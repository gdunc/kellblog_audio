from pathlib import Path

import pytest

from kellblog_audio import synthesize as synth
from kellblog_audio.catalog import Catalog, PostRow


def test_validate_audio_duration_rejects_implausibly_short_render():
    post = PostRow(
        slug="bad-render",
        url="https://example.com/bad-render",
        word_count=1200,
    )

    with pytest.raises(RuntimeError, match="Implausibly short audio"):
        synth.validate_audio_duration(post, duration_sec=240)


def test_validate_audio_duration_allows_reasonable_render():
    post = PostRow(
        slug="good-render",
        url="https://example.com/good-render",
        word_count=1200,
    )

    synth.validate_audio_duration(post, duration_sec=480)


def test_synthesize_preview_writes_separate_file_without_catalog_changes(
    tmp_path, monkeypatch
):
    post = PostRow(
        slug="pilot",
        url="https://example.com/pilot",
        title="Pilot Episode",
        published_at="2026-07-26T00:00:00Z",
        year=2026,
        text="Episode body text.",
        word_count=3,
        audio_status="done",
        audio_path="output/audio/2026/pilot.mp3",
    )

    class FakeCatalog:
        def get(self, slug):
            return post if slug == post.slug else None

        def update_post(self, *_args, **_kwargs):
            raise AssertionError("preview must not change catalog state")

    output_dir = tmp_path / "output"
    audio_dir = output_dir / "audio" / "2026"
    audio_dir.mkdir(parents=True)
    archive_audio = audio_dir / "pilot.mp3"
    archive_audio.write_bytes(b"original archive audio")

    generated_text: list[str] = []

    def fake_synthesize_text(_provider, text, out_wav):
        generated_text.append(text)
        out_wav.write_bytes(b"wav")

    def fake_merge_audio_parts(parts, out_mp3, **_kwargs):
        assert len(parts) == 2  # intro and body; the spoken outro is omitted
        out_mp3.parent.mkdir(parents=True, exist_ok=True)
        out_mp3.write_bytes(b"preview audio")
        return 120

    monkeypatch.setattr(synth, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(synth, "synthesize_text_to_wav", fake_synthesize_text)
    monkeypatch.setattr(synth, "merge_audio_parts", fake_merge_audio_parts)

    preview_path = synth.synthesize_preview(FakeCatalog(), "pilot", provider=object())

    assert preview_path == output_dir / "previews" / "2026" / "pilot.mp3"
    assert preview_path.read_bytes() == b"preview audio"
    assert archive_audio.read_bytes() == b"original archive audio"
    assert generated_text == [
        "Dave Kellogg wrote this post titled Pilot Episode. "
        "Grant Duncan produced this audio edition with Dave’s permission. "
        "The voice you’re hearing is AI-generated.",
        "Episode body text.",
    ]


def test_synthesize_batch_stops_on_first_qa_failure(monkeypatch):
    posts = [
        PostRow(slug="first", url="https://example.com/first", text="First"),
        PostRow(slug="second", url="https://example.com/second", text="Second"),
    ]

    class FakeCatalog:
        def __init__(self) -> None:
            self.errors: list[tuple[str, str]] = []

        def list_by_filter(self, *, audio_status=None, **_kwargs):
            return posts if audio_status == "pending" else []

        def update_post(self, slug, **fields):
            self.errors.append((slug, fields["audio_status"]))

    class FakeQAResult:
        passed = False
        reason = "coverage 10% < 70%"

    synthesized: list[str] = []
    monkeypatch.setattr(synth, "get_provider", lambda _name=None: object())
    monkeypatch.setattr(
        synth,
        "synthesize_post",
        lambda _catalog, slug, *_args, **_kwargs: synthesized.append(slug)
        or Path(f"/tmp/{slug}.mp3"),
    )
    monkeypatch.setattr(synth, "qa_post_audio", lambda _catalog, _slug: FakeQAResult())

    ok, err = synth.synthesize_batch(FakeCatalog(), qa_first=1)

    assert (ok, err) == (0, 1)
    assert synthesized == ["first"]


def test_synthesize_batch_marks_qa_failure_for_rerun(monkeypatch):
    posts = [
        PostRow(slug="first", url="https://example.com/first", text="First"),
    ]

    class FakeCatalog:
        def __init__(self) -> None:
            self.updated: list[tuple[str, dict]] = []

        def list_by_filter(self, *, audio_status=None, **_kwargs):
            return posts if audio_status == "pending" else []

        def update_post(self, slug, **fields):
            self.updated.append((slug, fields))

    class FakeQAResult:
        passed = False
        reason = "tail similarity 40% < 70%"

    catalog = FakeCatalog()
    monkeypatch.setattr(synth, "get_provider", lambda _name=None: object())
    monkeypatch.setattr(
        synth,
        "synthesize_post",
        lambda _catalog, slug, *_args, **_kwargs: Path(f"/tmp/{slug}.mp3"),
    )
    monkeypatch.setattr(synth, "qa_post_audio", lambda _catalog, _slug: FakeQAResult())

    synth.synthesize_batch(catalog, qa_first=1)

    assert catalog.updated == [
        (
            "first",
            {
                "audio_path": None,
                "audio_bytes": None,
                "audio_etag": None,
                "audio_status": "stale",
                "audio_error": "Audio QA failed; queued for rerun: tail similarity 40% < 70%",
                "duration_sec": None,
                "feed_published_at": None,
                "backfill_run_id": None,
            },
        )
    ]




def test_batch_leaves_a_paused_episode_pending(tmp_path, monkeypatch):
    from kellblog_audio.chunk_store import SynthesisPaused

    cat = Catalog(tmp_path / "catalog.sqlite")
    cat.init_schema()
    cat.upsert_sitemap_entry("long", "https://example.com/long", None)
    cat.update_post("long", text="Body", audio_status="pending")
    monkeypatch.setattr(synth, "get_provider", lambda _name=None: object())

    def pause(*_args, **kwargs):
        assert kwargs["should_stop"]() is False
        raise SynthesisPaused("time")

    monkeypatch.setattr(synth, "synthesize_post", pause)

    assert synth.synthesize_batch(cat, max_minutes=60) == (0, 0)
    assert cat.get("long").audio_status == "pending"
