"""Strict comparison of source text with a Whisper transcript of the rendered audio.

Both sides are normalised to the same token form (acronym respellings, spelled letters,
numbers, symbols) and aligned. Lost and invented/repeated passages fail; substitutions are
treated leniently, because most of them are Whisper mishearing names.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from kellblog_audio.glossary import apply_glossary
from kellblog_audio.text_clean import speakable

# Chatterbox stops at 1,000 speech tokens (40s); a chunk this long was cut off.
TRUNCATION_SEC = 39.5
MISSING_RUN_LIMIT = 4
INSERTED_RUN_LIMIT = 4
# The voice sometimes babbles once its text runs out; nothing belongs there, so be stricter.
TRAILING_RUN_LIMIT = 2

_UNITS = {
    w: i
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_TENS = {
    w: (i + 2) * 10
    for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())
}
_ORDINALS = {
    "1st": "first",
    "2nd": "second",
    "3rd": "third",
    "4th": "fourth",
    "5th": "fifth",
    "6th": "sixth",
    "7th": "seventh",
    "8th": "eighth",
    "9th": "ninth",
    "10th": "tenth",
}
_ALIASES = {
    "cack": "cac",
    "kak": "cac",
    "sas": "saas",
    "sass": "saas",
    "dollar": "dollars",
    "ok": "okay",
    "versus": "vs",
}
_MAGNITUDES = {
    "k": "thousand",
    "m": "million",
    "mm": "million",
    "b": "billion",
    "bn": "billion",
    "t": "trillion",
}


def normalize(text: str) -> list[str]:
    """Reduce text to comparable tokens; applied identically to source and transcript."""
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    # The catalog text already carries the pronunciation respellings ("CAC" -> "cack",
    # "ARR" -> "A R R"); give the transcript the same ones.
    text = speakable(apply_glossary(text)).lower()
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    text = re.sub(
        r"\$\s?(\d+(?:\.\d+)?)(?:\s*(thousand|million|billion|trillion|mm|bn|k|m|b|t)\b)?",
        lambda m: " {} {} dollars ".format(
            m.group(1), _MAGNITUDES.get(m.group(2) or "", m.group(2) or "")
        ),
        text,
    )
    text = text.replace("%", " percent ").replace("per cent", "percent")
    text = text.replace("&", " and ")
    text = re.sub(r"\bslash\b|/", " ", text)
    text = re.sub(r"\b(10th|[1-9](?:st|nd|rd|th))\b", lambda m: _ORDINALS.get(m.group(1), m.group(1)), text)
    text = re.sub(r"\b([a-z])'s\b", r"\1 s", text)  # "A E's" -> a e s
    text = text.replace("'", "")
    tokens = re.findall(r"\d+(?:\.\d+)?|[^\W\d_]+", text)
    tokens = _fold_numbers(tokens)
    tokens = _join_spelled_letters(tokens)
    return [_ALIASES.get(t, t) for t in tokens]


def _number_value(token: str) -> float | None:
    if token in _UNITS:
        return _UNITS[token]
    if token in _TENS:
        return _TENS[token]
    if token[0].isdigit():
        return float(token)
    return None


def _small_number(tokens: list[str], i: int) -> tuple[float | None, int]:
    """Read one number below 100 (word or digits) starting at i."""
    if i >= len(tokens):
        return None, i
    value = _number_value(tokens[i])
    if value is None:
        return None, i
    if tokens[i] in _TENS and i + 1 < len(tokens) and 0 < _UNITS.get(tokens[i + 1], 0) < 10:
        return value + _UNITS[tokens[i + 1]], i + 2
    return value, i + 1


def _read_hundreds(tokens: list[str], i: int) -> tuple[float | None, int]:
    value, i = _small_number(tokens, i)
    if value is None or i >= len(tokens) or tokens[i] != "hundred":
        return value, i
    value, i = value * 100, i + 1
    j = i + 1 if i < len(tokens) and tokens[i] == "and" else i
    rest, end = _small_number(tokens, j)
    if rest is not None and rest < 100:
        return value + rest, end
    return value, i


def _fold_numbers(tokens: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(tokens):
        value, end = _read_hundreds(tokens, i)
        if value is None:
            out.append(tokens[i])
            i += 1
            continue
        if end < len(tokens) and tokens[end] == "thousand":
            value, end = value * 1000, end + 1
            rest, after = _read_hundreds(tokens, end)
            if rest is not None and rest < 1000:
                value, end = value + rest, after
        out.append(str(int(value)) if value == int(value) else f"{value:g}")
        i = end
    return out


def _join_spelled_letters(tokens: list[str]) -> list[str]:
    out: list[str] = []
    run: list[str] = []
    for token in [*tokens, ""]:
        if len(token) == 1 and token.isalpha():
            run.append(token)
            continue
        if run:
            out.append("".join(run))
            run = []
        if token:
            out.append(token)
    return out


@dataclass
class Issue:
    """A lost ("missing") or invented/repeated ("inserted") passage."""

    kind: str
    start: int  # source token range the passage sits at (empty for a pure insertion)
    end: int
    words: int
    source: str
    heard: str

    def describe(self) -> str:
        if self.kind == "missing":
            return f"missing {self.words} words: \"{self.source}\""
        if self.kind == "tail":
            return f"final words missing: \"{self.source}\""
        return f"inserted/repeated {self.words} words: \"{self.heard}\""


@dataclass
class Comparison:
    source_tokens: int
    heard_tokens: int
    issues: list[Issue] = field(default_factory=list)
    missing_words: int = 0
    inserted_words: int = 0
    substituted_words: int = 0

    @property
    def passed(self) -> bool:
        return not self.issues

    @property
    def reasons(self) -> list[str]:
        return [i.describe() for i in self.issues]

    @property
    def score(self) -> float:
        lost = self.missing_words + self.inserted_words + 0.25 * self.substituted_words
        score = 1.0 - lost / max(1, self.source_tokens)
        if any(i.kind == "tail" for i in self.issues):
            score -= 0.25
        return score


def _regions(source: list[str], heard: list[str]) -> list[tuple[int, int, int, int]]:
    """Differing regions as (i1, i2, j1, j2), bridging lone coincidental matches."""
    matcher = SequenceMatcher(None, source, heard, autojunk=False)
    regions: list[tuple[int, int, int, int]] = []
    bridge = False
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            bridge = i2 - i1 <= 1 and i2 < len(source)
            continue
        if bridge and regions:
            prev = regions.pop()
            i1, j1 = prev[0], prev[2]
        regions.append((i1, i2, j1, j2))
        bridge = False
    return regions


def compare_tokens(source: list[str], heard: list[str]) -> Comparison:
    result = Comparison(source_tokens=len(source), heard_tokens=len(heard))
    if source and not heard:
        result.missing_words = len(source)
        result.issues.append(Issue("tail", 0, len(source), len(source), " ".join(source), ""))
        return result
    for i1, i2, j1, j2 in _regions(source, heard):
        a, b = source[i1:i2], heard[j1:j2]
        ja, jb = "".join(a), "".join(b)
        ratio = SequenceMatcher(None, ja, jb, autojunk=False).ratio() if ja and jb else 0.0
        missing = inserted = substituted = 0
        # Extra length in characters too, so "c a c" vs "cac" is not a lost word.
        if len(a) > len(b) and len(ja) - len(jb) >= 8:
            missing = len(a) - len(b)
        if len(b) > len(a) and len(jb) - len(ja) >= 8:
            inserted = len(b) - len(a)
        if ratio < 0.5:
            substituted = min(len(a), len(b))
            # A passage replaced by unrelated words is lost, not merely misheard.
            if len(a) >= MISSING_RUN_LIMIT and (len(a) - len(b) >= 2 or ratio < 0.35):
                missing = len(a)
            elif len(a) > len(b) and not b:
                missing = len(a)
            if len(b) >= INSERTED_RUN_LIMIT and (len(b) - len(a) >= 2 or ratio < 0.35):
                inserted = len(b)
            elif not a:
                inserted = len(b)
        substituted = max(0, substituted - max(missing, inserted))
        result.missing_words += missing
        result.inserted_words += inserted
        result.substituted_words += substituted
        issue = lambda kind, words: Issue(kind, i1, i2, words, " ".join(a), " ".join(b))  # noqa: E731
        at_end = i2 == len(source) and i2 > i1
        if missing >= MISSING_RUN_LIMIT:
            result.issues.append(issue("missing", missing))
        if at_end and (not b or (ratio < 0.5 and (len(b) < len(a) or len(a) >= 3))):
            result.issues.append(issue("tail", len(a)))
        trailing = not a and i1 == len(source) and len(b) >= TRAILING_RUN_LIMIT
        if inserted >= INSERTED_RUN_LIMIT or trailing:
            result.issues.append(issue("inserted", max(inserted, len(b) if trailing else 0)))
    return result


def compare(source_text: str, heard_text: str) -> Comparison:
    return compare_tokens(normalize(source_text), normalize(heard_text))


@dataclass
class ChunkScore:
    passed: bool
    reasons: list[str]
    score: float


def score_chunk(
    source_text: str, transcript: str | None, duration_sec: float | None = None
) -> ChunkScore:
    """Judge one rendered chunk. A chunk at the length cap needs no transcript."""
    if duration_sec is not None and duration_sec >= TRUNCATION_SEC:
        return ChunkScore(False, [f"hit the 40s cap ({duration_sec:.1f}s)"], -1.0)
    result = compare(source_text, transcript or "")
    return ChunkScore(result.passed, result.reasons, result.score)
