from __future__ import annotations

from pathlib import Path

import pytest

from kellblog_audio import tts
from kellblog_audio.tts import ChatterboxProvider, _resolve_reference_voice


def test_resolve_reference_voice_none_when_empty():
    assert _resolve_reference_voice(None) is None
    assert _resolve_reference_voice("") is None
    assert _resolve_reference_voice("   ") is None


def test_resolve_reference_voice_local_path(tmp_path):
    ref = tmp_path / "woman.wav"
    ref.write_bytes(b"RIFF")
    assert _resolve_reference_voice(str(ref)) == ref


def test_resolve_reference_voice_missing_path_raises(tmp_path):
    missing = tmp_path / "missing.wav"
    with pytest.raises(RuntimeError, match="reference voice not found"):
        _resolve_reference_voice(str(missing))


def test_resolve_reference_voice_downloads_url_once(tmp_path, monkeypatch):
    store = tmp_path / "reference_voices"
    monkeypatch.setattr(tts, "REFERENCE_VOICES_DIR", store)
    calls: list[str] = []

    def fake_urlretrieve(url: str, dest: Path) -> None:
        calls.append(url)
        Path(dest).write_bytes(b"RIFF")

    monkeypatch.setattr("urllib.request.urlretrieve", fake_urlretrieve)

    url = "https://example.com/wavs/00001.wav"
    first = _resolve_reference_voice(url)
    second = _resolve_reference_voice(url)
    assert first is not None and first.exists()
    assert first == second
    assert calls == [url]
    assert first.parent == store
    assert first.name.endswith("00001.wav")


def test_chatterbox_provider_resolves_reference_lazily(tmp_path):
    ref = tmp_path / "woman.wav"
    ref.write_bytes(b"RIFF")
    provider = ChatterboxProvider(reference_voice_url=str(ref))
    assert provider.reference_voice_url == str(ref)
    assert provider._get_reference_path() == ref


def test_make_provider_uses_env_reference(tmp_path, monkeypatch):
    ref = tmp_path / "woman.wav"
    monkeypatch.setattr(tts, "CHATTERBOX_VOICE_WAV", str(ref))
    provider = tts._make_provider("chatterbox")
    assert provider.reference_voice_url == str(ref)


def test_make_provider_explicit_none_reference_overrides_env(tmp_path, monkeypatch):
    monkeypatch.setattr(tts, "CHATTERBOX_VOICE_WAV", str(tmp_path / "woman.wav"))
    provider = tts._make_provider("chatterbox", reference_voice_url=None)
    assert provider.reference_voice_url is None
