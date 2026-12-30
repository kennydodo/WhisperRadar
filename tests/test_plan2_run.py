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
    if name.startswith("review_group_"):
        ids = re.findall(r"^(S\d+_\d+)\n  narration:", prompt, re.M)
        return json.dumps({"review": [{"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True, "narration_ok": True, "note": ""} for i in ids]})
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


def test_semantic_review_blocks_export_when_narration_objection_persists(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"

    def ask(name, prompt):
        if name.startswith("review_group_") and "_fix" not in name:
            ids = re.findall(r"^(S\d+_\d+)\n  narration:", prompt, re.M)
            return json.dumps({"review": [
                {"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                 "narration_ok": False, "note": "wrong workplace for this narration"} for i in ids
            ]})
        if name.startswith("replan_chunk_"):
            return json.dumps({"fixes": [{"replaces": ["S01_01", "S01_02"], "shots": [shot(1, 2), shot(3, 4)]}]})
        if "_fix" in name and name.startswith("review_group_"):
            rows = re.findall(r"^(S\d+_\d+) \[(?:.*\n)*?  draft: (.*)$", prompt, re.M)
            return json.dumps({"prompts": [{"id": i, "prompt": d} for i, d in rows]})
        return fake(name, prompt)

    res = R.Runner(prod, out, ask, R.Settings(max_hold=12, max_rounds=1), log=lambda m: None).run()
    assert res["status"] == "stuck" and res["at"] == "review_group_01"
    assert not (out / "shotlist.json").exists()


def test_failed_mechanical_repair_cannot_reach_export(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    rev_calls = 0

    def ask(name, prompt):
        nonlocal rev_calls
        if name.startswith("review_group_") and "_fix" not in name and "_mechfix" not in name:
            rev_calls += 1
            ids = re.findall(r"^(S\d+_\d+)\n  narration:", prompt, re.M)
            if rev_calls == 1:
                return json.dumps({"review": [
                    {"id": i, "roles_ok": False, "seats_ok": True, "action_ok": True,
                     "narration_ok": True, "note": "wrong role"} for i in ids
                ]})
            return json.dumps({"review": [
                {"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                 "narration_ok": True, "note": ""} for i in ids
            ]})
        if name.startswith("review_group_") and ("_fix" in name or "_mechfix" in name):
            rows = re.findall(r"^(S\d+_\d+) \[(?:.*\n)*?  draft: (.*)$", prompt, re.M)
            # Inject an unsupported figure ($999) so mechanical validation fails
            return json.dumps({"prompts": [{"id": i, "prompt": d + " Shows $999."} for i, d in rows]})
        return fake(name, prompt)

    res = R.Runner(prod, out, ask, R.Settings(max_hold=12, max_rounds=2), log=lambda m: None).run()
    assert res["status"] == "stuck" and res["at"] == "review_group_01"
    assert not (out / "shotlist.json").exists()


def test_narration_error_routes_to_breakdown_replan_before_rewriting(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    calls = []
    replanned = False

    def ask(name, prompt):
        nonlocal replanned
        calls.append(name)
        if name.startswith("replan_chunk_"):
            replanned = True
            return json.dumps({"fixes": [{"replaces": ["S01_01"], "shots": [
                {**shot(1, 2), "action": "replanned clean action"}
            ]}]})
        if name.startswith("review_group_"):
            ids = re.findall(r"^(S\d+_\d+)\n  narration:", prompt, re.M)
            if not replanned:
                return json.dumps({"review": [
                    {"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                     "narration_ok": i != "S01_01", "note": "wrong workplace" if i == "S01_01" else ""} for i in ids
                ]})
            return json.dumps({"review": [
                {"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                 "narration_ok": True, "note": ""} for i in ids
            ]})
        return fake(name, prompt)

    res = R.Runner(prod, out, ask, R.Settings(max_hold=12, max_rounds=2), log=lambda m: None).run()
    assert res["status"] == "done", res
    assert any(c.startswith("replan_chunk_01") for c in calls)
    sl = json.loads((out / "shotlist.json").read_text())
    assert "replanned clean action" in sl["images"][0]["prompt"]


def test_editing_saved_prompt_invalidates_cached_review(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    s = R.Settings(max_hold=12)
    assert R.Runner(prod, out, fake, s, log=lambda m: None).run()["status"] == "done"
    # Manually tamper with the saved prompt file after approval
    gp = out / "written" / "group_01.json"
    saved = json.loads(gp.read_text(encoding="utf-8"))
    saved["S01_01"] = saved["S01_01"].rstrip(".") + " with a casino table."
    gp.write_text(json.dumps(saved, indent=1), encoding="utf-8")
    calls = []
    res = R.Runner(prod, out, lambda n, p: calls.append(n) or fake(n, p), s, log=lambda m: None).run()
    assert res["status"] == "done"
    assert "review_group_01" in calls


def test_successive_replans_on_same_chunk_ask_fresh_replies(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    replan_keys = []
    stage = 0

    def ask(name, prompt):
        nonlocal stage
        if name.startswith("replan_chunk_"):
            replan_keys.append(name)
            if stage == 1:
                return json.dumps({"fixes": [{"replaces": ["S01_01"], "shots": [
                    {**shot(1, 2), "action": "fixed first shot"}
                ]}]})
            return json.dumps({"fixes": [{"replaces": ["S01_02"], "shots": [
                {**shot(3, 4), "action": "fixed second shot"}
            ]}]})
        if name.startswith("review_group_"):
            ids = re.findall(r"^(S\d+_\d+)\n  narration:", prompt, re.M)
            if stage == 0:
                stage = 1
                return json.dumps({"review": [
                    {"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                     "narration_ok": i != "S01_01", "note": "fix shot 1" if i == "S01_01" else ""} for i in ids
                ]})
            if stage == 1:
                stage = 2
                return json.dumps({"review": [
                    {"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                     "narration_ok": i != "S01_02", "note": "fix shot 2" if i == "S01_02" else ""} for i in ids
                ]})
            return json.dumps({"review": [
                {"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                 "narration_ok": True, "note": ""} for i in ids
            ]})
        return fake(name, prompt)

    res = R.Runner(prod, out, ask, R.Settings(max_hold=12, max_rounds=3), log=lambda m: None).run()
    assert res["status"] == "done", res
    assert len(replan_keys) == 2 and replan_keys[0] != replan_keys[1]
    sl = json.loads((out / "shotlist.json").read_text())
    assert "fixed first shot" in sl["images"][0]["prompt"]
    assert "fixed second shot" in sl["images"][1]["prompt"]


def test_failed_replan_rolls_back_chunk_checkpoint_and_recovers_on_resume(tmp_path):
    prod, out = _prod(tmp_path), tmp_path / "work"
    attempt = 0

    def ask_fail(name, prompt):
        nonlocal attempt
        if name.startswith("replan_chunk_"):
            attempt += 1
            # Return invalid character ref so cmd_fix fails validation
            return json.dumps({"fixes": [{"replaces": ["S01_01"], "shots": [
                {**shot(1, 2), "who": ["CH_INVALID"], "positions": {"s1": "CH_INVALID"}}
            ]}]})
        if name.startswith("review_group_"):
            ids = re.findall(r"^(S\d+_\d+)\n  narration:", prompt, re.M)
            return json.dumps({"review": [
                {"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                 "narration_ok": i != "S01_01", "note": "bad shot" if i == "S01_01" else ""} for i in ids
            ]})
        return fake(name, prompt)

    res1 = R.Runner(prod, out, ask_fail, R.Settings(max_hold=12, max_rounds=1), log=lambda m: None).run()
    assert res1["status"] == "stuck" and res1["at"] == "review_group_01"
    # Verify chunk_01.json was rolled back and does NOT contain CH_INVALID
    assert "CH_INVALID" not in (out / "chunks" / "chunk_01.json").read_text(encoding="utf-8")

    # Resuming with a working model should recover cleanly (not fail at assemble)
    calls = []
    res2 = R.Runner(prod, out, lambda n, p: calls.append(n) or fake(n, p), R.Settings(max_hold=12), log=lambda m: None).run()
    assert res2["status"] == "done", res2
    assert "review_group_01" in calls


def test_obsolete_group_file_cannot_overwrite_corrected_prompts_on_export(tmp_path):
    from whisperradar.plan2 import cli as C
    prod, out = _prod(tmp_path), tmp_path / "work"
    res = R.Runner(prod, out, fake, R.Settings(max_hold=12), log=lambda m: None).run()
    assert res["status"] == "done"
    # Simulate an obsolete later group_02.json left over from an earlier grouping containing a stale S01_01 prompt
    (out / "written" / "group_02.json").write_text(json.dumps({"S01_01": "STALE OVERWRITE PROMPT"}), encoding="utf-8")
    bd = json.loads((out / "breakdown.json").read_text(encoding="utf-8"))
    merged = C._all_written(out, bd)
    assert merged["S01_01"] != "STALE OVERWRITE PROMPT"
    assert "(CH_A)" in merged["S01_01"]


def test_cross_chunk_assemble_error_routes_back_to_chunk_repair(tmp_path, monkeypatch):
    from whisperradar.plan2 import breakdown as B
    # Build an 8-sentence script split into 2 chunks of 4 sentences each
    script = " ".join(f"Sentence number {i} happens here." for i in range(1, 9)) + "\n"
    srt = "".join(f"{i}\n00:00:{3*(i-1):02d},000 --> 00:00:{3*i:02d},000\nsentence number {i} happens here\n\n"
                  for i in range(1, 9))
    (tmp_path / "script.md").write_text(script)
    (tmp_path / "subtitles.srt").write_text(srt)
    (tmp_path / "style.md").write_text("flat 2D\n")
    (tmp_path / "refs").mkdir()
    for n in ("CH_A.png", "BG_ROOM.png", "BG_OFFICE.png"):
        (tmp_path / "refs" / n).write_bytes(b"x")
    out = tmp_path / "work"
    monkeypatch.setattr(B, "chunks", lambda sents, *a, **kw: [(1, 4), (5, 8)])

    sets1 = {"BG_ROOM": {"layout": "table and door",
                         "slots": [{"id": "s1", "label": "chair"}, {"id": "d1", "label": "standing by door"}],
                         "views": [{"id": "v", "label": "front", "left_to_right": ["s1", "d1"]}]}}
    sets2 = {"BG_OFFICE": {"layout": "desk and door",
                           "slots": [{"id": "s2", "label": "office chair"}, {"id": "d2", "label": "standing by door"}],
                           "views": [{"id": "v", "label": "front", "left_to_right": ["s2", "d2"]}]}}
    calls = []

    def ask(name, prompt):
        calls.append(name)
        if name == "chunk_01":
            # 4 seated shots in BG_ROOM (valid on its own)
            return json.dumps({"sets": sets1, "scenes": [{"place": "BG_ROOM", "summary": "room", "shots": [
                {"from": i, "to": i, "framing": "medium", "action": f"sits {i}", "purpose": "show sitting",
                 "who": ["CH_A"], "positions": {"s1": "CH_A"}} for i in range(1, 5)
            ]}]})
        if name == "chunk_02":
            # 4 seated shots in BG_OFFICE (valid on its own, but 4+4=8 seated across 2 places at assemble!)
            return json.dumps({"sets": sets2, "scenes": [{"place": "BG_OFFICE", "summary": "office", "shots": [
                {"from": i, "to": i, "framing": "medium", "action": f"sits {i}", "purpose": "show sitting",
                 "who": ["CH_A"], "positions": {"s2": "CH_A"}} for i in range(5, 9)
            ]}]})
        if name.startswith("assemble_fix_chunk_02"):
            # Stand up in shots 7 and 8 to break the cross-chunk seated run
            return json.dumps({"fixes": [{"replaces": ["S01_03", "S01_04"], "shots": [
                {"from": 7, "to": 7, "framing": "medium", "action": "stands by door", "purpose": "show standing",
                 "who": ["CH_A"], "positions": {"d2": "CH_A"}, "moved": ["CH_A"]},
                {"from": 8, "to": 8, "framing": "medium", "action": "stands by door", "purpose": "show standing",
                 "who": ["CH_A"], "positions": {"d2": "CH_A"}, "moved": []},
            ]}]})
        if name.startswith("review_group_"):
            ids = re.findall(r"^(S\d+_\d+)\n  narration:", prompt, re.M)
            return json.dumps({"review": [{"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                                           "narration_ok": True, "note": ""} for i in ids]})
        rows = re.findall(r"^(S\d+_\d+) \[(?:.*\n)*?  draft: (.*)$", prompt, re.M)
        return json.dumps({"prompts": [{"id": i, "prompt": d} for i, d in rows]})

    res = R.Runner(tmp_path, out, ask, R.Settings(max_hold=12), log=lambda m: None).run()
    assert res["status"] == "done", res
    assert any(c.startswith("assemble_fix_chunk_02") for c in calls)
    assert (out / "shotlist.json").is_file()


def test_assemble_repair_invalidates_stale_written_prompts_and_reviews(tmp_path, monkeypatch):
    from whisperradar.plan2 import breakdown as B
    script = " ".join(f"Sentence number {i} happens here." for i in range(1, 9)) + "\n"
    srt = "".join(f"{i}\n00:00:{3*(i-1):02d},000 --> 00:00:{3*i:02d},000\nsentence number {i} happens here\n\n"
                  for i in range(1, 9))
    (tmp_path / "script.md").write_text(script)
    (tmp_path / "subtitles.srt").write_text(srt)
    (tmp_path / "style.md").write_text("flat 2D\n")
    (tmp_path / "refs").mkdir()
    for n in ("CH_A.png", "BG_ROOM.png", "BG_OFFICE.png"):
        (tmp_path / "refs" / n).write_bytes(b"x")
    out = tmp_path / "work"
    monkeypatch.setattr(B, "chunks", lambda sents, *a, **kw: [(1, 4), (5, 8)])

    sets1 = {"BG_ROOM": {"layout": "table and door",
                         "slots": [{"id": "s1", "label": "chair"}, {"id": "d1", "label": "standing by door"}],
                         "views": [{"id": "v", "label": "front", "left_to_right": ["s1", "d1"]}]}}
    sets2 = {"BG_OFFICE": {"layout": "desk and door",
                           "slots": [{"id": "s2", "label": "office chair"}, {"id": "d2", "label": "standing by door"}],
                           "views": [{"id": "v", "label": "front", "left_to_right": ["s2", "d2"]}]}}
    # Pre-seed stale written/group_01.json and approved state as if resuming after a chunk change
    (out / "written").mkdir(parents=True)
    stale_prompts = {f"S02_0{i}": "STALE SITTING PROMPT" for i in range(1, 5)}
    (out / "written" / "group_01.json").write_text(json.dumps(stale_prompts), encoding="utf-8")
    (out / "run_state.json").write_text(json.dumps({
        "input_hash": R.input_hash(tmp_path), "group_01": True, "review_group_01": "stalehash",
    }), encoding="utf-8")

    def ask(name, prompt):
        if name == "chunk_01":
            return json.dumps({"sets": sets1, "scenes": [{"place": "BG_ROOM", "summary": "room", "shots": [
                {"from": i, "to": i, "framing": "medium", "action": f"sits {i}", "purpose": "show sitting",
                 "who": ["CH_A"], "positions": {"s1": "CH_A"}} for i in range(1, 5)
            ]}]})
        if name == "chunk_02":
            return json.dumps({"sets": sets2, "scenes": [{"place": "BG_OFFICE", "summary": "office", "shots": [
                {"from": i, "to": i, "framing": "medium", "action": f"sits {i}", "purpose": "show sitting",
                 "who": ["CH_A"], "positions": {"s2": "CH_A"}} for i in range(5, 9)
            ]}]})
        if name.startswith("assemble_fix_chunk_02"):
            return json.dumps({"fixes": [{"replaces": ["S01_03", "S01_04"], "shots": [
                {"from": 7, "to": 7, "framing": "medium", "action": "stands by door", "purpose": "show standing",
                 "who": ["CH_A"], "positions": {"d2": "CH_A"}, "moved": ["CH_A"]},
                {"from": 8, "to": 8, "framing": "medium", "action": "stands by door", "purpose": "show standing",
                 "who": ["CH_A"], "positions": {"d2": "CH_A"}, "moved": []},
            ]}]})
        if name.startswith("review_group_"):
            ids = re.findall(r"^(S\d+_\d+)\n  narration:", prompt, re.M)
            return json.dumps({"review": [{"id": i, "roles_ok": True, "seats_ok": True, "action_ok": True,
                                           "narration_ok": True, "note": ""} for i in ids]})
        rows = re.findall(r"^(S\d+_\d+) \[(?:.*\n)*?  draft: (.*)$", prompt, re.M)
        return json.dumps({"prompts": [{"id": i, "prompt": d} for i, d in rows]})

    res = R.Runner(tmp_path, out, ask, R.Settings(max_hold=12), log=lambda m: None).run()
    assert res["status"] == "done", res
    sl = json.loads((out / "shotlist.json").read_text())
    assert all("STALE SITTING PROMPT" not in im["prompt"] for im in sl["images"])
    assert "stands by door" in sl["images"][6]["prompt"]
