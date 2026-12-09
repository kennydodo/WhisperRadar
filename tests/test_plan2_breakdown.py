"""plan2 step 4a: breakdown prompt, parser, validator, fix. Synthetic data only."""
import json

from whisperradar.plan2 import breakdown as B

REG = {
    "refs": {
        "CH_A": {"kind": "CH", "family": "CH_A", "description": "a person"},
        "CH_A_OLD": {"kind": "CH", "family": "CH_A", "description": "older"},
        "BG_ROOM": {"kind": "BG", "family": "BG_ROOM", "description": "a room"},
        "OBJ_BOX": {"kind": "OBJ", "family": "OBJ_BOX", "description": "a box"},
    },
    "families": {"CH_A": ["CH_A", "CH_A_OLD"], "BG_ROOM": ["BG_ROOM"], "OBJ_BOX": ["OBJ_BOX"]},
}


def sents(n=8, each=3000):
    return [{"id": i, "paragraph": 1 + (i - 1) // 4, "text": f"Sentence number {i}.",
             "start_ms": (i - 1) * each, "end_ms": i * each, "flagged": False} for i in range(1, n + 1)]


SETS = {"BG_ROOM": {"layout": "one table against the left wall",
                    "slots": [{"id": "head", "label": "head of the table"}, {"id": "side", "label": "side chair"},
                              {"id": "door", "label": "doorway"}],
                    "views": [{"id": "main", "label": "from the door", "left_to_right": ["side", "head"]}]}}


def plan(ranges, place="BG_ROOM", framing="medium"):
    return B.number([{"place": place, "summary": "s", "status": "actual",
                      "shots": [{"from": a, "to": b, "framing": framing, "action": "does a thing",
                                 "who": ["CH_A"], "positions": {}, "moved": [], "objects": []}
                                for a, b in ranges]}])


def test_chunks_cut_at_paragraphs_and_cover_everything():
    s = sents(30)
    cs = B.chunks(s, max_sentences=10)
    assert cs[0][0] == 1 and cs[-1][1] == 30
    assert all(b + 1 == a2 for (_, b), (a2, _) in zip(cs, cs[1:]))
    assert all(b - a + 1 <= 10 for a, b in cs)


def test_prompt_has_ids_timing_limits_and_no_srt_words():
    s = sents(8)
    p = B.build_prompt(s, 1, 8, REG, style="flat 2D", min_hold=2.5, max_hold=8)
    assert "[1] (3.0s) Sentence number 1." in p
    assert "CH_A (also: CH_A_OLD)" in p and "BG_ROOM" in p and "OBJ_BOX" in p
    assert "at most 8s" in p and "exactly one shot" in p
    assert "REPLY FORMAT" in p and "BEFORE YOU REPLY" in p


def test_prompt_teaches_framing_and_slots_and_reuses_known_sets():
    p = B.build_prompt(sents(8), 1, 8, REG, sets=SETS)
    assert "CAMERA FRAMING" in p and "wide:" in p and "medium:" in p and "tight:" in p
    assert "PLACES, SLOTS AND POSITIONS" in p
    assert "ALREADY DEFINED PLACES" in p and "BG_ROOM: slots: head (head of the table)" in p
    assert "ALREADY DEFINED PLACES" not in B.build_prompt(sents(8), 1, 8, REG)


def test_prompt_range_only():
    p = B.build_prompt(sents(8), 3, 4, REG)
    assert "[3]" in p and "[4]" in p and "[5]" not in p and "[2]" not in p


def test_parser_tolerates_fences_and_chat_text():
    reply = 'Sure! Here you go:\n```json\n{"scenes":[{"place":"BG_ROOM","shots":[{"from":1,"to":2,"action":"a","who":"CH_A"}]}]}\n```\nHope it helps {not json}'
    sc = B.parse_reply(reply)
    assert sc[0]["shots"][0]["who"] == ["CH_A"] and sc[0]["status"] == "actual"


def test_parser_rejects_garbage():
    import pytest
    with pytest.raises(ValueError):
        B.parse_reply("no json at all")
    with pytest.raises(ValueError):
        B.parse_reply('{"scenes": []}')


def test_clean_plan_has_no_errors():
    f = B.validate(plan([(1, 3), (4, 6), (7, 8)]), sents(8), REG, min_hold=2.5, max_hold=12)
    assert [x for x in f if x["level"] == "error"] == []


def test_gap_overlap_and_uncovered_are_named():
    s = sents(8)
    gap = B.validate(plan([(1, 3), (5, 8)]), s, REG, max_hold=12)
    assert any("gap at sentences 4-4" in f["msg"] and "S01_02" in f["shots"] for f in gap)
    over = B.validate(plan([(1, 4), (4, 8)]), s, REG, max_hold=12)
    assert any("overlap" in f["msg"] for f in over)
    short = B.validate(plan([(1, 5)]), s, REG, max_hold=20)
    assert any("not covered" in f["msg"] for f in short)


def test_hold_limits():
    s = sents(8, each=5000)
    f = B.validate(plan([(1, 8)]), s, REG, min_hold=2.5, max_hold=12)
    assert any(x["level"] == "error" and "over the 12s" in x["msg"] for x in f)
    one = B.validate(plan([(1, 1), (2, 8)]), sents(8, each=14000), REG, max_hold=12)
    assert any(x["level"] == "warning" and "cannot be split" in x["msg"] for x in one)
    low = B.validate(plan([(1, 1), (2, 8)]), sents(8, each=1000), REG, min_hold=2.5, max_hold=12)
    assert any(x["level"] == "warning" and "under the 2.5s" in x["msg"] for x in low)


def test_unknown_and_wrong_kind_refs():
    p = plan([(1, 8)], place="BG_NOPE")
    p[0]["shots"][0]["who"] = ["OBJ_BOX", "CH_NOPE"]
    f = B.validate(p, sents(8), REG, max_hold=30)
    msgs = " | ".join(x["msg"] for x in f)
    assert "BG_NOPE is not in the registry" in msgs and "OBJ_BOX cannot be in who" in msgs \
        and "CH_NOPE in who is not in the registry" in msgs


def test_null_place_is_allowed_when_nobody_is_shown():
    p = plan([(1, 8)], place=None)
    for sh in p[0]["shots"]:
        sh["who"] = []
    assert [x for x in B.validate(p, sents(8), REG, max_hold=30) if x["level"] == "error"] == []


def test_variant_ids_are_kept_and_work_in_positions_and_sets():
    s = sents(8)
    sets = {"BG_ROOM": SETS["BG_ROOM"]}
    p = placed([(1, 8)], [{"head": "CH_A_OLD"}], framing="wide")
    p[0]["shots"][0]["who"] = ["CH_A_OLD"]
    assert errs(B.validate(p, s, REG, max_hold=30, sets=sets)) == []
    assert p[0]["shots"][0]["who"] == ["CH_A_OLD"]


def test_two_versions_of_one_person_warn_not_fail():
    s = sents(8)
    p = placed([(1, 4), (5, 8)], [{"head": "CH_A"}, {"head": "CH_A_OLD"}], [[], []], framing="wide")
    p[0]["shots"][1]["moved"] = []
    f = B.validate(p, s, REG, max_hold=30, sets={"BG_ROOM": SETS["BG_ROOM"]})
    assert any("CH_A and CH_A_OLD both appear" in m for m in warns(f))
    both = placed([(1, 8)], [{"head": "CH_A", "side": "CH_A_OLD"}], framing="wide")
    f2 = B.validate(both, s, REG, max_hold=30, sets={"BG_ROOM": SETS["BG_ROOM"]})
    assert any("versions of the same person but both are in one shot" in m for m in warns(f2))


def test_fix_prompt_carries_only_faulty_items():
    s = sents(8)
    p = plan([(1, 2), (3, 4), (6, 8)])
    p[0]["shots"][0]["action"] = "UNIQUE_GOOD_ONE"
    faults = B.validate(p, s, REG, max_hold=12)
    fp = B.build_fix_prompt(p, faults, s, REG)
    assert "gap at sentences 5-5" in fp
    assert "S01_03" in fp and "UNIQUE_GOOD_ONE" not in fp


def test_apply_fix_replaces_only_named_shots_and_keeps_coverage():
    s = sents(8)
    p = plan([(1, 2), (3, 4), (6, 8)])
    reply = json.dumps({"fixes": [{"replaces": ["S01_03"],
                                   "shots": [{"from": 5, "to": 8, "action": "fixed", "who": ["CH_A"], "objects": []}]}]})
    assert B.apply_fix(p, reply)[1] != []                       # must cover exactly 6-8
    reply = json.dumps({"fixes": [{"replaces": ["S01_03"],
                                   "shots": [{"from": 6, "to": 7, "action": "x"}, {"from": 8, "to": 8, "action": "y"}]}]})
    new, problems = B.apply_fix(p, reply)
    assert problems == []
    assert [sh["id"] for sh in new[0]["shots"]] == ["S01_01", "S01_02", "S01_03", "S01_04"]
    assert new[0]["shots"][0] == p[0]["shots"][0]               # untouched item is identical


def test_apply_fix_rejects_unknown_and_non_consecutive():
    p = plan([(1, 2), (3, 4), (5, 8)])
    for ids in (["S01_09"], ["S01_01", "S01_03"]):
        _, problems = B.apply_fix(p, json.dumps({"fixes": [{"replaces": ids, "shots": [{"from": 1, "to": 8, "action": "a"}]}]}))
        assert problems


def test_scene_fix_changes_place_only():
    p = plan([(1, 8)])
    new, problems = B.apply_fix(p, json.dumps({"fixes": [{"scene": "S01", "place": None}]}))
    assert problems == [] and new[0]["place"] is None and new[0]["shots"] == p[0]["shots"]


def test_save_and_load(tmp_path):
    B.save(tmp_path, plan([(1, 8)]))
    assert B.load(tmp_path)["scenes"][0]["shots"][0]["id"] == "S01_01"


# ---- framing, sets, positions -----------------------------------------------------

def errs(faults):
    return [f["msg"] for f in faults if f["level"] == "error"]


def warns(faults):
    return [f["msg"] for f in faults if f["level"] == "warning"]


def placed(ranges, positions_list, moved_list=None, who=None, **kw):
    p = plan(ranges, **kw)
    for i, sh in enumerate(p[0]["shots"]):
        sh["positions"] = positions_list[i]
        sh["who"] = who[i] if who else list(dict.fromkeys(positions_list[i].values()))
        sh["moved"] = (moved_list or [[]] * len(ranges))[i]
    return p


def test_framing_must_be_wide_medium_or_tight():
    p = plan([(1, 8)], framing="close")
    assert any("framing must be wide, medium or tight" in m for m in errs(B.validate(p, sents(8), REG, max_hold=30)))


def test_framing_advice_is_a_warning():
    s = sents(8)
    first = plan([(1, 8)], framing="medium")                       # a new place no longer needs a wide opening
    assert not any("should be wide" in m for m in warns(B.validate(first, s, REG, max_hold=30)))
    tight = plan([(1, 8)], framing="tight")
    tight[0]["shots"][0]["who"] = ["CH_A", "CH_A_OLD", "CH_A"]
    assert any("tight framing with 3 people" in m for m in warns(B.validate(tight, s, REG, max_hold=30)))
    long_run = plan([(i, i) for i in range(1, 9)], framing="wide")
    assert any("more than 5 wide shots in a row" in m for m in warns(B.validate(long_run, s, REG, min_hold=1, max_hold=30)))


def test_set_validation():
    bad = {"BG_ROOM": {"layout": "", "slots": [{"id": "a", "label": ""}, {"id": "a", "label": ""}],
                       "views": [{"id": "v", "label": "", "left_to_right": ["zzz"]}]},
           "BG_NOPE": {"layout": "x", "slots": [], "views": []}}
    msgs = " | ".join(f["msg"] for f in B.validate_sets(bad, REG))
    assert "slot ids must be present and different" in msgs and "lists a slot that is not defined" in msgs
    assert "BG_NOPE: not in the PLACES list" in msgs and "no layout sentence" in msgs
    noview = {"BG_ROOM": {"layout": "x", "slots": [{"id": "a", "label": ""}], "views": []}}
    assert any("no view" in m for m in errs(B.validate_sets(noview, REG)))
    assert B.validate_sets(SETS, REG) == []


def test_place_without_a_set_is_an_error_but_null_place_is_not():
    f = B.validate(plan([(1, 8)]), sents(8), REG, max_hold=30, sets={})
    assert any("has no set" in m for m in errs(f))
    assert not any("no set" in m for m in errs(B.validate(plan([(1, 8)], place=None), sents(8), REG,
                                                          max_hold=30, sets={})))


def test_positions_must_be_complete_known_and_single():
    s = sents(8)
    ok = placed([(1, 8)], [{"head": "CH_A"}], framing="wide")
    assert errs(B.validate(ok, s, REG, max_hold=30, sets=SETS)) == []
    nopos = placed([(1, 8)], [{}], who=[["CH_A"]], framing="wide")
    assert any("has no slot in positions" in m for m in errs(B.validate(nopos, s, REG, max_hold=30, sets=SETS)))
    bad_slot = placed([(1, 8)], [{"roof": "CH_A"}], framing="wide")
    assert any("slot 'roof' is not a slot of BG_ROOM" in m
               for m in errs(B.validate(bad_slot, s, REG, max_hold=30, sets=SETS)))
    twice = placed([(1, 8)], [{"head": "CH_A", "side": "CH_A"}], framing="wide")
    assert any("more than one slot" in m for m in errs(B.validate(twice, s, REG, max_hold=30, sets=SETS)))
    ghost = placed([(1, 8)], [{"head": "CH_A"}], who=[[]], framing="wide")
    assert any("has a slot but is not in 'who'" in m for m in errs(B.validate(ghost, s, REG, max_hold=30, sets=SETS)))
    view = placed([(1, 8)], [{"head": "CH_A"}], framing="wide")
    view[0]["shots"][0]["view"] = "nope"
    assert any("not a view of BG_ROOM" in m for m in errs(B.validate(view, s, REG, max_hold=30, sets=SETS)))


def test_changing_slot_needs_moved_and_scene_resets():
    s = sents(8)
    stay = placed([(1, 4), (5, 8)], [{"head": "CH_A"}, {"side": "CH_A"}], framing="wide")
    f = B.validate(stay, s, REG, max_hold=30, sets=SETS)
    assert any("changes from slot head to side but is not listed in 'moved'" in m for m in errs(f))
    moved = placed([(1, 4), (5, 8)], [{"head": "CH_A"}, {"side": "CH_A"}], [[], ["CH_A"]], framing="wide")
    assert errs(B.validate(moved, s, REG, max_hold=30, sets=SETS)) == []
    two_scenes = placed([(1, 8)], [{"head": "CH_A"}], framing="wide") + \
        placed([(9, 16)], [{"side": "CH_A"}], framing="wide")
    two_scenes[1]["id"] = "S02"
    two_scenes[1]["shots"][0]["id"] = "S02_01"
    assert errs(B.validate(two_scenes, sents(16), REG, max_hold=60, sets=SETS)) == []   # new scene: free to sit anywhere


def test_describe_placement_comes_from_the_view():
    st = SETS["BG_ROOM"]
    txt = B.describe_placement(st, None, {"head": "CH_A", "side": "CH_B"})
    assert txt == "side chair: CH_B (left of frame); head of the table: CH_A (right of frame)"
    assert B.describe_placement(st, "main", {"head": "CH_A"}) == "head of the table: CH_A"
    assert "doorway: CH_C" in B.describe_placement(st, None, {"door": "CH_C"})


def test_parse_reply_reads_sets_framing_positions_and_merge_keeps_first():
    reply = json.dumps({"sets": {"BG_ROOM": SETS["BG_ROOM"]},
                        "scenes": [{"place": "BG_ROOM", "shots": [
                            {"from": 1, "to": 2, "framing": "Wide", "view": "main", "action": "a",
                             "who": ["CH_A"], "positions": {"head": "CH_A"}, "moved": "CH_A"}]}]})
    scenes, sets = B.parse_reply(reply, with_sets=True)
    sh = scenes[0]["shots"][0]
    assert sh["framing"] == "wide" and sh["positions"] == {"head": "CH_A"} and sh["moved"] == ["CH_A"] \
        and sh["view"] == "main"
    assert sets["BG_ROOM"]["slots"][0]["id"] == "head"
    base = {"BG_ROOM": {"layout": "first", "slots": [], "views": []}}
    assert B.merge_sets(base, sets) == ["BG_ROOM"] and base["BG_ROOM"]["layout"] == "first"


def test_fix_can_add_a_missing_set():
    p = plan([(1, 8)], framing="wide")
    sets = {}
    new, problems = B.apply_fix(p, json.dumps({"fixes": [{"sets": {"BG_ROOM": SETS["BG_ROOM"]}}]}), sets=sets)
    assert problems == [] and "BG_ROOM" in sets
    _, problems = B.apply_fix(p, json.dumps({"fixes": [{"sets": {}}]}))      # no sets object given
    assert problems
    fp = B.build_fix_prompt(p, B.validate(p, sents(8), REG, max_hold=30, sets={}), sents(8), REG, sets={})
    assert "NO SET YET" in fp and "BG_ROOM" in fp


def test_names_get_their_ids():
    reg = {"families": {"CH_JOE": ["CH_JOE"], "OBJ_JOE_SEDAN": ["OBJ_JOE_SEDAN"],
                        "CH_GWEN_TOLLIVER": ["CH_GWEN_TOLLIVER"]},
           "refs": {"CH_JOE": {"kind": "CH", "description": "joe"},
                    "OBJ_JOE_SEDAN": {"kind": "OBJ", "description": "joe sedan"},
                    "CH_GWEN_TOLLIVER": {"kind": "CH", "description": "gwen tolliver"}}}
    t = B.tag_names("Joe backs Joe's sedan out; Gwen waves. CH_JOE stays.", reg)
    assert "Joe [CH_JOE] backs" in t
    assert "Joe's sedan [OBJ_JOE_SEDAN]" in t
    assert "Gwen [CH_GWEN_TOLLIVER]" in t
    assert t.endswith("CH_JOE stays.")


def test_short_name_needs_capital():
    reg = {"families": {"CH_SOCCER_DAD": ["CH_SOCCER_DAD"]},
           "refs": {"CH_SOCCER_DAD": {"kind": "CH", "description": "soccer dad"}}}
    assert B.tag_names("At the soccer game, Soccer starts.", reg) == "At the soccer game, Soccer [CH_SOCCER_DAD] starts."
    assert "[CH_SOCCER_DAD]" in B.tag_names("another soccer dad asks", reg)


def _seat_plan(n_seated, with_stand=True):
    slots = [{"id": "c1", "label": "first chair"}, {"id": "c2", "label": "second chair"}]
    if with_stand:
        slots.append({"id": "door", "label": "standing in the doorway"})
    sets = {"BG_X": {"layout": "x", "slots": slots, "views": []}}
    shots = [{"id": f"S01_{i + 1:02d}", "action": "talks", "positions": {"c1": "CH_A"}} for i in range(n_seated)]
    return [{"id": "S01", "place": "BG_X", "shots": shots}], sets


def test_long_run_of_seated_shots_is_an_error_naming_the_tail():
    scenes, sets = _seat_plan(9)
    f = B.seating_faults(scenes, sets)
    err = [x for x in f if x["level"] == "error"]
    assert len(err) == 1 and err[0]["shots"] == ["S01_07", "S01_08", "S01_09"]


def test_four_seated_shots_and_places_nobody_can_stand_in_are_fine():
    assert not [x for x in B.seating_faults(*_seat_plan(6)) if x["level"] == "error"]
    assert not [x for x in B.seating_faults(*_seat_plan(9, with_stand=False)) if x["level"] == "error"]


def test_a_standing_shot_breaks_the_run():
    scenes, sets = _seat_plan(8)
    scenes[0]["shots"][4]["positions"] = {"door": "CH_A"}
    assert not [x for x in B.seating_faults(scenes, sets) if x["level"] == "error"]


def test_a_new_place_needs_a_reference_sentence_and_a_proper_id():
    st = {"layout": "x", "slots": [], "views": []}
    msgs = lambda sets: " | ".join(f["msg"] for f in B.validate_sets(sets, REG))
    assert "not in the PLACES list" in msgs({"BG_STREET": dict(st)})
    assert "capital letters" in msgs({"BG_street": {**st, "new_ref": "an empty street"}})
    assert "at most" in msgs({"BG_STREET": {**st, "new_ref": "x" * 500}})
    assert not B.validate_sets({"BG_STREET": {**st, "new_ref": "an empty street"}}, REG)


def test_new_places_join_the_registry_and_scenes_may_use_them():
    sets = {"BG_STREET": {"layout": "x", "slots": [], "views": [], "new_ref": "an empty street"}}
    reg = B.add_new_places(REG, sets)
    assert reg["refs"]["BG_STREET"]["new_ref"] and "BG_STREET" in reg["families"]
    assert "BG_STREET" not in REG["refs"]                      # the original is untouched
    assert B.parse_sets({"sets": sets})["BG_STREET"]["new_ref"] == "an empty street"
    assert B.place_name("BG_MAIN_STREET_CROSSWALK") == "main street crosswalk"


def test_scene_with_people_and_no_place_is_an_error_naming_all_its_shots():
    scenes = [{"id": "S01", "place": None, "summary": "x", "status": "actual", "shots": [
        {"id": "S01_01", "from": 1, "to": 1, "framing": "wide", "action": "a", "who": ["CH_A"],
         "positions": {}, "moved": [], "objects": []}]}]
    sents = [{"id": 1, "text": "t", "start_ms": 0, "end_ms": 4000}]
    f = [x for x in B.validate(scenes, sents, REG, sets={}) if "no place" in x["msg"]]
    assert len(f) == 1 and f[0]["level"] == "error" and f[0]["shots"] == ["S01_01"] and f[0]["scenes"] == ["S01"]


def test_set_entries_that_are_not_objects_are_refused_and_positions_need_slots():
    import pytest
    with pytest.raises(ValueError):
        B.parse_sets({"sets": {"BG_X": {"layout": "x", "slots": ["a", "b"], "views": ["v"]}}})
    msgs = B.apply_fix([{"id": "S01", "shots": [{"id": "S01_01", "from": 1, "to": 1}]}],
                       '{"fixes": [{"sets": {"BG_X": {"slots": ["a"]}}}]}', sets={})[1]
    assert msgs and "must be an object" in msgs[0]
    scenes = [{"id": "S01", "place": "BG_X", "summary": "", "status": "actual", "shots": [
        {"id": "S01_01", "from": 1, "to": 1, "framing": "wide", "action": "a", "who": ["CH_A"],
         "positions": {"CH_A": "somewhere"}, "moved": [], "objects": []}]}]
    sets = {"BG_X": {"layout": "x", "slots": [], "views": []}}
    reg = {**REG, "refs": {**REG["refs"], "BG_X": {"kind": "BG", "description": "x"}}}
    f = B.validate(scenes, [{"id": 1, "text": "t", "start_ms": 0, "end_ms": 4000}], reg, sets=sets)
    assert any("has no slots" in x["msg"] for x in f)


def test_fix_lists_the_move_in_the_shot_after_the_replaced_block():
    def shot(i, pos):
        return {"id": f"S01_0{i}", "from": i, "to": i, "framing": "wide", "action": "a", "who": ["CH_A"],
                "positions": pos, "moved": [], "objects": []}
    scenes = [{"id": "S01", "place": "BG_X", "summary": "", "status": "actual",
               "shots": [shot(1, {"c1": "CH_A"}), shot(2, {"c1": "CH_A"})]}]
    reply = ('{"fixes": [{"replaces": ["S01_01"], "shots": [{"from": 1, "to": 1, "framing": "wide", "action": "a", '
             '"who": ["CH_A"], "positions": {"door": "CH_A"}, "moved": ["CH_A"], "objects": []}]}]}')
    notes: list = []
    new, problems = B.apply_fix(scenes, reply, notes=notes)
    assert not problems and new[0]["shots"][1]["moved"] == ["CH_A"] and notes
    assert "_fixed" not in new[0]["shots"][0]


def test_too_many_wide_shots_is_a_warning():
    s = sents(10)
    mostly_wide = plan([(i, i) for i in range(1, 11)], framing="wide")
    for sh in mostly_wide[0]["shots"][4:]:
        sh["framing"] = "medium"                                    # 4 wide of 10 = 40%
    assert any("4 of 10 shots are wide" in m for m in warns(B.validate(mostly_wide, s, REG, min_hold=1, max_hold=30)))
    for sh in mostly_wide[0]["shots"][2:4]:
        sh["framing"] = "medium"                                    # 2 wide of 10 = 20%
    assert not any("shots are wide" in m for m in warns(B.validate(mostly_wide, s, REG, min_hold=1, max_hold=30)))


def test_a_shot_needing_more_references_than_fit_is_an_error():
    s = sents(8)
    p = plan([(1, 8)])
    p[0]["shots"][0]["who"] = ["CH_A", "CH_A_OLD"]
    p[0]["shots"][0]["objects"] = ["OBJ_BOX"]
    assert any("needs 4 references" in m for m in errs(B.validate(p, s, REG, max_hold=30, max_refs=3)))
    assert not any("references" in m for m in errs(B.validate(p, s, REG, max_hold=30, max_refs=4)))
    assert not any("references" in m for m in errs(B.validate(p, s, REG, max_hold=30)))
