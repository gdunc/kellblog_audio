# Kellblog Audio

Turn [Kellblog](https://www.kellblog.com/) posts into an AI-narrated podcast. One episode per blog post, organized by publication year (`itunes:season`), hosted on **Cloudflare R2**, distributed via RSS to **Apple Podcasts** and **Spotify for Creators**.

## Quick start

### Prerequisites

- Python 3.11+
- [uv](https://github.com/astral-sh/uv)
- `ffmpeg` and `ffprobe` (`brew install ffmpeg`)
- Chatterbox dependencies installed by the `chatterbox` extra

### Install

```bash
cd kellblog_audio
uv sync --extra chatterbox --extra dev
uv pip install -e .
```

All TTS engines for bake-off comparisons:

```bash
uv sync --extra compare   # chatterbox + piper
uv run kellblog-audio providers
```

Individual extras: `--extra chatterbox`, `--extra piper`

### Phase 0 — TTS bake-off

```bash
# Ingest bake-off posts first
uv run kellblog-audio ingest --slug target-pipeline-coverage-is-not-the-inverse-of-win-rate

uv sync --extra compare   # chatterbox + piper (StyleTTS2 uses isolated uv env)
uv run kellblog-audio bakeoff
uv run kellblog-audio bakeoff-serve   # http://localhost:8765/index.html
```

The bake-off generates **multiple voices per engine** (see `bakeoff_voices.py`). StyleTTS2 was previously a stub; it now runs via an isolated `uv run --with styletts2` subprocess because its dependencies conflict with Chatterbox.

Browse voices online (not your text): [Piper samples](https://rhasspy.github.io/piper-samples/), [Chatterbox](https://huggingface.co/ResembleAI/chatterbox), [StyleTTS2 demo](https://styletts2.github.io/).

Default production voice: **Chatterbox** built-in voice, with the archive configured for its consistent voice profile.

### Full backfill (default: distributed GitHub Actions)

Use `.github/workflows/backfill-distributed.yml` for the archive run.

- `workflow_dispatch` defaults to `shard_count=72`, `qa_first=0`, all years, no local helper shards, and `auto_resume=1`.
- The default path uses free public GitHub-hosted Ubuntu runners with **Chatterbox** on CPU.
- `prepare` creates a run-scoped baseline catalog, shard jobs upload audio + manifests to R2, and `finalize` merges manifests and runs `publish --skip-audio` once.
- If you already have local `done` episodes, first run `uv run kellblog-audio seed-backfill-baseline --run-id <run_id>`, then dispatch the workflow with `resume_run_id=<run_id>` so GitHub only continues the remaining work.
- Optional `local_helper_shards` reserves one or more shard indexes for a Mac helper (for example `0`). After `prepare` finishes, copy its `run_id`, use a clean checkout/worktree of the same branch/commit on the Mac, restore the baseline catalog locally, and run exactly one reserved shard with the same `N`/optional `--year`, letting `synthesize --upload-r2` upload that shard's files.
- The Mac helper machine must already have working local `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, and `R2_BUCKET` configured before running `restore-catalog` or `synthesize --upload-r2`.
- During helper use, do **not** commit/push unrelated changes, and do **not** bulk-upload or publish unrelated pre-existing local audio. See [docs/BACKFILL.md](docs/BACKFILL.md).

### Full backfill (local fallback)

```bash
uv run kellblog-audio run-backfill
# Or step by step:
uv run kellblog-audio ingest
uv run kellblog-audio synthesize --pending
uv run kellblog-audio publish --local-only
```

Resume is automatic: re-run the same command after any failure.

### Partial feed while synthesis runs

See [docs/WHILE_BACKFILL.md](docs/WHILE_BACKFILL.md) — build and validate `output/feeds/feed.xml` from completed episodes, then publish to R2 when credentials are ready.

### Cloudflare R2 setup

1. Create bucket `kellblog-audio` in Cloudflare R2.
2. Enable public access via custom domain `kellblog.thisisgrant.com` (see [docs/R2_CLOUDFLARE_SETUP.md](docs/R2_CLOUDFLARE_SETUP.md)).
3. Create API token with Object Read & Write.
4. Export:

```bash
export R2_ACCOUNT_ID=...
export R2_ACCESS_KEY_ID=...
export R2_SECRET_ACCESS_KEY=...
export R2_BUCKET=kellblog-audio
export KELLBLOG_AUDIO_PUBLIC_URL=https://kellblog.thisisgrant.com
```

5. Publish:

```bash
uv run kellblog-audio publish
```

`publish` is QA-gated: every `done` episode must have a passing
`output/transcribe/qa/<slug>.qa.json` artifact. Generate missing reports with
`uv run kellblog-audio qa-audio --missing-only`; an R2 publish fails closed if
any completed episode is missing or fails QA.

### Podcast directory submission (one-time, manual)

Submit `https://kellblog.thisisgrant.com/feed.xml` to:

- [Apple Podcasts Connect](https://podcastsconnect.apple.com/)
- [Spotify for Creators](https://creators.spotify.com/) → Add show → RSS feed

Spotify and Apple poll the feed; new Kellblog posts are picked up automatically by the nightly GitHub Action.

### Slack alerts

Alerts post to a Slack incoming webhook stored as the GitHub secret `SLACK_WEBHOOK_URL_KELLBLOG` (locally: the same name in `.env`). With no webhook set, alerts are silently skipped.

| Alert | Trigger |
|-------|---------|
| Nightly sync failed | any step of `sync-podcast.yml` fails |
| Episodes need a look | `kellblog-audio check-audio`: paywalled post with audio, subscribe-wall text in narrated copy, or 300+ word post whose audio runs outside 130–260 words/min (truncated) |
| Post went paywalled / went free | ingest sees Dave flip a post; paywalled MP3s are also deleted from R2 on publish |
| Post shrank sharply | re-ingest loses over half the text of a 150+ word post (undetected paywall or markup change) |

Test the connection with `uv run kellblog-audio slack-test`.

### GitHub Actions secrets / vars

These power both `.github/workflows/sync-podcast.yml` and `.github/workflows/backfill-distributed.yml`.

| Secret | Purpose |
|--------|---------|
| `R2_ACCOUNT_ID` | Cloudflare account |
| `R2_ACCESS_KEY_ID` | R2 API key |
| `R2_SECRET_ACCESS_KEY` | R2 API secret |
| `R2_BUCKET` | Bucket name |
| `SLACK_WEBHOOK_URL_KELLBLOG` | Slack alerts (optional) |

Repository variable: `KELLBLOG_AUDIO_PUBLIC_URL` (optional).

## CLI commands

| Command | Description |
|---------|-------------|
| `kellblog-audio ingest` | Sync sitemap + fetch posts |
| `kellblog-audio synthesize --pending` | TTS for new/stale posts |
| `kellblog-audio preview --slug <slug>` | Synthesize one local preview without changing archive audio or catalog state |
| `kellblog-audio publish` | Upload QA-cleared MP3s + feed to R2 |
| `kellblog-audio publish --local-only` | Write `output/feeds/feed.xml` only |
| `kellblog-audio publish --skip-audio` | Refresh feed only from catalog metadata |
| `kellblog-audio status` | Pipeline counts |
| `kellblog-audio bakeoff` | Compare Chatterbox, Piper, and StyleTTS2 samples |
| `kellblog-audio run-backfill` | ingest → synthesize → publish |
| `kellblog-audio backup-catalog` | Push SQLite to R2 |
| `kellblog-audio restore-catalog` | Pull latest SQLite from R2 |
| `kellblog-audio create-backfill-baseline --run-id <id>` | Ingest + upload a run-scoped baseline catalog |
| `kellblog-audio merge-shard-manifests --run-id <id> --manifest-dir <dir>` | Merge distributed shard results into one catalog |

## Episode metadata

- **Title:** blog post title (verbatim)
- **Description:** Ghost RSS excerpt + link to original + attribution footer
- **Intro (spoken):** “Dave Kellogg wrote this post titled {title}. Grant Duncan produced this audio edition with Dave’s permission. The voice you’re hearing is AI-generated.”
- **Outro (spoken):** none
- **Show notes footer:** includes [thisisgrant.com](https://thisisgrant.com)

## Voice cloning

Chatterbox picks its voice from a reference clip. Set `KELLBLOG_TTS_PROVIDER=chatterbox` and point `KELLBLOG_CHATTERBOX_VOICE_WAV` at a local WAV or an HTTP(S) URL (empty = built-in voice). URLs are downloaded once into `data/reference_voices/`.

Example — LJSpeech 00001.wav (public domain, female reader; also used by StyleTTS2 demo variants):

```bash
export KELLBLOG_CHATTERBOX_VOICE_WAV=https://styletts2.github.io/wavs/LJSpeech/OOD/GT/00001.wav
uv run kellblog-audio synthesize --force   # or --slug <slug> for a quick A/B
```

Re-synthesize with `kellblog-audio synthesize --force`. No RSS schema changes. You can A/B built-in vs cloned voices with `uv run kellblog-audio bakeoff`.

## Hosting cost

Cloudflare R2: ~10–12 GB MP3 archive ≈ **$0–$0.20/month** (10 GB free tier, zero egress).

## Tests

```bash
uv run pytest
```

## License

Pipeline code: MIT. Respect Kellblog / Dave Kellogg content rights; this project is authorized by Dave.
