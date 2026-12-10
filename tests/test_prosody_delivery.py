from whisperradar import prosody as P
from whisperradar.prosody import WordTiming as W, Phrase


def _w(*toks, t=0.0, step=0.3):
    out = []
    for tok in toks:
        out.append(W(tok, t, t + step - 0.05))
        t += step
    return out


def test_numbers_are_joined():
    words = P.join_number_tokens(_w("It", "cost", "6", ".58", "and", "$214", ",000", "or", "50", "%", "of", "$", "3", ",100"))
    assert [w.text for w in words] == ["It", "cost", "6.58", "and", "$214,000", "or", "50%", "of", "$3,100"]
    joined = words[2]
    assert joined.start < joined.end


def test_normal_words_not_joined():
    words = P.join_number_tokens(_w("in", "2024", ".", "Then", "we", "left"))
    assert [w.text for w in words][:2] == ["in", "2024"]


def test_function_words_never_emphasised():
    for t in ["the", "your", "from", "and", "to", "of", "was", "with"]:
        assert not P.is_content_word(t), t
    for t in ["never", "not", "only", "house", "$214,000", "6.58", "every"]:
        assert P.is_content_word(t), t


def test_emphasis_limit_and_strongest_win():
    cand = {0: 1.1, 1: 3.0, 2: 2.0, 3: 1.5, 4: 2.5}
    assert P.pick_emphasis(cand, 5) == {1}
    assert P.pick_emphasis(cand, 10) == {1, 4}
    assert P.pick_emphasis(cand, 20) == {1, 4, 2}
    assert P.pick_emphasis({}, 20) == set()


def test_pause_labels_tiered():
    assert P.pause_label(0.40) == "[short pause]"
    assert P.pause_label(0.70) == "[pause]"
    assert "s]" not in P.pause_label(0.70)
    assert P.pause_label(1.20) == "[long pause 1.2s]"
    assert P.pause_label(2.04) == "[break 2.0s]"


def _phrase(text, start, pause=0.0, tags=None):
    ws = _w(*text.split(), t=start)
    p = Phrase(ws, ws[0].start, ws[-1].end, pause_before=pause)
    p.tags = tags or []
    return p


def test_format_no_timestamps_or_falling_by_default():
    ph = [_phrase("You sold the house.", 0.0, tags=["falling"][:0]),
          _phrase("Then nothing happened at all.", 5.0, pause=0.9, tags=["rising"]),
          _phrase("Silence.", 9.0, pause=1.8)]
    out = P.format_delivery_script(ph, {})
    body = [l for l in out.splitlines() if not l.startswith("#")]
    assert "00:00" not in "\n".join(body)
    assert "[pause]" in body            # 0.9s -> medium, no seconds
    assert "[rising] Then nothing happened at all." in body
    assert "[break 1.8s]" in body
    assert "[falling]" not in "\n".join(body)


def test_timestamps_opt_in():
    ph = [_phrase("Hello there friend.", 65.0)]
    assert "[01:05] Hello there friend." in P.format_delivery_script(ph, {}, timestamps=True)


def test_inline_pause_labelled():
    ws = _w("one", "two", t=0.0) + _w("three", t=1.2) + _w("four", t=2.65)
    p = Phrase(ws, 0, ws[-1].end)
    text = P._render_phrase_text(p)
    assert text == "one two [pause] three [long pause 1.2s] four"
