"""Intro/outro spoken lines and RSS attribution footer."""

from __future__ import annotations

from datetime import datetime

# Spoken outro (audio). An empty line omits the outro from generated episodes.
SPOKEN_OUTRO = ""

# RSS / show notes footer (HTML)
ATTRIBUTION_HTML = (
    "<p>This audio version was created by Grant Duncan and AI, "
    "with permission from Dave. Grant can be found at "
    '<a href="https://thisisgrant.com">thisisgrant.com</a>.</p>'
)

ATTRIBUTION_PLAIN = (
    "This audio version was created by Grant Duncan and AI, "
    "with permission from Dave. Grant can be found at thisisgrant.com."
)

SHOW_DESCRIPTION_HTML = """<p>Grant Duncan uses an AI voice to read Dave Kellogg's public Kellblog posts \
with Dave's permission.</p>
<p>The Kellblog is Dave Kellogg's blog on enterprise software startups. He's an independent consultant, \
EIR at Balderton Capital, and startup advisor. He brings an uncommon perspective to enterprise software, \
having more than ten years of experience in each of the CEO, CMO, and independent director roles in \
companies from zero to over $1B in revenues.</p>
<p>Dave can be found at <a href="https://www.kellblog.com">kellblog.com</a>, and Grant can be found at \
<a href="https://thisisgrant.com">thisisgrant.com</a>.</p>"""


def format_long_date(iso_date: str) -> str:
    """e.g. 2024-11-05T... -> November 5, 2024"""
    dt = datetime.fromisoformat(iso_date.replace("Z", "+00:00"))
    return f"{dt.strftime('%B')} {dt.day}, {dt.year}"


def spoken_intro(title: str, published_at: str) -> str:
    return (
        f"Dave Kellogg wrote this post titled {title}. "
        "Grant Duncan produced this audio edition with Dave’s permission. "
        "The voice you’re hearing is AI-generated."
    )


def build_episode_description_html(
    author_excerpt: str,
    post_url: str,
) -> str:
    excerpt = author_excerpt.strip()
    if excerpt and not excerpt.startswith("<"):
        excerpt = f"<p>{_escape_html(excerpt)}</p>"
    elif excerpt and not excerpt.startswith("<p"):
        excerpt = f"<p>{excerpt}</p>"

    parts = [
        excerpt,
        f'<p>Read the original post on Kellblog: <a href="{post_url}">{post_url}</a></p>',
        ATTRIBUTION_HTML,
    ]
    return "\n".join(p for p in parts if p)


def build_episode_description_plain(author_excerpt: str, post_url: str) -> str:
    parts = [
        author_excerpt.strip(),
        f"Read the original post on Kellblog: {post_url}",
        ATTRIBUTION_PLAIN,
    ]
    return "\n\n".join(p for p in parts if p)


def _escape_html(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
