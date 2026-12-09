"""plan2 helper CLI: the whole loop on a tiny synthetic production."""
import json

from whisperradar.plan2 import cli

SCRIPT = "First thing happens here. Second thing happens now.\n\nThird thing follows soon. Fourth thing ends it.\n"
SRT = """1
00:00:00,000 --> 00:00:03,000
first thing happens here

2
00:00:03,000 --> 00:00:06,000
second thing happens now

3
00:00:06,000 --> 00:00:09,000
third thing follows soon

4
00:00:09,000 --> 00:00:12,000
fourth thing ends it
"""


def _prod(tmp_path):
    (tmp_path / "script.md").write_text(SCRIPT)
    (tmp_path / "subtitles.srt").write_text(SRT)
    (tmp_path / "style.md").write_text("flat 2D\n")
    (tmp_path / "refs").mkdir()
    for n in ("CH_A.png", "BG_ROOM.png", "OBJ_BOX.png"):
        (tmp_path / "refs" / n).write_bytes(b"x")
    return tmp_path


def _run(*args):
    return cli.main([str(a) for a in args])


def test_full_loop_with_a_fix(tmp_path, capsys):
    prod = _prod(tmp_path)
    out = tmp_path / "work"
    assert _run("prompt", prod, "--chunk", 1, "--out", out) == 0
    prompt = (out / "prompts" / "breakdown_chunk_01.txt").read_text()
    assert "[1] (3.0s) First thing happens here." in prompt and "CH_A" in prompt
    assert "00:00" not in prompt                                   # no SRT timestamps in the prompt

    bad = {"sets": {"BG_ROOM": {"layout": "one table", "slots": [{"id": "s1", "label": "chair"}],
                                "views": [{"id": "v", "label": "front", "left_to_right": ["s1"]}]}},
           "scenes": [{"place": "BG_ROOM", "summary": "s", "shots": [
               {"from": 1, "to": 2, "framing": "wide", "action": "a", "who": ["CH_A"], "positions": {"s1": "CH_A"}},
               {"from": 4, "to": 4, "framing": "medium", "action": "c", "who": ["CH_A"], "positions": {"s1": "CH_A"}}]}]}
    (tmp_path / "reply.txt").write_text("Here:\n```json\n" + json.dumps(bad) + "\n```")
    assert _run("check", prod, "--chunk", 1, tmp_path / "reply.txt", "--out", out, "--max-hold", 12) == 1
    fp = (out / "prompts" / "fix_chunk_01.txt").read_text()
    assert "gap at sentences 3-3" in fp and "replaced TOGETHER" in fp and "sentences 1-4 exactly" in fp

    fix = {"fixes": [{"replaces": ["S01_01", "S01_02"], "shots": [
        {"from": 1, "to": 2, "framing": "wide", "action": "a", "who": ["CH_A"], "positions": {"s1": "CH_A"}},
        {"from": 3, "to": 4, "framing": "medium", "action": "c", "who": ["CH_A"], "positions": {"s1": "CH_A"}}]}]}
    (tmp_path / "fix.txt").write_text(json.dumps(fix))
    assert _run("fix", prod, "--chunk", 1, tmp_path / "fix.txt", "--out", out, "--max-hold", 12) == 0

    assert _run("assemble", prod, "--out", out, "--max-hold", 12) == 0
    plan = json.loads((out / "breakdown.json").read_text())
    assert plan["approved"] is False and "BG_ROOM" in plan["sets"]
    assert [(s["from"], s["to"]) for s in plan["scenes"][0]["shots"]] == [(1, 2), (3, 4)]
    assert not (prod / "plan_v2").exists()                         # production folder untouched


def test_status_and_unparseable_reply(tmp_path, capsys):
    prod = _prod(tmp_path)
    out = tmp_path / "work"
    assert _run("status", prod, "--out", out) == 0
    assert "chunk 1" in capsys.readouterr().out
    (tmp_path / "r.txt").write_text("sorry, I can't")
    assert _run("check", prod, "--chunk", 1, tmp_path / "r.txt", "--out", out) == 1
