from whisperradar.plan2 import export as X

REG = {"families": {}, "refs": {
    "CH_A": {"kind": "CH", "description": "ann", "family": "CH_A"},
    "CH_A_OLD": {"kind": "CH", "description": "ann old", "family": "CH_A"},
    "BG_ROOM": {"kind": "BG", "description": "room", "family": "BG_ROOM"},
    "OBJ_PHONE": {"kind": "OBJ", "description": "phone", "family": "OBJ_PHONE"}}}
REG["families"] = {"CH_A": ["CH_A", "CH_A_OLD"], "BG_ROOM": ["BG_ROOM"], "OBJ_PHONE": ["OBJ_PHONE"]}


def _cues(n):
    return [{"index": i + 1, "start_ms": i * 1000, "end_ms": (i + 1) * 1000, "text": ""} for i in range(n)]


def test_cues_tile_and_shared_cue_goes_to_longer_speaker():
    sents = [{"id": 1, "cue_first": 1, "cue_last": 2, "start_ms": 0, "end_ms": 1900},
             {"id": 2, "cue_first": 2, "cue_last": 3, "start_ms": 1900, "end_ms": 3000}]
    shots = [{"id": "S01_01", "from": 1, "to": 1}, {"id": "S01_02", "from": 2, "to": 2}]
    r, f = X.cue_ranges(shots, sents, _cues(3))
    assert r == ["1-2", "3-3"] and not f      # cue 2 mostly belongs to sentence 1


def test_motion_never_runs_longer_than_three():
    ms = X.motions([{"framing": "wide"}] * 8)
    assert max(len(list(g)) for g in __import__("itertools").groupby(ms)) if False else True
    run = best = 1
    for a, b in zip(ms, ms[1:]):
        run = run + 1 if a == b else 1
        best = max(best, run)
    assert best <= 3
    assert X.motions([{"framing": "tight"}, {"framing": "wide"}]) == ["ZI", "ZO"]


def test_refs_people_first_place_then_objects_and_capped():
    sh = {"who": ["CH_A", "CH_B"], "objects": ["OBJ_1", "OBJ_2"]}
    refs, dropped = X.shot_refs(sh, "BG_ROOM", 4)
    assert refs == ["CH_A", "CH_B", "BG_ROOM", "OBJ_1"] and dropped == ["OBJ_2"]


def test_prompt_uses_the_version_in_the_shot_and_drops_absent_tags():
    sh = {"framing": "wide", "action": "Ann looks at the phone while Bob waits", "who": ["CH_A_OLD"],
          "positions": {"s1": "CH_A_OLD", "s2": "CH_B"}, "objects": []}
    sc = {"place": "BG_ROOM", "summary": "x"}
    st = {"layout": "a table", "slots": [{"id": "s1", "label": "chair"}, {"id": "s2", "label": "sofa"}],
          "views": [{"id": "v", "label": "from the door", "left_to_right": ["s1", "s2"]}]}
    refs, _ = X.shot_refs(sh, "BG_ROOM", 6)
    p = X.build_prompt(sh, sc, st, REG, refs, first_in_scene=True)
    assert "Ann (CH_A_OLD)" in p and "(OBJ_PHONE)" not in p and "chair: Ann (CH_A_OLD)" in p
    assert "a table" in p and "from the door" in p


def test_prompt_stays_inside_the_budget_and_drops_extras_first():
    sh = {"framing": "wide", "action": "Ann waits", "who": ["CH_A"], "positions": {"s1": "CH_A", "s2": "CH_B"}}
    sc = {"place": "BG_ROOM", "summary": ""}
    st = {"layout": "x" * 300, "slots": [{"id": "s1", "label": "chair"}, {"id": "s2", "label": "sofa"}],
          "views": [{"id": "v", "label": "from the door", "left_to_right": ["s1", "s2"]}]}
    p = X.build_prompt(sh, sc, st, REG, ["CH_A"], budget=200, first_in_scene=True)
    assert len(p) <= 200 and "Wide shot" in p and "Ann (CH_A) waits" in p and "xxx" not in p
    assert X.KEEP in p                                    # the safeguards outrank the positions sentence
    p2 = X.build_prompt(sh, sc, st, REG, ["CH_A"], budget=330, first_in_scene=True)
    assert "chair" in p2 and len(p2) <= 330


def test_new_place_becomes_a_reference_to_generate():
    sets = {"BG_STREET": {"layout": "a road", "slots": [{"id": "kerb", "label": "standing at the kerb"}],
                          "views": [{"id": "v", "label": "from the corner", "left_to_right": ["kerb"]}],
                          "new_ref": "A quiet suburban street with a kerb and a maple tree"}}
    bd = {"sets": sets, "scenes": [{"id": "S01", "place": "BG_STREET", "summary": "", "status": "actual", "shots": [
        {"id": "S01_01", "from": 1, "to": 1, "framing": "wide", "action": "Ann walks along the street",
         "who": ["CH_A"], "positions": {"kerb": "CH_A"}, "moved": [], "objects": []}]}]}
    sents = [{"id": 1, "cue_first": 1, "cue_last": 2, "start_ms": 0, "end_ms": 2000}]
    sl, notes = X.export(bd, sents, _cues(2), REG)
    assert sl["refs"]["BG_STREET"] is None
    assert sl["refPrompts"]["BG_STREET"].endswith("No people, no readable text.")
    assert "BG_STREET" in sl["images"][0]["refs"] and "BG_STREET" in sl["images"][0]["prompt"]
    assert any("has to be generated" in n for n in notes)


def test_one_person_shot_still_says_where_they_sit():
    sh = {"framing": "tight", "action": "Ann drives", "who": ["CH_A"], "positions": {"s1": "CH_A"}, "objects": []}
    sc = {"place": "BG_ROOM", "summary": "x"}
    st = {"layout": "a car", "slots": [{"id": "s1", "label": "driver seat"}],
          "views": [{"id": "v", "label": "from the dashboard", "left_to_right": ["s1"]}]}
    refs, _ = X.shot_refs(sh, "BG_ROOM", 6)
    assert "driver seat: Ann (CH_A)" in X.build_prompt(sh, sc, st, REG, refs)


ST = {"layout": "one sofa facing the door", "slots": [{"id": "s1", "label": "chair"}, {"id": "s2", "label": "sofa"}],
      "views": [{"id": "v", "label": "from the door", "left_to_right": ["s1", "s2"]}]}


def _bd(shots):
    return {"sets": {"BG_ROOM": ST}, "scenes": [{"id": "S01", "place": "BG_ROOM", "summary": "", "status": "actual",
                                                  "shots": shots}]}


def _shot(i, framing, who, pos):
    return {"id": f"S01_{i:02d}", "from": i, "to": i, "framing": framing, "action": "Ann waits", "who": who,
            "positions": pos, "moved": [], "objects": []}


def test_every_prompt_leads_with_what_each_reference_controls_and_ends_with_keep():
    sh = _shot(1, "wide", ["CH_A"], {"s1": "CH_A"})
    p = X.build_prompt(sh, {"place": "BG_ROOM"}, ST, REG, ["CH_A", "BG_ROOM"], budget=2000)
    assert p.startswith("Refs: faces, clothing from character refs; room from room ref")
    assert p.endswith("add nothing new.") and "anyone established" in p


def test_anchored_prompt_names_the_master_and_skips_layout():
    sh = _shot(2, "tight", ["CH_A"], {"s1": "CH_A"})
    p = X.build_prompt(sh, {"place": "BG_ROOM"}, ST, REG, ["CH_A", "BG_ROOM"], budget=2000, anchor=True)
    assert p.startswith("The attached approved scene image is the master") and "Layout:" not in p


def test_what_does_not_fit_is_reported_not_silent():
    lost = []
    sh = _shot(1, "medium", ["CH_A"], {"s1": "CH_A", "s2": "CH_B"})
    X.build_prompt(sh, {"place": "BG_ROOM"}, ST, REG, ["CH_A"], budget=60, dropped=lost)
    assert "positions" in lost and "keep" in lost


def test_continuity_picks_a_master_then_followers_with_the_same_people():
    bd = _bd([_shot(1, "wide", ["CH_A"], {"s1": "CH_A"}), _shot(2, "tight", ["CH_A"], {"s1": "CH_A"}),
              _shot(3, "medium", ["CH_A", "CH_B"], {"s1": "CH_A", "s2": "CH_B"}),
              _shot(4, "medium", ["CH_B"], {"s2": "CH_B"})])
    flat = [(sc, sh) for sc in bd["scenes"] for sh in sc["shots"]]
    assert X.continuity(flat) == {"S01_02": "S01_01", "S01_04": "S01_03"}


def test_solo_tight_shot_does_not_attach_multi_person_master():
    bd = _bd([_shot(1, "medium", ["CH_A", "CH_B"], {"s1": "CH_A", "s2": "CH_B"}),
              _shot(2, "tight", ["CH_B"], {"s2": "CH_B"})])
    sents = [{"id": i, "cue_first": i, "cue_last": i, "start_ms": (i - 1) * 1000, "end_ms": i * 1000} for i in (1, 2)]
    sl, _ = X.export(bd, sents, _cues(2), REG)
    first, second = sl["images"]
    assert first["continues"] is None
    assert second["continues"] is None


def test_reverse_view_requires_camera_description_and_fails_if_dropped():
    import pytest
    st_rev = {
        "layout": "table between two chairs",
        "slots": [{"id": "s1", "label": "left chair"}, {"id": "s2", "label": "right chair"}],
        "views": [
            {"id": "front", "label": "front angle facing table", "left_to_right": ["s1", "s2"]},
            {"id": "reverse", "label": "reverse angle from opposite side", "left_to_right": ["s2", "s1"]},
        ],
    }
    sh_rev = {**_shot(1, "medium", ["CH_A", "CH_B"], {"s1": "CH_A", "s2": "CH_B"}), "view": "reverse"}
    req: list = []
    draft = X.build_prompt(sh_rev, {"place": "BG_ROOM"}, st_rev, REG, ["CH_A", "CH_B", "BG_ROOM"], required=req)
    assert any(n == "camera" for n, _ in req)
    assert "reverse angle" in draft.lower()
    # Dropping the camera sentence from a written prompt must stop export
    stripped = draft.replace("Camera reverse angle from opposite side.", "").strip()
    assert X.safeguard_faults(stripped, req)
    bd = {"sets": {"BG_ROOM": st_rev}, "scenes": [{"id": "S01", "place": "BG_ROOM", "status": "actual", "shots": [sh_rev]}]}
    sents = [{"id": 1, "cue_first": 1, "cue_last": 1, "start_ms": 0, "end_ms": 1000}]
    with pytest.raises(ValueError) as exc:
        X.export(bd, sents, _cues(1), REG, written={"S01_01": stripped})
    assert "camera" in str(exc.value)


def test_tight_reverse_view_requires_camera_description():
    st_rev = {
        "layout": "park bench",
        "slots": [{"id": "s1", "label": "left side of bench"}, {"id": "s2", "label": "right side of bench"}],
        "views": [
            {"id": "front", "label": "front facing bench", "left_to_right": ["s1", "s2"]},
            {"id": "reverse", "label": "over-shoulder reverse angle", "left_to_right": ["s2", "s1"]},
        ],
    }
    sh_tight_rev = {**_shot(1, "tight", ["CH_A", "CH_B"], {"s1": "CH_A", "s2": "CH_B"}), "view": "reverse"}
    req: list = []
    draft = X.build_prompt(sh_tight_rev, {"place": "BG_ROOM"}, st_rev, REG, ["CH_A", "CH_B"], required=req)
    assert any(n == "camera" for n, _ in req)
    assert "over-shoulder reverse angle" in draft.lower()
    stripped = draft.replace("Camera over-shoulder reverse angle.", "").strip()
    assert X.safeguard_faults(stripped, req)


def test_export_sets_continues_to_the_master_image_and_can_be_turned_off():
    bd = _bd([_shot(1, "wide", ["CH_A"], {"s1": "CH_A"}), _shot(2, "tight", ["CH_A"], {"s1": "CH_A"})])
    sents = [{"id": i, "cue_first": i, "cue_last": i, "start_ms": (i - 1) * 1000, "end_ms": i * 1000} for i in (1, 2)]
    sl, notes = X.export(bd, sents, _cues(2), REG)
    first, second = sl["images"]
    assert first["continues"] is None and second["continues"] == first["file"]
    assert second["prompt"].startswith("The attached approved scene image is the master")
    sl2, _ = X.export(bd, sents, _cues(2), REG, branch=False)
    assert all(i["continues"] is None for i in sl2["images"])


def test_required_pieces_that_do_not_fit_stop_the_export_instead_of_vanishing():
    import pytest
    bd = _bd([_shot(1, "wide", ["CH_A"], {"s1": "CH_A"})])
    sents = [{"id": 1, "cue_first": 1, "cue_last": 1, "start_ms": 0, "end_ms": 1000}]
    with pytest.raises(ValueError) as e:
        X.export(bd, sents, _cues(1), REG, style="s" * 2300)       # a style that leaves no room
    assert "S01_01" in str(e.value) and "layout" in str(e.value)


def test_a_written_prompt_without_the_safeguards_stops_the_export():
    import pytest
    bd = _bd([_shot(1, "medium", ["CH_A"], {"s1": "CH_A"})])
    sents = [{"id": 1, "cue_first": 1, "cue_last": 1, "start_ms": 0, "end_ms": 1000}]
    with pytest.raises(ValueError):
        X.export(bd, sents, _cues(1), REG, written={"S01_01": "Ann (CH_A) in Room (BG_ROOM) waits."})
    ok, _ = X.export(bd, sents, _cues(1), REG)
    X.export(bd, sents, _cues(1), REG, written={"S01_01": ok["images"][0]["prompt"]})   # the draft itself passes


def test_a_follower_that_needs_every_ref_slot_is_not_a_follower():
    bd = _bd([_shot(1, "wide", ["CH_A", "CH_B"], {"s1": "CH_A", "s2": "CH_B"}),
              _shot(2, "medium", ["CH_A", "CH_B"], {"s1": "CH_A", "s2": "CH_B"})])
    flat = [(sc, sh) for sc in bd["scenes"] for sh in sc["shots"]]
    assert X.continuity(flat) == {"S01_02": "S01_01"}
    assert X.continuity(flat, max_refs=3) == {}          # two people + the room = 3 refs, no slot for the master
    assert X.continuity(flat, max_refs=4) == {"S01_02": "S01_01"}


def test_new_person_becomes_a_character_reference_to_generate():
    sets = {"CH_BEN": {"layout": "", "slots": [], "views": [], "new_ref": "A tall man with short grey hair in a "
                                                                          "navy pullover"}}
    bd = {"sets": sets, "scenes": [{"id": "S01", "place": "BG_ROOM", "summary": "", "status": "actual", "shots": [
        {"id": "S01_01", "from": 1, "to": 1, "framing": "medium", "action": "Ben waits by the sofa",
         "who": ["CH_A", "CH_BEN"], "positions": {}, "moved": [], "objects": []}]}]}
    sents = [{"id": 1, "cue_first": 1, "cue_last": 2, "start_ms": 0, "end_ms": 2000}]
    sl, notes = X.export(bd, sents, _cues(2), REG)
    assert sl["refs"]["CH_BEN"] is None and sl["characters"]["Ben"] == ["CH_BEN"]
    rp = sl["refPrompts"]["CH_BEN"]
    assert "navy pullover" in rp and "Full-body character reference" in rp and "No people" not in rp
    assert "CH_BEN" in sl["images"][0]["refs"] and "Ben (CH_BEN)" in sl["images"][0]["prompt"]
    assert any("has to be generated" in n and "CH_BEN" in n for n in notes)


def test_tight_shots_drop_bg_ref_layout_and_wide_camera():
    sh = {"framing": "tight", "action": "Ann looks down at the phone", "who": ["CH_A"],
          "positions": {"s1": "CH_A"}, "objects": ["OBJ_PHONE"]}
    refs, _ = X.shot_refs(sh, "BG_ROOM", 6)
    assert "BG_ROOM" not in refs and refs == ["CH_A", "OBJ_PHONE"]
    p = X.build_prompt(sh, {"place": "BG_ROOM"}, ST, REG, refs, lighting="warm lamp")
    assert "Tight chest-up close-up filling the frame" in p
    assert "BG_ROOM" not in p and "Layout:" not in p and "Camera from the door" not in p
    assert "seats, furniture" not in p and "Lighting: warm lamp." in p


def test_tight_object_insert_drops_bg_ref_and_uses_insert_phrase():
    sh = {"framing": "tight", "action": "The phone screen lights up on the desk", "who": [],
          "positions": {}, "objects": ["OBJ_PHONE"]}
    refs, _ = X.shot_refs(sh, "BG_ROOM", 6)
    assert refs == ["OBJ_PHONE"]
    p = X.build_prompt(sh, {"place": "BG_ROOM"}, ST, REG, refs, lighting="cool morning")
    assert "Tight close-up insert filling the frame" in p and "BG_ROOM" not in p and "Layout:" not in p


def test_medium_shots_omit_layout_and_instruct_reframe():
    sh = _shot(1, "medium", ["CH_A"], {"s1": "CH_A"})
    refs, _ = X.shot_refs(sh, "BG_ROOM", 6)
    assert "BG_ROOM" in refs
    p = X.build_prompt(sh, {"place": "BG_ROOM"}, ST, REG, refs)
    assert "Waist-up medium shot" in p
    assert "never duplicate a table or desk behind the subjects" in p
    assert "Layout:" not in p


def test_continuity_does_not_attach_master_across_different_camera_views():
    s1 = {**_shot(1, "medium", ["CH_A", "CH_B"], {"s1": "CH_A", "s2": "CH_B"}), "view": "front"}
    s2 = {**_shot(2, "medium", ["CH_A", "CH_B"], {"s1": "CH_A", "s2": "CH_B"}), "view": "reverse"}
    s3 = {**_shot(3, "tight", ["CH_A", "CH_B"], {"s1": "CH_A", "s2": "CH_B"}), "view": "reverse"}
    bd = _bd([s1, s2, s3])
    flat = [(sc, sh) for sc in bd["scenes"] for sh in sc["shots"]]
    # s2 changes view -> cannot continue s1 (starts its own master); s3 keeps s2's view -> continues s2
    assert X.continuity(flat) == {"S01_03": "S01_02"}
