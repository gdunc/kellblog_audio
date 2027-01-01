"""synthesize_post with chunk storage, pausing, episode QA and reports."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from kellblog_audio import podcast, qa, synthesize as synth, tts
from kellblog_audio.catalog import Catalog
from kellblog_audio.chunk_store import SynthesisPaused

BODY = "\n\n".join(
    [
        "Investors have lots of good habits when it comes to reading metrics, and operators "
        "can copy many of them without much trouble at all.",
        "Smoothing hides the very volatility you should be looking for, so do not smooth "
        "the numbers that you use to run your own business.",
        "We should have been discussing it at the October 2025 board meeting. "
        "The spreadsheet is available here.",
    ]
)


class Provider:
    name = "chatterbox"
    exaggeration = 0.4
    cfg_weight = 0.5
    reference_voice_url = None

    def __init__(self):
        self.calls: list[str] = []

    def synthesize_chunk(self, text, out_wav):
        self.calls.append(text)
        out_wav.write_text(text, encoding="utf-8")


class Store:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir()

    def get(self, key, dest):
        if not (self.root / key).exists():
            return False
        shutil.copy(self.root / key, dest)
        return True

    def put(self, key, path):
        shutil.copy(path, self.root / key)

    def chunks(self):
        return [p for p in self.root.iterdir() if p.name[0].isdigit() and "stats" not in p.name]


@pytest.fixture
def episode(tmp_path, monkeypatch):
    """A one-post catalog where "audio" is the text that was spoken."""
    catalog = Catalog(tmp_path / "catalog.sqlite")
    catalog.init_schema()
    catalog.upsert_sitemap_entry("smooth", "https://example.com/smooth", None)
    catalog.update_post(
        "smooth",
        title="Smooth",
        published_at="2026-07-26T00:00:00Z",
        year=2026,
        text=BODY,
        word_count=len(BODY.split()),
    )
    settings = SimpleNamespace(root=tmp_path)
    monkeypatch.setattr(synth, "get_settings", lambda: settings)
    monkeypatch.setattr(qa, "get_settings", lambda: settings)
    monkeypatch.setattr(synth, "AUDIO_DIR", tmp_path / "output" / "audio")
    monkeypatch.setattr(synth, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(synth, "QA_TRANSCRIPTS_DIR", tmp_path / "qa")
    monkeypatch.setattr(tts, "CHUNK_QA_ENABLED", True)
    monkeypatch.setattr(tts, "_seed_torch", lambda _seed: None)
    monkeypatch.setattr(tts, "CHATTERBOX_MAX_CHUNK_CHARS", 140)
    monkeypatch.setattr(qa, "ensure_local_whisper_ready", lambda: ("fake", Path("m")))

    def fake_merge(parts, out_mp3, **_kwargs):
        out_mp3.parent.mkdir(parents=True, exist_ok=True)
        out_mp3.write_text("\n".join(p.read_text() for p in parts), encoding="utf-8")
        return 120

    monkeypatch.setattr(synth, "merge_audio_parts", fake_merge)
    env = SimpleNamespace(catalog=catalog, root=tmp_path, hear=lambda path, said: said)

    def fake_transcribe(audio_path, *, output_dir, output_stem=None):
        out = output_dir / f"{output_stem}.txt"
        out.write_text(env.hear(audio_path, audio_path.read_text()), encoding="utf-8")
        return out

    monkeypatch.setattr(qa, "transcribe_audio", fake_transcribe)
    return env


def _report(env):
    return json.loads((env.root / "qa" / "smooth.qa.json").read_text())


def test_clean_episode_writes_report_and_voice_profile(episode):
    path = synth.synthesize_post(episode.catalog, "smooth", provider=Provider())

    report = _report(episode)
    post = episode.catalog.get("smooth")
    assert report["passed"] is True and report["best_effort"] is False
    assert report["audio_bytes"] == path.stat().st_size == post.audio_bytes
    assert report["audio_sha256"] == qa.file_sha256(path)
    assert report["voice_profile"] == post.voice_profile == synth.VOICE_PROFILE


def test_pause_and_resume_reuses_saved_chunks(episode):
    store = Store(episode.root / "store")
    first = Provider()
    with pytest.raises(SynthesisPaused):
        synth.synthesize_post(
            episode.catalog, "smooth", provider=first, chunk_store=store,
            should_stop=lambda: len(first.calls) >= 2,
        )
    assert len(store.chunks()) == 2
    assert episode.catalog.get("smooth").audio_status != "done"

    second = Provider()
    synth.synthesize_post(episode.catalog, "smooth", provider=second, chunk_store=store)

    assert not set(first.calls) & set(second.calls)
    assert _report(episode)["chunks_total"] == len(first.calls) + len(second.calls)


def test_chunk_keys_change_with_settings_and_position():
    provider = Provider()
    key = synth.chunk_key(provider, 0, "text")
    assert key != synth.chunk_key(provider, 1, "text")
    assert key != synth.chunk_key(provider, 0, "other")
    provider.cfg_weight = 0.3
    assert key != synth.chunk_key(provider, 0, "text")


def test_episode_check_rerenders_only_the_bad_chunk(episode):
    heard = {"episode": 0}

    def hear(path, said):
        if path.suffix == ".mp3":
            heard["episode"] += 1
            if heard["episode"] == 1:
                return said.replace(
                    "We should have been discussing it at the October 2025 board meeting.", ""
                )
        return said

    episode.hear = hear
    provider = Provider()
    synth.synthesize_post(episode.catalog, "smooth", provider=provider)

    report = _report(episode)
    repeats = {t for t in provider.calls if provider.calls.count(t) > 1}
    assert len(repeats) == 1 and "October 2025" in repeats.pop()
    assert report["passed"] is True and report["episode_rounds"] == 1


def test_persistent_failure_is_accepted_as_best_effort(episode):
    episode.hear = lambda _path, said: said.replace("The spreadsheet is available here.", "")

    path = synth.synthesize_post(episode.catalog, "smooth", provider=Provider())

    report = _report(episode)
    assert path.exists()
    assert report["passed"] is False and report["best_effort"] and report["waived"]
    assert report["waived_reason"] and report["failures"] and report["chunk_retries"] > 0
    assert qa.qa_report_passed("smooth", output_dir=episode.root / "qa")
    # A later QA sweep over the same file keeps that verdict.
    again = qa.qa_post_audio(episode.catalog, "smooth", output_dir=episode.root / "qa")
    assert again.passed and again.reason.startswith("waived")
    assert _report(episode)["best_effort"] is True


def test_implausibly_short_episode_is_kept_as_best_effort(episode, monkeypatch):
    monkeypatch.setattr(synth, "MAX_AUDIO_BODY_WPM", 1.0)

    path = synth.synthesize_post(episode.catalog, "smooth", provider=Provider())

    assert path.exists()
    assert "Implausibly short" in _report(episode)["reason"]


def test_preview_report_sits_beside_the_preview(episode):
    path = synth.synthesize_preview(episode.catalog, "smooth", provider=Provider())

    assert path.with_suffix(".qa.json").exists()
    assert not (episode.root / "qa").exists()
    assert episode.catalog.get("smooth").voice_profile is None


@pytest.mark.parametrize(
    ("report", "profile", "included"),
    [
        ({"passed": False}, None, False),  # legacy report, legacy audio
        ({"passed": False}, "new", True),  # legacy report says nothing about new audio
        ({"passed": False, "voice_profile": "new", "audio_bytes": 10}, "new", False),
        ({"passed": False, "voice_profile": "new", "audio_bytes": 9}, "new", True),
        ({"passed": False, "voice_profile": None, "audio_bytes": 10}, "new", True),
    ],
)
def test_reports_for_other_audio_are_ignored(tmp_path, report, profile, included):
    (tmp_path / "s.qa.json").write_text(json.dumps(report))
    post = SimpleNamespace(slug="s", voice_profile=profile, audio_bytes=10)

    assert podcast._include_in_feed(post, require_qa=True, qa_dir=tmp_path) is included


def test_long_file_whisper_slips_are_rechecked_chunk_by_chunk(tmp_path, monkeypatch):
    segments = ["The first chunk is read out in full here.", "The second chunk is read as well."]
    clips: list[str] = []

    def fake_transcribe(audio_path, *, output_dir, output_stem=None):
        clips.append(output_stem)
        out = output_dir / f"{output_stem}.txt"
        # The long transcript loses chunk two; hearing it alone shows it is there.
        out.write_text(segments[0] if output_stem == "ep" else segments[1])
        return out

    monkeypatch.setattr(qa, "transcribe_audio", fake_transcribe)
    monkeypatch.setattr(qa, "_to_16k_mono", lambda *_a, **_k: None)

    args = (tmp_path / "ep.mp3", segments)
    unconfirmed = qa.check_episode_audio(*args, output_dir=tmp_path, output_stem="ep")
    confirmed = qa.check_episode_audio(
        *args, output_dir=tmp_path, output_stem="ep", windows=[(0, 3), (3, 3)]
    )

    assert list(unconfirmed.bad_segments) == [1]
    assert confirmed.passed and "segment-1" in clips
