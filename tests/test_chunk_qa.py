from kellblog_audio.chunk_qa import compare, normalize, score_chunk

REAL_SOURCE = (
    "I'm here for the volatility. If I want to smooth the metrics, I can. "
    "But I can never unsmooth them.\n\nThe spreadsheet is available here."
)
REAL_HEARD = (
    "I'm here for the volatility. If I want to smooth the metrics, I can. "
    "But I can never unsmooth the metrics, I can. But I can never unsmooth them."
)


def kinds(source, heard):
    return {i.kind for i in compare(source, heard).issues}


def test_real_loop_and_lost_ending_fails():
    result = score_chunk(REAL_SOURCE, REAL_HEARD)
    assert not result.passed
    assert {"inserted", "tail"} <= kinds(REAL_SOURCE, REAL_HEARD)
    assert any("spreadsheet" in r for r in result.reasons)


def test_missing_final_sentence_fails():
    source = (
        "The problem actually began in 3Q25. "
        "We should have been discussing it at the October 2025 board meeting."
    )
    result = score_chunk(source, "The problem actually began in 3Q25.")
    assert not result.passed
    assert any("discussing it at the october 2025 board meeting" in r for r in result.reasons)


def test_lost_passage_inside_a_sentence_fails():
    source = "Let's show an example of where smoothing gets in the way.\n\nLooking at this chart."
    heard = "Let's show an example of where you're looking at this chart."
    assert "missing" in kinds(source, heard)


def test_acronym_respellings_and_numbers_do_not_fail():
    source = (
        "A rolling 12-month C A C ratio is often better. Suppose 40 percent of orders "
        "come in Q three, about 16.3 million dollars in A R R in 3Q25. "
        "Look at churn A R R slash starting A R R at 2 million dollars."
    )
    heard = (
        "A rolling twelve month CAC ratio is often better. Suppose 40% of orders "
        "come in Q3, about $16.3 million in ARR in 3 Q 25. "
        "Look at churn ARR/starting ARR at $2 million."
    )
    result = compare(source, heard)
    assert result.issues == []
    assert result.missing_words == 0


def test_cack_cac_and_spelled_forms_match():
    assert normalize("C A C") == normalize("CAC") == normalize("cack")
    assert normalize("go-to-market’s “plan”") == normalize("go to market's \"plan\"")


def test_mishearing_a_name_is_not_a_missing_passage():
    source = "StartCo hired Thormeier Kellogg to run the Balderton Capital review."
    heard = "Star Co hired Tor Meyer Kellog to run the Baldurton Capital review."
    assert compare(source, heard).passed


def test_invented_words_fail():
    source = "Metrics matter a great deal."
    heard = "Metrics matter a great deal. Thanks so much for watching this video today."
    assert "inserted" in kinds(source, heard)


def test_three_word_slip_passes():
    source = "We sold more and more customers who were not successful with the product."
    heard = "We sold more customers who were not successful with the product."
    assert compare(source, heard).passed


def test_capped_duration_fails_without_a_transcript():
    result = score_chunk("Anything at all.", None, duration_sec=40.0)
    assert not result.passed
    assert "cap" in result.reasons[0]


def test_empty_transcript_fails():
    assert not score_chunk("Why?", "").passed


def test_better_attempt_scores_higher():
    source = "one two three four five six seven eight nine ten eleven twelve"
    worse = score_chunk(source, "one two three")
    better = score_chunk(source, "one two three four five six seven")
    assert better.score > worse.score
