"""Pending versions, version changes inside a shot, protected lighting, strict reviews, the wide share as a
setting and the place-vs-character reference instruction. Offline only."""
import ast
import json
import re
from pathlib import Path

import pytest

from whisperradar import refcatalog
from whisperradar.plan2 import breakdown as B, export as X, registry as R, run as RUN, stage as ST, writer as W


# ---- registry: a declared version without a picture is pending, not gone ----------------------------
def _prod(tmp_path, files, catalog):
    (tmp_path / "refs").mkdir()
    for f in files:
        (tmp_path / "refs" / f).write_bytes(b"x")
    (tmp_path / refcatalog.CATALOG).write_text(json.dumps({"version": 1, "refs": catalog}), encoding="utf-8")
    return tmp_path


CAT = {"CH_LEON": {"description": "Leon as an adult, navy coat"},
       "CH_LEON_CHILD": {"description": "Leon as a boy, red jumper"}}


def test_a_declared_adult_without_a_picture_stays_a_member_of_the_family(tmp_path):
    reg = R.build(_prod(tmp_path, ["CH_LEON_CHILD.png"], CAT))
    assert reg["families"]["CH_LEON"] == ["CH_LEON", "CH_LEON_CHILD"]
    assert reg["refs"]["CH_LEON"]["pending"] is True and reg["refs"]["CH_LEON"]["file"] is None
    assert not reg["refs"]["CH_LEON_CHILD"].get("pending")


def test_a_catalog_entry_with_no_family_mate_is_not_invented(tmp_path):
    reg = R.build(_prod(tmp_path, ["CH_LEON_CHILD.png"], {**CAT, "CH_STRANGER": {"description": "x"}}))
    assert "CH_STRANGER" not in reg["refs"]
    assert any(f["id"] == "CH_STRANGER" for f in reg["faults"])           # still reported as before


def test_the_timeline_is_checked_against_the_pending_adult(tmp_path):
    reg = R.build(_prod(tmp_path, ["CH_LEON_CHILD.png"], CAT))
    stages = {"CH_LEON": [{"variant": "CH_LEON_CHILD", "from": 1}, {"variant": "CH_LEON", "from": 4}]}
    assert not [f for f in R.validate_stages(reg, stages) if f["level"] == "error"]    # CH_LEON is a member
    sh = {"id": "S01_01", "from": 4, "to": 6, "who": ["CH_LEON_CHILD"], "objects": []}
    f = B.variant_faults(sh, {"id": "S01"}, reg, stages)
    assert f and "gives CH_LEON there" in f[0]["msg"]
    ok = B.variant_faults({**sh, "who": ["CH_LEON"]}, {"id": "S01"}, reg, stages)
    assert not ok                                                          # right version; its picture is what is missing


def test_the_planner_is_told_which_version_has_no_picture(tmp_path):
    reg = R.build(_prod(tmp_path, ["CH_LEON_CHILD.png"], CAT))
    ch, _, _ = B._ref_lines(reg)
    assert "no picture yet: CH_LEON" in ch[0]


def test_export_says_which_shots_wait_for_a_pending_picture(tmp_path):
    reg = R.build(_prod(tmp_path, ["CH_LEON_CHILD.png"], CAT))
    sh = {"id": "S01_01", "from": 1, "to": 1, "framing": "medium", "action": "Leon waits", "who": ["CH_LEON"],
          "positions": {}, "moved": [], "objects": []}
    bd = {"sets": {}, "scenes": [{"id": "S01", "place": None, "summary": "", "status": "actual", "shots": [sh]}]}
    sl, notes = X.export(bd, [{"id": 1, "cue_first": 1, "cue_last": 1, "start_ms": 0, "end_ms": 1000}],
                         [{"index": 1, "start_ms": 0, "end_ms": 1000, "text": ""}], reg)
    assert sl["refs"]["CH_LEON"] is None and any("no picture yet" in n and "CH_LEON" in n for n in notes)


# ---- every sentence of a shot, not just its ends -------------------------------------------------
def test_adult_child_adult_inside_one_shot_is_an_error_even_though_the_ends_match(tmp_path):
    reg = R.build(_prod(tmp_path, ["CH_LEON.png", "CH_LEON_CHILD.png"], CAT))
    stages = {"CH_LEON": [{"variant": "CH_LEON", "from": 1}, {"variant": "CH_LEON_CHILD", "from": 3},
                          {"variant": "CH_LEON", "from": 5}]}
    sh = {"id": "S01_01", "from": 1, "to": 6, "who": ["CH_LEON"], "objects": []}
    f = B.variant_faults(sh, {"id": "S01"}, reg, stages)
    assert f and "CH_LEON from 1, CH_LEON_CHILD from 3, CH_LEON from 5" in f[0]["msg"]


# ---- lighting is protected like the other essentials ---------------------------------------------
ST_ = {"layout": "a diner", "slots": [{"id": "s1", "label": "booth"}],
       "views": [{"id": "v", "label": "from the door", "left_to_right": ["s1"]}]}
REG_ = {"families": {"CH_A": ["CH_A"], "BG_D": ["BG_D"]},
        "refs": {"CH_A": {"kind": "CH", "description": "a", "family": "CH_A"},
                 "BG_D": {"kind": "BG", "description": "d", "family": "BG_D"}}}


def test_lighting_is_a_required_sentence_the_writer_cannot_drop():
    sh = {"framing": "medium", "action": "Ann waits", "who": ["CH_A"], "positions": {"s1": "CH_A"}}
    req = []
    p = X.build_prompt(sh, {"place": "BG_D"}, ST_, REG_, ["CH_A", "BG_D"], budget=2000, lighting="low evening sun",
                       required=req)
    assert "lighting" in dict(req) and not X.safeguard_faults(p, req)
    without = p.replace("Lighting: low evening sun.", "")
    assert any("lighting facts" in f for f in X.safeguard_faults(without, req))


def test_lighting_that_does_not_fit_stops_the_export_instead_of_vanishing():
    sh = {"id": "S01_01", "from": 1, "to": 1, "framing": "medium", "action": "Ann waits", "who": ["CH_A"],
          "positions": {"s1": "CH_A"}, "moved": [], "objects": []}
    bd = {"sets": {"BG_D": ST_}, "scenes": [{"id": "S01", "place": "BG_D", "summary": "", "status": "actual",
                                             "lighting": "low evening sun", "shots": [sh]}]}
    args = (bd, [{"id": 1, "cue_first": 1, "cue_last": 1, "start_ms": 0, "end_ms": 1000}],
            [{"index": 1, "start_ms": 0, "end_ms": 1000, "text": ""}], REG_)
    X.export(*args)                                                       # fits with the normal style
    seen = set()
    for n in range(1800, 2300, 5):                                        # squeeze the room left for the draft
        try:
            X.export(*args, style="s" * n)
        except ValueError as e:
            seen.add("lighting" in str(e))
    assert True in seen                                                   # lighting is named when it is what is missing


# ---- reviews that cannot be trusted are reported as invalid --------------------------------------
def _rev(*rows):
    return json.dumps({"review": list(rows)})


GOOD = {"id": "S01_01", "roles_ok": True, "seats_ok": True, "action_ok": True, "narration_ok": True}


def test_a_complete_boolean_review_is_accepted():
    assert W.parse_review(_rev(GOOD), ["S01_01"]) == {}
    bad = {**GOOD, "roles_ok": False, "note": "Leon hands the check"}
    assert "roles not ok: Leon hands the check" in W.parse_review(_rev(bad), ["S01_01"])["S01_01"][0]


@pytest.mark.parametrize("text, why", [
    (_rev(), "no review"),
    (_rev({**GOOD, "roles_ok": "false", "note": "x"}), "must be true or false"),
    (_rev({**GOOD, "seats_ok": None}), "must be true or false"),
    (_rev({"id": "S01_01", "roles_ok": True}), "must be true or false"),
    (_rev({"id": "S01_01", "roles_ok": True, "seats_ok": True, "action_ok": True}), "narration_ok must be true or false"),
    (_rev({**GOOD, "roles_ok": False}), "needs a note"),
    (_rev(GOOD, GOOD), "appears twice"),
])
def test_an_untrustworthy_review_is_invalid_not_clear(text, why):
    with pytest.raises(ValueError) as e:
        W.parse_review(text, ["S01_01"])
    assert why in str(e.value)


def test_missing_and_extra_shots_make_a_review_invalid():
    with pytest.raises(ValueError, match="no row for S01_02"):
        W.parse_review(_rev(GOOD), ["S01_01", "S01_02"])
    with pytest.raises(ValueError, match="not in this group"):
        W.parse_review(_rev(GOOD, {**GOOD, "id": "S09_09"}), ["S01_01"])


# ---- the wide share is a setting ------------------------------------------------------------------
def _plan(n_wide, n=10):
    shots = [{"id": f"S01_{i:02d}", "from": i, "to": i, "framing": "wide" if i <= n_wide else "medium",
              "action": "a", "who": [], "positions": {}, "moved": [], "objects": [], "purpose": "show the room layout"}
             for i in range(1, n + 1)]
    sents = [{"id": i, "text": "x", "start_ms": (i - 1) * 3000, "end_ms": i * 3000} for i in range(1, n + 1)]
    return [{"id": "S01", "place": None, "summary": "", "status": "actual", "shots": shots}], sents


def _wide_warning(**kw):
    sc, sents = _plan(4)
    f = B.validate(sc, sents, None, min_hold=1, max_hold=20, **kw)
    return [x for x in f if "are wide" in x["msg"]]


def test_the_wide_share_default_warns_and_a_channel_value_overrides_it():
    assert _wide_warning() and "25%" in _wide_warning()[0]["msg"]
    assert not _wide_warning(max_wide_share=0.5)
    assert "20%" in _wide_warning(max_wide_share=0.2)[0]["msg"]


def test_the_setting_reaches_the_validation_from_profile_and_from_config():
    class P:
        min_hold = 3.0
        max_hold = None
        allowed = None
        max_wide_share = 0.4
    assert RUN.Settings.from_profile(P()).max_wide_share == 0.4
    assert ST.settings_for(P(), None, None, True, 0.1).max_wide_share == 0.4         # the channel wins
    class Q(P):
        max_wide_share = None
    assert ST.settings_for(Q(), None, None, True, 0.1).max_wide_share == 0.1         # else the global setting
    assert ST.settings_for(Q(), None, None, True, None).max_wide_share is None       # else the default constant


# ---- references: characters and objects on neutral ground, places keep their furniture --------------
def _studio_symbols():
    src = (Path(__file__).resolve().parents[1] / "whisperradar" / "studio.py").read_text(encoding="utf-8")
    keep = {}
    for node in ast.parse(src).body:
        names = [t.id for t in getattr(node, "targets", []) if isinstance(t, ast.Name)]
        if (names and names[0] in ("REFERENCE_STYLE_LEAD", "_REF_STYLE_DROP")) or (
                isinstance(node, ast.FunctionDef) and node.name == "reference_style"):
            keep[getattr(node, "name", names[0] if names else "")] = node
    ns = {"re": re}
    exec(compile(ast.Module(list(keep.values()), []), "studio", "exec"), ns)
    return ns


def test_a_place_reference_keeps_its_fixed_furniture_and_a_character_stays_alone():
    ns = _studio_symbols()
    lead = ns["REFERENCE_STYLE_LEAD"]
    assert "A place (BG_)" in lead and "fixed furniture and layout" in lead
    place_part = lead.split("A place (BG_)")[1]
    assert "no people" in place_part and "furniture" in place_part and "no furniture" not in place_part
    char_part = lead.split("A place (BG_)")[0]
    assert "alone on a plain flat neutral background" in char_part and "no furniture" in char_part
    assert ns["reference_style"]("warm flat 2D look.").startswith(lead)


# ---- a reply that is only the prompt's empty template is never accepted ---------------------------
from whisperradar.plan2 import webroute as WR


def _template_text():
    return B.SCHEMA                        # what the chat echoed back in the failed job


def test_the_empty_template_is_not_a_plan():
    with pytest.raises(ValueError, match="empty reply-format template"):
        B.parse_reply(_template_text())
    with pytest.raises(ValueError, match="empty reply-format template"):
        B.parse_reply("```json\n" + _template_text() + "\n```")
    assert not WR.json_ready(_template_text())          # the chat keeps waiting for the real answer


def test_the_fix_and_writer_templates_are_not_answers_either():
    assert not WR.json_ready(B.FIX_SCHEMA)
    assert not WR.json_ready(W.SCHEMA)
    with pytest.raises(ValueError):
        W.parse_reply(W.SCHEMA)
    scenes, problems = B.apply_fix([], B.FIX_SCHEMA)
    assert problems and "template" in problems[0]


def test_a_real_reply_after_an_echoed_template_is_used():
    real = json.dumps({"scenes": [{"place": None, "summary": "s", "status": "actual", "shots": [
        {"from": 1, "to": 2, "framing": "medium", "action": "Ann waits", "who": [], "positions": {}}]}]})
    scenes = B.parse_reply("Here is the format:\n" + _template_text() + "\nAnd my answer:\n" + real)
    assert scenes[0]["shots"][0]["action"] == "Ann waits"
    assert WR.json_ready(real) and WR.json_ready(_template_text() + real)


def test_a_template_reply_is_asked_again_not_fixed():
    # the runner treats "unreadable reply:" as nothing-to-fix and asks again with the original prompt
    from whisperradar.plan2 import cli as C
    import inspect
    assert 'print("unreadable reply:", exc)' in inspect.getsource(C.cmd_check)


# ---- fix9: the writer group that could not fit -----------------------------------------

def test_required_sentences_are_short_enough_to_leave_room():
    assert len(X.ANCHOR) <= 170 and len(X.KEEP) <= 95
    assert sum(len(v) for v in X.ROLES.values()) <= 90


def test_lighting_may_be_compacted_but_not_emptied():
    req = [("lighting", "Lighting: low evening sun through the dusty windows.")]
    assert not X.safeguard_faults("Ann waits. Low evening sun, dusty windows.", req)
    assert X.safeguard_faults("Ann waits in a room.", req)


def test_the_roles_and_keep_sentences_stay_word_for_word():
    req = [("keep", X.KEEP)]
    assert X.safeguard_faults("Ann waits.", req)
    assert not X.safeguard_faults("Ann waits. " + X.KEEP, req)


def test_a_standing_spot_is_not_a_seat_and_the_label_is_clean():
    from whisperradar.plan2 import writer as W
    assert W.seat_label("seated in the driver seat of Joe's sedan") == "driver seat of Joe's sedan"
    assert W._NOT_A_SEAT.search("standing by the SUV rear passenger door")
    assert not W._NOT_A_SEAT.search("driver seat")


def test_fallback_uses_the_code_draft_only_when_it_passes(tmp_path, monkeypatch):
    import argparse, json
    from whisperradar.plan2 import cli as C, writer as W
    good = {"id": "S01_01", "refs": ["CH_A"], "draft": "Ann (CH_A) waits.", "required": [], "seats": [],
            "place_title": "", "narration": "x", "names": {}}
    bad = {**good, "id": "S01_02", "draft": "Ann waits."}                 # the draft itself lacks the tag
    monkeypatch.setattr(C, "_writer_setup", lambda a: (tmp_path, [good, bad], 600, 1))
    a = argparse.Namespace(group=1)
    assert C.cmd_wfallback(a) == 1
    saved = json.loads((tmp_path / "written" / "group_01.json").read_text(encoding="utf-8"))
    assert saved == {"S01_01": "Ann (CH_A) waits."}
    assert "S01_01" in (tmp_path / "fallback_prompts.txt").read_text(encoding="utf-8")


def test_a_scene_sentence_is_compacted_before_it_is_dropped():
    lay = "Layout: concrete driveway leading from the open two-car garage toward the street, with the SUV parked near the garage and Joe's sedan parked behind it."
    short = X.compact(lay)
    assert len(short) < len(lay) - 30 and not X.safeguard_faults(short, [("layout", lay)])


def test_a_person_naming_their_own_seat_is_tied_to_it():
    from whisperradar.plan2 import writer as W
    t = "Joe (CH_JOE) in the driver seat of Joe's sedan backs Joe Sedan (OBJ_JOE_SEDAN) down the driveway."
    assert not W.seat_faults(t, [("driver seat of Joe's sedan", "CH_JOE")])
    swapped = "Ann (CH_A) in the driver seat of Joe's sedan, Joe (CH_JOE) in the passenger seat."
    assert W.seat_faults(swapped, [("driver seat of Joe's sedan", "CH_JOE"), ("passenger seat", "CH_A")])


# ---- fix11: the review's counts/positions case and the real-production gaps --------------

LAYOUT = "Layout: one table against the left wall with two chairs."


def test_a_layout_with_other_counts_or_sides_is_rejected():
    req = [("layout", LAYOUT)]
    assert not X.safeguard_faults("One table against the left wall, two chairs.", req)
    assert X.safeguard_faults("Two tables against the right wall with one chair.", req)
    assert X.safeguard_faults("One table against the right wall with two chairs.", req)       # the side changed
    assert X.safeguard_faults("One table against the left wall with one chair.", req)         # the count changed
    assert X.safeguard_faults("Two tables against the left wall with two chairs.", req)


def test_a_planner_tag_in_the_action_is_not_doubled():
    reg = {"refs": {"CH_A": {"family": "CH_A", "kind": "CH", "description": "ann"}}, "families": {"CH_A": ["CH_A"]}}
    out = X._prompt_text("Ann [CH_A] waits", reg, {"CH_A": "CH_A"})
    assert out.count("(CH_A)") == 1


def test_a_ref_the_action_never_names_is_still_tagged_in_the_draft():
    reg = {"refs": {"CH_A": {"family": "CH_A", "kind": "CH", "description": "ann"},
                    "OBJ_BIN": {"family": "OBJ_BIN", "kind": "OBJ", "description": "plastic bin"}},
           "families": {"CH_A": ["CH_A"], "OBJ_BIN": ["OBJ_BIN"]}}
    sh = {"framing": "tight", "action": "Hands steady the drawings", "who": ["CH_A"], "positions": {}}
    p = X.build_prompt(sh, {"place": None}, None, reg, ["CH_A", "OBJ_BIN"], budget=900)
    assert "Plastic Bin (OBJ_BIN)" in p


def test_scene_text_comes_before_a_long_action_and_every_piece_is_compacted_first():
    reg = {"refs": {"CH_A": {"family": "CH_A", "kind": "CH", "description": "ann"},
                    "BG_R": {"family": "BG_R", "kind": "BG", "description": "room"}},
           "families": {"CH_A": ["CH_A"], "BG_R": ["BG_R"]}}
    st = {"layout": "a long room with a table, with the sofa parked near the window, leading toward the hall " * 2,
          "slots": [{"id": "s", "label": "standing by the door"}], "views": []}
    sh = {"framing": "medium", "action": "Ann crosses the room " + "slowly " * 5, "who": ["CH_A"],
          "positions": {"s": "CH_A"}}
    req = []
    p = X.build_prompt(sh, {"place": "BG_R"}, st, reg, ["CH_A", "BG_R"], budget=520, lighting="cool pre-dawn light with warm light from the doorway", required=req)
    assert len(p) <= 520 and not X.safeguard_faults(p, req)


def test_a_standing_spot_shared_word_does_not_make_a_seat():
    from whisperradar.plan2 import writer as W
    seats = [("swivel chair behind the metal desk", "CH_VERNON")]
    others = ["standing in front of the metal desk", "seated in the swivel chair behind the metal desk"]
    text = "Joe (CH_JOE) stands in front of the metal desk speaking to Vernon (CH_VERNON) seated behind it."
    assert not W.seat_faults(text, seats, others)


# ---- fix12: counts and positions are bound to their own objects ----------------------------

REL = "Layout: one table against the left wall, two chairs on the right."


def _rel(t):
    return X.safeguard_faults(t, [("layout", REL)])


def test_digits_and_words_are_the_same_count_but_a_changed_count_fails():
    assert not _rel("1 table against the left wall, 2 chairs on the right.")
    assert _rel("2 tables against the left wall, 2 chairs on the right.")
    assert _rel("One table against the left wall, 1 chair on the right.")
    assert X.safeguard_faults("1 table against the left wall.", [("layout", "Layout: 2 tables against the left wall.")])


def test_swapped_sides_fail_even_though_both_direction_words_remain():
    assert not _rel("One table against the left wall, two chairs on the right.")
    assert _rel("One table against the right wall, two chairs on the left.")
    assert _rel("Two chairs on the left; one table against the right wall.")


# ---- fix13: a prompt a few characters over is trimmed by the code, not sent round again -----

def test_a_prompt_only_over_the_limit_loses_articles_but_never_the_required_sentences():
    from whisperradar.plan2 import writer as W
    keep = X.KEEP
    it = {"id": "S1", "refs": ["CH_A"], "required": [("keep", keep)], "seats": [], "place_title": "",
          "narration": "x", "names": {}}
    text = "Ann (CH_A) walks across the room to the door and opens the window for a moment. " + keep
    limit = len(text) - 12
    short = W.trim_to_budget(it, text, limit)
    assert short and len(short) <= limit and keep in short and "Ann (CH_A)" in short
    assert W.trim_to_budget(it, text, 60) is None                          # removing words is not enough
    assert W.trim_to_budget(it, "Ann walks.", 150) is None                 # not over: nothing to trim


# ---- fix23: one web chat per stage, not one per prompt -----------------------------------

class _FakeTransport:
    def __init__(self, lose_at=()):
        self.calls, self.n, self.url, self.lose_at, self.adopted = [], 0, None, set(lose_at), []

    def adopt(self, key, url):
        self.adopted.append(url)

    def urls(self):
        return {"gemini": self.url} if self.url else {}

    def ask(self, key, prompt, files=(), new_chat=True, **kw):
        from whisperradar.webchat import ChatLost
        self.n += 1
        if not new_chat and self.n in self.lose_at:
            raise ChatLost("gone")
        self.calls.append(new_chat)
        if new_chat:
            self.url = f"https://g/chat{self.n}"
        return "{}"


def test_each_stage_shares_one_chat_and_fix_rounds_continue_it():
    t = _FakeTransport()
    ask = WR.WebAsk(t, "gemini", log=lambda m: None)
    for name in ["chunk_01", "chunk_01_fix1", "chunk_02", "group_01", "group_01_fix1", "group_02"]:
        ask(name, "p")
    assert t.calls == [True, False, False, True, False, False]       # 2 chats for 6 prompts
    assert t.adopted == ["https://g/chat1"] * 2 + ["https://g/chat4"] * 2


def test_a_stage_chat_is_replaced_after_max_asks():
    t = _FakeTransport()
    ask = WR.WebAsk(t, "gemini", log=lambda m: None, max_asks=3)
    for i in range(1, 8):
        ask(f"chunk_{i:02d}", "p")
    assert t.calls == [True, False, False, True, False, False, True]


def test_a_lost_stage_chat_opens_a_new_one_with_the_same_prompt():
    t = _FakeTransport(lose_at=[2])
    ask = WR.WebAsk(t, "gemini", log=lambda m: None)
    ask("chunk_01", "p")
    ask("chunk_02", "p")
    assert t.calls == [True, True]
    ask("chunk_03", "p")                                              # continues the NEW chat
    assert t.calls == [True, True, False] and t.adopted[-1] == "https://g/chat3"


def test_stage_names():
    assert [WR.WebAsk.stage_of(n) for n in ("chunk_03", "chunk_03_fix2", "group_02_retry1")] == ["chunk", "chunk", "group"]


def test_left_column_on_legal_pad_is_not_misread_as_left_chair():
    from whisperradar.plan2 import writer as W
    prompt = (
        "Refs: faces, clothing from character refs; room ref for walls, windows, lighting and furniture placement "
        "(reframe closer at the room's own furniture; never duplicate a table or desk behind the subjects); objects "
        "from own refs. Waist-up medium shot, Colonial Back Deck (BG_COLONIAL_BACK_DECK). Joe (CH_JOE) in left chair "
        "watches across table; Claire (CH_CLAIRE) in right chair lists repairs down left column of yellow legal pad "
        "(OBJ_YELLOW_PAD). Lighting: warm evening sunset light. Keep named people, their relative sides, and "
        "foreground props; add nothing new."
    )
    seats = [("left chair", "CH_JOE"), ("right chair", "CH_CLAIRE")]
    assert W.seat_faults(prompt, seats, ["left chair", "right chair"]) == []
    # Swapping Joe into the right chair must still fail
    swapped = prompt.replace("Joe (CH_JOE) in left chair", "Joe (CH_JOE) in right chair")
    assert W.seat_faults(swapped, seats, ["left chair", "right chair"])
