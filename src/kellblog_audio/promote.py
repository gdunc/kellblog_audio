"""Move a regeneration run's staged audio onto the live podcast, and back again.

Order of live writes in ``finalize_run(publish=True)``:

1. ``backfill/runs/<run_id>/catalog/pre-promotion.sqlite`` and ``pre-promotion-qa.zip``
2. ``backfill/runs/<run_id>/promotion.json``: what is about to be replaced
3. per episode: ``audio/...`` copied to ``archive/voice-v1/...``, then staged over ``audio/...``
4. QA backup, catalog backup, site assets and ``feed.xml``, catalog backup again
5. ``promoted.json``, then the staged audio is deleted

Everything that can refuse the run (manifests, staged files, live catalog, feed
comparison) is checked before step 1, and every step is safe to repeat.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from kellblog_audio import publish as publish_mod
from kellblog_audio.catalog import Catalog
from kellblog_audio.config import R2_BUCKET, VOICE_PROFILE
from kellblog_audio.distributed_backfill import (
    RunPlan,
    ShardManifest,
    ShardManifestItem,
    final_catalog_key,
    is_missing_error,
    load_run_plan,
    manifest_key,
    read_object,
    run_key,
    staged_audio_key,
    staged_qa_key,
    validate_manifests,
    validate_run_id,
)
from kellblog_audio.podcast import build_feed, episode_guid


@dataclass(frozen=True)
class ObjectInfo:
    size: int
    etag: str

    def same_as(self, other: "ObjectInfo") -> bool:
        # A multipart ETag ("...-N") is not a content hash, and a server-side copy
        # turns it into a plain one, so only the size can be compared.
        if "-" in self.etag or "-" in other.etag:
            return self.size == other.size
        return self.size == other.size and self.etag == other.etag


def _head(client, key: str) -> ObjectInfo | None:
    try:
        resp = client.head_object(Bucket=R2_BUCKET, Key=key)
    except Exception as exc:
        if is_missing_error(exc):
            return None
        raise
    return ObjectInfo(int(resp["ContentLength"]), str(resp.get("ETag", "")).strip('"'))


def _copy_verified(client, source: str, target: str) -> ObjectInfo:
    client.copy_object(
        Bucket=R2_BUCKET, CopySource={"Bucket": R2_BUCKET, "Key": source}, Key=target
    )
    expected, actual = _head(client, source), _head(client, target)
    if expected is None or actual is None or not actual.same_as(expected):
        raise RuntimeError(f"copy verification failed: {source} -> {target}")
    return actual


def _put_json(client, key: str, payload: Any) -> None:
    publish_mod.upload_bytes(
        client, json.dumps(payload, indent=2, sort_keys=True).encode(), key, "application/json"
    )


def _get_json(client, key: str) -> Any | None:
    raw = read_object(client, key)
    return None if raw is None else json.loads(raw.decode("utf-8"))


def _live_key(year: int | None, slug: str) -> str:
    return f"audio/{year or 1970}/{slug}.mp3"


def _archive_key(year: int | None, slug: str) -> str:
    return f"{publish_mod.ARCHIVE_PREFIX}/{year or 1970}/{slug}.mp3"


# ---------------------------------------------------------------------------
# Feed safety
# ---------------------------------------------------------------------------


def _feed_guids(xml: str | bytes) -> list[str]:
    root = ET.fromstring(xml.encode("utf-8") if isinstance(xml, str) else xml)
    return [(item.findtext("guid") or "").strip() for item in root.iter("item")]


def _check_feed(client, catalog: Catalog, *, must_include: list[str]) -> int:
    """Refuse to publish a feed that would lose episodes compared with the live one."""
    live = read_object(client, "feed.xml")
    if live is None:
        raise RuntimeError("no live feed.xml found; refusing to publish")
    live_guids = _feed_guids(live)
    catalog.assign_episode_numbers()
    publish_mod.check_qa_coverage(catalog.list_by_filter(audio_status="done"))
    new_guids = _feed_guids(build_feed(catalog, require_qa=True))
    lost = set(live_guids) - set(new_guids)
    if lost or len(new_guids) < len(live_guids):
        raise RuntimeError(
            f"new feed would drop episodes ({len(live_guids)} live, {len(new_guids)} new, "
            f"{len(lost)} GUIDs missing); nothing was changed"
        )
    hidden = [slug for slug in must_include if episode_guid(slug) not in new_guids]
    if hidden:
        raise RuntimeError("regenerated episodes missing from the new feed: " + ", ".join(hidden))
    return len(new_guids)


def _restore_live_state(workdir: Path) -> Catalog:
    catalog = Catalog(workdir / "live.sqlite")
    if not publish_mod.restore_catalog(catalog):
        raise RuntimeError("no live catalog backup found in R2")
    catalog.init_schema()
    if not publish_mod.restore_qa_reports():
        # Backing up only this run's reports would hide every other episode's history.
        raise RuntimeError("no QA report backup found in R2")
    return catalog


def _publish(catalog: Catalog) -> None:
    # Audio is already in place, so record it before the feed: if publishing fails,
    # the nightly job or a re-run publishes from an accurate catalog.
    publish_mod.backup_qa_reports()
    publish_mod.backup_catalog(catalog)
    publish_mod.publish_to_r2(catalog, upload_audio=False, mark_published=False)


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def _summary_rows(items: list[ShardManifestItem], outcomes: dict[str, str]) -> list[dict]:
    rows = []
    for item in items:
        if item.status != "done":
            qa = "-"
        elif item.best_effort:
            qa = "best_effort"
        else:
            qa = "pass" if item.qa_passed else "waived"
        rows.append(
            {
                "slug": item.slug,
                "status": outcomes.get(item.slug, "staged" if item.status == "done" else item.status),
                "qa": qa,
                "retries": item.retries,
                "audio_min": round((item.duration_sec or 0) / 60, 1),
                "wall_min": round((item.wall_sec or 0) / 60, 1),
                "best_effort_reason": item.reason if item.best_effort else None,
                "error": item.error,
            }
        )
    return rows


def _write_step_summary(run_id: str, rows: list[dict], *, published: bool) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        f"## Run `{run_id}`: {'published' if published else 'staged, not published'}",
        "",
        "| Episode | Status | QA | Retries | Audio min | Wall min (last attempt) |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        status = f"{r['status']}: {r['error']}" if r["error"] else r["status"]
        status = status.replace("|", "/").replace("\n", " ")
        retries = "-" if r["retries"] is None else r["retries"]
        lines.append(
            f"| {r['slug']} | {status} | {r['qa']} | {retries} | {r['audio_min']} | {r['wall_min']} |"
        )
    best = [r for r in rows if r["qa"] == "best_effort"]
    if best:
        lines += ["", "### Best effort (please listen)", ""]
        lines += [f"- `{r['slug']}`: {r['best_effort_reason']}" for r in best]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Finalize / promote
# ---------------------------------------------------------------------------


def _load_manifests(client, plan: RunPlan) -> tuple[list[ShardManifest], list[int]]:
    """Read exactly this run's manifests from R2; no local directory is consulted."""
    manifests, missing = [], []
    for index in range(plan.shard_count):
        raw = read_object(client, manifest_key(plan.run_id, index, plan.shard_count))
        if raw is None:
            missing.append(index)
        else:
            manifests.append(ShardManifest.from_json(raw.decode("utf-8")))
    return manifests, missing


def _check_staged(client, plan: RunPlan, items: list[ShardManifestItem]) -> None:
    problems = []
    for item in items:
        if item.status != "done":
            continue
        staged = _head(client, staged_audio_key(plan.run_id, plan.posts[item.slug]["year"], item.slug))
        if staged is None:
            problems.append(f"{item.slug}: staged audio missing")
        elif staged.size != item.audio_bytes or (item.audio_etag and staged.etag != item.audio_etag):
            problems.append(f"{item.slug}: staged audio does not match its manifest")
        elif _head(client, staged_qa_key(plan.run_id, item.slug)) is None:
            problems.append(f"{item.slug}: QA report missing")
    if problems:
        raise RuntimeError("staged files failed validation:\n" + "\n".join(problems))


def _skip_reason(row, plan: RunPlan, slug: str) -> str | None:
    if row is None:
        return "not in the live catalog yet"
    if row.paywalled or row.audio_status in ("skip", "paywalled"):
        return "now paywalled or skipped"
    if row.content_hash != plan.posts[slug]["content_hash"]:
        return "text changed since the baseline"
    if row.voice_profile == plan.voice_profile and row.backfill_run_id != plan.run_id:
        return "already in the new voice"
    return None


def _delete_staged_audio(client, plan: RunPlan) -> None:
    for slug, post in plan.posts.items():
        client.delete_object(Bucket=R2_BUCKET, Key=staged_audio_key(plan.run_id, post["year"], slug))


def finalize_run(
    run_id: str,
    *,
    publish: bool = False,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Validate a run and, with ``publish``, promote it. ``dry_run`` writes nothing to R2."""
    run_id = validate_run_id(run_id)
    client = publish_mod.get_s3_client()
    plan = load_run_plan(run_id, client)

    if _head(client, run_key(run_id, "rolled-back.json")):
        raise RuntimeError(f"run {run_id} was rolled back; start a new run")
    if _head(client, run_key(run_id, "promoted.json")):
        log(f"Run {run_id} is already published; only staged audio is left to clean up.")
        if not dry_run:
            _delete_staged_audio(client, plan)
        return {"run_id": run_id, "complete": True, "published": True}

    manifests, missing = _load_manifests(client, plan)
    if missing:
        log(f"Run is incomplete; unfinished shards: {missing}")
        return {"run_id": run_id, "complete": False, "published": False, "missing_shards": missing}
    items = validate_manifests(plan, manifests)
    _check_staged(client, plan, items)

    outcomes: dict[str, str] = {}

    def report(*, published: bool) -> dict[str, Any]:
        rows = _summary_rows(items, outcomes)
        summary = {
            "run_id": run_id,
            "complete": True,
            "published": published,
            "voice_profile": plan.voice_profile,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "ineligible": plan.ineligible,
            "episodes": rows,
        }
        if not dry_run:
            _put_json(client, run_key(run_id, "reports/summary.json"), summary)
        _write_step_summary(run_id, rows, published=published)
        for row in rows:
            log(f"{row['slug']}: {row['status']} (qa={row['qa']}) {row['error'] or ''}".rstrip())
        return summary

    if not publish and not dry_run:
        log("publish=false: nothing on the live podcast was changed.")
        return report(published=False)

    if plan.voice_profile != VOICE_PROFILE:
        raise RuntimeError(
            f"run voice {plan.voice_profile} differs from the configured {VOICE_PROFILE}"
        )

    with tempfile.TemporaryDirectory() as tmp:
        catalog = _restore_live_state(Path(tmp))
        # Keep the untouched state aside; it is uploaded once the feed check passes.
        before = Catalog(Path(tmp) / "before.sqlite")
        with sqlite3.connect(catalog.path) as source, sqlite3.connect(before.path) as target:
            source.backup(target)
        before_qa = Path(tmp) / "before-qa"
        shutil.copytree(publish_mod.QA_TRANSCRIPTS_DIR, before_qa)

        promote: list[tuple[ShardManifestItem, str, str]] = []  # item, staged key, live key
        year_of: dict[str, int | None] = {}
        for item in items:
            if item.status != "done":
                outcomes[item.slug] = item.status
                continue
            row = catalog.get(item.slug)
            reason = _skip_reason(row, plan, item.slug)
            if reason:
                outcomes[item.slug] = f"not promoted: {reason}"
                continue
            year_of[item.slug] = row.year
            staged_key = staged_audio_key(run_id, plan.posts[item.slug]["year"], item.slug)
            promote.append((item, staged_key, _live_key(row.year, item.slug)))

        for item, staged_key, _live in promote:
            qa_path = publish_mod.QA_TRANSCRIPTS_DIR / f"{item.slug}.qa.json"
            payload = read_object(client, staged_qa_key(run_id, item.slug))
            if payload is None:
                raise RuntimeError(f"QA report missing for {item.slug}")
            qa_path.write_bytes(payload)
            catalog.update_post(
                item.slug,
                audio_path=item.audio_path,
                audio_bytes=item.audio_bytes,
                duration_sec=item.duration_sec,
                audio_etag=item.audio_etag,
                voice_profile=plan.voice_profile,
                audio_status="done",
                audio_error=None,
                backfill_run_id=run_id,
            )

        count = _check_feed(client, catalog, must_include=[item.slug for item, _, _ in promote])
        log(f"Feed check passed: {count} episodes.")

        if dry_run:
            for item, staged_key, live_key in promote:
                archive_key = _archive_key(year_of[item.slug], item.slug)
                if _head(client, archive_key) is None and _head(client, live_key):
                    log(f"would copy {live_key} -> {archive_key}")
                log(f"would copy {staged_key} -> {live_key}")
                outcomes[item.slug] = "would be promoted"
            log("would back up QA reports and catalog, then publish feed.xml")
            return report(published=False)

        # Taken once: a retry must not replace the originals with half-promoted state.
        qa_snapshot_key = run_key(run_id, "catalog/pre-promotion-qa.zip")
        if _head(client, qa_snapshot_key) is None:
            publish_mod.backup_qa_reports(key=qa_snapshot_key, source_dir=before_qa)
        snapshot_key = run_key(run_id, "catalog/pre-promotion.sqlite")
        if _head(client, snapshot_key) is None:
            publish_mod.backup_catalog(before, key=snapshot_key)

        journal_key = run_key(run_id, "promotion.json")
        journal = _get_json(client, journal_key) or {}
        for item, _staged, live_key in promote:
            journal[item.slug] = {
                "live_key": live_key,
                "archive_key": _archive_key(year_of[item.slug], item.slug),
                "size": item.audio_bytes,
                "etag": item.audio_etag,
            }
        _put_json(client, journal_key, journal)

        for item, staged_key, live_key in promote:
            archive_key = journal[item.slug]["archive_key"]
            live, staged = _head(client, live_key), _head(client, staged_key)
            if staged is None:
                raise RuntimeError(f"staged audio disappeared: {staged_key}")
            # Never overwrite an archived original, and never archive our own new audio.
            if live and _head(client, archive_key) is None and live != staged:
                _copy_verified(client, live_key, archive_key)
            promoted = _copy_verified(client, staged_key, live_key)
            catalog.update_post(item.slug, audio_etag=promoted.etag)
            outcomes[item.slug] = "promoted"
            log(f"promoted {item.slug}")

        _publish(catalog)
        for item, _staged, _live in promote:
            row = catalog.get(item.slug)
            if row and not row.feed_published_at:
                catalog.mark_feed_published(item.slug)
        publish_mod.backup_catalog(catalog)
        publish_mod.backup_catalog(catalog, key=final_catalog_key(run_id))

    summary = report(published=True)
    _put_json(client, run_key(run_id, "promoted.json"), {"promoted": sorted(journal)})
    _delete_staged_audio(client, plan)
    return summary


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------

_ROLLBACK_FIELDS = (
    "audio_path",
    "duration_sec",
    "voice_profile",
    "audio_status",
    "audio_error",
    "backfill_run_id",
)


def rollback_run(
    run_id: str, *, dry_run: bool = False, log: Callable[[str], None] = print
) -> dict[str, list[str]]:
    """Put a run's archived audio and catalog rows back. ``dry_run`` writes nothing."""
    run_id = validate_run_id(run_id)
    client = publish_mod.get_s3_client()
    journal = _get_json(client, run_key(run_id, "promotion.json"))
    if not journal:
        raise RuntimeError(f"run {run_id} never promoted anything; nothing to roll back")

    restored: list[str] = []
    skipped: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        before = Catalog(workdir / "before.sqlite")
        if not publish_mod.restore_catalog(
            before, key=run_key(run_id, "catalog/pre-promotion.sqlite")
        ):
            raise RuntimeError("pre-promotion catalog snapshot is missing")
        before.init_schema()
        catalog = _restore_live_state(workdir)

        qa_zip = workdir / "before-qa.zip"
        client.download_file(
            R2_BUCKET, run_key(run_id, "catalog/pre-promotion-qa.zip"), str(qa_zip)
        )
        with zipfile.ZipFile(qa_zip) as zf:
            old_reports = {name: zf.read(name) for name in zf.namelist()}

        copies: list[tuple[str, str, str]] = []
        for slug, record in sorted(journal.items()):
            row, old = catalog.get(slug), before.get(slug)
            live, archive = _head(client, record["live_key"]), _head(client, record["archive_key"])
            if row is None or old is None or archive is None:
                skipped.append(f"{slug}: no archived original, left as it is")
                continue
            if live is None:
                skipped.append(f"{slug}: live audio was removed (paywalled?), left as it is")
                continue
            if not live.same_as(archive):
                if (live.size, live.etag) != (record["size"], record["etag"]):
                    skipped.append(f"{slug}: live audio changed since promotion, left as it is")
                    continue
                copies.append((slug, record["archive_key"], record["live_key"]))
            fields = {name: getattr(old, name) for name in _ROLLBACK_FIELDS}
            if row.audio_status == "stale":
                fields["audio_status"] = "stale"
            catalog.update_post(slug, audio_bytes=archive.size, audio_etag=archive.etag, **fields)
            report_path = publish_mod.QA_TRANSCRIPTS_DIR / f"{slug}.qa.json"
            if report_path.name in old_reports:
                report_path.write_bytes(old_reports[report_path.name])
            else:
                report_path.unlink(missing_ok=True)
            restored.append(slug)

        _check_feed(client, catalog, must_include=[])

        for line in skipped:
            log(line)
        if dry_run:
            for _slug, source, target in copies:
                log(f"would copy {source} -> {target}")
            log(f"would restore {len(restored)} catalog rows and republish the feed")
        else:
            for slug, source, target in copies:
                _copy_verified(client, source, target)
                log(f"restored {slug}")
            _publish(catalog)
            publish_mod.backup_catalog(catalog)
            _put_json(client, run_key(run_id, "rolled-back.json"), {"restored": restored})
            log(f"Rolled back {len(restored)} episodes; {len(skipped)} left as they are.")
    return {"restored": restored, "skipped": skipped}
