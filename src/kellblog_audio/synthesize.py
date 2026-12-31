"""Synthesize episodes from catalog text."""

from __future__ import annotations

import hashlib
import json
import resource
import shutil
import signal
import tempfile
import threading
from dataclasses import asdict, replace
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

from kellblog_audio import qa
from kellblog_audio.catalog import Catalog, PostRow
from kellblog_audio.chunk_store import ChunkStore, SynthesisPaused
from kellblog_audio.chunk_qa import TRUNCATION_SEC
from kellblog_audio.config import (
    AUDIO_DIR,
    AUDIO_TEMPO,
    DATA_DIR,
    EPISODE_QA_ROUNDS,
    MAX_AUDIO_BODY_WPM,
    OUTPUT_DIR,
    QA_TRANSCRIPTS_DIR,
    VOICE_PROFILE,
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
    ChunkResult,
    TTSProvider,
    _resolve_reference_voice,
    chunk_qa_enabled,
    chunk_text,
    get_provider,
    max_chunk_chars_for_provider,
    merge_audio_parts,
    synthesize_chunk_with_qa,
    synthesize_text_to_wav,
    wav_duration,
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


def _reference_digest(provider: TTSProvider) -> str:
    """Identify the reference clip by content, so keys match across machines."""
    ref = getattr(provider, "reference_voice_url", None)
    if not ref:
        return "builtin"
    path = _resolve_reference_voice(str(ref))
    return qa.file_sha256(path) if path else "builtin"


def chunk_key(provider: TTSProvider, position: int, text: str) -> str:
    identity = json.dumps(
        [
            provider.name,
            str(getattr(provider, "voice", "")),
            str(getattr(provider, "exaggeration", "")),
            str(getattr(provider, "cfg_weight", "")),
            _reference_digest(provider),
            VOICE_PROFILE,
            position,
            text,
        ]
    )
    return f"{position:04d}-{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:32]}"


class _EpisodeRender:
    """The chunk WAVs of one episode: rendered, reused, and re-rendered."""

    def __init__(
        self,
        provider: TTSProvider,
        texts: list[str],
        work_dir: Path,
        store: ChunkStore | None,
        should_stop: Callable[[], bool] | None,
    ) -> None:
        self.provider = provider
        self.texts = texts
        self.work_dir = work_dir
        self.store = store
        self.should_stop = should_stop
        self.wavs = [work_dir / f"part_{i:04d}.wav" for i in range(len(texts))]
        self.results = [ChunkResult() for _ in texts]
        self.keys = (
            [chunk_key(provider, i, t) for i, t in enumerate(texts)] if store else []
        )

    def check_stop(self) -> None:
        if self.should_stop and self.should_stop():
            raise SynthesisPaused("stop requested; finished chunks are saved")

    def render_all(self) -> None:
        for i in range(len(self.texts)):
            if self.store and self.store.get(self.keys[i], self.wavs[i]):
                self.results[i] = self._load_stats(self.keys[i])
                continue
            self.render(i)

    def render(self, i: int, *, round_number: int = 0) -> None:
        self.check_stop()
        previous = self.results[i].attempts if round_number else 0
        result = synthesize_chunk_with_qa(
            self.provider, self.texts[i], self.wavs[i], seed_offset=round_number
        )
        result.attempts += previous
        self.results[i] = result
        if self.store:
            # Stats first: a chunk counts as saved only once its audio is there.
            self._save_json(f"{self.keys[i]}-stats", asdict(result))
            self.store.put(self.keys[i], self.wavs[i])

    def _save_json(self, key: str, payload: object) -> None:
        path = self.work_dir / f"{key}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.store.put(key, path)

    def _load_json(self, key: str) -> dict:
        path = self.work_dir / f"{key}.json"
        if not self.store or not self.store.get(key, path):
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _load_stats(self, key: str) -> ChunkResult:
        saved = self._load_json(f"{key}-stats")
        if not saved:
            return ChunkResult()
        saved["reasons"] = tuple(saved.get("reasons", ()))
        return ChunkResult(**saved)

    def _rounds_key(self) -> str:
        return "rounds-" + hashlib.sha256("".join(self.keys).encode()).hexdigest()[:32]

    def rounds_done(self) -> int:
        return int(self._load_json(self._rounds_key()).get("rounds", 0)) if self.store else 0

    def save_rounds(self, rounds: int) -> None:
        if self.store:
            self._save_json(self._rounds_key(), {"rounds": rounds})

    def capped(self) -> list[int]:
        return [
            i
            for i, wav in enumerate(self.wavs)
            if (wav_duration(wav) or 0.0) >= TRUNCATION_SEC
        ]

    def windows(self) -> list[tuple[float, float]] | None:
        """Where each chunk sits in the sped-up MP3."""
        windows, start = [], 0.0
        for wav in self.wavs:
            duration = wav_duration(wav)
            if duration is None:
                return None
            windows.append((start, duration / AUDIO_TEMPO))
            start += duration / AUDIO_TEMPO
        return windows

    def snapshot(self, name: str) -> list[tuple[Path, ChunkResult]]:
        folder = self.work_dir / name
        folder.mkdir(exist_ok=True)
        saved = []
        for wav, result in zip(self.wavs, self.results):
            copy = folder / wav.name
            shutil.copy(wav, copy)
            saved.append((copy, result))
        return saved

    def restore(self, saved: list[tuple[Path, ChunkResult]]) -> None:
        for i, (copy, result) in enumerate(saved):
            shutil.copy(copy, self.wavs[i])
            self.results[i] = result


def _render_episode(
    post: PostRow,
    slug: str,
    provider: TTSProvider,
    intro: str,
    out_path: Path,
    *,
    report_path: Path,
    chunk_store: ChunkStore | None,
    should_stop: Callable[[], bool] | None,
) -> int:
    """Chunk-by-chunk render with strict QA of the chunks and of the finished file."""
    use_qa = chunk_qa_enabled(provider)
    if use_qa:
        qa.ensure_local_whisper_ready()
    limit = max_chunk_chars_for_provider(provider)
    texts = [
        chunk
        for part in (intro, post.text, SPOKEN_OUTRO)
        if part and part.strip()
        for chunk in chunk_text(part, max_chars=limit)
    ]

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        render = _EpisodeRender(provider, texts, work, chunk_store, should_stop)

        def assemble() -> int:
            return merge_audio_parts(
                render.wavs, out_path, title=post.title or slug, track=post.episode_in_season
            )

        render.render_all()
        duration = assemble()
        if not use_qa:
            try:
                validate_audio_duration(post, duration)
            except RuntimeError:
                out_path.unlink(missing_ok=True)
                raise
            return duration

        rounds = render.rounds_done()
        best: tuple | None = None
        while True:
            render.check_stop()
            check = qa.check_episode_audio(
                out_path, texts, output_dir=work, output_stem="episode",
                windows=render.windows(),
            )
            for i in render.capped():
                check.bad_segments.setdefault(i, []).append("hit the 40s cap")
            try:
                validate_audio_duration(post, duration)
                too_fast = None
            except RuntimeError as exc:
                too_fast = str(exc)
            badness = (bool(too_fast), check.lost_words)
            if best is None or badness <= best[0]:
                best = (badness, check, too_fast, duration, render.snapshot(f"round{rounds}"))
            if (check.passed and not too_fast) or rounds >= EPISODE_QA_ROUNDS:
                break
            rounds += 1
            for i in sorted(check.bad_segments) or range(len(texts)):
                render.render(i, round_number=rounds)
            render.save_rounds(rounds)
            duration = assemble()

        if best[1] is not check:
            # A later round came out worse than an earlier one; ship the earlier one.
            _, check, too_fast, _, saved = best
            render.restore(saved)
            duration = assemble()

        transcript_path = report_path.with_name(report_path.name.replace(".qa.json", ".txt"))
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        transcript_path.write_text(check.transcript, encoding="utf-8")

        failures = [
            {
                "chunk": i,
                "stage": "episode",
                "reasons": check.bad_segments[i],
                "text": texts[i][:200],
            }
            for i in sorted(check.bad_segments)
        ]
        failures += [
            {"chunk": i, "stage": "chunk", "reasons": list(r.reasons), "text": texts[i][:200]}
            for i, r in enumerate(render.results)
            if r.passed is False
        ]
        messages = [r for i in sorted(check.bad_segments) for r in check.bad_segments[i]]
        if too_fast:
            messages.append(too_fast)
        result = qa.strict_result(
            post.text,
            check,
            duration_sec=duration,
            intro_text=intro,
            failures=messages,
        )
        best_effort = not result.passed
        result.auto_rerun = False  # every automatic retry has already been spent
        extra: dict[str, object] = {
            "best_effort": best_effort,
            "chunks_total": len(texts),
            "chunk_retries": sum(r.attempts - 1 for r in render.results),
            "chunk_attempts": sum(r.attempts for r in render.results),
            "chunks_failed": sum(r.passed is False for r in render.results),
            "episode_rounds": rounds,
            "failures": failures,
        }
        if best_effort:
            extra["waived"] = True
            extra["waived_reason"] = "best effort after automatic retries: " + result.reason[:300]
        qa.write_episode_report(
            report_path, result, audio_path=out_path, voice_profile=VOICE_PROFILE, **extra
        )
        return duration


def synthesize_post(
    catalog: Catalog,
    slug: str,
    provider_name: str | None = None,
    *,
    force: bool = False,
    provider: TTSProvider | None = None,
    output_path: Path | None = None,
    update_catalog: bool = True,
    chunk_store: ChunkStore | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Path | None:
    """Render one episode. Raises SynthesisPaused if should_stop asks between chunks."""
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

    chunked = getattr(provider, "name", None) != "styletts2" and (
        chunk_qa_enabled(provider) or chunk_store is not None or should_stop is not None
    )
    if chunked:
        # Previews write no catalog or QA-directory state; their report sits beside them.
        report_path = (
            QA_TRANSCRIPTS_DIR / f"{slug}.qa.json"
            if update_catalog
            else out_path.with_suffix(".qa.json")
        )
        duration = _render_episode(
            post,
            slug,
            provider,
            intro,
            out_path,
            report_path=report_path,
            chunk_store=chunk_store,
            should_stop=should_stop,
        )
    else:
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
            voice_profile=(
                VOICE_PROFILE if getattr(provider, "name", None) == "chatterbox" else None
            ),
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
