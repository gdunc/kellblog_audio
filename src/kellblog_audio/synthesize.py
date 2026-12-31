"""Synthesize episodes from catalog text."""

from __future__ import annotations

import hashlib
import resource
import shutil
import signal
import tempfile
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

# ---------------------------------------------------------------------------
# Graceful-shutdown support
#
# When the OS delivers SIGTERM (e.g. macOS memory-pressure kill, `kill <pid>`,
# or launchd stopping the process) we set this event.  synthesize_batch checks
# the flag between episodes so the in-progress chunk can finish and the catalog
# entry can be committed before we exit – avoiding a partial-write.
#
# SIGKILL (kill -9) cannot be caught; in that case Chatterbox's multiprocessing
# semaphores leak (harmless warning from resource_tracker at shutdown).
# ---------------------------------------------------------------------------
_stop_requested = threading.Event()


def _handle_stop_signal(signum: int, _frame: object) -> None:
    _stop_requested.set()


signal.signal(signal.SIGTERM, _handle_stop_signal)

from kellblog_audio.catalog import Catalog
from kellblog_audio.config import (
    AUDIO_DIR,
    DATA_DIR,
    MAX_AUDIO_BODY_WPM,
    OUTPUT_DIR,
    get_settings,
)
from kellblog_audio.distributed_backfill import (
    ShardManifest,
    ShardManifestItem,
    ShardProgress,
    read_shard_checkpoint,
    shard_checkpoint_key,
    shard_progress_key,
)
from kellblog_audio.intro_outro import SPOKEN_OUTRO, spoken_intro
from kellblog_audio.publish import get_s3_client, upload_bytes
from kellblog_audio.qa import qa_post_audio, queue_audio_rerun
from kellblog_audio.tts import (
    TTSProvider,
    get_provider,
    merge_audio_parts,
    synthesize_text_to_wav,
    wav_to_mp3,
)

OUTRO_CACHE_DIR = DATA_DIR / "tts_cache"


def audio_output_path(year: int, slug: str) -> Path:
    return AUDIO_DIR / str(year) / f"{slug}.mp3"


def preview_output_path(year: int, slug: str) -> Path:
    return OUTPUT_DIR / "previews" / str(year) / f"{slug}.mp3"


def shard_index_for(slug: str, shard_count: int) -> int:
    """Stable shard assignment for a slug (independent of process/list ordering)."""
    digest = hashlib.md5(slug.encode("utf-8")).hexdigest()
    return int(digest, 16) % shard_count


def _provider_cache_key(provider: TTSProvider) -> str:
    attrs = [
        provider.name,
        str(getattr(provider, "voice", "")),
        str(getattr(provider, "exaggeration", "")),
        str(getattr(provider, "cfg_weight", "")),
        str(getattr(provider, "reference_voice_url", "")),
    ]
    digest = hashlib.sha256("|".join(attrs).encode("utf-8")).hexdigest()[:16]
    return f"{provider.name}-{digest}"


def synthesize_outro_to_wav(provider: TTSProvider, out_wav: Path) -> None:
    """Synthesize the shared outro once per provider/voice and reuse it."""
    OUTRO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = OUTRO_CACHE_DIR / f"outro-{_provider_cache_key(provider)}.wav"
    if not cache_path.exists():
        with tempfile.TemporaryDirectory(dir=OUTRO_CACHE_DIR) as tmp:
            tmp_cache = Path(tmp) / cache_path.name
            synthesize_text_to_wav(provider, SPOKEN_OUTRO, tmp_cache)
            tmp_cache.replace(cache_path)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(cache_path, out_wav)


def validate_audio_duration(post, duration_sec: int | None) -> None:
    if not post.word_count or not duration_sec:
        return
    body_wpm = post.word_count * 60.0 / duration_sec
    if body_wpm > MAX_AUDIO_BODY_WPM:
        raise RuntimeError(
            "Implausibly short audio for "
            f"{post.slug}: {duration_sec}s for {post.word_count} body words "
            f"({body_wpm:.1f} body wpm, limit {MAX_AUDIO_BODY_WPM:g})"
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _manifest_done_item(
    catalog: Catalog,
    slug: str,
    *,
    year: int | None,
    audio_etag: str | None = None,
) -> ShardManifestItem:
    post = catalog.get(slug)
    if post is None:
        raise ValueError(f"Post {slug} missing after synthesis")
    return ShardManifestItem(
        slug=slug,
        status="done",
        year=post.year if post.year is not None else year,
        audio_path=post.audio_path,
        duration_sec=post.duration_sec,
        audio_bytes=post.audio_bytes,
        audio_etag=audio_etag or post.audio_etag,
    )


def _progress_payload(
    *,
    run_id: str,
    shard_index: int,
    shard_count: int,
    assigned_count: int,
    processed_count: int,
    done: int,
    errors: int,
    skipped: int,
    provider_name: str | None,
    started_at: str | None,
    last_slug: str | None,
    last_status: str | None,
    complete: bool,
    error: str | None = None,
) -> str:
    progress = ShardProgress(
        run_id=run_id,
        shard_index=shard_index,
        shard_count=shard_count,
        provider=provider_name,
        started_at=started_at,
        updated_at=_now_iso(),
        finished_at=_now_iso() if complete else None,
        assigned_count=assigned_count,
        processed_count=processed_count,
        counts={"done": done, "error": errors, "skipped": skipped},
        last_slug=last_slug,
        last_status=last_status,
        complete=complete,
        error=error,
    )
    return progress.to_json()


def synthesize_post(
    catalog: Catalog,
    slug: str,
    provider_name: str | None = None,
    *,
    force: bool = False,
    provider: TTSProvider | None = None,
    output_path: Path | None = None,
    update_catalog: bool = True,
) -> Path | None:
    post = catalog.get(slug)
    if not post or not post.text:
        raise ValueError(f"Post {slug} not ingested or has no text")
    if post.audio_status == "skip":
        return None
    out_path = output_path or audio_output_path(post.year or 1970, slug)
    if (
        output_path is None
        and out_path.exists()
        and post.audio_status == "done"
        and not force
    ):
        return out_path

    if provider is None:
        provider = get_provider(provider_name)
    intro = spoken_intro(post.title or slug, post.published_at or "1970-01-01T00:00:00Z")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        intro_wav = tmp_path / "intro.wav"
        body_wav = tmp_path / "body.wav"
        synthesize_text_to_wav(provider, intro, intro_wav)
        synthesize_text_to_wav(provider, post.text, body_wav)

        audio_parts = [intro_wav, body_wav]
        if SPOKEN_OUTRO:
            outro_wav = tmp_path / "outro.wav"
            synthesize_outro_to_wav(provider, outro_wav)
            audio_parts.append(outro_wav)

        duration = merge_audio_parts(
            audio_parts,
            out_path,
            title=post.title or slug,
            track=post.episode_in_season,
        )
        try:
            validate_audio_duration(post, duration)
        except RuntimeError:
            out_path.unlink(missing_ok=True)
            raise

    if update_catalog:
        catalog.update_post(
            slug,
            audio_path=str(out_path.relative_to(get_settings().root)),
            audio_bytes=out_path.stat().st_size,
            audio_status="done",
            audio_error=None,
            duration_sec=duration,
        )
    return out_path


def synthesize_preview(
    catalog: Catalog,
    slug: str,
    provider_name: str | None = None,
    *,
    provider: TTSProvider | None = None,
) -> Path:
    """Render one episode to output/previews without changing catalog state."""
    post = catalog.get(slug)
    if not post:
        raise ValueError(f"Post {slug} not ingested")
    if post.year is None:
        raise ValueError(f"Post {slug} has no publication year")
    out_path = preview_output_path(post.year, slug)
    result = synthesize_post(
        catalog,
        slug,
        provider_name,
        force=True,
        provider=provider,
        output_path=out_path,
        update_catalog=False,
    )
    if result is None:
        raise ValueError(f"Post {slug} is skipped and cannot be previewed")
    return result


def _stop_check(max_minutes: float | None) -> Callable[[], bool]:
    """True once SIGTERM arrives or the time budget is spent."""
    import time

    deadline = None if max_minutes is None else time.monotonic() + max_minutes * 60

    def should_stop() -> bool:
        return _stop_requested.is_set() or (deadline is not None and time.monotonic() >= deadline)

    return should_stop


def synthesize_batch(
    catalog: Catalog,
    *,
    pending_only: bool = True,
    year: int | None = None,
    slug: str | None = None,
    force: bool = False,
    provider_name: str | None = None,
    limit: int | None = None,
    shard_index: int | None = None,
    shard_count: int | None = None,
    qa_first: int = 0,
    stop_on_qa_failure: bool = True,
    max_minutes: float | None = None,
    r2_chunks: bool = False,
    progress: Callable[[str], None] | None = None,
) -> tuple[int, int]:
    """Synthesize matching posts into the local catalog (nightly and local runs).

    With ``r2_chunks`` finished chunks are saved in R2, so an episode cut off by
    ``max_minutes`` continues where it stopped on the next run.
    """
    from kellblog_audio import alerts
    from kellblog_audio.chunk_store import SynthesisPaused
    from kellblog_audio.distributed_backfill import R2ChunkStore, nightly_chunk_prefix
    from kellblog_audio.qa import read_qa_report

    # Reset stop flag for this run (important when called multiple times in-process,
    # e.g. from the `status` command's interactive restart prompt). Clear before
    # startup so stop signals raised during model init are preserved.
    _stop_requested.clear()
    should_stop = _stop_check(max_minutes)

    settings = get_settings()
    settings.ensure_dirs()

    if pending_only:
        posts = catalog.list_by_filter(audio_status="pending")
        posts += catalog.list_by_filter(audio_status="stale")
    else:
        posts = catalog.list_by_filter()
        posts = [p for p in posts if p.audio_status not in ("skip",) and p.text]

    if year is not None:
        posts = [p for p in posts if p.year == year]
    if slug:
        posts = [p for p in posts if p.slug == slug]
    if shard_count and shard_count > 1:
        idx = shard_index or 0
        posts = [p for p in posts if shard_index_for(p.slug, shard_count) == idx]
    if limit:
        posts = posts[:limit]

    # Build the model once and reuse it for the whole batch.
    provider = get_provider(provider_name)
    s3_client = get_s3_client() if r2_chunks else None

    ok, err = 0, 0
    qa_checked = 0
    best_effort: list[str] = []
    paused: str | None = None

    for post in posts:
        if should_stop():
            paused = post.slug
            break
        store = (
            R2ChunkStore(s3_client, nightly_chunk_prefix(post.slug))
            if s3_client is not None
            else None
        )
        extra: dict[str, object] = {}
        if store is not None:
            extra["chunk_store"] = store
        if max_minutes is not None:
            extra["should_stop"] = should_stop
        try:
            out_path = synthesize_post(
                catalog, post.slug, provider_name, force=force, provider=provider, **extra
            )
            if out_path is None:
                continue

            if qa_checked < qa_first:
                qa_checked += 1
                qa_result = qa_post_audio(catalog, post.slug)
                if not qa_result.passed:
                    if getattr(qa_result, "auto_rerun", True):
                        queue_audio_rerun(catalog, post.slug, qa_result.reason)
                    err += 1
                    if progress:
                        progress(
                            f"qa failed {post.slug}; queued for rerun: {qa_result.reason}"
                            if getattr(qa_result, "auto_rerun", True)
                            else f"qa failed {post.slug} (no auto-rerun): {qa_result.reason}"
                        )
                    if stop_on_qa_failure:
                        break
                    continue
                if progress:
                    progress(f"qa passed {post.slug}: {qa_result.reason}")
            if progress:
                rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
                try:
                    import torch

                    mps_mb = (
                        torch.mps.current_allocated_memory() // 1024 // 1024
                        if torch.backends.mps.is_available()
                        else 0
                    )
                except Exception:
                    mps_mb = 0
                progress(f"synthesized {post.slug}  [rss={rss_mb}MB mps={mps_mb}MB]")
            ok += 1
            report = read_qa_report(post.slug)
            if report and report.get("best_effort"):
                best_effort.append(f"• `{post.slug}`: {report.get('reason')}")
            if store is not None:
                try:
                    store.clear()
                except Exception as exc:  # noqa: BLE001 - leftover chunks are harmless
                    if progress:
                        progress(f"could not delete saved chunks for {post.slug}: {exc}")
        except SynthesisPaused:
            paused = post.slug
            break
        except Exception as e:
            catalog.update_post(post.slug, audio_status="error", audio_error=str(e)[:500])
            err += 1
            if progress:
                progress(f"error {post.slug}: {e}")

    if paused:
        note = f"Stopped before finishing {paused}; it stays pending for the next run."
        if progress:
            progress(note)
        if max_minutes is not None:
            alerts.send_slack(f":hourglass: Kellblog Audio: {note}")
    if best_effort:
        alerts.send_slack(
            "\n".join(
                [":ear: Kellblog Audio: published as best effort, please listen", *best_effort]
            )
        )
    return ok, err


# ---------------------------------------------------------------------------
# Regeneration shards (see distributed_backfill.py and promote.py)
# ---------------------------------------------------------------------------

EPISODE_ATTEMPTS = 2


def _stage_episode(
    catalog: Catalog,
    client,
    run_id: str,
    slug: str,
    *,
    provider: TTSProvider,
    should_stop: Callable[[], bool],
    store,
) -> ShardManifestItem:
    """Render one episode and upload its audio and QA report under the run prefix."""
    from kellblog_audio import config
    from kellblog_audio.config import R2_BUCKET
    from kellblog_audio.distributed_backfill import staged_audio_key, staged_qa_key
    from kellblog_audio.qa import read_qa_report

    qa_path = config.QA_TRANSCRIPTS_DIR / f"{slug}.qa.json"
    qa_path.unlink(missing_ok=True)  # never accept a report left by an earlier render
    out_path = synthesize_post(
        catalog,
        slug,
        force=True,
        provider=provider,
        chunk_store=store,
        should_stop=should_stop,
    )
    post = catalog.get(slug)
    if out_path is None:
        return ShardManifestItem(slug=slug, status="skip", year=post.year)

    report = read_qa_report(slug, output_dir=config.QA_TRANSCRIPTS_DIR)
    if report is None:
        raise RuntimeError("no QA report was written")
    if not any(report.get(name) is True for name in ("passed", "waived", "best_effort")):
        raise RuntimeError(f"QA did not accept the audio: {report.get('reason')}")
    payload = out_path.read_bytes()
    if report.get("audio_sha256") not in (None, hashlib.sha256(payload).hexdigest()):
        raise RuntimeError("QA report describes different audio")

    audio_key = staged_audio_key(run_id, post.year, slug)
    etag = upload_bytes(client, payload, audio_key, "audio/mpeg")
    stored = client.head_object(Bucket=R2_BUCKET, Key=audio_key)["ContentLength"]
    if stored != len(payload):
        raise RuntimeError(f"staged upload is {stored} bytes, expected {len(payload)}")
    upload_bytes(client, qa_path.read_bytes(), staged_qa_key(run_id, slug), "application/json")

    return ShardManifestItem(
        slug=slug,
        status="done",
        year=post.year,
        audio_path=post.audio_path,
        duration_sec=post.duration_sec,
        audio_bytes=len(payload),
        audio_etag=etag,
        qa_passed=report.get("passed") is True,
        best_effort=bool(report.get("best_effort")),
        reason=report.get("reason"),
        retries=report.get("chunk_retries"),
    )


def synthesize_shard(
    catalog: Catalog,
    run_id: str,
    shard_index: int,
    *,
    max_minutes: float | None = None,
    provider_name: str | None = None,
    progress: Callable[[str], None] | None = None,
) -> bool:
    """Work through one shard of a run. Returns False if it stopped with work left.

    ``catalog`` must be the run's restored baseline. A manifest is uploaded only when
    every episode of the shard has an outcome.
    """
    import time

    from kellblog_audio.chunk_store import SynthesisPaused
    from kellblog_audio.config import VOICE_PROFILE
    from kellblog_audio.distributed_backfill import (
        R2ChunkStore,
        chunk_prefix,
        load_run_plan,
        manifest_key,
    )

    _stop_requested.clear()
    should_stop = _stop_check(max_minutes)
    client = get_s3_client()
    plan = load_run_plan(run_id, client)
    if not 0 <= shard_index < plan.shard_count:
        raise ValueError(f"shard {shard_index} is not in this {plan.shard_count}-shard run")
    if plan.voice_profile != VOICE_PROFILE:
        raise RuntimeError(
            f"run voice {plan.voice_profile} differs from the configured {VOICE_PROFILE}"
        )
    settings = get_settings()
    settings.ensure_dirs()

    assigned = plan.shards[shard_index]
    checkpoint = read_shard_checkpoint(run_id, shard_index, plan.shard_count)
    # Errored episodes get another chance when a shard is resumed.
    items = [i for i in (checkpoint.items if checkpoint else []) if i.status != "error"]
    started_at = (checkpoint.started_at if checkpoint else None) or _now_iso()
    finished = {item.slug for item in items}
    advanced = False
    last: ShardManifestItem | None = None

    def emit_progress(*, complete: bool = False, error: str | None = None) -> None:
        counts = ShardManifest(run_id=run_id, items=items).counts
        payload = ShardProgress(
            run_id=run_id,
            shard_index=shard_index,
            shard_count=plan.shard_count,
            started_at=started_at,
            updated_at=_now_iso(),
            finished_at=_now_iso() if complete else None,
            assigned_count=len(assigned),
            processed_count=len(items),
            counts=counts,
            last_slug=last.slug if last else None,
            last_status=last.status if last else None,
            complete=complete,
            error=error,
            advanced=advanced,
        ).to_json()
        upload_bytes(
            client,
            payload.encode("utf-8"),
            shard_progress_key(run_id, shard_index, plan.shard_count),
            "application/json",
        )

    def manifest(finished_at: str | None = None) -> bytes:
        return ShardManifest(
            run_id=run_id,
            shard_index=shard_index,
            shard_count=plan.shard_count,
            started_at=started_at,
            finished_at=finished_at,
            items=items,
        ).to_json().encode("utf-8")

    def chunk_saved() -> None:
        nonlocal advanced
        if not advanced:
            advanced = True
            emit_progress()

    emit_progress()
    provider = get_provider(provider_name)
    checkpoint_key = shard_checkpoint_key(run_id, shard_index, plan.shard_count)
    paused = False

    for slug in assigned:
        if slug in finished:
            continue
        if should_stop():
            paused = True
            break
        store = R2ChunkStore(client, chunk_prefix(run_id, slug), on_put=chunk_saved)
        began = time.monotonic()
        item = None
        for attempt in range(1, EPISODE_ATTEMPTS + 1):
            try:
                item = _stage_episode(
                    catalog,
                    client,
                    run_id,
                    slug,
                    provider=provider,
                    should_stop=should_stop,
                    store=store,
                )
                break
            except SynthesisPaused:
                paused = True
                break
            except Exception as exc:  # noqa: BLE001 - one bad episode must not end the shard
                if progress:
                    progress(f"error {slug} (attempt {attempt}): {exc}")
                if attempt == EPISODE_ATTEMPTS:
                    post = catalog.get(slug)
                    item = ShardManifestItem(
                        slug=slug,
                        status="error",
                        year=post.year if post else None,
                        error=str(exc)[:500],
                    )
        if paused:
            break
        item = replace(item, wall_sec=int(time.monotonic() - began))
        items.append(item)
        last = item
        advanced = True
        upload_bytes(client, manifest(), checkpoint_key, "application/json")
        emit_progress()
        if item.status == "done":
            try:
                store.clear()
            except Exception as exc:  # noqa: BLE001 - leftover chunks only cost storage
                if progress:
                    progress(f"could not delete saved chunks for {slug}: {exc}")
        if progress:
            progress(f"{item.status} {slug}")

    if paused:
        upload_bytes(client, manifest(), checkpoint_key, "application/json")
        emit_progress(error="paused at the time limit; resume to continue")
        if progress:
            progress(f"paused with {len(assigned) - len(items)} episode(s) left")
        return False

    payload = manifest(_now_iso())
    upload_bytes(client, payload, checkpoint_key, "application/json")
    upload_bytes(
        client, payload, manifest_key(run_id, shard_index, plan.shard_count), "application/json"
    )
    emit_progress(complete=True)
    return True
