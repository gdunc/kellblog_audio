# Full archive backfill

~778 posts, ~117 hours of audio, ~8–12 GB MP3 at 128 kbps mono.

## Regenerating the archive (GitHub Actions)

`.github/workflows/backfill-distributed.yml` re-renders episodes in the current voice
(`config.VOICE_PROFILE`) on free public runners and, only if asked, puts them live.

A run's worklist is every post in the **latest live catalog** (plus newly ingested posts)
that has text, is not paywalled or skipped, and is not already in the current voice,
narrowed by `years` or `slugs`. The worklist and shard assignment are saved in
`backfill/runs/<run_id>/plan.json`, so resumes are identical.

| Input | Default | Meaning |
|---|---|---|
| `years` | blank (all) | `2025-2026`, `2024`, `2009,2011` |
| `slugs` | blank | comma-separated, for pilots |
| `publish` | `false` | replace live audio and republish the feed |
| `shard_count` | `38` | maximum parallel shards, balanced by text length |
| `resume_run_id` | blank | continue or publish an existing run |
| `auto_resume`, `max_auto_resumes` | `true`, `10` | continue unfinished shards automatically |

```bash
# Pilot: render and stage, change nothing live
gh workflow run backfill-distributed.yml --ref <branch> \
  -f slugs=slug-one,slug-two -f publish=false

# Approve a staged run: nothing is rendered again
gh workflow run backfill-distributed.yml --ref <branch> \
  -f resume_run_id=<run_id> -f publish=true

# A batch that goes live when it finishes
gh workflow run backfill-distributed.yml --ref main -f years=2025-2026 -f publish=true
```

The run ID and a per-episode table (QA result, retries, audio and wall minutes, plus a
best-effort list to listen to) are in the job summaries. The same data is saved to
`backfill/runs/<run_id>/reports/summary.json`. Staged audio is at
`<public URL>/backfill/runs/<run_id>/audio/<year>/<slug>.mp3`.

### Long episodes and failures

- Shards stop at 5h15m. Finished chunks are saved as FLAC under the run, and
  `auto-restart` dispatches a continuation. It stops if an attempt neither finished an
  episode nor saved a new chunk.
- An episode that errors keeps its old audio. It stays in the old voice, so the next run
  over the same years picks it up.
- A failed `finalize` is not retried automatically. Read the error, then "Re-run failed
  jobs"; every step is safe to repeat.

### What publishing does

1. Checks every manifest and staged file, then builds the new feed and refuses to continue
   if any GUID would disappear.
2. Snapshots the catalog and QA reports to `backfill/runs/<run_id>/catalog/`.
3. Copies each live MP3 to `archive/voice-v1/` (never overwriting an existing copy), then
   copies the staged MP3 over it.
4. Updates only this run's rows in the latest catalog, publishes the feed, backs up.
5. Deletes the staged audio.

Posts whose text changed since the run started are not promoted and are listed.
Publishing and the nightly sync share the `live-catalog` concurrency group.

Preview it from a machine with R2 credentials:
`uv run kellblog-audio finalize-backfill --run-id <run_id> --dry-run`.

### Rollback

```bash
uv run kellblog-audio rollback-backfill --run-id <run_id> --dry-run
uv run kellblog-audio rollback-backfill --run-id <run_id>
```

Restores the archived audio and this run's catalog rows, then republishes. Audio that
changed after the run is left alone. New episodes with no earlier audio stay. Run it when
the nightly sync is not running (it starts at 06:17 UTC); local commands do not take the
concurrency lock. Afterwards run `gh workflow run sync-podcast.yml` to rebuild the
listening page with the repository's subscribe-button variables.

After regenerating, old MP3s in a local `output/audio/` no longer match the catalog;
`publish` skips files whose size differs from the catalog's.

## Quality checks

`synthesize` checks every chunk and the whole episode with Whisper, regenerates bad
chunks, and publishes the best attempt as `best_effort` if retries run out. The nightly
job uses the same path, saves chunks to R2 so a very long post can finish the next night,
and posts best-effort episodes to Slack.

## Local-only fallback commands

```bash
uv sync --extra chatterbox
export KELLBLOG_TTS_PROVIDER=chatterbox
uv run kellblog-audio run-backfill
```

Or stepwise (recommended for long runs):

```bash
uv run kellblog-audio ingest          # ~15–30 min (network)
uv run kellblog-audio synthesize --pending   # Chatterbox CPU/MPS; use the configured archive voice
uv run kellblog-audio publish --local-only   # keep the fallback fully local
```

## Resume

Every step is idempotent. Re-run after crash; completed rows are skipped unless `--force`.
Each episode is committed to the catalog only after its MP3 is fully written, so an interrupted run loses at most the in-progress episode.

## Long local MPS jobs (watchdog)

Cursor/`nohup` agent shells are unreliable for multi-hour Chatterbox runs: macOS idle sleep, reboots, and tool-shell teardown kill MPS jobs without a Python traceback.

For ordinary pending synth:

```bash
# Prefer tmux/Terminal — not a Cursor agent shell
tmux new -s kellblog-synth
cd /path/to/kellblog_audio
bash scripts/synth_watchdog.sh
```

For a fixed QA re-run slug list (chunk-loop retry + calmer TTS):

```bash
tmux new -s kellblog-qa
cd /path/to/kellblog_audio
bash scripts/qa_rerun_watchdog.sh
# optional: KELLBLOG_QA_RERUN_SLUGS=artifacts/repetition-rerun-remaining.txt
```

Both scripts hold `caffeinate -i -s -w $$`, restart after silent deaths, and process work in small units so a kill loses at most one episode.

## Speed (Chatterbox on Apple Silicon)

Measured on an M-series, 16 GB Mac:

| Config | Throughput | Notes |
|--------|-----------|-------|
| 1 CPU worker | ~7 it/s | original baseline |
| **1 MPS worker** (`KELLBLOG_CHATTERBOX_DEVICE=auto`) | **~13 it/s** | **recommended — ~2× faster, low RAM, laptop stays usable** |
| 2 CPU workers (`--shard 0/2`, `1/2`) | ~13 it/s aggregate | ~5.6 GB RAM, ~5 cores; only ties MPS while maxing the machine |
| 2 MPS workers | ~0.07 it/s | **do not use** — GPU thrashing, ~180× slower |
| 1 MPS + 1 CPU | ~7.6 it/s | worse — CPU worker starves MPS fallback ops |

A single MPS worker (the default with `auto`) is the best option on this hardware.
The model is loaded once and reused for the whole batch.

Parallel workers are available via `--shard i/N` (stable hash split, WAL-mode SQLite),
but on a single-GPU Mac they don't beat one MPS worker. They help only on multi-GPU /
CUDA machines, e.g. `synthesize --pending --shard 0/2` and `--shard 1/2` on two GPUs.

## Runtime (M-series Mac, Chatterbox)

| Step | Estimate |
|------|----------|
| Ingest 778 URLs | 15–45 min |
| Synthesize ~117 hr audio | 1–2 days |
| Publish to R2 | minutes |

## Monitor

```bash
uv run kellblog-audio status
uv run kellblog-audio progress-backfill --run-id <run_id>
```

## Skip list

`audio-from-my-exit-five-cmo-leadership-retreat-presentation` is skipped (links to external audio). Add more via `KELLBLOG_SKIP_SLUGS=slug1,slug2`.
