"""plan2 step 1: parse and align. Synthetic data only, no story names."""
from whisperradar.plan2 import align

SRT = """1
00:00:00,000 --> 00:00:04,000
is 5 .40 on a Saturday morning

2
00:00:04,000 --> 00:00:08,000
the kitchen light is on

3
00:00:09,000 --> 00:00:12,000
pay 1 ,450 dollars today
"""

SCRIPT = """# Title line is not narrated

It's 5:40 on a Saturday morning. The kitchen light is on.

"Bye, Dad," she says. Then Mr. Smith pays $1,450 today.
"""


def test_parse_srt_times_and_text():
    cues = align.parse_srt(SRT)
    assert [c["index"] for c in cues] == [1, 2, 3]
    assert cues[2]["start_ms"] == 9000 and cues[2]["end_ms"] == 12000
    assert cues[0]["text"] == "is 5 .40 on a Saturday morning"


def test_parse_script_sentences_and_headings():
    sents, skipped = align.parse_script(SCRIPT)
    assert skipped == ["# Title line is not narrated"]
    texts = [s["text"] for s in sents]
    assert texts[0] == "It's 5:40 on a Saturday morning."
    assert '"Bye, Dad," she says.' in texts
    assert "Then Mr. Smith pays $1,450 today." in texts      # abbreviation kept
    assert sents[0]["paragraph"] == 1 and sents[-1]["paragraph"] == 2


def test_tokens_normalise_numbers_and_punctuation():
    assert align.tokens("$1,450") == align.tokens("$1 ,450") == ["1", "450"]
    assert align.tokens("5:40") == align.tokens("5 .40") == ["5", "40"]
    assert align.tokens("Ten") == ["10"]


def test_align_contiguous_monotonic_and_spans_cues():
    cues = align.parse_srt(SRT)
    sents, _ = align.parse_script(SCRIPT)
    r = align.align(sents, cues)
    assert align.check(r) == []
    ss = r["sentences"]
    assert ss[0]["start_ms"] == 0 and ss[-1]["end_ms"] == 12000
    for a, b in zip(ss, ss[1:]):
        assert a["end_ms"] == b["start_ms"] and b["start_ms"] >= a["start_ms"]
    assert ss[0]["cue_first"] == 1
    assert ss[-1]["cue_last"] == 3


def test_srt_text_never_enters_sentences():
    cues = align.parse_srt(SRT)
    sents, _ = align.parse_script(SCRIPT)
    r = align.align(sents, cues)
    joined = " ".join(s["text"] for s in r["sentences"])
    assert "5 .40" not in joined and "1 ,450" not in joined


def test_unmatched_sentence_is_flagged_not_guessed():
    cues = align.parse_srt(SRT)
    sents, _ = align.parse_script(SCRIPT + "\nCompletely unrelated invented words appear here.\n")
    r = align.align(sents, cues)
    assert r["sentences"][-1]["flagged"] is True
    assert align.check(r) == []


def test_empty_inputs_raise():
    import pytest
    with pytest.raises(ValueError):
        align.align([], align.parse_srt(SRT))
    with pytest.raises(ValueError):
        align.align([{"id": 1, "paragraph": 1, "text": "x"}], [])
