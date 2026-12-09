"""plan2 step 3a: registry and variant timeline. Synthetic names only."""
import json

from whisperradar.plan2 import registry as R


def _production(tmp_path, names, catalog=None):
    refs = tmp_path / "refs"
    refs.mkdir()
    for n in names:
        (refs / n).write_bytes(b"x")
    if catalog is not None:
        (tmp_path / "refs_catalog.json").write_text(json.dumps({"version": 1, "refs": catalog}))
    return tmp_path


def test_kinds_files_and_families(tmp_path):
    p = _production(tmp_path, ["CH_A.png", "CH_A_YOUNG.png", "CH_B.jpg", "BG_ROOM.png",
                               "BG_ROOM_EMPTY.png", "OBJ_BOX.png", "PRESENTER.png"])
    reg = R.build(p)
    assert reg["refs"]["CH_B"]["file"] == "refs/CH_B.jpg"
    assert reg["refs"]["CH_A_YOUNG"]["family"] == "CH_A"
    assert reg["refs"]["BG_ROOM_EMPTY"]["family"] == "BG_ROOM"
    assert reg["families"]["CH_A"] == ["CH_A", "CH_A_YOUNG"]
    assert R.multi_variant_families(reg) == ["BG_ROOM", "CH_A"]
    assert reg["refs"]["PRESENTER"]["kind"] == "other" and reg["refs"]["PRESENTER"]["always"]
    assert any(f["id"] == "PRESENTER" for f in reg["faults"])


def test_kinds_do_not_mix_in_a_family(tmp_path):
    p = _production(tmp_path, ["CH_X.png", "OBJ_X_PHONE.png", "OBJ_X.png"])
    reg = R.build(p)
    assert reg["refs"]["OBJ_X_PHONE"]["family"] == "OBJ_X"
    assert reg["refs"]["CH_X"]["family"] == "CH_X"


def test_descriptions_from_catalog_or_derived(tmp_path):
    p = _production(tmp_path, ["CH_A.png", "OBJ_COIN_JAR.png"],
                    catalog={"CH_A": {"description": "a tall person"}})
    reg = R.build(p)
    assert reg["refs"]["CH_A"]["description"] == "a tall person"
    assert reg["refs"]["OBJ_COIN_JAR"]["description"] == "coin jar"


def test_no_refs_folder_and_missing_file_are_reported_not_raised(tmp_path):
    assert R.build(tmp_path)["faults"][0]["level"] == "error"
    q = tmp_path / "q"
    q.mkdir()
    p = _production(q, ["CH_A.png"], catalog={"CH_GONE": {}})
    reg = R.build(p)
    assert any(f["id"] == "CH_GONE" for f in reg["faults"])


def test_single_ref_family_needs_no_timeline(tmp_path):
    reg = R.build(_production(tmp_path, ["CH_A.png"]))
    assert R.validate_stages(reg, {}) == []
    assert R.resolve(reg, {}, "CH_A", 50) == "CH_A"


def test_timeline_is_sticky_with_scene_override(tmp_path):
    reg = R.build(_production(tmp_path, ["CH_A.png", "CH_A_1.png", "CH_A_2.png"]))
    stages = {"CH_A": [{"from": 10, "variant": "CH_A_1"}, {"from": 40, "variant": "CH_A_2"},
                       {"scene": "S9", "variant": "CH_A"}]}
    assert R.validate_stages(reg, stages) == []
    assert R.resolve(reg, stages, "CH_A", 5) == "CH_A"           # before the first entry
    assert R.resolve(reg, stages, "CH_A", 10) == "CH_A_1"
    assert R.resolve(reg, stages, "CH_A", 39) == "CH_A_1"        # sticky
    assert R.resolve(reg, stages, "CH_A_1", 99) == "CH_A_2"      # any member resolves the family
    assert R.resolve(reg, stages, "CH_A", 99, scene="S9") == "CH_A"


def test_validate_stages_names_the_problem(tmp_path):
    reg = R.build(_production(tmp_path, ["CH_A.png", "CH_A_1.png", "CH_B.png", "CH_B_1.png"]))
    faults = R.validate_stages(reg, {
        "CH_A": [{"from": 10, "variant": "CH_ZZ"}, {"from": 5, "variant": "CH_A_1"}],
        "CH_NOPE": [{"from": 1, "variant": "CH_NOPE"}]})
    msgs = " | ".join(f["msg"] for f in faults)
    assert "CH_ZZ" in msgs and "not after the previous" in msgs and "not in the registry" in msgs
    warn = [f for f in faults if f["level"] == "warning"]
    assert [w["id"] for w in warn] == ["CH_B"]                    # several variants, no timeline


def test_write_and_cli(tmp_path, capsys):
    p = _production(tmp_path, ["CH_A.png"])
    assert R.main([str(p)]) == 0
    assert json.loads((p / "plan_v2" / "registry.json").read_text())["refs"]["CH_A"]["kind"] == "CH"


def test_separate_ids_become_their_own_family(tmp_path):
    p = _production(tmp_path, ["OBJ_PHONE.png", "OBJ_PHONE_B.png"])
    assert R.build(p)["refs"]["OBJ_PHONE_B"]["family"] == "OBJ_PHONE"
    reg = R.build(p, separate=["OBJ_PHONE_B"])
    assert reg["refs"]["OBJ_PHONE_B"]["family"] == "OBJ_PHONE_B"
    assert R.multi_variant_families(reg) == []
    assert R.validate_stages(reg, {"_separate": ["OBJ_PHONE_B"]}) == []
