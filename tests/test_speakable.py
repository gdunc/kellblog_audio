import subprocess

import pytest

from kellblog_audio import chunk_qa
from kellblog_audio.text_clean import speakable
from kellblog_audio.tts import chunk_text, wav_to_mp3


@pytest.mark.parametrize(
    ("written", "spoken"),
    [
        ("operating income of -5.4 million dollars", "operating income of minus 5.4 million dollars"),
        ("growth + -26 percent\n-37 percent", "growth plus minus 26 percent\nminus 37 percent"),
        ("the original {-10 percent, 0}", "the original {minus 10 percent, 0}"),
        ("it costs 12 dollars,500 to acquire", "it costs 12,500 dollars to acquire"),
        ("a pipeline of 9 dollars,750 thousand. Once", "a pipeline of 9,750 thousand dollars. Once"),
        (
            "C P P = 12 * (1 slash 0.8) * C A C ratio",
            "C P P equals 12 times (1 slash 0.8) times C A C ratio",
        ),
        ("(0.25*0.09) = 10", "(0.25 times 0.09) equals 10"),
        ("win rate = wins slash (wins + losses)", "win rate equals wins divided by (wins plus losses)"),
        ("Renewal rate = 1 - churn rate", "Renewal rate equals 1 minus churn rate"),
        ("new A R R - churn A R R = ending", "new A R R minus churn A R R equals ending"),
        ("372,300 to 120,000 = 252,300", "372,300 minus 120,000 equals 252,300"),
        ("124,100 = 120,000 + 40,800 to 36,700.", "124,100 equals 120,000 plus 40,800 minus 36,700."),
        ("from 25 to 30 percent = good", "from 25 to 30 percent equals good"),
        ("margin >= 40 percent", "margin is at least 40 percent"),
        ("means ~59 million shares", "means roughly 59 million shares"),
        ("It's taken 30+ years at 100 percent+ of quota", "It's taken 30 plus years at 100 percent plus of quota"),
        ("transactions > 50 thousand", "transactions more than 50 thousand"),
        ("A S P × win rate ÷ sales cycle", "A S P times win rate divided by sales cycle"),
    ],
)
def test_symbols_are_written_as_words(written, spoken):
    assert speakable(written) == spoken
    assert speakable(spoken) == spoken  # chunks are cleaned again when split


@pytest.mark.parametrize(
    "text",
    [
        "A well-known, sub-10 person, 2007-08 thing - and it works.",
        "Gross = churn rate - and it doesn't.",
        "I use * and ** for notes.",
        "Berkeley > Salesforce > failure",
        "raised 83 million — > 1.8",
        "-- an aside --",
    ],
)
def test_ordinary_punctuation_is_left_alone(text):
    assert speakable(text).replace(" equals ", " = ") == text


def test_chunks_are_speakable():
    assert chunk_text("Income was -5 dollars.", max_chars=350) == ["Income was minus 5 dollars."]


def test_transcript_symbols_match_spoken_words():
    assert chunk_qa.compare(
        "Income was minus 5 million dollars. Rate equals 12 times 3 plus 4.",
        "Income was -$5 million. Rate = 12 * 3 + 4.",
    ).issues == []


@pytest.mark.parametrize("babble", ["ASH-1.", "tums tum", "one one"])
def test_babble_after_the_text_ends_fails(babble):
    text = "Here are some quick highlights:"
    assert not chunk_qa.compare(text, f"{text} {babble}").passed
    assert chunk_qa.compare(text, text).passed
    assert chunk_qa.compare(text, f"{text} Uh").passed


def _lufs(path):
    log = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    ).stderr
    return float(log.rsplit("I:", 1)[1].split()[0])


def test_mp3_is_levelled_to_the_show_loudness(tmp_path):
    wav = tmp_path / "quiet.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "anoisesrc=color=pink:amplitude=0.05:duration=6:sample_rate=24000", str(wav)],
        check=True,
    )
    wav_to_mp3(wav, tmp_path / "out.mp3", title="t")
    assert _lufs(tmp_path / "out.mp3") == pytest.approx(-18, abs=1)


@pytest.mark.parametrize("divider", ["# # #", "* * *", "***", "---", "#"])
def test_divider_lines_are_not_read(divider):
    assert chunk_text(f"The end.\n\n{divider}\n\nNotes follow.", max_chars=350) == [
        "The end.\n\nNotes follow."
    ]


def test_notes_heading_is_not_said_twice():
    assert speakable("Notes follow.\n\nNotes\n\nThis model") == "Notes follow.\n\nThis model"
    assert speakable("Notes follow.\n\nNotes on this") == "Notes follow.\n\nNotes on this"
