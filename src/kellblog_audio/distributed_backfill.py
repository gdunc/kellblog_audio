"""Run-scoped state for regenerating the archive on parallel GitHub runners.

Everything a run produces lives under ``backfill/runs/<run_id>/`` in R2. Nothing here
writes to the live ``audio/`` keys, feed or catalog backups; see ``promote.py`` for that.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from kellblog_audio.catalog import Catalog, PostRow
from kellblog_audio.config import R2_BUCKET, VOICE_PROFILE
from kellblog_audio.ingest import ingest_all
from kellblog_audio.publish import backup_catalog, get_s3_client, restore_catalog, upload_bytes

_ALLOWED_ITEM_STATUSES = frozenset({"done", "error", "skip", "skipped"})
MAX_SHARD_COUNT = 256  # GitHub's job matrix limit
_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _required_done_fields(item: "ShardManifestItem") -> list[str]:
    required = {
        "audio_path": item.audio_path,
        "duration_sec": item.duration_sec,
        "audio_bytes": item.audio_bytes,
    }
    return [field for field, value in required.items() if value is None]

@dataclass(frozen=True)
class ShardManifestItem:
    slug: str
    status: str
    year: int | None = None
    audio_path: str | None = None
    duration_sec: int | None = None
    audio_bytes: int | None = None
    audio_etag: str | None = None
    error: str | None = None
    qa_passed: bool | None = None
    best_effort: bool | None = None
    reason: str | None = None
    retries: int | None = None
    wall_sec: int | None = None

    def __post_init__(self) -> None:
        if not self.slug:
            raise ValueError("manifest item slug is required")
        if self.status not in _ALLOWED_ITEM_STATUSES:
            raise ValueError(f"unsupported manifest item status: {self.status}")
        if self.status == "done":
            missing_fields = _required_done_fields(self)
            if missing_fields:
                missing = ", ".join(missing_fields)
                raise ValueError(
                    f"done manifest item missing required fields: {missing}"
                )

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in self.__dict__.items() if value is not None}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ShardManifestItem:
        return cls(**{key: data[key] for key in cls.__dataclass_fields__ if key in data})


@dataclass(frozen=True)
class ShardManifest:
    run_id: str
    shard_index: int | None = None
    shard_count: int | None = None
    provider: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    qa_checked: int | None = None
    items: list[ShardManifestItem] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        counts = {"done": 0, "error": 0, "skipped": 0}
        for item in self.items:
            if item.status == "done":
                counts["done"] += 1
            elif item.status == "error":
                counts["error"] += 1
            else:
                counts["skipped"] += 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        data = {
            "run_id": self.run_id,
            "shard_index": self.shard_index,
            "shard_count": self.shard_count,
            "provider": self.provider,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "qa_checked": self.qa_checked,
            "items": [item.to_dict() for item in self.items],
            "counts": self.counts,
        }
        return {key: value for key, value in data.items() if value is not None}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ShardManifest:
        return cls(
            run_id=data["run_id"],
            shard_index=data.get("shard_index"),
            shard_count=data.get("shard_count"),
            provider=data.get("provider"),
            started_at=data.get("started_at"),
            finished_at=data.get("finished_at"),
            qa_checked=data.get("qa_checked"),
            items=[ShardManifestItem.from_dict(item) for item in data.get("items", [])],
        )

    @classmethod
    def from_json(cls, raw: str) -> ShardManifest:
        return cls.from_dict(json.loads(raw))

    @classmethod
    def from_path(cls, path: Path) -> ShardManifest:
        return cls.from_json(path.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class ShardProgress:
    run_id: str
    shard_index: int
    shard_count: int
    assigned_count: int
    processed_count: int
    counts: dict[str, int]
    provider: str | None = None
    started_at: str | None = None
    updated_at: str | None = None
    finished_at: str | None = None
    last_slug: str | None = None
    last_status: str | None = None
    complete: bool = False
    error: str | None = None
    # Did this attempt finish an episode or save at least one new chunk?
    advanced: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {
            "run_id": self.run_id,
            "shard_index": self.shard_index,
            "shard_count": self.shard_count,
            "provider": self.provider,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "assigned_count": self.assigned_count,
            "processed_count": self.processed_count,
            "counts": self.counts,
            "last_slug": self.last_slug,
            "last_status": self.last_status,
            "complete": self.complete,
            "error": self.error,
            "advanced": self.advanced,
        }
        return {key: value for key, value in data.items() if value is not None}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ShardProgress":
        return cls(
            run_id=data["run_id"],
            shard_index=data["shard_index"],
            shard_count=data["shard_count"],
            provider=data.get("provider"),
            started_at=data.get("started_at"),
            updated_at=data.get("updated_at"),
            finished_at=data.get("finished_at"),
            assigned_count=data["assigned_count"],
            processed_count=data["processed_count"],
            counts=data.get("counts", {"done": 0, "error": 0, "skipped": 0}),
            last_slug=data.get("last_slug"),
            last_status=data.get("last_status"),
            complete=bool(data.get("complete", False)),
            error=data.get("error"),
            advanced=data.get("advanced"),
        )

    @classmethod
    def from_json(cls, raw: str) -> "ShardProgress":
        return cls.from_dict(json.loads(raw))


@dataclass(frozen=True)
class BackfillProgressSnapshot:
    run_id: str
    shard_count: int
    assigned_count: int
    processed_count: int
    counts: dict[str, int]
    shards: list[ShardProgress] = field(default_factory=list)


@dataclass(frozen=True)
class ShardManifestSnapshot:
    run_id: str
    shard_count: int
    found_shards: list[int] = field(default_factory=list)
    missing_shards: list[int] = field(default_factory=list)
    unexpected_keys: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RunPlan:
    """The fixed worklist and shard assignment of a run, so resumes are identical."""

    run_id: str
    voice_profile: str
    created_at: str
    years: str
    slugs: list[str]
    shards: list[list[str]]
    posts: dict[str, dict[str, Any]]
    ineligible: list[str] = field(default_factory=list)

    @property
    def shard_count(self) -> int:
        return len(self.shards)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "RunPlan":
        return cls(**json.loads(raw))


@dataclass(frozen=True)
class BackfillAutoRestartPlan:
    should_dispatch: bool
    reason: str
    next_resume_depth: int
    missing_shards: list[int] = field(default_factory=list)


def validate_run_id(run_id: str) -> str:
    value = (run_id or "").strip()
    if not _RUN_ID_PATTERN.match(value):
        raise ValueError(f"invalid run_id: {run_id!r}")
    return value


def run_key(run_id: str, suffix: str) -> str:
    return f"backfill/runs/{run_id}/{suffix}"


def baseline_catalog_key(run_id: str) -> str:
    return run_key(run_id, "baseline/catalog.sqlite")


def final_catalog_key(run_id: str) -> str:
    return run_key(run_id, "catalog/final.sqlite")


def plan_key(run_id: str) -> str:
    return run_key(run_id, "plan.json")


def staged_audio_key(run_id: str, year: int | None, slug: str) -> str:
    return run_key(run_id, f"audio/{year or 1970}/{slug}.mp3")


def staged_qa_key(run_id: str, slug: str) -> str:
    return run_key(run_id, f"qa/{slug}.qa.json")


def chunk_prefix(run_id: str, slug: str) -> str:
    return run_key(run_id, f"chunks/{slug}/")


def nightly_chunk_prefix(slug: str) -> str:
    return f"backfill/nightly/chunks/{slug}/"


def _manifest_prefix(run_id: str) -> str:
    return run_key(run_id, "manifests/")


def manifest_key(run_id: str, shard_index: int, shard_count: int) -> str:
    return f"{_manifest_prefix(run_id)}shard-{shard_index}-of-{shard_count}.json"


def shard_checkpoint_key(run_id: str, shard_index: int, shard_count: int) -> str:
    return run_key(run_id, f"checkpoints/shard-{shard_index}-of-{shard_count}.json")


def shard_progress_key(run_id: str, shard_index: int, shard_count: int) -> str:
    return run_key(run_id, f"progress/shard-{shard_index}-of-{shard_count}.json")


def is_missing_error(exc: Exception) -> bool:
    text = str(exc)
    return "NoSuchKey" in text or "Not Found" in text or "(404)" in text


def read_object(client, key: str) -> bytes | None:
    """Return the object's bytes, or None only if it does not exist."""
    try:
        return client.get_object(Bucket=R2_BUCKET, Key=key)["Body"].read()
    except Exception as exc:
        if is_missing_error(exc):
            return None
        raise


def list_keys(client, prefix: str) -> list[str]:
    paginator = client.get_paginator("list_objects_v2")
    return [
        item["Key"]
        for page in paginator.paginate(Bucket=R2_BUCKET, Prefix=prefix)
        for item in page.get("Contents", [])
    ]


# ---------------------------------------------------------------------------
# Chunk storage
# ---------------------------------------------------------------------------


def _ffprobe_codec(path: Path) -> str:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
         "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def _flac_source_codec(path: Path) -> str:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags=source_codec",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip() or "pcm_s16le"


class R2ChunkStore:
    """``ChunkStore`` that keeps finished chunk WAVs in R2 as FLAC.

    Other files the engine saves alongside them (JSON stats) are stored byte for byte.
    16/24-bit audio round-trips exactly; float WAVs are stored at 24 bits, far below
    anything audible. The original sample format is restored on the way out.
    """

    def __init__(self, client, prefix: str, on_put: Callable[[], None] | None = None) -> None:
        self.client = client
        self.prefix = prefix
        self.on_put = on_put

    def _key(self, key: str, path: Path) -> str:
        return f"{self.prefix}{key}" + (".flac" if path.suffix == ".wav" else path.suffix)

    def get(self, key: str, dest: Path) -> bool:
        payload = read_object(self.client, self._key(key, dest))
        if payload is None:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.suffix != ".wav":
            dest.write_bytes(payload)
            return True
        with tempfile.TemporaryDirectory() as tmp:
            flac = Path(tmp) / "chunk.flac"
            flac.write_bytes(payload)
            try:
                codec = _flac_source_codec(flac)
                subprocess.run(
                    ["ffmpeg", "-y", "-i", str(flac), "-map_metadata", "-1",
                     "-c:a", codec, str(dest)],
                    check=True, capture_output=True,
                )
            except subprocess.CalledProcessError:
                dest.unlink(missing_ok=True)
                return False  # a damaged chunk is simply rendered again
        return True

    def put(self, key: str, path: Path) -> None:
        if path.suffix != ".wav":
            upload_bytes(
                self.client, path.read_bytes(), self._key(key, path), "application/octet-stream"
            )
            return
        codec = _ffprobe_codec(path)
        with tempfile.TemporaryDirectory() as tmp:
            flac = Path(tmp) / "chunk.flac"
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(path), "-c:a", "flac", "-sample_fmt",
                 "s16" if codec in {"pcm_s16le", "pcm_u8"} else "s32",
                 "-metadata", f"source_codec={codec}", str(flac)],
                check=True, capture_output=True,
            )
            upload_bytes(self.client, flac.read_bytes(), self._key(key, path), "audio/flac")
        if self.on_put:
            self.on_put()

    def clear(self) -> None:
        for key in list_keys(self.client, self.prefix):
            self.client.delete_object(Bucket=R2_BUCKET, Key=key)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def parse_years(raw: str | None) -> set[int] | None:
    """``"2025-2026"``, ``"2024"`` or ``"2009,2011-2012"``; blank means every year."""
    text = (raw or "").strip()
    if not text:
        return None
    years: set[int] = set()
    for token in text.split(","):
        match = re.fullmatch(r"\s*(\d{4})\s*(?:-\s*(\d{4})\s*)?", token)
        if not match:
            raise ValueError(f"years must look like 2024 or 2025-2026, got {raw!r}")
        start, end = int(match.group(1)), int(match.group(2) or match.group(1))
        if end < start:
            raise ValueError(f"year range is backwards: {token.strip()}")
        years.update(range(start, end + 1))
    return years


def parse_slugs(raw: str | None) -> list[str]:
    return list(dict.fromkeys(s for s in re.split(r"[\s,]+", raw or "") if s))


def is_eligible(post: PostRow) -> bool:
    return bool(
        post.text
        and not post.paywalled
        and post.audio_status not in ("skip", "paywalled")
        and post.voice_profile != VOICE_PROFILE
    )


def select_worklist(
    catalog: Catalog, *, years: str | None = None, slugs: str | None = None
) -> tuple[list[PostRow], list[str]]:
    """Return (posts to regenerate, requested slugs that need no work)."""
    wanted_years = parse_years(years)
    wanted_slugs = parse_slugs(slugs)
    posts = catalog.list_by_filter()
    ineligible: list[str] = []
    if wanted_slugs:
        by_slug = {post.slug: post for post in posts}
        unknown = [slug for slug in wanted_slugs if slug not in by_slug]
        if unknown:
            raise ValueError("unknown slugs: " + ", ".join(unknown))
        posts = [by_slug[slug] for slug in wanted_slugs]
        ineligible = [post.slug for post in posts if not is_eligible(post)]
    if wanted_years is not None:
        posts = [post for post in posts if post.year in wanted_years]
    return [post for post in posts if is_eligible(post)], ineligible


def balance_shards(sizes: dict[str, int], shard_count: int) -> list[list[str]]:
    """Greedy longest-first assignment to the lightest shard; empty shards are dropped."""
    if not 1 <= shard_count <= MAX_SHARD_COUNT:
        raise ValueError(f"shard_count must be between 1 and {MAX_SHARD_COUNT}")
    shards: list[list[str]] = [[] for _ in range(shard_count)]
    loads = [0] * shard_count
    for slug, size in sorted(sizes.items(), key=lambda item: (-item[1], item[0])):
        target = loads.index(min(loads))
        shards[target].append(slug)
        loads[target] += size
    return [shard for shard in shards if shard]


def load_run_plan(run_id: str, client=None) -> RunPlan:
    raw = read_object(client or get_s3_client(), plan_key(run_id))
    if raw is None:
        raise ValueError(f"no plan found for run_id: {run_id}")
    plan = RunPlan.from_json(raw.decode("utf-8"))
    if plan.run_id != run_id:
        raise ValueError(f"plan run_id mismatch: {plan.run_id} != {run_id}")
    return plan


def create_run_plan(
    catalog: Catalog,
    run_id: str,
    *,
    shard_count: int,
    years: str | None = None,
    slugs: str | None = None,
) -> RunPlan:
    """Restore the latest live catalog, ingest, and fix this run's worklist.

    Never falls back to an empty catalog: a feed built from one would drop episodes.
    """
    run_id = validate_run_id(run_id)
    client = get_s3_client()
    if read_object(client, plan_key(run_id)) is not None:
        raise ValueError(f"run {run_id} already has a plan; resume it instead")
    if not restore_catalog(catalog):
        raise RuntimeError("no live catalog backup found in R2; refusing to start")
    catalog.init_schema()
    if not catalog.list_by_filter(audio_status="done"):
        raise RuntimeError("the restored live catalog has no finished episodes; aborting")
    ingest_all(catalog)

    posts, ineligible = select_worklist(catalog, years=years, slugs=slugs)
    if not posts:
        raise ValueError(
            f"nothing to regenerate for years={years or 'all'} slugs={slugs or 'none'}"
        )
    plan = RunPlan(
        run_id=run_id,
        voice_profile=VOICE_PROFILE,
        created_at=datetime.now(timezone.utc).isoformat(),
        years=(years or "").strip(),
        slugs=parse_slugs(slugs),
        shards=balance_shards({p.slug: len(p.text or "") for p in posts}, shard_count),
        posts={
            p.slug: {"year": p.year, "content_hash": p.content_hash, "chars": len(p.text or "")}
            for p in posts
        },
        ineligible=ineligible,
    )
    backup_catalog(catalog, key=baseline_catalog_key(run_id))
    # The plan is written last: its presence means the baseline is complete.
    upload_bytes(client, plan.to_json().encode("utf-8"), plan_key(run_id), "application/json")
    return plan


def read_shard_checkpoint(
    run_id: str,
    shard_index: int,
    shard_count: int,
) -> ShardManifest | None:
    key = shard_checkpoint_key(run_id, shard_index, shard_count)
    client = get_s3_client()
    try:
        body = client.get_object(Bucket=R2_BUCKET, Key=key)["Body"].read()
    except Exception as exc:
        if "NoSuchKey" in str(exc) or "Not Found" in str(exc):
            return None
        raise

    checkpoint = ShardManifest.from_json(body.decode("utf-8"))
    if checkpoint.run_id != run_id:
        raise ValueError(
            f"checkpoint run_id mismatch for {key}: {checkpoint.run_id} != {run_id}"
        )
    if checkpoint.shard_index != shard_index:
        raise ValueError(
            f"checkpoint shard_index mismatch for {key}: {checkpoint.shard_index} != {shard_index}"
        )
    if checkpoint.shard_count != shard_count:
        raise ValueError(
            f"checkpoint shard_count mismatch for {key}: {checkpoint.shard_count} != {shard_count}"
        )
    return checkpoint


def read_backfill_progress(run_id: str) -> BackfillProgressSnapshot:
    client = get_s3_client()
    prefix = f"backfill/runs/{run_id}/progress/"
    pattern = re.compile(rf"^{re.escape(prefix)}shard-([0-9]+)-of-([0-9]+)\.json$")
    paginator = client.get_paginator("list_objects_v2")
    keys: list[str] = []

    for page in paginator.paginate(Bucket=R2_BUCKET, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            if pattern.match(key):
                keys.append(key)

    if not keys:
        raise ValueError(f"no shard progress found for run_id: {run_id}")

    shards: list[ShardProgress] = []
    shard_count: int | None = None
    assigned_count = 0
    processed_count = 0
    counts = {"done": 0, "error": 0, "skipped": 0}

    for key in sorted(keys):
        body = client.get_object(Bucket=R2_BUCKET, Key=key)["Body"].read()
        progress = ShardProgress.from_json(body.decode("utf-8"))
        if progress.run_id != run_id:
            raise ValueError(f"progress run_id mismatch for {key}: {progress.run_id} != {run_id}")
        if shard_count is None:
            shard_count = progress.shard_count
        elif progress.shard_count != shard_count:
            raise ValueError(
                f"progress shard_count mismatch for {key}: {progress.shard_count} != {shard_count}"
            )
        shards.append(progress)
        assigned_count += progress.assigned_count
        processed_count += progress.processed_count
        counts["done"] += progress.counts.get("done", 0)
        counts["error"] += progress.counts.get("error", 0)
        counts["skipped"] += progress.counts.get("skipped", 0)

    shards.sort(key=lambda progress: progress.shard_index)
    return BackfillProgressSnapshot(
        run_id=run_id,
        shard_count=shard_count or 0,
        assigned_count=assigned_count,
        processed_count=processed_count,
        counts=counts,
        shards=shards,
    )


def read_backfill_manifest_state(run_id: str, shard_count: int) -> ShardManifestSnapshot:
    if shard_count < 1:
        raise ValueError("shard_count must be >= 1")

    client = get_s3_client()
    prefix = _manifest_prefix(run_id)
    pattern = re.compile(rf"^{re.escape(prefix)}shard-([0-9]+)-of-([0-9]+)\.json$")
    paginator = client.get_paginator("list_objects_v2")
    found_shards: set[int] = set()
    unexpected_keys: list[str] = []

    for page in paginator.paginate(Bucket=R2_BUCKET, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            match = pattern.match(key)
            if not match:
                unexpected_keys.append(key)
                continue
            shard_index = int(match.group(1))
            key_shard_count = int(match.group(2))
            if key_shard_count != shard_count or not 0 <= shard_index < shard_count:
                unexpected_keys.append(key)
                continue
            found_shards.add(shard_index)

    found = sorted(found_shards)
    missing = sorted(set(range(shard_count)) - found_shards)
    return ShardManifestSnapshot(
        run_id=run_id,
        shard_count=shard_count,
        found_shards=found,
        missing_shards=missing,
        unexpected_keys=sorted(unexpected_keys),
    )


def plan_backfill_auto_restart(
    *,
    run_id: str,
    shard_count: int,
    auto_resume: bool = True,
    resume_depth: int = 0,
    max_auto_resumes: int = 10,
    stalled_shards: list[int] | None = None,
) -> BackfillAutoRestartPlan:
    """Continue a run while shards are unfinished and at least one is still advancing.

    A failed finalize is deliberately not retried here: re-running it is safe, but a
    person should see why promotion failed first.
    """
    if resume_depth < 0:
        raise ValueError("resume_depth must be >= 0")
    if max_auto_resumes < 0:
        raise ValueError("max_auto_resumes must be >= 0")

    def decide(dispatch: bool, reason: str, missing: list[int] | None = None):
        return BackfillAutoRestartPlan(dispatch, reason, resume_depth + 1, missing or [])

    if not auto_resume:
        return decide(False, "auto-resume disabled")
    missing = read_backfill_manifest_state(run_id, shard_count).missing_shards
    if not missing:
        return decide(False, "every shard is complete")
    if resume_depth >= max_auto_resumes:
        return decide(False, f"resume limit reached ({resume_depth}/{max_auto_resumes})", missing)
    shard_list = ",".join(str(shard) for shard in missing)
    if set(missing) <= set(stalled_shards or []):
        return decide(False, f"no progress on unfinished shards: {shard_list}", missing)
    return decide(True, f"unfinished shards: {shard_list}", missing)


def stalled_shards(run_id: str) -> list[int]:
    """Shards whose latest attempt neither finished an episode nor saved a chunk."""
    try:
        progress = read_backfill_progress(run_id)
    except ValueError:
        return []  # no runner ever reported, so a retry is safe
    return [s.shard_index for s in progress.shards if not s.complete and s.advanced is False]


def validate_manifests(plan: RunPlan, manifests: list[ShardManifest]) -> list[ShardManifestItem]:
    """Check that the manifests cover exactly this run's worklist, shard by shard."""
    seen_shards: set[int] = set()
    items: list[ShardManifestItem] = []
    for manifest in manifests:
        if manifest.run_id != plan.run_id:
            raise ValueError(f"manifest run_id mismatch: {manifest.run_id} != {plan.run_id}")
        if manifest.shard_count != plan.shard_count:
            raise ValueError(
                f"manifest shard_count mismatch: {manifest.shard_count} != {plan.shard_count}"
            )
        index = manifest.shard_index
        if index is None or not 0 <= index < plan.shard_count or index in seen_shards:
            raise ValueError(f"missing, duplicate or out-of-range shard_index: {index}")
        seen_shards.add(index)
        slugs = [item.slug for item in manifest.items]
        if sorted(slugs) != sorted(plan.shards[index]):
            raise ValueError(f"shard {index} manifest does not match its assigned worklist")
        items.extend(manifest.items)
    if len(seen_shards) != plan.shard_count:
        raise ValueError("missing shard manifests")
    return sorted(items, key=lambda item: item.slug)
