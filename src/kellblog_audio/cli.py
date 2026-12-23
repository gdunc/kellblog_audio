"""Typer CLI for kellblog-audio."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from kellblog_audio.bakeoff import run_bakeoff
from kellblog_audio.bakeoff_voices import BAKEOFF_SLUGS
from kellblog_audio.bakeoff_html import write_bakeoff_page
from kellblog_audio.catalog import Catalog, PostRow
from kellblog_audio.config import (
    CATALOG_PATH,
    QA_TRANSCRIPTS_DIR,
    TTS_PROVIDER,
    get_settings,
)
from kellblog_audio.distributed_backfill import (
    read_backfill_progress,
    create_backfill_baseline,
    prepare_backfill_baseline,
    merge_shard_manifests,
    seed_backfill_baseline_from_local_catalog,
    seed_backfill_baseline_from_run_catalog,
)
from kellblog_audio.maintenance import reset_generated_audio
from kellblog_audio.ingest import ingest_all
from kellblog_audio.publish import (
    backup_catalog,
    backup_qa_reports,
    publish_local,
    publish_site_to_r2,
    publish_to_r2,
    restore_catalog,
    restore_qa_reports,
)
from kellblog_audio.qa import (
    ensure_local_whisper_ready,
    qa_post_audio,
    queue_audio_rerun,
    waive_qa_report,
)
from kellblog_audio.review_html import collect_review_items, write_review_page
from kellblog_audio.synthesize import synthesize_batch, synthesize_preview
from kellblog_audio.tts import list_available_providers

app = typer.Typer(
    name="kellblog-audio",
    help="Kellblog → podcast pipeline (ingest, TTS, publish)",
)
console = Console()


def _is_synthesize_running() -> bool:
    """Return True if a 'kellblog-audio synthesize' process is currently active."""
    try:
        result = subprocess.run(
            ["pgrep", "-f", "kellblog-audio synthesize"],
            capture_output=True,
        )
        # pgrep exits 0 when at least one match is found, 1 when none
        return result.returncode == 0
    except Exception:
        return False


def _catalog_uninitialized() -> Catalog:
    settings = get_settings()
    settings.ensure_dirs()
    return Catalog(settings.catalog_path)


def _catalog() -> Catalog:
    cat = _catalog_uninitialized()
    cat.init_schema()
    return cat


def _run_scoped_catalog_key(run_id: str, kind: str) -> str:
    normalized = kind.lower()
    if normalized == "baseline":
        return f"backfill/runs/{run_id}/baseline/catalog.sqlite"
    if normalized == "final":
        return f"backfill/runs/{run_id}/catalog/final.sqlite"
    raise typer.BadParameter("--kind must be baseline or final")


def _resolve_catalog_backup_key(
    *,
    key: str | None,
    run_id: str | None,
    kind: str,
) -> str | None:
    if key and run_id:
        raise typer.BadParameter("Use either --key or --run-id, not both")
    if key:
        return key
    if run_id:
        return _run_scoped_catalog_key(run_id, kind)
    return None


@app.command()
def ingest(
    slug: Optional[str] = typer.Option(None, help="Single post slug"),
    limit: Optional[int] = typer.Option(None, help="Max posts to ingest"),
    refresh: bool = typer.Option(
        False,
        "--refresh",
        help="Re-fetch and re-clean already ingested posts",
    ),
) -> None:
    """Sync sitemap and fetch/extract posts."""
    if slug and limit:
        ingest_all(_catalog(), slug=slug, limit=limit, force_refresh=refresh)
    elif slug:
        ingest_all(_catalog(), slug=slug, force_refresh=refresh)
    elif limit:
        ingest_all(_catalog(), limit=limit, force_refresh=refresh)
    else:
        ingest_all(_catalog(), force_refresh=refresh)


@app.command()
def synthesize(
    pending: bool = typer.Option(True, "--pending/--all", help="Only pending/stale"),
    year: Optional[int] = typer.Option(None, "--year", "-y"),
    slug: Optional[str] = typer.Option(None, "--slug", "-s"),
    force: bool = typer.Option(False, "--force", help="Re-synthesize even if done"),
    provider: Optional[str] = typer.Option(
        None, "--provider", "-p", help="chatterbox | piper | styletts2"
    ),
    limit: Optional[int] = typer.Option(None, help="Max episodes"),
    qa_first: int = typer.Option(
        0,
        "--qa-first",
        help="Transcribe and score the first N newly synthesized episodes",
    ),
    shard: Optional[str] = typer.Option(
        None, "--shard", help="Parallel worker shard as i/N, e.g. 0/2 and 1/2"
    ),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="Distributed backfill run id"),
    upload_r2: bool = typer.Option(
        False,
        "--upload-r2",
        help="Upload completed MP3s to canonical R2 audio keys",
    ),
    manifest_out: Optional[Path] = typer.Option(
        None,
        "--manifest-out",
        help="Write shard manifest JSON locally",
    ),
    manifest_r2_key: Optional[str] = typer.Option(
        None,
        "--manifest-r2-key",
        help="Upload shard manifest JSON to this R2 key",
    ),
) -> None:
    """Run TTS for matching posts."""
    shard_index = shard_count = None
    manifest_enabled = manifest_out is not None or manifest_r2_key is not None
    if shard:
        try:
            i_str, n_str = shard.split("/")
            shard_index, shard_count = int(i_str), int(n_str)
        except ValueError as exc:
            raise typer.BadParameter("--shard must be i/N, e.g. 0/2") from exc
        if not (0 <= shard_index < shard_count):
            raise typer.BadParameter("--shard i must satisfy 0 <= i < N")
    if manifest_enabled and shard_index is None:
        raise typer.BadParameter("--shard is required when writing shard manifests")
    cat = _catalog()
    ok, err = synthesize_batch(
        cat,
        pending_only=pending,
        year=year,
        slug=slug,
        force=force,
        provider_name=provider,
        limit=limit,
        shard_index=shard_index,
        shard_count=shard_count,
        qa_first=qa_first,
        run_id=run_id,
        manifest_out=manifest_out,
        manifest_r2_key=manifest_r2_key,
        upload_r2=upload_r2,
        progress=console.print,
    )
    console.print(f"Done: {ok} ok, {err} errors (provider={provider or TTS_PROVIDER})")


@app.command()
def preview(
    slug: str = typer.Option(..., "--slug", "-s", help="Single post slug"),
    provider: Optional[str] = typer.Option(
        None, "--provider", "-p", help="chatterbox | piper | styletts2"
    ),
) -> None:
    """Synthesize one local preview without replacing archive audio or catalog state."""
    path = synthesize_preview(_catalog(), slug, provider_name=provider)
    console.print(f"Wrote preview: {path}")


@app.command()
def publish(
    local_only: bool = typer.Option(
        False, "--local-only", help="Write feed.xml locally only"
    ),
    skip_audio: bool = typer.Option(
        False, "--skip-audio", help="Skip MP3 upload; only rebuild/upload site/feed"
    ),
    site_only: bool = typer.Option(
        False,
        "--site-only",
        help="Upload listening page (+ audio) to R2 without updating podcast feed.xml",
    ),
) -> None:
    """Build RSS and/or listening page and upload to R2."""
    cat = _catalog()
    if local_only and site_only:
        raise typer.BadParameter("--local-only and --site-only cannot be combined")
    if local_only:
        path = publish_local(cat)
        console.print(f"Wrote {path}")
        return
    try:
        if site_only:
            url = publish_site_to_r2(cat, upload_audio=not skip_audio)
            console.print(f"Published site: {url}")
            return
        url = publish_to_r2(cat, upload_audio=not skip_audio)
        console.print(f"Published feed: {url}")
    except RuntimeError as e:
        if "R2 not configured" not in str(e):
            raise
        console.print(f"[yellow]R2 not configured: {e}[/yellow]")
        path = publish_local(cat)
        console.print(f"Wrote local feed: {path}")


@app.command()
def status() -> None:
    """Show pipeline counts and synthesis process state."""
    cat = _catalog()
    c = cat.counts()
    running = _is_synthesize_running()

    table = Table(title="Kellblog Audio Status")
    table.add_column("Metric", style="cyan")
    table.add_column("Count", justify="right")
    for k, v in c.items():
        table.add_row(k.replace("_", " "), str(v))
    process_label = "[green]Running[/green]" if running else "[red]Stopped[/red]"
    table.add_row("synthesis process", process_label)
    console.print(table)
    console.print(f"TTS provider: {TTS_PROVIDER}")
    console.print(f"Catalog: {CATALOG_PATH}")

    if not running and c["audio_pending"] > 0:
        restart = typer.confirm(
            "\nSynthesis is not running. Would you like to restart it now?",
            default=False,
        )
        if restart:
            console.print("Restarting synthesis (synthesize --pending) …")
            ok, err = synthesize_batch(cat, pending_only=True, progress=console.print)
            console.print(f"Done: {ok} ok, {err} errors (provider={TTS_PROVIDER})")


@app.command("reset-audio")
def reset_audio(
    yes: bool = typer.Option(False, "--yes", help="Confirm destructive reset"),
    keep_files: bool = typer.Option(False, "--keep-files", help="Keep local MP3 files"),
) -> None:
    """Reset generated audio state so all non-skip posts can be re-synthesized."""
    if not yes:
        typer.confirm(
            "Reset all generated audio metadata and delete local MP3 files?",
            abort=True,
        )
    result = reset_generated_audio(_catalog(), delete_files=not keep_files)
    console.print(
        "Reset "
        f"{result.reset_posts} posts; deleted {result.deleted_files} files; "
        f"{result.missing_files} referenced files were already missing."
    )


def _select_qa_posts(
    catalog: Catalog,
    *,
    slug: str | None,
    missing_only: bool,
    limit: int | None,
) -> list[PostRow]:
    if limit is not None and limit < 0:
        raise typer.BadParameter("--limit must be >= 0")

    if slug and missing_only:
        raise typer.BadParameter("--slug and --missing-only cannot be combined")

    if slug:
        post = catalog.get(slug)
        return [post] if post else []

    posts = catalog.list_by_filter(audio_status="done")
    if missing_only:
        existing = {
            path.name[: -len(".qa.json")]
            for path in QA_TRANSCRIPTS_DIR.glob("*.qa.json")
        }
        posts = [post for post in posts if post.slug not in existing]
        return posts if limit is None else posts[:limit]

    effective_limit = 5 if limit is None else limit
    return posts[:effective_limit]


@app.command("qa-audio")
def qa_audio(
    slug: Optional[str] = typer.Option(None, "--slug", "-s"),
    missing_only: bool = typer.Option(
        False,
        "--missing-only",
        help="Only QA done episodes without existing QA artifacts",
    ),
    limit: Optional[int] = typer.Option(None, "--limit", help="Max done episodes to QA"),
    rerun_failed: bool = typer.Option(
        False,
        "--rerun-failed",
        help="Mark failed QA episodes stale so synthesize --pending regenerates them",
    ),
) -> None:
    """Transcribe generated audio with local Whisper and compare it to source text."""
    cat = _catalog()
    posts = _select_qa_posts(cat, slug=slug, missing_only=missing_only, limit=limit)
    if not posts:
        console.print(
            "QA sweep complete: "
            "selected=0 checked=0 passed=0 failed=0 errored=0 queued-for-rerun=0"
        )
        return

    ensure_local_whisper_ready()
    selected = len(posts)
    checked = 0
    passed = 0
    failed = 0
    errored = 0
    queued = 0

    for post in posts:
        if not post:
            continue

        try:
            result = qa_post_audio(cat, post.slug)
        except Exception as exc:
            errored += 1
            console.print(f"[yellow]{post.slug}: error {exc}[/yellow]")
            continue

        checked += 1
        if rerun_failed and not result.passed and getattr(result, "auto_rerun", True):
            queue_audio_rerun(cat, post.slug, result.reason)
            queued += 1

        if result.passed:
            passed += 1
            style = "green"
        else:
            failed += 1
            style = "red"

        queued_this = (
            rerun_failed and not result.passed and getattr(result, "auto_rerun", True)
        )
        rerun_note = " queued-for-rerun" if queued_this else ""
        console.print(
            f"[{style}]{post.slug}: {result.reason}{rerun_note} "
            f"(coverage={result.source_coverage:.1%}, "
            f"tail={result.tail_similarity:.1%}, "
            f"repeat3={result.max_repeated_three_gram})[/{style}]"
        )

    console.print(
        "QA sweep complete: "
        f"selected={selected} checked={checked} passed={passed} "
        f"failed={failed} errored={errored} queued-for-rerun={queued}"
    )


@app.command("check-audio")
def check_audio(
    alert: bool = typer.Option(True, "--alert/--no-alert", help="Post findings to Slack"),
) -> None:
    """Flag finished episodes that look truncated, preview-only, or paywalled."""
    from kellblog_audio import alerts

    findings = alerts.audio_findings(_catalog())
    if not findings:
        console.print("[green]All finished episodes look sane.[/green]")
        return
    message = alerts.format_findings(findings)
    console.print(message)
    if alert and not alerts.send_slack(message):
        console.print("[yellow]Slack alert not sent (no webhook, or Slack rejected it).[/yellow]")
    raise typer.Exit(code=1)


@app.command("slack-test")
def slack_test() -> None:
    """Send a test message to confirm the Slack webhook works."""
    from kellblog_audio import alerts

    ok = alerts.send_slack(":white_check_mark: Kellblog Audio alerts are connected.")
    console.print("sent" if ok else "[red]not sent: set SLACK_WEBHOOK_URL_KELLBLOG[/red]")
    raise typer.Exit(code=0 if ok else 1)


@app.command("qa-waive")
def qa_waive(
    slug: list[str] = typer.Option(..., "--slug", "-s", help="Episode slug (repeatable)"),
    reason: str = typer.Option(..., "--reason", help="Why the failing report is acceptable"),
) -> None:
    """Accept failing QA reports so the episodes stay in the feed."""
    for item in slug:
        ok = waive_qa_report(item, reason)
        console.print(f"{'waived' if ok else 'no QA report for'} {item}")


@app.command("qa-stats")
def qa_stats() -> None:
    """Summarize local QA artifacts and catalog rerun state."""
    cat = _catalog()
    done_slugs = {p.slug for p in cat.list_by_filter(audio_status="done")}
    stale_reruns = [
        p
        for p in cat.list_by_filter(audio_status="stale")
        if p.audio_error and p.audio_error.startswith("Audio QA failed")
    ]

    reports = []
    for path in sorted(QA_TRANSCRIPTS_DIR.glob("*.qa.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        slug = path.name[: -len(".qa.json")]
        reports.append((slug, data))

    report_slugs = {slug for slug, _data in reports}
    missing = sorted(done_slugs - report_slugs)
    failed = [(slug, data) for slug, data in reports if data.get("passed") is not True]
    passed = [(slug, data) for slug, data in reports if data.get("passed") is True]
    coverage = [float(data["source_coverage"]) for _slug, data in reports]
    tail = [float(data["tail_similarity"]) for _slug, data in reports]

    table = Table(title="Kellblog Audio QA Stats")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")
    table.add_row("done episodes", str(len(done_slugs)))
    table.add_row("qa artifacts", str(len(reports)))
    table.add_row("qa pass", str(len(passed)))
    table.add_row("qa fail", str(len(failed)))
    table.add_row("done missing qa", str(len(missing)))
    table.add_row("queued QA reruns", str(len(stale_reruns)))
    table.add_row("coverage min", _format_pct(_quantile(coverage, 0.0)))
    table.add_row("coverage p10", _format_pct(_quantile(coverage, 0.10)))
    table.add_row("tail min", _format_pct(_quantile(tail, 0.0)))
    table.add_row("tail p10", _format_pct(_quantile(tail, 0.10)))
    console.print(table)

    for slug, data in failed[:10]:
        console.print(
            "[red]"
            f"failed {slug}: coverage={float(data.get('source_coverage', 0)):.1%}, "
            f"tail={float(data.get('tail_similarity', 0)):.1%}, "
            f"repeat3={data.get('max_repeated_three_gram')}, "
            f"reason={data.get('reason')}"
            "[/red]"
        )
    for slug in missing[:10]:
        console.print(f"[yellow]missing QA {slug}[/yellow]")


@app.command("queue-qa-concerns")
def queue_qa_concerns(
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Mark concerning episodes stale so synthesize --pending regenerates them",
    ),
    limit: Optional[int] = typer.Option(None, help="Max episodes to queue"),
) -> None:
    """Dry-run or queue QA warning episodes for regeneration."""
    cat = _catalog()
    concerning = [item for item in collect_review_items(cat) if item.concerns]
    if limit is not None:
        concerning = concerning[:limit]

    if not concerning:
        console.print("[green]No QA concern episodes found.[/green]")
        return

    action = "Queued" if apply else "Would queue"
    for item in concerning:
        reason = "; ".join(item.concerns)
        if apply:
            queue_audio_rerun(cat, item.post.slug, reason)
        console.print(f"{action} {item.post.slug}: {reason}")

    if not apply:
        console.print("\nRun again with --apply to mark these episodes stale.")


@app.command("review-page")
def review_page() -> None:
    """Regenerate output/index.html for collaborator listening review."""
    page = write_review_page(_catalog())
    console.print(f"Wrote {page}")


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = round((len(ordered) - 1) * q)
    return ordered[idx]


def _format_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


@app.command("restore-catalog")
def restore_catalog_cmd(
    key: Optional[str] = typer.Option(None, "--key", help="Explicit R2 key to restore"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="Distributed backfill run id"),
    kind: str = typer.Option("baseline", "--kind", help="baseline | final"),
) -> None:
    """Download latest SQLite catalog backup from R2."""
    cat = _catalog_uninitialized()
    resolved_key = _resolve_catalog_backup_key(key=key, run_id=run_id, kind=kind)
    if restore_catalog(cat, key=resolved_key):
        cat.init_schema()
        console.print(f"Restored catalog to {cat.path}")
    else:
        console.print("No backup found in R2")


@app.command("backup-catalog")
def backup_catalog_cmd(
    key: Optional[str] = typer.Option(None, "--key", help="Explicit R2 key to upload to"),
    run_id: Optional[str] = typer.Option(None, "--run-id", help="Distributed backfill run id"),
    kind: str = typer.Option("baseline", "--kind", help="baseline | final"),
) -> None:
    """Upload SQLite catalog to R2."""
    cat = _catalog()
    resolved_key = _resolve_catalog_backup_key(key=key, run_id=run_id, kind=kind)
    uploaded_key = backup_catalog(cat, key=resolved_key)
    console.print(f"Backed up to s3://{uploaded_key}")


@app.command("restore-qa")
def restore_qa_cmd(
    key: Optional[str] = typer.Option(None, "--key", help="Explicit R2 key to restore"),
) -> None:
    """Download latest QA report zip from R2 into output/transcribe/qa."""
    if restore_qa_reports(key=key):
        console.print(f"Restored QA reports to {QA_TRANSCRIPTS_DIR}")
    else:
        console.print("No QA backup found in R2")


@app.command("backup-qa")
def backup_qa_cmd(
    key: Optional[str] = typer.Option(None, "--key", help="Explicit R2 key to upload to"),
) -> None:
    """Upload QA JSON reports to R2 (transcripts stay local)."""
    uploaded_key = backup_qa_reports(key=key)
    console.print(f"Backed up QA reports to s3://{uploaded_key}")


@app.command("create-backfill-baseline")
def create_backfill_baseline_cmd(
    run_id: str = typer.Option(..., "--run-id", help="Distributed backfill run id"),
    resume_existing: bool = typer.Option(
        False,
        "--resume-existing",
        help="Require an existing run-scoped baseline instead of recreating it",
    ),
) -> None:
    """Run ingest and upload a run-scoped baseline catalog."""
    if resume_existing:
        key = prepare_backfill_baseline(_catalog_uninitialized(), run_id, resume=True)
    else:
        key = create_backfill_baseline(_catalog(), run_id)
    console.print(f"Backed up to s3://{key}")


@app.command("seed-backfill-baseline")
def seed_backfill_baseline_cmd(
    run_id: str = typer.Option(..., "--run-id", help="Distributed backfill run id"),
    from_run_id: Optional[str] = typer.Option(
        None,
        "--from-run-id",
        help="Seed a fresh run from a prior run-scoped catalog in R2",
    ),
    from_kind: str = typer.Option(
        "final",
        "--from-kind",
        help="baseline | final",
    ),
    retry_errors: bool = typer.Option(
        False,
        "--retry-errors/--keep-errors",
        help="Mark error rows stale so synthesize --pending retries them",
    ),
) -> None:
    """Seed a run baseline from local done audio or a prior run-scoped catalog."""
    if from_run_id:
        result = seed_backfill_baseline_from_run_catalog(
            _catalog_uninitialized(),
            run_id,
            from_run_id,
            source_kind=from_kind,
            retry_errors=retry_errors,
        )
    else:
        result = seed_backfill_baseline_from_local_catalog(
            _catalog(),
            run_id,
            retry_errors=retry_errors,
        )
    message = (
        f"Uploaded {result.uploaded} local done episodes and backed up s3://{result.baseline_key}"
    )
    if result.requeued_errors:
        message += f" (requeued {result.requeued_errors} error episodes)"
    console.print(message)


@app.command("merge-shard-manifests")
def merge_shard_manifests_cmd(
    run_id: str = typer.Option(..., "--run-id", help="Distributed backfill run id"),
    manifest_dir: Path = typer.Option(
        ...,
        "--manifest-dir",
        help="Directory containing shard manifest JSON files",
        exists=True,
        file_okay=False,
        dir_okay=True,
    ),
) -> None:
    """Merge shard manifest results into the local catalog."""
    result = merge_shard_manifests(
        _catalog(),
        run_id,
        sorted(manifest_dir.glob("*.json")),
    )
    console.print(
        f"Merged {result.done} done / {result.errors} errors / {result.skipped} skipped"
    )


@app.command("progress-backfill")
def progress_backfill_cmd(
    run_id: str = typer.Option(..., "--run-id", help="Distributed backfill run id"),
) -> None:
    """Show per-shard distributed backfill progress from R2."""
    snapshot = read_backfill_progress(run_id)
    console.print(f"Run {snapshot.run_id}")
    console.print(
        f"{snapshot.counts['done']} done / {snapshot.counts['error']} errors / "
        f"{snapshot.counts['skipped']} skipped"
    )
    console.print(f"Processed {snapshot.processed_count}/{snapshot.assigned_count}")
    for shard in snapshot.shards:
        complete = "yes" if shard.complete else "no"
        console.print(
            f"{shard.shard_index}/{shard.shard_count} "
            f"{shard.processed_count}/{shard.assigned_count} "
            f"{shard.counts['done']} done / {shard.counts['error']} errors / "
            f"{shard.counts['skipped']} skipped "
            f"last={shard.last_slug or '-'} complete={complete}"
        )


@app.command()
def providers() -> None:
    """List installed TTS engines available for bake-off."""
    available = list(list_available_providers())
    if not available:
        console.print("[yellow]No TTS extras installed.[/yellow]")
        console.print("Run: uv sync --extra compare")
        return
    for name in available:
        console.print(f"  • {name}")
    console.print("\nInstall all comparison engines: uv sync --extra compare")


@app.command()
def bakeoff(
    slugs: Optional[list[str]] = typer.Option(
        None, "--slug", "-s", help="Post slugs (repeatable)"
    ),
    html_only: bool = typer.Option(
        False, "--html-only", help="Regenerate index.html from existing MP3s"
    ),
) -> None:
    """Generate TTS comparison samples and listening page."""
    cat = _catalog()
    if html_only:
        page = write_bakeoff_page(cat)
        console.print(f"Wrote {page}")
        console.print("Serve: cd output/bakeoff && python3 -m http.server 8765")
        return
    use_slugs = slugs or list(BAKEOFF_SLUGS)
    run_bakeoff(cat, use_slugs)


@app.command("bakeoff-serve")
def bakeoff_serve(
    port: int = typer.Option(8765, help="HTTP port"),
) -> None:
    """Serve the bake-off comparison page locally."""
    import http.server
    import socketserver

    from kellblog_audio.config import BAKEOFF_DIR

    BAKEOFF_DIR.mkdir(parents=True, exist_ok=True)
    if not (BAKEOFF_DIR / "index.html").exists():
        write_bakeoff_page(_catalog())
    os.chdir(BAKEOFF_DIR)
    console.print(f"Open http://localhost:{port}/index.html")
    with socketserver.TCPServer(("", port), http.server.SimpleHTTPRequestHandler) as httpd:
        httpd.serve_forever()


@app.command("run-backfill")
def run_backfill(
    limit: Optional[int] = typer.Option(
        None, help="Limit posts (for testing); omit for full archive"
    ),
    local_publish: bool = typer.Option(
        True, "--local-publish/--r2-publish", help="Publish feed locally vs R2"
    ),
) -> None:
    """Full pipeline: ingest → synthesize → publish."""
    cat = _catalog()
    console.print("Step 1/3: ingest")
    ingest_all(cat, limit=limit)
    console.print("Step 2/3: synthesize")
    synthesize_batch(cat, pending_only=True, limit=limit, progress=console.print)
    console.print("Step 3/3: publish")
    if local_publish:
        path = publish_local(cat)
        console.print(f"Feed: {path}")
    else:
        try:
            url = publish_to_r2(cat)
            console.print(f"Feed: {url}")
        except RuntimeError as e:
            console.print(f"[red]{e}[/red]")


if __name__ == "__main__":
    app()
