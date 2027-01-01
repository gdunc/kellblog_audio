from pathlib import Path

import pytest

from kellblog_audio import qa as qa_mod
from kellblog_audio import tts
from kellblog_audio.tts import chunk_text


def test_chunk_splits_long_paragraph():
    para = "a" * 2000
    chunks = chunk_text(para, max_chars=500)
    assert len(chunks) >= 4
    assert all(len(c) <= 500 for c in chunks)


def test_chunk_keeps_short_paragraphs_together():
    text = "First para.\n\nSecond para."
    chunks = chunk_text(text, max_chars=500)
    assert len(chunks) == 1


class RecordingProvider:
    def __init__(self, name: str) -> None:
        self.name = name
        self.chunks: list[str] = []

    def synthesize_chunk(self, text: str, out_wav: Path) -> None:
        self.chunks.append(text)
        out_wav.write_text(text, encoding="utf-8")


def test_synthesize_uses_smaller_chunks_for_chatterbox(tmp_path, monkeypatch):
    monkeypatch.setattr(tts, "MAX_CHUNK_CHARS", 1000)
    monkeypatch.setattr(tts, "CHATTERBOX_MAX_CHUNK_CHARS", 50)
    monkeypatch.setattr(tts, "CHUNK_QA_ENABLED", False)
    monkeypatch.setattr(
        tts,
        "concat_wavs",
        lambda _parts, out_wav: out_wav.write_text("combined", encoding="utf-8"),
    )
    provider = RecordingProvider("chatterbox")

    tts.synthesize_text_to_wav(provider, "a" * 120, tmp_path / "out.wav")

    assert [len(chunk) for chunk in provider.chunks] == [50, 50, 20]


def test_synthesize_keeps_default_chunks_for_other_providers(tmp_path):
    provider = RecordingProvider("fake")

    tts.synthesize_text_to_wav(provider, "a" * 120, tmp_path / "out.wav")

    assert len(provider.chunks) == 1


def test_kokoro_is_not_a_supported_provider():
    with pytest.raises(ValueError, match="Unknown TTS provider: kokoro"):
        tts._make_provider("kokoro")


SAMPLE = (
    "Mr. J. Smith ran the U.S. business, e.g. the SaaS unit, at 3.5 times revenue. "
    "It applies to C A C. If you hire a bunch of salespeople, those investments won't "
    "pay off until later; looking at it quarterly can produce wild swings that don't "
    "reflect the underlying efficiency of your go-to-market model — not at all.\n\n"
    "Why?\n\nBecause smoothing hides the very volatility you should be looking for. "
) * 6


def _squash(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("limit", [60, 120, 350])
def test_chunks_lose_no_text_and_cut_no_word(limit):
    chunks = chunk_text(SAMPLE, max_chars=limit)
    assert _squash(" ".join(chunks)) == _squash(SAMPLE)
    assert all(len(c) <= limit for c in chunks)


def test_chunks_do_not_break_after_abbreviations_or_decimals():
    for chunk in chunk_text(SAMPLE, max_chars=120):
        assert not chunk.endswith(("Mr.", "J.", "U.S.", "e.g.", "3."))


def test_sentence_can_end_after_a_spelled_acronym():
    text = "The same argument applies to C A C. " + "If you hire people, it takes a while. "
    assert chunk_text(text, max_chars=50)[0].endswith("C A C.")


def test_short_fragments_join_a_neighbour():
    text = "A" + " word" * 40 + ". Why? " + "B" + " word" * 40 + "."
    chunks = chunk_text(text, max_chars=250)
    assert all(len(c) >= 40 for c in chunks)


def test_split_half_cuts_at_a_sentence_boundary():
    left, right = tts.split_half("The first sentence is here. The second sentence is there.")
    assert left == "The first sentence is here."
    assert right == "The second sentence is there."


class ScriptedProvider:
    """Records each render; the transcript for it comes from `heard`."""

    name = "chatterbox"

    def __init__(self) -> None:
        self.exaggeration = 0.4
        self.cfg_weight = 0.5
        self.calls: list[str] = []
        self.params: set[tuple[float, float]] = set()

    def synthesize_chunk(self, text: str, out_wav: Path) -> None:
        self.calls.append(text)
        self.params.add((self.exaggeration, self.cfg_weight))
        out_wav.write_text(text, encoding="utf-8")


TEXT = "The first sentence talks about metrics. The second one talks about churn rates."


def _scripted(monkeypatch, heard):
    seeds: list[int] = []
    monkeypatch.setattr(tts, "CHUNK_QA_ENABLED", True)
    monkeypatch.setattr(tts, "CHUNK_QA_MAX_ATTEMPTS", 5)
    monkeypatch.setattr(tts, "_seed_torch", seeds.append)
    monkeypatch.setattr(
        tts,
        "concat_wavs",
        lambda parts, out: out.write_text(
            " ".join(p.read_text() for p in parts), encoding="utf-8"
        ),
    )
    count = {"n": 0}

    def fake_transcribe(audio_path: Path, **_kwargs) -> Path:
        out = audio_path.with_suffix(".txt")
        out.write_text(heard(count["n"], audio_path.read_text()), encoding="utf-8")
        count["n"] += 1
        return out

    monkeypatch.setattr(qa_mod, "transcribe_audio", fake_transcribe)
    return seeds


def test_retry_rerolls_the_seed_and_keeps_voice_settings(tmp_path, monkeypatch):
    seeds = _scripted(monkeypatch, lambda n, said: "The first sentence" if n == 0 else said)
    provider = ScriptedProvider()

    result = tts.synthesize_chunk_with_qa(provider, TEXT, tmp_path / "out.wav")

    assert (result.passed, result.attempts) == (True, 2)
    assert len(set(seeds)) == 2
    assert provider.params == {(0.4, 0.5)}


def test_late_attempts_render_the_chunk_in_halves(tmp_path, monkeypatch):
    _scripted(monkeypatch, lambda n, said: "nothing useful" if n < 3 else said)
    provider = ScriptedProvider()

    result = tts.synthesize_chunk_with_qa(provider, TEXT, tmp_path / "out.wav")

    assert (result.passed, result.attempts) == (True, 4)
    assert provider.calls[3:] == list(tts.split_half(TEXT))
    assert (tmp_path / "out.wav").read_text() == TEXT


def test_best_attempt_is_kept_when_none_pass(tmp_path, monkeypatch):
    heard = ["The first", "The first sentence talks about metrics. The second one", "no"]
    seeds = _scripted(monkeypatch, lambda n, said: heard[n] if n < 3 else "no")
    monkeypatch.setattr(
        ScriptedProvider,
        "synthesize_chunk",
        lambda self, text, out: out.write_text(f"{len(seeds)}", encoding="utf-8"),
    )

    result = tts.synthesize_chunk_with_qa(ScriptedProvider(), TEXT, tmp_path / "out.wav")

    assert result.passed is False and result.attempts == 5
    assert (tmp_path / "out.wav").read_text() == "2"


def test_unusable_transcriber_is_an_error(tmp_path, monkeypatch):
    def broken(n, said):
        raise OSError("no model")

    _scripted(monkeypatch, broken)
    with pytest.raises(RuntimeError, match="Could not transcribe"):
        tts.synthesize_chunk_with_qa(ScriptedProvider(), TEXT, tmp_path / "out.wav")


@pytest.mark.parametrize(("tempo", "expected"), [(1.15, ["atempo=1.15"]), (1.0, [])])
def test_tempo_is_applied_at_mp3_export_only(tmp_path, monkeypatch, tempo, expected):
    commands: list[list[str]] = []
    monkeypatch.setattr(tts.subprocess, "run", lambda cmd, **_k: commands.append(cmd))
    monkeypatch.setattr(tts, "probe_duration", lambda _p: 1)
    monkeypatch.setattr(tts, "_measure_lufs", lambda _p: None)
    monkeypatch.setattr(tts, "AUDIO_TEMPO", tempo)

    tts.merge_audio_parts([tmp_path / "a.wav", tmp_path / "b.wav"], tmp_path / "o.mp3", title="t")

    assert [a for cmd in commands for a in cmd if a.startswith("atempo")] == expected


@pytest.mark.parametrize(
    "code",
    [
        "[slideshare id=1549490 and doc=vcnonadmissions-090608115036-phpapp02]",
        "[scribd id=21362630 key=key-2aawco48dmd4cge7k8pt mode=list]",
        "[vimeo 262585174 w=640 h=360]",
    ],
)
def test_chunk_drops_embed_codes_so_they_are_not_read_aloud(code):
    assert chunk_text(f"Here it is.\n\n{code}One of the many.", max_chars=500) == [
        "Here it is.\n\nOne of the many."
    ]


def test_chunk_keeps_editorial_brackets():
    text = "They invest in [technology] startups for two reasons: [a] money and [sic] fame."
    assert chunk_text(text, max_chars=500) == [text]
