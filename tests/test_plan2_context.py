"""Purpose, lighting, background people, props, seat attribution, version timeline and review: the
checks that keep the approved facts alive from the plan to the final prompt. Offline only."""
import json

from whisperradar.plan2 import breakdown as B, export as X, writer as W

REG = {"families": {"CH_JOE": ["CH_JOE"], "CH_LEON": ["CH_LEON", "CH_LEON_CHILD"], "BG_CAR": ["BG_CAR"],
                    "BG_DINER": ["BG_DINER"], "OBJ_CHECK": ["OBJ_CHECK"]},
       "refs": {"CH_JOE": {"kind": "CH", "description": "Joe, grey cardigan", "family": "CH_JOE"},
                "CH_LEON": {"kind": "CH", "description": "Leon, adult, navy coat", "family": "CH_LEON"},
                "CH_LEON_CHILD": {"kind": "CH", "description": "Leon as a boy, red jumper", "family": "CH_LEON"},
                "BG_CAR": {"kind": "BG", "description": "car", "family": "BG_CAR"},
                "BG_DINER": {"kind": "BG", "description": "diner", "family": "BG_DINER"},
                "OBJ_CHECK": {"kind": "OBJ", "description": "a check", "family": "OBJ_CHECK"}}}
CAR = {"layout": "a sedan, two front seats", "lighting": "grey morning light",
       "slots": [{"id": "driver", "label": "driver seat"}, {"id": "pass", "label": "passenger seat"}],
       "views": [{"id": "v", "label": "from the dashboard", "left_to_right": ["pass", "driver"]}]}
BENCH = {"layout": "a booth with two benches facing each other",
         "slots": [{"id": "near", "label": "near bench"}, {"id": "far", "label": "far bench"}],
         "views": [{"id": "v", "label": "from the aisle", "left_to_right": ["near", "far"]}]}


# ---- seats: each person tied to their own seat -----------------------------------------
SEATS = [("driver seat", "CH_JOE"), ("passenger seat", "CH_LEON")]


def test_correct_seats_in_several_sentence_shapes_pass():
    for ok in ("Joe (CH_JOE) sits in the driver seat and Leon (CH_LEON) in the passenger seat.",
               "In the passenger seat, Leon (CH_LEON); in the driver seat, Joe (CH_JOE).",
               "Joe (CH_JOE), in the driver seat, glances at Leon (CH_LEON) in the passenger seat.".replace(
                   " glances at", ","),
               "Positions: driver seat: Joe (CH_JOE); passenger seat: Leon (CH_LEON)."):
        assert not W.seat_faults(ok, SEATS), ok


def test_swapped_driver_and_passenger_fail_even_though_every_word_is_present():
    for bad in ("Joe (CH_JOE) sits in the passenger seat and Leon (CH_LEON) in the driver seat.",
                "The driver seat holds Leon (CH_LEON), while Joe (CH_JOE) rides in the passenger seat."):
        f = W.seat_faults(bad, SEATS)
        assert f and any("belongs to" in x for x in f), bad


def test_two_people_in_one_seat_phrase_is_ambiguous_and_fails():
    f = W.seat_faults("Joe (CH_JOE) and Leon (CH_LEON) sit in the driver seat and passenger seat.", SEATS)
    assert f and any("belongs to" in x for x in f)


def test_opposing_benches_are_told_apart():
    seats = [("near bench", "CH_JOE"), ("far bench", "CH_LEON")]
    assert not W.seat_faults("Joe (CH_JOE) on the near bench, Leon (CH_LEON) on the far bench.", seats)
    assert W.seat_faults("Joe (CH_JOE) on the far bench, Leon (CH_LEON) on the near bench.", seats)
    assert W.seat_faults("Joe (CH_JOE) sits facing Leon (CH_LEON) across the table.", seats)   # no seat named at all


def test_a_seat_with_a_pronoun_and_no_name_is_not_accepted():
    assert W.seat_faults("Joe (CH_JOE) smiles. He sits in the driver seat.", [("driver seat", "CH_JOE")])


# ---- the plan: purpose, props, version timeline ----------------------------------------
def _sh(i, a, b, who, pos, **kw):
    return {"id": f"S01_{i:02d}", "from": a, "to": b, "framing": "medium", "action": "Joe hands the check back",
            "who": who, "positions": pos, "moved": [], "objects": [], **kw}


def _faults(shots, **kw):
    sents = [{"id": i, "text": "x", "start_ms": (i - 1) * 3000, "end_ms": i * 3000} for i in range(1, 7)]
    sc = {"id": "S01", "place": "BG_CAR", "summary": "", "status": "actual", "shots": shots}
    return B.validate([sc], sents, REG, sets={"BG_CAR": {**CAR}}, min_hold=1, max_hold=20, **kw)


def test_a_mood_is_not_a_purpose_and_a_visible_decision_is():
    vague = _faults([_sh(1, 1, 6, ["CH_JOE"], {"driver": "CH_JOE"}, purpose="make it emotional")])
    good = _faults([_sh(1, 1, 6, ["CH_JOE"], {"driver": "CH_JOE"}, purpose="show Joe returning the check to Leon")])
    assert any("mood" in f["msg"] for f in vague) and not any("purpose" in f["msg"] for f in good)
    assert any("no purpose" in f["msg"] for f in _faults([_sh(1, 1, 6, ["CH_JOE"], {"driver": "CH_JOE"})]))


def test_props_must_be_objects_of_the_shot():
    f = _faults([_sh(1, 1, 6, ["CH_JOE"], {"driver": "CH_JOE"}, purpose="show the check changing hands",
                     props={"OBJ_CHECK": "held by Joe"})])
    assert any("props names OBJ_CHECK" in x["msg"] for x in f)


STAGES = {"CH_LEON": [{"variant": "CH_LEON_CHILD", "from": 1}, {"variant": "CH_LEON", "from": 4}]}


def test_adult_leon_in_a_child_moment_is_an_error_and_the_right_version_passes():
    wrong = _faults([_sh(1, 1, 3, ["CH_LEON"], {"driver": "CH_LEON"}, action="Leon grips the wheel", purpose="show Leon at the wheel as a boy"),
                     _sh(2, 4, 6, ["CH_LEON"], {"driver": "CH_LEON"}, action="Leon grips the wheel", purpose="show Leon at the wheel today")],
                    stages=STAGES)
    assert [f["shots"][0] for f in wrong if f["level"] == "error"] == ["S01_01"]
    assert "CH_LEON_CHILD" in [f for f in wrong if f["level"] == "error"][0]["msg"]
    right = _faults([_sh(1, 1, 3, ["CH_LEON_CHILD"], {"driver": "CH_LEON_CHILD"}, action="Leon grips the wheel", purpose="show Leon at the wheel"),
                     _sh(2, 4, 6, ["CH_LEON"], {"driver": "CH_LEON"}, action="Leon grips the wheel", purpose="show Leon at the wheel today")],
                    stages=STAGES)
    assert not [f for f in right if f["level"] == "error"]


def test_a_shot_that_spans_a_version_change_must_be_split():
    f = _faults([_sh(1, 2, 5, ["CH_LEON_CHILD"], {"driver": "CH_LEON_CHILD"}, purpose="show Leon at the wheel")],
                stages=STAGES)
    assert any("changes version" in x["msg"] for x in f)


def test_the_planner_is_told_the_timeline():
    t = B.describe_timeline(REG, STAGES)
    assert "CH_LEON_CHILD (from sentence 1)" in t and "never swap an adult for a child" in t
    assert "no timeline given" in B.describe_timeline(REG, {})


def test_a_scene_override_in_the_timeline_wins():
    from whisperradar.plan2 import registry as R
    st = {"CH_LEON": [{"variant": "CH_LEON_CHILD", "from": 1}, {"variant": "CH_LEON", "scene": "S01"}]}
    assert R.resolve(REG, st, "CH_LEON_CHILD", 2, "S01") == "CH_LEON"


# ---- export: lighting per scene, background people, tighter crops --------------------------
def _scene(**kw):
    return {"id": "S01", "place": "BG_DINER", "summary": "", "status": "actual", **kw}


def test_lighting_belongs_to_the_scene_and_a_place_default_is_only_a_default():
    assert X.scene_lighting(_scene(lighting="night, neon sign"), {"lighting": "morning daylight"}) == "night, neon sign"
    assert X.scene_lighting(_scene(), {"lighting": "morning daylight"}) == "morning daylight"
    assert X.scene_lighting(_scene(), {}) == ""          # nothing is invented: no default colour, no "crisis blue"


def test_a_tighter_crop_keeps_the_background_people_and_the_furniture():
    st = {**BENCH}
    # Wide keeps both Layout and Background; tight drops them to prevent Nano Banana zooming out
    sh_wide = {"framing": "wide", "action": "Joe pushes the check away", "who": ["CH_JOE"], "positions": {"near": "CH_JOE"}}
    req_w = []
    pw = X.build_prompt(sh_wide, _scene(), st, REG, ["CH_JOE", "BG_DINER"], budget=2000, lighting="night",
                        background="two customers at the far table", required=req_w)
    assert "Background, wherever it falls in frame: two customers at the far table." in pw
    assert "Layout: a booth" in pw and "anyone established" in pw and "Lighting: night." in pw
    assert "background" in dict(req_w) and "layout" in dict(req_w)

    sh_tight = {"framing": "tight", "action": "Joe pushes the check away", "who": ["CH_JOE"], "positions": {"near": "CH_JOE"}}
    req_t = []
    pt = X.build_prompt(sh_tight, _scene(), st, REG, ["CH_JOE"], budget=2000, lighting="night",
                        background="two customers at the far table", required=req_t)
    assert "Layout:" not in pt and "Background" not in pt and "Lighting: night." in pt


def test_background_people_that_do_not_fit_stop_the_export():
    import pytest
    sh = {"id": "S01_01", "from": 1, "to": 1, "framing": "medium", "action": "Joe pushes the check away",
          "who": ["CH_JOE"], "positions": {"near": "CH_JOE"}, "moved": [], "objects": []}
    bd = {"sets": {"BG_DINER": BENCH}, "scenes": [_scene(background="two customers at the far table", shots=[sh])]}
    sents = [{"id": 1, "cue_first": 1, "cue_last": 1, "start_ms": 0, "end_ms": 1000}]
    cues = [{"index": 1, "start_ms": 0, "end_ms": 1000, "text": ""}]
    with pytest.raises(ValueError) as e:
        X.export(bd, sents, cues, REG, style="s" * 2250)
    assert "background" in str(e.value)


def test_nothing_is_added_when_the_plan_gives_no_lighting_or_background():
    sh = {"framing": "medium", "action": "Joe waits", "who": ["CH_JOE"], "positions": {"near": "CH_JOE"}}
    p = X.build_prompt(sh, _scene(), BENCH, REG, ["CH_JOE", "BG_DINER"], budget=2000)
    assert "Lighting:" not in p and "Background" not in p


# ---- writer: the same grounding in the first prompt, the fix and the review ---------------
def _item(**facts):
    base = {"purpose": "show Joe returning the check", "action": "Joe hands the check back to Leon", "framing": "medium",
            "people": [("CH_JOE", "Joe", "Joe, grey cardigan"), ("CH_LEON", "Leon", "Leon, adult, navy coat")],
            "positions": "driver seat: Joe (CH_JOE); passenger seat: Leon (CH_LEON)", "layout": "a sedan",
            "lighting": "grey morning light", "background": None, "props": {"OBJ_CHECK": "held by Joe, uncrumpled"},
            "objects": [("OBJ_CHECK", "check")]}
    base.update(facts)
    return {"id": "S01_01", "refs": ["CH_JOE", "CH_LEON", "OBJ_CHECK", "BG_CAR"], "shot": {"framing": "medium"},
            "narration": "Joe gave the check back.", "draft": "d", "facts": base, "names": {}, "place_title": ""}


def test_first_prompt_fix_prompt_and_review_all_carry_the_approved_facts():
    it = _item()
    for text in (W.build_prompt([it], 600), W.build_fix_prompt([it], {"S01_01": "bad"}, {"S01_01": ["x"]}, 600),
                 W.build_review_prompt([it], {"S01_01": "p"})):
        for fact in ("Joe hands the check back to Leon", "grey cardigan", "navy coat", "grey morning light",
                     "OBJ_CHECK: held by Joe, uncrumpled", "driver seat: Joe (CH_JOE)", "show Joe returning the check"):
            assert fact in text, fact


def test_missing_facts_are_flagged_not_invented():
    it = _item(lighting=None, props=None, purpose=None, layout=None)
    t = W.context_block(it)
    assert "lighting: not given" in t and "props: not given" in t and "purpose: not given" in t
    assert "established background people: none stated (add nobody)" in t


def test_review_is_separate_and_never_approves():
    ok = json.dumps({"review": [{"id": "S01_01", "roles_ok": True, "seats_ok": True, "action_ok": True, "narration_ok": True}]})
    bad = json.dumps({"review": [{"id": "S01_01", "roles_ok": False, "seats_ok": True, "action_ok": True, "narration_ok": True,
                                  "note": "Leon hands the check, not Joe"}]})
    assert W.parse_review(ok) == {}
    assert "roles not ok: Leon hands the check" in W.parse_review(bad)["S01_01"][0]


def test_rule_checks_do_not_claim_to_catch_a_reversed_action():
    # "Leon hands the check to Joe" instead of "Joe hands the check to Leon": every rule check passes,
    # which is exactly why the review prompt and the export note exist
    it = {**_item(), "required": [], "seats": [("driver seat", "CH_JOE"), ("passenger seat", "CH_LEON")]}
    text = ("Leon (CH_LEON) in the passenger seat hands the check (OBJ_CHECK) to Joe (CH_JOE) in the driver seat, "
            "in the car (BG_CAR).")
    assert not W.check_prompt(it, text, 600)
    bd = {"sets": {"BG_CAR": CAR}, "scenes": [{"id": "S01", "place": "BG_CAR", "summary": "", "status": "actual",
                                                "shots": [_sh(1, 1, 1, ["CH_JOE"], {"driver": "CH_JOE"})]}]}
    sl, notes = X.export(bd, [{"id": 1, "cue_first": 1, "cue_last": 1, "start_ms": 0, "end_ms": 1000}],
                         [{"index": 1, "start_ms": 0, "end_ms": 1000, "text": ""}], REG)
    assert any("do not confirm that the right person does the right action" in n for n in notes)


# ---- anchoring is not reuse ---------------------------------------------------------------
def test_an_anchored_shot_is_a_new_image_never_the_same_file():
    sh1 = _sh(1, 1, 1, ["CH_JOE"], {"driver": "CH_JOE"}, framing="wide")
    sh2 = _sh(2, 2, 2, ["CH_JOE"], {"driver": "CH_JOE"}, framing="tight")
    bd = {"sets": {"BG_CAR": CAR}, "scenes": [{"id": "S01", "place": "BG_CAR", "summary": "", "status": "actual",
                                                "shots": [sh1, sh2]}]}
    sents = [{"id": i, "cue_first": i, "cue_last": i, "start_ms": (i - 1) * 1000, "end_ms": i * 1000} for i in (1, 2)]
    cues = [{"index": i, "start_ms": (i - 1) * 1000, "end_ms": i * 1000, "text": ""} for i in (1, 2)]
    sl, _ = X.export(bd, sents, cues, REG)
    files = [i["file"] for i in sl["images"]]
    assert len(set(files)) == 2 and sl["images"][1]["continues"] == files[0]
    assert sl["images"][1]["file"] != sl["images"][1]["continues"]
    off, _ = X.export(bd, sents, cues, REG, branch=False)
    assert all(i["continues"] is None for i in off["images"])


def test_alternative_sentence_shapes_cannot_hide_a_swap():
    assert W.seat_faults("Joe (CH_JOE) hands the check to Leon (CH_LEON) in the driver seat.", SEATS)
    assert W.seat_faults("Joe (CH_JOE) sits in the passenger seat beside Leon (CH_LEON) in the driver seat.", SEATS)
    assert not W.seat_faults("Joe (CH_JOE) in the driver seat hands the check to Leon (CH_LEON) in the passenger seat.",
                             SEATS)
    assert not W.seat_faults("Leon (CH_LEON) in the passenger seat hands the check to Joe (CH_JOE) in the driver seat.",
                             SEATS)
