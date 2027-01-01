"""Audio QA using local Whisper transcripts."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from kellblog_audio import chunk_qa
from kellblog_audio.catalog import Catalog, PostRow
from kellblog_audio.config import (
    AUDIO_TEMPO,
    MAX_AUDIO_BODY_WPM,
    QA_TRANSCRIPTS_DIR,
    SHORT_SOURCE_WORDS,
    VOICE_PROFILE,
    WHISPER_CLI,
    WHISPER_MODEL,
    WHISPER_MODEL_NAME,
    WHISPER_THREADS,
    get_settings,
)
from kellblog_audio.intro_outro import SPOKEN_OUTRO, spoken_intro


MIN_SOURCE_COVERAGE = 0.85
MIN_TAIL_SIMILARITY = 0.70
MAX_REPEATED_THREE_GRAM = 12
# Audio either side of a chunk when re-listening to it, so boundary words are not clipped.
CONFIRM_PADDING_SEC = 0.3

KNOWN_ACRONYMS = {
    "abm",
    "ai",
    "api",
    "arr",
    "asp",
    "atr",
    "bi",
    "cac",
    "ceo",
    "cfo",
    "cmo",
    "cpp",
    "crm",
    "cro",
    "dbms",
    "ecm",
    "eii",
    "emc",
    "epm",
    "erp",
    "faq",
    "gaap",
    "gsi",
    "gtm",
    "hp",
    "ibm",
    "icp",
    "ipo",
    "it",
    "kpi",
    "ltv",
    "mba",
    "ml",
    "mql",
    "mrr",
    "nps",
    "nrr",
    "odbms",
    "okr",
    "olap",
    "pe",
    "plg",
    "plm",
    "pmm",
    "rdbms",
    "rfid",
    "roi",
    "rto",
    "sap",
    "sdr",
    "sql",
    "tcv",
    "tla",
    "us",
    "usa",
    "vc",
    "vp",
    "xml",
}

CANONICAL_WORDS = {
    "apis": "api",
    "ceos": "ceo",
    "cmos": "cmo",
    "dbmss": "dbms",
    "kpis": "kpi",
    "mqls": "mql",
    "okrs": "okr",
    "rdmbs": "rdbms",
    "rdbmss": "rdbms",
    "sdrs": "sdr",
    "sequel": "sql",
    "tlAs".lower(): "tla",
    "vcs": "vc",
    "vps": "vp",
    "xquery": "xquery",
}


@dataclass
class TranscriptQAResult:
    passed: bool
    reason: str
    source_coverage: float
    tail_similarity: float
    max_repeated_three_gram: int
    body_wpm: float | None
    source_words: int
    transcript_words: int
    auto_rerun: bool = True


def chunk_has_loop(
    transcript_text: str,
    *,
    max_repeated: int = MAX_REPEATED_THREE_GRAM,
) -> bool:
    words = normalize_words(transcript_text)
    return _max_repeated_ngram(words, n=3) > max_repeated


def normalize_words(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+(?:'[a-z0-9]+)?", text.lower())
    words = _collapse_spelled_acronyms(words)
    normalized: list[str] = []
    for word in words:
        if word in {"sas", "sass"}:
            normalized.append("saas")
        elif word == "x" and normalized and normalized[-1] == "query":
            normalized[-1] = "xquery"
        else:
            normalized.append(CANONICAL_WORDS.get(word, word))
    return normalized


def _collapse_spelled_acronyms(words: list[str]) -> list[str]:
    collapsed: list[str] = []
    i = 0
    while i < len(words):
        matched = False
        for size in range(6, 1, -1):
            group = words[i : i + size]
            if len(group) != size or not all(_is_spelled_letter(w) for w in group):
                continue
            joined = "".join(_letter_value(w) for w in group)
            if joined in KNOWN_ACRONYMS:
                collapsed.append(joined)
                i += size
                matched = True
                break
            if joined.endswith("s") and joined[:-1] in KNOWN_ACRONYMS:
                collapsed.append(joined[:-1])
                i += size
                matched = True
                break
        if matched:
            continue
        word = words[i]
        if word == "x" and i + 1 < len(words) and words[i + 1] == "query":
            collapsed.append("xquery")
            i += 2
            continue
        collapsed.append(_letter_value(word) if _is_spelled_letter(word) else word)
        i += 1
    return collapsed


def _is_spelled_letter(word: str) -> bool:
    return len(word) == 1 or (len(word) == 3 and word.endswith("'s"))


def _letter_value(word: str) -> str:
    return word[0]


def analyze_transcript(
    source_text: str,
    transcript_text: str,
    *,
    duration_sec: int | None = None,
    intro_text: str | None = None,
    outro_text: str | None = SPOKEN_OUTRO,
) -> TranscriptQAResult:
    source_words = normalize_words(source_text)
    transcript_words = _strip_known_intro_outro(
        normalize_words(transcript_text),
        intro_words=normalize_words(intro_text or ""),
        outro_words=normalize_words(outro_text or ""),
    )
    source_coverage = _source_coverage(source_words, transcript_words)
    tail_similarity = _tail_similarity(source_words, transcript_words)
    max_repeated = _max_repeated_ngram(transcript_words, n=3)
    body_wpm = None
    if duration_sec and duration_sec > 0:
        body_wpm = len(source_words) * 60.0 / duration_sec

    failures: list[str] = []
    if body_wpm is not None and body_wpm > MAX_AUDIO_BODY_WPM:
        failures.append(f"body wpm {body_wpm:.1f} > {MAX_AUDIO_BODY_WPM:g}")
    if source_coverage < MIN_SOURCE_COVERAGE:
        failures.append(f"coverage {source_coverage:.1%} < {MIN_SOURCE_COVERAGE:.0%}")
    if tail_similarity < MIN_TAIL_SIMILARITY:
        failures.append(
            f"tail similarity {tail_similarity:.1%} < {MIN_TAIL_SIMILARITY:.0%}"
        )
    if max_repeated > MAX_REPEATED_THREE_GRAM:
        failures.append(
            f"repetition {max_repeated} > {MAX_REPEATED_THREE_GRAM} repeated 3-grams"
        )

    soft_only = bool(failures) and all(
        f.startswith("coverage ") or f.startswith("tail similarity ") for f in failures
    )
    auto_rerun = bool(failures) and not (
        soft_only and len(source_words) < SHORT_SOURCE_WORDS
    )

    return TranscriptQAResult(
        passed=not failures,
        reason="ok" if not failures else "; ".join(failures),
        source_coverage=source_coverage,
        tail_similarity=tail_similarity,
        max_repeated_three_gram=max_repeated,
        body_wpm=body_wpm,
        source_words=len(source_words),
        transcript_words=len(transcript_words),
        auto_rerun=auto_rerun,
    )


def _whisper_cli() -> tuple[str, Path] | None:
    whisper = shutil.which(WHISPER_CLI)
    model = Path(WHISPER_MODEL).expanduser()
    return (whisper, model) if whisper and model.exists() else None


def whisper_backend() -> str | None:
    """Cheap availability check: "whisper-cli", "pywhispercpp", or None."""
    if _whisper_cli():
        return "whisper-cli"
    if importlib.util.find_spec("pywhispercpp") is not None:
        return "pywhispercpp"
    return None


def ensure_local_whisper_ready() -> tuple[str, Path]:
    """Return (engine, model) or raise, so a run fails before doing any work."""
    cli = _whisper_cli()
    if cli:
        return cli
    if whisper_backend() == "pywhispercpp":
        return "pywhispercpp", Path(WHISPER_MODEL_NAME)
    hint = "install the qa extra (uv sync --extra qa)"
    if not shutil.which(WHISPER_CLI):
        raise RuntimeError(f"Local Whisper CLI not found: {WHISPER_CLI}; or {hint}")
    raise RuntimeError(
        f"Local Whisper model not found: {Path(WHISPER_MODEL).expanduser()}; or {hint}"
    )


@lru_cache(maxsize=1)
def _pywhisper_model():
    from pywhispercpp.model import Model

    local = Path(WHISPER_MODEL).expanduser()
    # A model name (rather than a path) is downloaded on first use.
    return Model(
        str(local) if local.exists() else WHISPER_MODEL_NAME,
        n_threads=WHISPER_THREADS,
        redirect_whispercpp_logs_to=None,
        print_progress=False,
        print_realtime=False,
    )


def _to_16k_mono(source: Path, dest: Path, *, start: float | None = None,
                 length: float | None = None) -> None:
    window: list[str] = []
    if start is not None:
        window += ["-ss", f"{start:.3f}"]
    if length is not None:
        window += ["-t", f"{length:.3f}"]
    subprocess.run(
        ["ffmpeg", "-y", *window, "-i", str(source), "-ac", "1", "-ar", "16000",
         "-c:a", "pcm_s16le", str(dest)],
        check=True,
        capture_output=True,
    )


def transcribe_audio(
    audio_path: Path,
    *,
    output_dir: Path = QA_TRANSCRIPTS_DIR,
    output_stem: str | None = None,
) -> Path:
    """Transcribe to <output_dir>/<stem>.txt and return that path."""
    engine, model = ensure_local_whisper_ready()
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = output_stem or audio_path.stem
    out_path = output_dir / f"{stem}.txt"
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "audio-16k.wav"
        _to_16k_mono(audio_path, wav)
        if engine == "pywhispercpp":
            import soundfile as sf

            samples, _rate = sf.read(str(wav), dtype="float32")
            segments = _pywhisper_model().transcribe(
                samples, language="en", no_context=True
            )
            out_path.write_text(
                "\n".join(seg.text.strip() for seg in segments) + "\n", encoding="utf-8"
            )
        else:
            subprocess.run(
                [engine, "-m", str(model), "-f", str(wav), "-l", "en",
                 "-t", str(WHISPER_THREADS), "-otxt", "-oj",
                 "-of", str(output_dir / stem), "-np"],
                check=True,
                capture_output=True,
            )
    return out_path


@dataclass
class EpisodeCheck:
    transcript: str
    comparison: chunk_qa.Comparison
    # Segment index -> what is wrong with it.
    bad_segments: dict[int, list[str]]

    @property
    def passed(self) -> bool:
        return not self.bad_segments

    @property
    def lost_words(self) -> int:
        """Rough size of the confirmed damage, for choosing between renders."""
        if not self.bad_segments:
            return 0
        return self.comparison.missing_words + self.comparison.inserted_words or 1


def _issue_segments(issue: chunk_qa.Issue, owner: list[int]) -> list[int]:
    if not owner:
        return [0]
    last = len(owner) - 1
    if issue.end > issue.start:
        return sorted(set(owner[issue.start : issue.end])) or [owner[last]]
    # An insertion belongs to the chunk it follows: that is where loops happen.
    return [owner[max(0, min(issue.start - 1, last))]]


def check_episode_audio(
    audio_path: Path,
    segments: list[str],
    *,
    output_dir: Path,
    output_stem: str,
    windows: list[tuple[float, float]] | None = None,
) -> EpisodeCheck:
    """Transcribe a finished episode and map lost or repeated passages to its chunks.

    Whisper sometimes skips or loops on long files. With `windows` (start, length of each
    segment in the finished audio) a flagged segment is listened to again on its own and
    only counted if it still fails.
    """
    transcript = transcribe_audio(
        audio_path, output_dir=output_dir, output_stem=output_stem
    ).read_text(encoding="utf-8")
    tokens: list[str] = []
    owner: list[int] = []
    for index, segment in enumerate(segments):
        words = chunk_qa.normalize(segment)
        tokens += words
        owner += [index] * len(words)
    comparison = chunk_qa.compare_tokens(tokens, chunk_qa.normalize(transcript))
    bad: dict[int, list[str]] = {}
    for issue in comparison.issues:
        for index in _issue_segments(issue, owner):
            bad.setdefault(index, []).append(issue.describe())
    if windows is not None and bad:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for index in list(bad):
                start, length = windows[index]
                clip = tmp_dir / f"segment-{index}.wav"
                _to_16k_mono(
                    audio_path,
                    clip,
                    start=max(0.0, start - CONFIRM_PADDING_SEC),
                    length=length + 2 * CONFIRM_PADDING_SEC,
                )
                heard = transcribe_audio(
                    clip, output_dir=tmp_dir, output_stem=f"segment-{index}"
                ).read_text(encoding="utf-8")
                if chunk_qa.compare(segments[index], heard).passed:
                    del bad[index]
    return EpisodeCheck(transcript, comparison, bad)


def episode_segments(post: PostRow) -> list[str]:
    """The text chunks an episode is rendered from, in order."""
    from kellblog_audio.config import CHATTERBOX_MAX_CHUNK_CHARS
    from kellblog_audio.tts import chunk_text

    intro = spoken_intro(post.title or post.slug, post.published_at or "1970-01-01T00:00:00Z")
    parts = [intro, post.text or "", SPOKEN_OUTRO]
    return [
        chunk
        for part in parts
        if part.strip()
        for chunk in chunk_text(part, max_chars=CHATTERBOX_MAX_CHUNK_CHARS)
    ]


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_episode_report(
    report_path: Path,
    result: TranscriptQAResult,
    *,
    audio_path: Path,
    voice_profile: str | None,
    **extra: object,
) -> dict[str, object]:
    report: dict[str, object] = {
        **asdict(result),
        "voice_profile": voice_profile,
        "audio_bytes": audio_path.stat().st_size,
        "audio_sha256": file_sha256(audio_path),
        **extra,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def strict_result(
    source_text: str,
    check: EpisodeCheck,
    *,
    duration_sec: int | None,
    intro_text: str,
    failures: list[str],
) -> TranscriptQAResult:
    """The legacy report fields, with pass/fail decided by the strict check."""
    result = analyze_transcript(
        source_text,
        check.transcript,
        duration_sec=duration_sec,
        intro_text=intro_text,
        outro_text=SPOKEN_OUTRO or None,
    )
    reasons = list(failures)
    if result.body_wpm is not None and result.body_wpm > MAX_AUDIO_BODY_WPM:
        reasons.append(f"body wpm {result.body_wpm:.1f} > {MAX_AUDIO_BODY_WPM:g}")
    result.passed = not reasons
    result.reason = "ok" if not reasons else "; ".join(reasons)[:2000]
    result.auto_rerun = bool(reasons)
    return result


def qa_post_audio(
    catalog: Catalog,
    slug: str,
    *,
    output_dir: Path = QA_TRANSCRIPTS_DIR,
    recheck: bool = False,
) -> TranscriptQAResult:
    post = catalog.get(slug)
    if not post or not post.text:
        raise ValueError(f"Post {slug} not ingested or has no text")
    if not post.audio_path:
        raise ValueError(f"Post {slug} has no audio path")
    audio_path = get_settings().root / post.audio_path
    report_path = output_dir / f"{slug}.qa.json"

    # Synthesis already judged this exact file; keep its chunk history and verdict.
    previous = read_qa_report(slug, output_dir=output_dir, post=post)
    if (
        not recheck
        and previous
        and "chunks_total" in previous
        and audio_path.is_file()
        and previous.get("audio_sha256") == file_sha256(audio_path)
    ):
        fields = {k: previous[k] for k in TranscriptQAResult.__dataclass_fields__ if k in previous}
        result = TranscriptQAResult(**fields)
        if previous.get("waived"):
            result.passed = True
            result.auto_rerun = False
            result.reason = f"waived: {previous.get('waived_reason')}"
        return result

    intro = spoken_intro(post.title or slug, post.published_at or "1970-01-01T00:00:00Z")
    if post.voice_profile == VOICE_PROFILE:
        segments = episode_segments(post)
        check = check_episode_audio(
            audio_path, segments, output_dir=output_dir, output_stem=slug
        )
        result = strict_result(
            post.text,
            check,
            duration_sec=post.duration_sec,
            intro_text=intro,
            failures=[r for i in sorted(check.bad_segments) for r in check.bad_segments[i]],
        )
    else:
        # Older renders have a different intro and outro; judge them as before.
        transcript = transcribe_audio(
            audio_path, output_dir=output_dir, output_stem=slug
        ).read_text(encoding="utf-8")
        result = analyze_transcript(
            post.text,
            transcript,
            duration_sec=post.duration_sec,
            intro_text=intro,
            outro_text=SPOKEN_OUTRO or None,
        )
    if audio_path.is_file():
        write_episode_report(
            report_path, result, audio_path=audio_path, voice_profile=post.voice_profile
        )
    else:
        report_path.write_text(json.dumps(asdict(result), indent=2), encoding="utf-8")
    return result


def report_matches_post(report: dict[str, object], post: PostRow) -> bool:
    """False when the report describes other audio than the catalog row does."""
    if "voice_profile" not in report and "audio_bytes" not in report:
        return post.voice_profile is None
    if report.get("voice_profile") != post.voice_profile:
        return False
    recorded = report.get("audio_bytes")
    return recorded is None or post.audio_bytes is None or recorded == post.audio_bytes


def read_qa_report(
    slug: str,
    *,
    output_dir: Path = QA_TRANSCRIPTS_DIR,
    post: PostRow | None = None,
) -> dict[str, object] | None:
    """Load a report; with `post`, one written for different audio counts as absent."""
    path = output_dir / f"{slug}.qa.json"
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if post is not None and not report_matches_post(payload, post):
        return None
    return payload


def report_accepted(report: dict[str, object]) -> bool:
    """A report counts as publishable if it passed or was explicitly waived."""
    return report.get("passed") is True or report.get("waived") is True


def qa_report_passed(
    slug: str,
    *,
    output_dir: Path = QA_TRANSCRIPTS_DIR,
    post: PostRow | None = None,
) -> bool:
    report = read_qa_report(slug, output_dir=output_dir, post=post)
    return bool(report and report_accepted(report))


def waive_qa_report(
    slug: str,
    reason: str,
    *,
    output_dir: Path = QA_TRANSCRIPTS_DIR,
) -> bool:
    """Mark a failing QA report as accepted; the failure details stay in the report."""
    report = read_qa_report(slug, output_dir=output_dir)
    if report is None:
        return False
    report["waived"] = True
    report["waived_reason"] = reason
    (output_dir / f"{slug}.qa.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return True


def queue_audio_rerun(catalog: Catalog, slug: str, reason: str) -> None:
    catalog.update_post(
        slug,
        audio_path=None,
        audio_bytes=None,
        audio_etag=None,
        audio_status="stale",
        audio_error=f"Audio QA failed; queued for rerun: {reason}"[:500],
        duration_sec=None,
        feed_published_at=None,
        backfill_run_id=None,
    )


def _source_coverage(source_words: list[str], transcript_words: list[str]) -> float:
    if not source_words:
        return 1.0
    matcher = SequenceMatcher(None, source_words, transcript_words, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched / len(source_words)


def _tail_similarity(source_words: list[str], transcript_words: list[str]) -> float:
    if not source_words:
        return 1.0
    tail = source_words[-min(80, len(source_words)) :]
    if not transcript_words:
        return 0.0
    if len(transcript_words) <= len(tail):
        return SequenceMatcher(None, tail, transcript_words, autojunk=False).ratio()
    best = 0.0
    for start in range(0, len(transcript_words) - len(tail) + 1):
        window = transcript_words[start : start + len(tail)]
        score = SequenceMatcher(None, tail, window, autojunk=False).ratio()
        best = max(best, score)
    return best


def _strip_known_intro_outro(
    words: list[str],
    *,
    intro_words: list[str],
    outro_words: list[str],
) -> list[str]:
    words = _strip_boundary_segment(words, intro_words, from_start=True)
    return _strip_boundary_segment(words, outro_words, from_start=False)


def _strip_boundary_segment(
    words: list[str],
    segment: list[str],
    *,
    from_start: bool,
) -> list[str]:
    if not words or not segment:
        return words

    # Whisper may hear titles/acronyms differently, so trim a fuzzy boundary match.
    max_extra = 12
    min_len = max(1, len(segment) - max_extra)
    max_len = min(len(words), len(segment) + max_extra)
    best_len = 0
    best_score = 0.0
    for size in range(min_len, max_len + 1):
        candidate = words[:size] if from_start else words[-size:]
        score = SequenceMatcher(None, segment, candidate, autojunk=False).ratio()
        if score > best_score:
            best_score = score
            best_len = size

    if best_score < 0.60 or best_len == 0:
        return words
    return words[best_len:] if from_start else words[:-best_len]


def _max_repeated_ngram(words: list[str], *, n: int) -> int:
    if len(words) < n:
        return 0
    counts = Counter(tuple(words[i : i + n]) for i in range(len(words) - n + 1))
    return max(counts.values(), default=0)
