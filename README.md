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

Default production voice: **Chatterbox** cloning the committed LJSpeech clip
(`src/kellblog_audio/assets/voices/`, public domain), played at 1.15×.

### Regenerate the archive (GitHub Actions)

`.github/workflows/backfill-distributed.yml` re-renders episodes in the current voice on
free public runners. It stages audio first and changes the live podcast only with
`publish=true`, archiving the originals so `rollback-backfill` can restore them.

```bash
gh workflow run backfill-distributed.yml -f years=2025-2026 -f publish=false
```

See [docs/BACKFILL.md](docs/BACKFILL.md).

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

Synthesis checks each episode with Whisper (`uv sync --extra chatterbox --extra qa`),
regenerates bad chunks, and writes `output/transcribe/qa/<slug>.qa.json`. An episode with
a failing report is held out of the feed unless it is waived (`qa-waive`). Publishing
stops if most finished episodes have no passing report, which means the QA restore failed.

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

Repository variables (optional): `KELLBLOG_AUDIO_PUBLIC_URL`,
`KELLBLOG_APPLE_PODCASTS_ID`, `KELLBLOG_SPOTIFY_SHOW_ID`, `KELLBLOG_AMAZON_MUSIC_URL`,
`KELLBLOG_IHEART_URL`.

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
| `kellblog-audio finalize-backfill --run-id <id> [--publish] [--dry-run]` | Validate a regeneration run and optionally put it live |
| `kellblog-audio rollback-backfill --run-id <id> [--dry-run]` | Restore what a published run replaced |
| `kellblog-audio progress-backfill --run-id <id>` | Per-shard progress |

## Episode metadata

- **Title:** blog post title (verbatim)
- **Description:** Ghost RSS excerpt + link to original + attribution footer
- **Intro (spoken):** “Dave Kellogg wrote this post titled {title}. Grant Duncan produced this audio edition with Dave’s permission. The voice you’re hearing is AI-generated.”
- **Outro (spoken):** none
- **Show notes footer:** includes [thisisgrant.com](https://thisisgrant.com)

## Voice

Chatterbox clones a reference clip. The default is committed in the repo; override it with
`KELLBLOG_CHATTERBOX_VOICE_WAV` (a local WAV or URL; empty = built-in voice). Bump
`VOICE_PROFILE` in `config.py` when the voice changes: a regeneration run redoes every
episode with a different profile. Also change `ARCHIVE_PREFIX` in `publish.py` then, so the
new run keeps its own copy of what it replaces.

## Hosting cost

Cloudflare R2: ~10–12 GB MP3 archive ≈ **$0–$0.20/month** (10 GB free tier, zero egress).

## Tests

```bash
uv run pytest
```

## License

Pipeline code: MIT. Respect Kellblog / Dave Kellogg content rights; this project is authorized by Dave.
