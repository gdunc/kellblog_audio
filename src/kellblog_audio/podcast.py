"""Build iTunes-compliant podcast RSS feed."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

from feedgen.feed import FeedGenerator

from kellblog_audio.catalog import Catalog, PostRow
from kellblog_audio.config import (
    FEED_URL,
    PUBLIC_BASE_URL,
    ARTWORK_FILENAME,
    SHOW_AUTHOR,
    SHOW_CATEGORY,
    SHOW_CATEGORY_SUB,
    SHOW_EMAIL,
    SHOW_OWNER_NAME,
    SHOW_LANGUAGE,
    SHOW_SUBTITLE,
    SHOW_TITLE,
    get_settings,
)
from kellblog_audio.intro_outro import (
    SHOW_DESCRIPTION_HTML,
    build_episode_description_html,
    build_episode_description_plain,
)
from kellblog_audio.qa import read_qa_report, report_accepted
from kellblog_audio.text_clean import excerpt_from_body, html_to_plain


def _include_in_feed(post: PostRow, *, require_qa: bool, qa_dir: Path | None) -> bool:
    if not require_qa:
        return True
    report = (
        read_qa_report(post.slug, output_dir=qa_dir, post=post)
        if qa_dir is not None
        else read_qa_report(post.slug, post=post)
    )
    if report is None:
        return True
    return report_accepted(report)


def episode_guid(slug: str) -> str:
    return hashlib.sha256(f"kellblog-audio:{slug}".encode()).hexdigest()


def format_duration(seconds: int | None) -> str:
    if not seconds:
        return "00:00:00"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def enclosure_url(year: int, slug: str) -> str:
    return f"{PUBLIC_BASE_URL}/audio/{year}/{slug}.mp3"


def pub_date_rfc2822(iso: str) -> str:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return format_datetime(dt)


def build_feed(
    catalog: Catalog,
    *,
    local_audio: bool = False,
    require_qa: bool = False,
    qa_dir: Path | None = None,
) -> str:
    """Build RSS XML for all published episodes."""
    fg = FeedGenerator()
    fg.load_extension("podcast")
    fg.title(SHOW_TITLE)
    fg.link(href=FEED_URL, rel="self")
    fg.link(href=f"{PUBLIC_BASE_URL}", rel="alternate")
    fg.description(html_to_plain(SHOW_DESCRIPTION_HTML))
    fg.language(SHOW_LANGUAGE)
    fg.generator("kellblog-audio")
    fg.author({"name": SHOW_AUTHOR, "email": SHOW_EMAIL})

    fg.podcast.itunes_category(SHOW_CATEGORY, SHOW_CATEGORY_SUB)
    fg.podcast.itunes_summary(html_to_plain(SHOW_DESCRIPTION_HTML))
    fg.podcast.itunes_author(SHOW_AUTHOR)
    fg.podcast.itunes_owner(SHOW_OWNER_NAME, SHOW_EMAIL)
    fg.podcast.itunes_explicit("no")
    fg.podcast.itunes_type("episodic")

    settings = get_settings()
    artwork = settings.root / "src" / "kellblog_audio" / "assets" / ARTWORK_FILENAME
    if artwork.exists():
        fg.podcast.itunes_image(f"{PUBLIC_BASE_URL}/{ARTWORK_FILENAME}")

    posts = catalog.list_by_filter()
    episodes = [
        p
        for p in posts
        if p.audio_status == "done"
        and p.published_at
        and p.title
        and _include_in_feed(p, require_qa=require_qa, qa_dir=qa_dir)
    ]
    # Newest first in feed (podcast convention), by when the episode became available
    episodes.sort(key=lambda p: _release_iso(p), reverse=True)

    for post in episodes:
        _add_episode(fg, post, catalog, local_audio=local_audio)

    xml = fg.rss_str(pretty=True).decode("utf-8")
    # feedgen only accepts yes/no/clean, but validators want the true/false form.
    return xml.replace("<itunes:explicit>no</itunes:explicit>", "<itunes:explicit>false</itunes:explicit>")


def _release_iso(post: PostRow) -> str:
    """pubDate source: when a once-paywalled post went free, else its publish date."""
    return post.released_at or post.published_at or ""


def _add_episode(
    fg: FeedGenerator,
    post: PostRow,
    catalog: Catalog,
    *,
    local_audio: bool,
) -> None:
    fe = fg.add_entry(order="append")
    title = post.title or post.slug
    fe.title(title)
    fe.podcast.itunes_title(title)

    excerpt = post.rss_excerpt or excerpt_from_body(post.text or "")
    if post.rss_excerpt and "<" in post.rss_excerpt:
        excerpt_plain = html_to_plain(post.rss_excerpt)
    else:
        excerpt_plain = excerpt

    desc_html = build_episode_description_html(excerpt_plain, post.url)
    desc_plain = build_episode_description_plain(excerpt_plain, post.url)
    fe.description(desc_html)
    fe.content(desc_html)
    fe.podcast.itunes_summary(desc_plain)

    fe.guid(episode_guid(post.slug), permalink=False)
    fe.link(href=post.url)
    if post.published_at:
        fe.pubDate(pub_date_rfc2822(_release_iso(post)))

    if post.year:
        fe.podcast.itunes_season(post.year)
    if post.episode_in_season:
        fe.podcast.itunes_episode(post.episode_in_season)
    fe.podcast.itunes_episode_type("full")

    year = post.year or 1970
    if local_audio and post.audio_path:
        audio_file = get_settings().root / post.audio_path
        if audio_file.exists():
            length = audio_file.stat().st_size
            fe.enclosure(str(audio_file.resolve()), length, "audio/mpeg")
    else:
        url = enclosure_url(year, post.slug)
        length = _remote_length(post)
        fe.enclosure(url, length, "audio/mpeg")

    fe.podcast.itunes_duration(format_duration(post.duration_sec))


def _remote_length(post: PostRow) -> int:
    # audio_bytes tracks what was uploaded; a leftover local MP3 can be an older render.
    if post.audio_bytes:
        return post.audio_bytes
    if post.audio_path:
        local = get_settings().root / post.audio_path
        if local.exists():
            return local.stat().st_size
    return 0


def write_feed(
    catalog: Catalog,
    out_path: Path,
    *,
    local_audio: bool = False,
    require_qa: bool = False,
    qa_dir: Path | None = None,
) -> Path:
    xml = build_feed(
        catalog,
        local_audio=local_audio,
        require_qa=require_qa,
        qa_dir=qa_dir,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(xml, encoding="utf-8")
    return out_path
