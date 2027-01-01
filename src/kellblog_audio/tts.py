"""TTS provider interface and implementations."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from kellblog_audio import chunk_qa
from kellblog_audio.config import (
    AUDIO_LUFS,
    AUDIO_TEMPO,
    CHATTERBOX_CFG_WEIGHT,
    CHATTERBOX_MAX_CHUNK_CHARS,
    CHATTERBOX_DEVICE,
    CHATTERBOX_EXAGGERATION,
    CHUNK_QA_ENABLED,
    CHUNK_QA_MAX_ATTEMPTS,
    MAX_CHUNK_CHARS,
    PIPER_VOICE,
    PIPER_VOICES_DIR,
    CHATTERBOX_VOICE_WAV,
    REFERENCE_VOICES_DIR,
    ROOT,
    TTS_PROVIDER,
)
from kellblog_audio.text_clean import speakable


def _resolve_torch_device(preference: str = "auto") -> str:
    """Resolve a torch device string. 'auto' prefers CUDA, then Apple MPS, else CPU."""
    import torch

    pref = (preference or "auto").lower()
    if pref == "cpu":
        return "cpu"
    if pref == "cuda":
        return "cuda" if torch.cuda.is_available() else "cpu"
    if pref == "mps":
        return "mps" if torch.backends.mps.is_available() else "cpu"
    # auto
    if torch.cuda.is_available():
        return "cuda"
    if torch.backends.mps.is_available():
        return "mps"
    return "cpu"


class TTSProvider(ABC):
    name: str

    @abstractmethod
    def synthesize_chunk(self, text: str, out_wav: Path) -> None:
        ...

    def is_available(self) -> bool:
        try:
            self._check_deps()
            return True
        except ImportError:
            return False

    def _check_deps(self) -> None:
        pass


def _resolve_reference_voice(ref: str | None) -> Path | None:
    """Resolve a reference voice source (local path or URL) to a local file path.

    Returns None when no reference is configured (Chatterbox built-in voice).
    URLs are downloaded once into REFERENCE_VOICES_DIR and cached by content hash.
    """
    if not ref:
        return None
    ref = ref.strip()
    if not ref:
        return None
    if ref.startswith(("http://", "https://")):
        import hashlib
        import urllib.request

        REFERENCE_VOICES_DIR.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(ref.encode("utf-8")).hexdigest()[:12]
        fname = ref.rstrip("/").rsplit("/", 1)[-1] or "reference.wav"
        dest = REFERENCE_VOICES_DIR / f"{digest}-{fname}"
        if not dest.exists():
            urllib.request.urlretrieve(ref, dest)
        return dest
    path = Path(ref).expanduser()
    if not path.is_file():
        raise RuntimeError(f"Chatterbox reference voice not found: {path}")
    return path


class ChatterboxProvider(TTSProvider):
    name = "chatterbox"

    def __init__(
        self,
        exaggeration: float = CHATTERBOX_EXAGGERATION,
        device: str = CHATTERBOX_DEVICE,
        cfg_weight: float = CHATTERBOX_CFG_WEIGHT,
        reference_voice_url: str | None = None,
    ) -> None:
        self.exaggeration = exaggeration
        self.cfg_weight = cfg_weight
        self.device_preference = device
        # Reference clip for voice cloning (path or URL); None = built-in voice.
        # Kept as `reference_voice_url` so synthesize.py's provider cache key and
        # manifest metadata pick it up automatically (same attr as StyleTTS2).
        self.reference_voice_url = reference_voice_url
        self._reference_path: Path | None = None
        self._reference_resolved = False
        self._device: str | None = None
        self._model = None

    def _get_reference_path(self) -> Path | None:
        """Lazily resolve the reference clip (avoids network/disk access at construction)."""
        if not self._reference_resolved:
            self._reference_resolved = True
            self._reference_path = _resolve_reference_voice(self.reference_voice_url)
        return self._reference_path

    def _check_deps(self) -> None:
        import chatterbox  # noqa: F401

    def _get_model(self):
        if self._model is None:
            self._device = _resolve_torch_device(self.device_preference)
            if self._device == "mps":
                # Some Chatterbox ops aren't implemented on MPS; fall back to CPU per-op.
                os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
            from chatterbox.tts import ChatterboxTTS

            self._model = ChatterboxTTS.from_pretrained(device=self._device)
        return self._model

    def synthesize_chunk(self, text: str, out_wav: Path) -> None:
        import gc

        import torch
        import torchaudio

        model = self._get_model()
        # Flush stale allocations from the previous chunk BEFORE generating.
        # Flushing before (not after) means the model's JIT/shader cache and
        # warm allocation patterns are preserved for the current chunk, while
        # the previous chunk's now-unused KV-cache pages are returned to Metal
        # before the new KV cache starts growing. This prevents the Metal heap
        # from accumulating across chunks (which causes the catastrophic
        # >10 s/token slowdown that starts at token ~150 when heaps overflow).
        gc.collect()
        if self._device == "mps" and torch.backends.mps.is_available():
            torch.mps.synchronize()  # ensure all pending MPS ops complete before clearing
            torch.mps.empty_cache()
        elif self._device == "cuda":
            torch.cuda.synchronize()
            torch.cuda.empty_cache()

        # inference_mode disables autograd tracking, reducing per-step memory overhead.
        # cfg_weight=0.0 skips the doubled-batch CFG pass in T3, halving memory and compute
        # per autoregressive step — critical for long posts on MPS where heap pressure
        # causes severe slowdowns (~150x) when Metal runs out of contiguous pages.
        ref_path = self._get_reference_path()
        with torch.inference_mode():
            wav = model.generate(
                text,
                exaggeration=self.exaggeration,
                cfg_weight=self.cfg_weight,
                # Voice cloning: passing a reference clip replaces the built-in
                # voice conditionals with ones derived from the reference speaker.
                audio_prompt_path=str(ref_path) if ref_path else None,
            )
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        torchaudio.save(str(out_wav), wav.cpu(), model.sr)
        del wav


class PiperProvider(TTSProvider):
    name = "piper"

    def __init__(self, voice: str = PIPER_VOICE) -> None:
        self.voice = voice
        self._piper_voice = None

    def _check_deps(self) -> None:
        import piper  # noqa: F401

    def _get_voice(self):
        if self._piper_voice is None:
            from piper import PiperVoice
            from piper.download_voices import download_voice

            PIPER_VOICES_DIR.mkdir(parents=True, exist_ok=True)
            onnx_path = PIPER_VOICES_DIR / f"{self.voice}.onnx"
            json_path = PIPER_VOICES_DIR / f"{self.voice}.onnx.json"
            if not onnx_path.exists():
                download_voice(self.voice, PIPER_VOICES_DIR)
            self._piper_voice = PiperVoice.load(onnx_path, json_path)
        return self._piper_voice

    def synthesize_chunk(self, text: str, out_wav: Path) -> None:
        import numpy as np
        import soundfile as sf

        voice = self._get_voice()
        chunks = list(voice.synthesize(text))
        if not chunks:
            raise RuntimeError("Piper produced no audio")
        audio = np.concatenate([c.audio_float_array for c in chunks])
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out_wav), audio, chunks[0].sample_rate)


class StyleTTS2Provider(TTSProvider):
    """StyleTTS2 via isolated subprocess (transformers version conflicts with Chatterbox)."""

    name = "styletts2"

    def __init__(self, reference_voice_url: str | None = None) -> None:
        self.reference_voice_url = reference_voice_url

    def _check_deps(self) -> None:
        if not shutil.which("uv"):
            raise ImportError("uv is required to run StyleTTS2 in an isolated environment")

    def is_available(self) -> bool:
        return shutil.which("uv") is not None

    def synthesize_full_text(self, text: str, out_wav: Path) -> None:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as tmp:
            tmp.write(text)
            text_file = tmp.name
        try:
            cmd = [
                "uv",
                "run",
                "--with",
                "styletts2",
                "python",
                "-m",
                "kellblog_audio.styletts2_worker",
                "--text-file",
                text_file,
                "--out",
                str(out_wav),
            ]
            if self.reference_voice_url:
                cmd.extend(["--ref-url", self.reference_voice_url])
            subprocess.run(cmd, check=True, cwd=str(ROOT), capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            raise RuntimeError(f"StyleTTS2 synthesis failed: {detail}") from exc
        finally:
            os.unlink(text_file)

    def synthesize_chunk(self, text: str, out_wav: Path) -> None:
        self.synthesize_full_text(text, out_wav)


def _make_provider(provider_name: str, **kwargs) -> TTSProvider:
    provider_name = provider_name.lower()
    if provider_name == "chatterbox":
        ex = kwargs.get("exaggeration", CHATTERBOX_EXAGGERATION)
        device = kwargs.get("device", CHATTERBOX_DEVICE)
        cfg_weight = kwargs.get("cfg_weight", CHATTERBOX_CFG_WEIGHT)
        # Explicit None wins (bake-off built-ins), otherwise fall back to env.
        ref = kwargs.get("reference_voice_url", CHATTERBOX_VOICE_WAV or None)
        return ChatterboxProvider(
            exaggeration=float(ex),
            device=device,
            cfg_weight=float(cfg_weight),
            reference_voice_url=ref,
        )
    if provider_name == "piper":
        return PiperProvider(voice=kwargs.get("voice", PIPER_VOICE))
    if provider_name == "styletts2":
        return StyleTTS2Provider(reference_voice_url=kwargs.get("reference_voice_url"))
    raise ValueError(f"Unknown TTS provider: {provider_name}")


def get_provider(name: str | None = None, **kwargs) -> TTSProvider:
    provider_name = (name or TTS_PROVIDER).lower()
    p = _make_provider(provider_name, **kwargs)
    if not p.is_available():
        extra = provider_name if provider_name != "styletts2" else "compare + uv"
        raise ImportError(
            f"TTS provider '{provider_name}' is not installed. "
            f"Run: uv sync --extra {extra}"
        )
    return p


# A fragment shorter than this is read with odd intonation; join it to a neighbour.
MIN_CHUNK_CHARS = 40

# All boundaries fall on whitespace, so no text is ever changed by splitting there.
_SENTENCE_END = re.compile(r"""(?:(?<=[.!?…])|(?<=[.!?…]["'”’)\]]))\s+(?![a-z])|\s*\n\s*""")
_CLAUSE_END = re.compile(r"(?<=[,;:—)\]])\s+|\s+(?=[—–(])|(?<=\s-)\s+")
_WORD_END = re.compile(r"\s+")
_DOTTED = re.compile(r"(?:[A-Za-z]\.){2,}$")
_ABBREVIATIONS = {
    "mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.", "st.", "vs.", "fig.", "gen.", "approx.",
}


def _ends_in_abbreviation(before: str) -> bool:
    words = before.split()
    if not words:
        return False
    last = words[-1].lstrip("(\"'“‘")
    if last.lower() in _ABBREVIATIONS or _DOTTED.match(last):
        return True
    if re.match(r"[A-Z]\.$", last) and last != "I.":
        # "J. Smith" is an initial; "C A C." ends a sentence about a spelled acronym.
        previous = words[-2] if len(words) > 1 else ""
        return not re.match(r"[A-Z]$", previous)
    return False


def _split_at(text: str, pattern: re.Pattern[str]) -> list[tuple[str, str]]:
    """Split into (preceding whitespace, piece) pairs."""
    pieces: list[tuple[str, str]] = []
    start, sep = 0, ""
    for match in pattern.finditer(text):
        before = text[start : match.start()]
        if not before:
            continue
        if pattern is _SENTENCE_END and "\n" not in match.group() and _ends_in_abbreviation(before):
            continue
        pieces.append((sep, before))
        sep, start = match.group(), match.end()
    if start < len(text):
        pieces.append((sep, text[start:]))
    return pieces


def _fit(text: str, max_chars: int, patterns: tuple[re.Pattern[str], ...]) -> list[tuple[str, str]]:
    """Cut text into pieces of at most max_chars at the coarsest boundaries available."""
    if len(text) <= max_chars:
        return [("", text)]
    if not patterns:  # a single token longer than the limit
        return [("", text[i : i + max_chars]) for i in range(0, len(text), max_chars)]
    units: list[tuple[str, str]] = []
    for sep, piece in _split_at(text, patterns[0]):
        sub = _fit(piece, max_chars, patterns[1:])
        units.append((sep, sub[0][1]))
        units.extend(sub[1:])
    return _pack(units, max_chars)


def _pack(units: list[tuple[str, str]], max_chars: int) -> list[tuple[str, str]]:
    packed: list[tuple[str, str]] = []
    for sep, piece in units:
        if packed and len(packed[-1][1]) + len(sep) + len(piece) <= max_chars:
            packed[-1] = (packed[-1][0], packed[-1][1] + sep + piece)
        else:
            packed.append((sep, piece))
    return packed


def split_half(text: str) -> tuple[str, str] | None:
    """Two halves divided at the sentence, clause or word boundary nearest the middle."""
    for pattern in (_SENTENCE_END, _CLAUSE_END, _WORD_END):
        pieces = _split_at(text, pattern)
        cuts: list[tuple[float, str, str]] = []
        for i in range(1, len(pieces)):
            left = "".join(s + p for s, p in pieces[:i]).strip()
            right = "".join(s + p for s, p in pieces[i:]).strip()
            cuts.append((abs(len(left) - len(right)), left, right))
        if cuts:
            off_centre, left, right = min(cuts)
            if off_centre <= len(text) * 0.6 or pattern is _WORD_END:
                return left, right
    return None


def _merge_fragments(chunks: list[tuple[str, str]], max_chars: int) -> list[str]:
    out = list(chunks)
    i = 0
    while i < len(out) and len(out) > 1:
        sep, piece = out[i]
        if len(piece) >= MIN_CHUNK_CHARS:
            i += 1
            continue
        if i > 0 and len(out[i - 1][1]) + len(sep) + len(piece) <= max_chars:
            out[i - 1] = (out[i - 1][0], out[i - 1][1] + sep + piece)
            del out[i]
        elif i + 1 < len(out) and len(piece) + len(out[i + 1][0]) + len(out[i + 1][1]) <= max_chars:
            out[i] = (sep, piece + out[i + 1][0] + out[i + 1][1])
            del out[i + 1]
        else:
            # Neither neighbour has room: share the text with the previous chunk instead.
            if i > 0 and sep:
                halves = split_half(out[i - 1][1] + sep + piece)
                if halves and all(MIN_CHUNK_CHARS <= len(h) <= max_chars for h in halves):
                    out[i - 1] = (out[i - 1][0], halves[0])
                    out[i] = (" ", halves[1])
            i += 1
    return [piece.strip() for _sep, piece in out]


# WordPress embeds left in the post text, e.g. "[slideshare id=1 and doc=x]". Dropped here
# rather than at ingest so posts already in the catalog are covered too.
_EMBED_CODE = re.compile(r"\[/?(?:slideshare|scribd|vimeo|youtube)\b[^\]]*\]", re.I)


def chunk_text(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """Pack whole sentences into chunks; never cut a word to make one fit."""
    text = speakable(_EMBED_CODE.sub("\n\n", text))
    text = re.sub(r"\n[ \t]*\n\s*", "\n\n", text.strip())
    if not text:
        return [""]
    units: list[tuple[str, str]] = []
    for sep, sentence in _split_at(text, _SENTENCE_END):
        sub = _fit(sentence, max_chars, (_CLAUSE_END, _WORD_END))
        units.append((sep, sub[0][1]))
        units.extend((s or "", p) for s, p in sub[1:])
    return _merge_fragments(_pack(units, max_chars), max_chars)


def max_chunk_chars_for_provider(provider: TTSProvider) -> int:
    if provider.name == "chatterbox":
        return CHATTERBOX_MAX_CHUNK_CHARS
    return MAX_CHUNK_CHARS


def chunk_qa_enabled(provider: object) -> bool:
    return bool(CHUNK_QA_ENABLED) and getattr(provider, "name", None) == "chatterbox"


@dataclass
class ChunkResult:
    """How one chunk's accepted audio was arrived at. passed is None if never checked."""

    attempts: int = 1
    passed: bool | None = None
    reasons: tuple[str, ...] = ()
    score: float = 0.0


def _seed_torch(seed: int) -> None:
    try:
        import torch
    except ImportError:
        return
    torch.manual_seed(seed)


def wav_duration(path: Path) -> float | None:
    try:
        import soundfile as sf

        return float(sf.info(str(path)).duration)
    except Exception:  # noqa: BLE001 — unreadable means unknown, not fatal
        return None


def _render_and_score(
    provider: TTSProvider, text: str, out_wav: Path, seed: int
) -> tuple[chunk_qa.ChunkScore, bool]:
    """Render once and judge it; the flag says whether the judgement could be made."""
    from kellblog_audio import qa

    _seed_torch(seed)
    out_wav.unlink(missing_ok=True)
    provider.synthesize_chunk(text, out_wav)
    duration = wav_duration(out_wav)
    if duration is not None and duration >= chunk_qa.TRUNCATION_SEC:
        return chunk_qa.score_chunk(text, None, duration), True
    try:
        transcript = qa.transcribe_audio(
            out_wav, output_dir=out_wav.parent, output_stem=out_wav.stem
        ).read_text(encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 — another attempt may transcribe
        return chunk_qa.ChunkScore(False, [f"transcription failed: {exc}"], -2.0), False
    return chunk_qa.score_chunk(text, transcript, duration), True


def synthesize_chunk_with_qa(
    provider: TTSProvider,
    text: str,
    out_wav: Path,
    *,
    seed_offset: int = 0,
) -> ChunkResult:
    """Render one chunk, re-rolling until it passes strict QA; else keep the best try.

    Voice settings never change between attempts, only the seed. The fourth attempt
    onwards renders the chunk as two halves, which Chatterbox finishes more reliably.
    """
    if not chunk_qa_enabled(provider):
        provider.synthesize_chunk(text, out_wav)
        return ChunkResult()

    base = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:7], 16)
    attempts = max(1, CHUNK_QA_MAX_ATTEMPTS)
    best: chunk_qa.ChunkScore | None = None
    verified = False
    last_error: Exception | None = None
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        for attempt in range(attempts):
            seed = base + seed_offset * 1000 + attempt * 10
            candidate = tmp_path / f"attempt{attempt}.wav"
            halves = split_half(text) if attempt >= 3 else None
            try:
                if halves:
                    scores, parts = [], []
                    for i, half in enumerate(halves):
                        part = tmp_path / f"attempt{attempt}-{i}.wav"
                        score, ok = _render_and_score(provider, half, part, seed + i)
                        verified = verified or ok
                        scores.append(score)
                        parts.append(part)
                    concat_wavs(parts, candidate)
                    score = chunk_qa.ChunkScore(
                        all(s.passed for s in scores),
                        [r for s in scores for r in s.reasons],
                        sum(s.score * len(h) for s, h in zip(scores, halves))
                        / sum(len(h) for h in halves),
                    )
                else:
                    score, ok = _render_and_score(provider, text, candidate, seed)
                    verified = verified or ok
            except Exception as exc:  # noqa: BLE001 — keep what other attempts produced
                last_error = exc
                continue
            if best is None or score.passed or score.score > best.score:
                best = score
                shutil.copy(candidate, out_wav)
            if score.passed:
                return ChunkResult(attempt + 1, True, (), score.score)

    if best is None:
        raise last_error or RuntimeError("chunk synthesis produced no audio")
    if not verified:
        raise RuntimeError(f"Could not transcribe any attempt: {best.reasons}")
    return ChunkResult(attempts, False, tuple(best.reasons), best.score)


def synthesize_text_to_wav(
    provider: TTSProvider,
    text: str,
    out_wav: Path,
) -> None:
    synthesize_full = getattr(provider, "synthesize_full_text", None)
    if provider.name == "styletts2" and synthesize_full is not None:
        synthesize_full(text, out_wav)
        return
    if chunk_qa_enabled(provider):
        from kellblog_audio.qa import ensure_local_whisper_ready

        ensure_local_whisper_ready()
    chunks = chunk_text(text, max_chars=max_chunk_chars_for_provider(provider))
    if len(chunks) == 1:
        synthesize_chunk_with_qa(provider, chunks[0], out_wav)
        return
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        part_files: list[Path] = []
        for i, chunk in enumerate(chunks):
            part = tmp_path / f"part_{i:04d}.wav"
            synthesize_chunk_with_qa(provider, chunk, part)
            part_files.append(part)
        concat_wavs(part_files, out_wav)


def concat_wavs(wav_files: list[Path], out_wav: Path) -> None:
    if len(wav_files) == 1:
        shutil.copy(wav_files[0], out_wav)
        return
    list_file = out_wav.parent / "concat_list.txt"
    with list_file.open("w") as f:
        for p in wav_files:
            f.write(f"file '{p.resolve()}'\n")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            str(out_wav),
        ],
        check=True,
        capture_output=True,
    )
    list_file.unlink(missing_ok=True)


def _measure_lufs(path: Path) -> float | None:
    """Integrated loudness, or None for silence or audio too short to measure."""
    log = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
         "-af", "ebur128", "-f", "null", "-"],
        check=True,
        capture_output=True,
        text=True,
    ).stderr
    match = re.search(r"Integrated loudness:\s+I:\s+(-?[\d.]+) LUFS", log)
    value = float(match.group(1)) if match else -70.0
    return value if value > -69 else None


def wav_to_mp3(
    wav_path: Path,
    mp3_path: Path,
    *,
    title: str,
    artist: str = "Dave Kellogg",
    album: str = "Kellblog Audio",
    track: int | None = None,
    tempo: float | None = None,
) -> int:
    """Convert WAV to 128k mono MP3 with ID3; return the MP3's duration in seconds.

    This is the only place the playback speed-up is applied, so pass natural-speed audio.
    """
    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    meta: list[str] = []
    if title:
        meta.extend(["-metadata", f"title={title}"])
    if artist:
        meta.extend(["-metadata", f"artist={artist}"])
    if album:
        meta.extend(["-metadata", f"album={album}"])
    if track is not None:
        meta.extend(["-metadata", f"track={track}"])

    tempo = AUDIO_TEMPO if tempo is None else tempo
    filters = [f"atempo={tempo:g}"] if abs(tempo - 1.0) > 1e-6 else []
    loudness = _measure_lufs(wav_path)
    if loudness is not None:
        # One steady gain, with only the peaks limited (0.84 is -1.5 dBFS).
        filters += [f"volume={AUDIO_LUFS - loudness:.2f}dB", "alimiter=limit=0.84:level=false"]
    audio_filter = ["-filter:a", ",".join(filters)] if filters else []

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(wav_path),
            *audio_filter,
            "-ac",
            "1",
            "-ar",
            "44100",
            "-b:a",
            "128k",
            *meta,
            str(mp3_path),
        ],
        check=True,
        capture_output=True,
    )
    return probe_duration(mp3_path)


def probe_duration(path: Path) -> int:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(float(result.stdout.strip()))


def merge_audio_parts(parts: list[Path], out_mp3: Path, **id3) -> int:
    """Concatenate WAV/MP3 parts and encode to final MP3."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        wav_parts: list[Path] = []
        for i, p in enumerate(parts):
            if p.suffix.lower() == ".mp3":
                wav = tmp_path / f"p{i}.wav"
                subprocess.run(
                    ["ffmpeg", "-y", "-i", str(p), str(wav)],
                    check=True,
                    capture_output=True,
                )
                wav_parts.append(wav)
            else:
                wav_parts.append(p)
        combined = tmp_path / "combined.wav"
        concat_wavs(wav_parts, combined)
        return wav_to_mp3(combined, out_mp3, **id3)


def list_available_providers() -> Iterator[str]:
    for name in ("chatterbox", "piper", "styletts2"):
        try:
            p = _make_provider(name)
            if p.is_available():
                yield name
        except Exception:
            continue
