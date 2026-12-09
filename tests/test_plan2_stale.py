from whisperradar.plan2 import stale


def test_only_existing_images_of_changed_shots_are_listed(tmp_path):
    img = tmp_path / "images"
    img.mkdir()
    for n in ("S01_01_SCN_ZO.png", "S01_02_SCN_ZI.png", "S09_01_SCN_ZO.png", "S99_01_SCN_ZO.png"):
        (img / n).write_bytes(b"x")
    old = {"images": [{"file": "S01_01_SCN_ZO.png", "prompt": "a", "refs": ["CH_A"]},
                      {"file": "S01_02_SCN_ZI.png", "prompt": "b", "refs": ["CH_A"]},
                      {"file": "S09_01_SCN_ZO.png", "prompt": "c", "refs": []}]}
    new = {"images": [{"file": "S01_01_SCN_ZO.png", "prompt": "a", "refs": ["CH_A"]},      # same: keep
                      {"file": "S01_02_SCN_ZI.png", "prompt": "b changed", "refs": ["CH_A"]}]}   # changed; S09 gone
    assert stale.stale_images(old, new, img) == ["S01_02_SCN_ZI.png", "S09_01_SCN_ZO.png"]
    assert stale.stale_images(None, new, img) == [] and stale.stale_images(old, new, tmp_path / "none") == []


def test_a_new_style_and_flow_images_are_counted(tmp_path):
    img, flow = tmp_path / "images", tmp_path / "flow_images"
    img.mkdir(); flow.mkdir()
    (flow / "S01_01_SCN_ZO_2k.png").write_bytes(b"x")          # a FlowBatch tier file, not yet adopted
    (img / "S01_02_SCN_ZI.png").write_bytes(b"x")
    shots = [{"file": "S01_01_SCN_ZO.png", "prompt": "a", "refs": []}, {"file": "S01_02_SCN_ZI.png", "prompt": "b", "refs": []}]
    old, same = {"style": "flat", "images": shots}, {"style": "flat", "images": shots}
    assert stale.stale_images(old, same, img, flow) == []
    assert stale.stale_images(old, {**same, "style": "painted"}, img, flow) == ["S01_01_SCN_ZO.png", "S01_02_SCN_ZI.png"]
