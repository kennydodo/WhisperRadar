import json

import pytest

from whisperradar.plan2 import run as R, stage as S

SCRIPT = "First thing happens here. Second thing happens now.\n\nThird thing follows soon. Fourth thing ends it.\n"
SRT = "".join(f"{i}\n00:00:{3*(i-1):02d},000 --> 00:00:{3*i:02d},000\n{t}\n\n" for i, t in enumerate(
    ["first thing happens here", "second thing happens now", "third thing follows soon", "fourth thing ends it"], 1))
SET = {"BG_ROOM": {"layout": "one table", "slots": [{"id": "s1", "label": "chair"}],
                   "views": [{"id": "v", "label": "front", "left_to_right": ["s1"]}]}}


def _prod(p):
    (p / "script.md").write_text(SCRIPT); (p / "subtitles.srt").write_text(SRT); (p / "style.md").write_text("flat\n")
    (p / "refs").mkdir()
    for n in ("CH_A.png", "BG_ROOM.png"):
        (p / "refs" / n).write_bytes(b"x")
    return p


def fake(name, prompt):
    shot = lambda a, b: {"from": a, "to": b, "framing": "wide", "action": "a", "who": ["CH_A"],
                         "positions": {"s1": "CH_A"}}
    if name == "chunk_01":
        return json.dumps({"sets": SET, "scenes": [{"place": "BG_ROOM", "summary": "s", "shots": [shot(1, 4)]}]})
    import re
    if name.startswith("review_group_"):
        ids = re.findall(r"^(S\d+_\d+)\n  narration:", prompt, re.M)
        return json.dumps({"review": [{"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True, "narration_ok": True, "note": ""} for i in ids]})
    rows = re.findall(r"^(S\d+_\d+) \[(?:.*\n)*?  draft: (.*)$", prompt, re.M)
    return json.dumps({"prompts": [{"id": i, "prompt": d} for i, d in rows]})


def test_settings_use_the_plan_cap_and_the_refs_setting():
    class P: min_hold = 3.0; max_hold = None; allowed = None
    s = S.settings_for(P(), {"max_hold": 9}, max_refs=4)
    assert (s.min_hold, s.max_hold, s.max_refs) == (3.0, 9.0, 4)


def test_run_in_writes_only_under_plan_v2(tmp_path):
    prod = _prod(tmp_path)
    before = {p.name for p in prod.iterdir()}
    res = S.run_in(prod, fake, R.Settings(max_hold=12), log=lambda m: None)
    assert res["status"] == "done"
    assert (prod / "plan_v2" / "shotlist.json").is_file()
    assert {p.name for p in prod.iterdir()} == before | {"plan_v2"}     # the production's own files untouched


def test_stop_between_prompts(tmp_path):
    prod = _prod(tmp_path)
    with pytest.raises(S.Stopped):
        S.run_in(prod, fake, R.Settings(max_hold=12), log=lambda m: None, should_stop=lambda: True)
