from whisperradar.plan2 import writer as W

IT = {"id": "S01_01", "refs": ["CH_A", "BG_ROOM", "OBJ_PHONE"], "place_title": "14 Larkspur Court",
      "narration": "The price was four thousand dollars, due October fourth, at 4.375 percent.",
      "shot": {"framing": "medium"}, "draft": "d",
      "facts": {"purpose": None, "action": "Ann waits", "framing": "medium", "people": [], "positions": None,
                "layout": None, "lighting": None, "background": None, "props": None, "objects": []}}


def ok(text):
    return W.check_prompt(IT, text, 500)


def test_spoken_numbers_match_digits():
    said = W._said("four thousand dollars, October fourth, four point three seven five percent, $12")
    assert {"4000", "4", "4.375", "12"} <= said


def test_good_prompt_with_the_figure_on_a_visible_phone_passes():
    assert not ok("Ann (CH_A) in 14 Larkspur Court (BG_ROOM) holds a phone (OBJ_PHONE) whose screen shows $4,000.")


def test_figure_on_paper_is_a_fault_and_unnamed_ref_is_too():
    f = ok("Ann (CH_A) reads a check for $4,000 in (BG_ROOM).")
    assert any("device" in x for x in f) and any("OBJ_PHONE" in x for x in f)


def test_invented_figure_and_foreign_id_and_length():
    f = ok("Ann (CH_A) (BG_ROOM) (OBJ_PHONE) (CH_B) phone shows $99.")
    assert any("99" in x for x in f) and any("CH_B" in x for x in f)
    assert W.check_prompt(IT, "x" * 600, 500)


def test_readable_text_words_are_faults():
    assert any("readable" in x for x in ok('Ann (CH_A) (BG_ROOM) (OBJ_PHONE) next to a sign reading "Sale".'))


def test_house_numbers_are_not_figures():
    assert not ok("Ann (CH_A) outside 14 Larkspur Court (BG_ROOM) with a phone (OBJ_PHONE).")


def test_fix_prompt_has_only_faulty_shots():
    g = [IT, {**IT, "id": "S01_02"}]
    t = W.build_fix_prompt(g, {"S01_01": "bad", "S01_02": "fine"}, {"S01_01": ["x"]}, 500)
    assert "S01_01" in t and "S01_02" not in t


NAMES = {"ann": {"CH_A"}, "bob": {"CH_B"}, "old": {"CH_A_OLD"}}


def test_a_name_tagged_with_another_persons_id_is_a_fault():
    it = {**IT, "refs": ["CH_A", "CH_B", "BG_ROOM"], "names": NAMES}
    good = W.check_prompt(it, "Ann (CH_A) and Bob (CH_B) in 14 Larkspur Court (BG_ROOM).", 500)
    swapped = W.check_prompt(it, "Ann (CH_B) and Bob (CH_A) in 14 Larkspur Court (BG_ROOM).", 500)
    assert not good and any("Ann but tags it CH_B" in x for x in swapped)


def test_the_seat_words_must_survive_in_the_written_prompt():
    it = {**IT, "refs": ["CH_A", "BG_ROOM"], "seats": [("driver seat", "CH_A")]}
    miss = W.check_prompt(it, "Ann (CH_A) drives with a calm face in 14 Larkspur Court (BG_ROOM).", 500)
    ok = W.check_prompt(it, "Ann (CH_A) sits in the driver seat of 14 Larkspur Court (BG_ROOM).", 500)
    assert any("driver seat" in x for x in miss) and not ok


def test_required_sentences_cannot_be_removed():
    keep = "Keep the people named here; add no new people."
    it = {**IT, "required": [("roles", "Take faces and clothing from the character references."), ("keep", keep)]}
    full = ("Take faces and clothing from the character references. Ann (CH_A) in 14 Larkspur Court (BG_ROOM) "
            "holds a phone (OBJ_PHONE). " + keep)
    assert not W.check_prompt(it, full, 500)
    f = W.check_prompt(it, "Ann (CH_A) in 14 Larkspur Court (BG_ROOM) holds a phone (OBJ_PHONE).", 500)
    assert len(f) == 2 and all("word for word" in x for x in f)


def test_an_anchored_shot_must_carry_the_master_sentence_in_full():
    from whisperradar.plan2 import export as X
    it = {**IT, "master": "S01_01", "required": [("anchor", X.ANCHOR)]}
    body = "Ann (CH_A) in 14 Larkspur Court (BG_ROOM) holds a phone (OBJ_PHONE)."
    assert W.check_prompt(it, "The attached approved master image. " + body, 900)
    assert not W.check_prompt(it, X.ANCHOR + " " + body, 900)


# ---- a seat phrase that points AT a person is not a seat for that person -----------------------------

DESK_SEATS = [("chair across the oak desk", "CH_JOE"), ("behind the oak desk", "CH_NADINE")]
DESK_OTHERS = ["seated in the chair across the oak desk", "seated behind the oak desk"]
DESK_POS = (" Positions: seated in the chair across the oak desk: Joe (CH_JOE) (left of frame); seated behind "
            "the oak desk: Nadine (CH_NADINE) (right of frame).")


def _desk(text):
    return W.seat_faults(text, DESK_SEATS, DESK_OTHERS)


def test_across_the_desk_to_a_named_person_does_not_seat_that_person():
    for verb in ("explaining his hesitation across the desk to Nadine (CH_NADINE)",
                 "talking across the desk with Nadine (CH_NADINE)",
                 "looking across the desk at Nadine (CH_NADINE)"):
        assert not _desk(f"Joe (CH_JOE) leans forward in the visitor chair, {verb}." + DESK_POS), verb


def test_a_person_put_in_the_wrong_seat_still_fails():
    f = _desk("Nadine (CH_NADINE) sits in the chair across the oak desk." + DESK_POS)
    assert any("puts CH_NADINE in the chair across the oak desk" in x for x in f)


def test_a_seat_phrase_that_runs_straight_into_a_name_still_introduces_that_person():
    text = "Mia (CH_MIA) smiles, and in the driver seat Joe (CH_JOE) laughs."
    people = [(0, 12, "CH_MIA"), (text.index("Joe"), text.index("Joe") + 12, "CH_JOE")]
    start = text.index("driver")
    assert W._owner_of(text, start, start + len("driver seat"), people) == "CH_JOE"
    pointing = "Mia (CH_MIA) smiles, and across the desk to Joe (CH_JOE) she nods."
    people = [(0, 12, "CH_MIA"), (pointing.index("Joe"), pointing.index("Joe") + 12, "CH_JOE")]
    start = pointing.index("across")
    assert W._owner_of(pointing, start, start + len("across the desk"), people) == "CH_MIA"
