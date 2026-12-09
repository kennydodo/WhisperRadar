"""The headless runner: whole loop with a fake model, and the copy-paste route."""
import json
import re

from whisperradar.plan2 import run as R

SCRIPT = "First thing happens here. Second thing happens now.\n\nThird thing follows soon. Fourth thing ends it.\n"
SRT = "".join(f"{i}\n00:00:{3*(i-1):02d},000 --> 00:00:{3*i:02d},000\n{t}\n\n" for i, t in enumerate(
    ["first thing happens here", "second thing happens now", "third thing follows soon", "fourth thing ends it"], 1))


def _prod(tmp_path):
    (tmp_path / "script.md").write_text(SCRIPT)
    (tmp_path / "subtitles.srt").write_text(SRT)
    (tmp_path / "style.md").write_text("flat 2D\n")
    (tmp_path / "refs").mkdir()
    for n in ("CH_A.png", "BG_ROOM.png", "OBJ_BOX.png"):
        (tmp_path / "refs" / n).write_bytes(b"x")
    return tmp_path

SETS = {"BG_ROOM": {"layout": "one table", "slots": [{"id": "s1", "label": "chair"}],
                    "views": [{"id": "v", "label": "front", "left_to_right": ["s1"]}]}}


def shot(a, b):
    return {"from": a, "to": b, "framing": "wide", "action": "a", "who": ["CH_A"], "positions": {"s1": "CH_A"}}


def fake(name, prompt):
    if name == "chunk_01":                     # gap at sentence 3: the model needs one fix round
        return json.dumps({"sets": SETS, "scenes": [{"place": "BG_ROOM", "summary": "s",
                                                    "shots": [shot(1, 2), shot(4, 4)]}]})
    if name == "chunk_01_fix1":
        return json.dumps({"fixes": [{"replaces": ["S01_01", "S01_02"], "shots": [shot(1, 2), shot(3, 4)]}]})
    assert name.startswith("group_")
    rows = re.findall(r"^(S\d+_\d+) \[(?:.*\n)*?  draft: (.*)$", prompt, re.M)
    return json.dumps({"prompts": [{"id": i, "prompt": d} for i, d in rows]})


def test_whole_run_with_a_fix_round_and_resume(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    s = R.Settings(max_hold=12)
    res = R.Runner(prod, out, fake, s, log=lambda m: None).run()
    assert res["status"] == "done", res
    sl = json.loads((out / "shotlist.json").read_text())
    assert [i["file"][:6] for i in sl["images"]] == ["S01_01", "S01_02"]
    assert all("(CH_A)" in i["prompt"] for i in sl["images"])
    calls = []
    R.Runner(prod, out, lambda n, p: calls.append(n) or fake(n, p), s, log=lambda m: None).run()
    assert calls == []                          # a finished run asks nothing again


def test_copy_paste_route_waits_then_continues(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    ask = R.FileAsk(tmp_path / "chat")
    res = R.Runner(prod, out, ask, R.Settings(max_hold=12), log=lambda m: None).run()
    assert res["status"] == "waiting" and res["name"] == "chunk_01"
    assert (tmp_path / "chat" / "inbox" / "chunk_01.txt").is_file()
    (tmp_path / "chat" / "replies").mkdir(exist_ok=True)
    (tmp_path / "chat" / "replies" / "chunk_01.txt").write_text(fake("chunk_01", ""))
    res = R.Runner(prod, out, ask, R.Settings(max_hold=12), log=lambda m: None).run()
    assert res["status"] == "waiting" and res["name"] == "chunk_01_fix1"


def test_settings_from_profile_reads_holds_and_codes():
    class P: min_hold = 3.0; max_hold = 9.0
    s = R.Settings.from_profile(P(), max_refs=8, allows=lambda c: c == "ZI")
    assert (s.min_hold, s.max_hold, s.max_refs, s.motion_codes) == (3.0, 9.0, 8, ("ZI",))


def test_a_changed_script_starts_over_and_keeps_the_old_plan(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    s = R.Settings(max_hold=12)
    assert R.Runner(prod, out, fake, s, log=lambda m: None).run()["status"] == "done"
    (prod / "subtitles.srt").write_text(SRT.replace("00:00:03,000 -->", "00:00:02,900 -->"))
    calls = []
    R.Runner(prod, out, lambda n, p: calls.append(n) or fake(n, p), s, log=lambda m: None).run()
    assert "chunk_01" in calls                              # asked again, not "done" from before
    assert any(p.name.startswith("previous_") and (p / "shotlist.json").is_file() for p in out.iterdir())


def test_copy_paste_resumes_after_the_fix_reply_without_asking_the_first_again(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    ask = R.FileAsk(tmp_path / "chat")
    (tmp_path / "chat" / "replies").mkdir(parents=True)
    (tmp_path / "chat" / "replies" / "chunk_01.txt").write_text(fake("chunk_01", ""))
    R.Runner(prod, out, ask, R.Settings(max_hold=12), log=lambda m: None).run()
    (tmp_path / "chat" / "replies" / "chunk_01_fix1.txt").write_text(fake("chunk_01_fix1", ""))
    res = R.Runner(prod, out, ask, R.Settings(max_hold=12), log=lambda m: None).run()
    assert res["status"] == "waiting" and res["name"] == "group_01"


def test_archive_moves_everything_but_earlier_archives(tmp_path):
    out = tmp_path / "plan"
    (out / "chunks").mkdir(parents=True)
    (out / "chunks" / "a.json").write_text("{}")
    (out / "shotlist.json").write_text("{}")
    dest = R.archive(out, log=lambda m: None)
    assert dest and (dest / "shotlist.json").is_file() and not (out / "shotlist.json").exists()
    assert R.archive(out, log=lambda m: None) is None        # only the archive is left


def test_archive_keeps_the_creators_own_inputs(tmp_path):
    out = tmp_path / "plan"
    out.mkdir()
    for n in ("notes.txt", "stages.json", "shotlist.json"):
        (out / n).write_text("x")
    dest = R.archive(out, log=lambda m: None)
    assert (out / "notes.txt").is_file() and (out / "stages.json").is_file()
    assert (dest / "shotlist.json").is_file() and not (dest / "notes.txt").exists()


def test_an_unreadable_first_reply_is_asked_again_instead_of_crashing(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    calls = []

    def ask(name, prompt):
        calls.append(name)
        if name == "chunk_01":
            return "sorry, here is some prose"
        if name == "chunk_01_retry1":
            return fake("chunk_01", prompt)
        return fake("chunk_01_fix1" if name.startswith("chunk_01_fix") else name, prompt)

    res = R.Runner(prod, out, ask, R.Settings(max_hold=12), log=lambda m: None).run()
    assert res["status"] == "done", res
    assert calls[:2] == ["chunk_01", "chunk_01_retry1"]
