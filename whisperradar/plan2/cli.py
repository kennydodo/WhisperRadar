"""plan2 helper: try the breakdown loop with any chat, by hand.

    python -m whisperradar.plan2.cli prompt   <production> --chunk 1 [--out DIR]
    python -m whisperradar.plan2.cli check    <production> --chunk 1 reply.txt [--out DIR]
    python -m whisperradar.plan2.cli fix      <production> --chunk 1 reply.txt [--out DIR]
    python -m whisperradar.plan2.cli assemble <production> [--out DIR]
    python -m whisperradar.plan2.cli status   <production> [--out DIR]
    python -m whisperradar.plan2.cli wprompt|wcheck|wfix <production> --group 1 [reply.txt]   (prompt-writer pass)
    python -m whisperradar.plan2.cli export   <production> [--out DIR] [--max-refs 6]   (writes <out>\\shotlist.json)

Reads script.md, subtitles.srt, refs\\, style.md and bible.md from the production.
Writes only under --out (default <production>\\plan_v2). Never touches the production's own files.
Copy the prompt file into any chat, paste the reply into a text file, run `check`.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import align, breakdown as B, registry as R, writer as W


def _out(a) -> Path:
    return Path(a.out) if a.out else Path(a.production) / B.PLAN_DIR


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8-sig") if p.is_file() else ""


def _sentences(a, out: Path) -> list[dict]:
    p = out / "sentences.json"
    if not p.is_file():
        prod = Path(a.production)
        res = align.run(prod / "script.md", prod / "subtitles.srt", out)
        print(f"aligned script to SRT: {res['stats']['sentences']} sentences, "
              f"{res['stats']['flagged']} flagged, {len(res['faults'])} faults")
    return json.loads(p.read_text(encoding="utf-8"))["sentences"]


def _stages(out: Path) -> dict:
    """The version timeline (stages.json) of this production, {} when there is none."""
    sp = out / R.STAGES_FILE
    if not sp.is_file():
        return {}
    data = json.loads(sp.read_text(encoding="utf-8"))
    return {k: v for k, v in data.items() if k != R.SEPARATE_KEY}


def _registry(a, out: Path) -> dict:
    stages = {}
    sp = out / R.STAGES_FILE
    if sp.is_file():
        stages = json.loads(sp.read_text(encoding="utf-8"))
    return R.build(a.production, stages.get(R.SEPARATE_KEY, []))


def _chunk_range(sents, n: int) -> tuple[int, int]:
    cs = B.chunks(sents)
    if not 1 <= n <= len(cs):
        raise SystemExit(f"chunk must be 1-{len(cs)}")
    return cs[n - 1]



def _chunk_file(out: Path, n: int) -> Path:
    return out / "chunks" / f"chunk_{n:02d}.json"


def _earlier_sets(out: Path, n: int) -> dict:
    """The places defined by chunks before chunk n (first definition wins)."""
    sets: dict = {}
    for k in range(1, n):
        p = _chunk_file(out, k)
        if p.is_file():
            B.merge_sets(sets, json.loads(p.read_text(encoding="utf-8")).get("sets", {}))
    return sets


def _previous(out: Path, n: int) -> str:
    lines = []
    for k in range(1, n):
        p = _chunk_file(out, k)
        if p.is_file():
            for sc in json.loads(p.read_text(encoding="utf-8"))["scenes"]:
                a, b = sc["shots"][0]["from"], sc["shots"][-1]["to"]
                lines.append(f"- sentences {a}-{b}: {sc.get('summary') or '(no summary)'} "
                             f"[place {sc.get('place')}, {sc.get('status')}]")
    return "\n".join(lines[-40:])


def _print_faults(faults: list[dict]) -> None:
    for f in faults:
        print(f"{f['level']}: {f['msg']}")
    e = sum(f["level"] == "error" for f in faults)
    print(f"{e} errors, {len(faults) - e} warnings")


def cmd_prompt(a) -> int:
    out = _out(a)
    sents = _sentences(a, out)
    reg = B.add_new_places(_registry(a, out), _earlier_sets(out, a.chunk))
    first, last = _chunk_range(sents, a.chunk)
    prod = Path(a.production)
    style = _read(prod / "style.md").split("NEGATIVE")[0].strip()
    text = B.build_prompt(sents, first, last, reg, style=style, bible=_read(prod / "bible.md"),
                          notes=_read(out / "notes.txt"), min_hold=a.min_hold, max_hold=a.max_hold,
                          previous=_previous(out, a.chunk), sets=_earlier_sets(out, a.chunk),
                          stages=_stages(out))
    p = out / "prompts" / f"breakdown_chunk_{a.chunk:02d}.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    print(f"chunk {a.chunk}: sentences {first}-{last}, {len(text)} characters\n{p}")
    return 0


def _save_chunk(out: Path, n: int, first: int, last: int, scenes: list[dict], sets: dict) -> None:
    p = _chunk_file(out, n)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"first": first, "last": last, "sets": sets, "scenes": scenes}, indent=1,
                            ensure_ascii=False), encoding="utf-8")


def _report(a, out, sents, reg, n, first, last, scenes, own_sets) -> int:
    all_sets = _earlier_sets(out, n)
    B.merge_sets(all_sets, own_sets)
    reg_all = B.add_new_places(reg, all_sets)
    faults = B.validate_sets(own_sets, B.add_new_places(reg, _earlier_sets(out, n))) + B.validate(
        scenes, sents, reg_all, min_hold=a.min_hold, max_hold=a.max_hold, first=first, last=last, sets=all_sets,
        max_refs=a.max_refs, stages=_stages(out), max_wide_share=getattr(a, "max_wide_share", None))
    _print_faults(faults)
    errors = [f for f in faults if f["level"] == "error"]
    if errors:
        fp = out / "prompts" / f"fix_chunk_{n:02d}.txt"
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(B.build_fix_prompt(scenes, faults, sents, reg_all, min_hold=a.min_hold, max_hold=a.max_hold,
                                      sets=all_sets, stages=_stages(out)),
                      encoding="utf-8")
        print(f"fix prompt (only the faulty items): {fp}")
        return 1
    print(f"chunk {n} is clean and saved: {_chunk_file(out, n)}")
    return 0


def cmd_check(a) -> int:
    out = _out(a)
    sents = _sentences(a, out)
    reg = _registry(a, out)
    first, last = _chunk_range(sents, a.chunk)
    try:
        scenes, own_sets = B.parse_reply(Path(a.reply).read_text(encoding="utf-8-sig"), with_sets=True)
    except ValueError as exc:
        print("unreadable reply:", exc)
        return 1
    again = [pl for pl in own_sets if pl in _earlier_sets(out, a.chunk)]
    for pl in again:
        print(f"note: {pl} was already defined by an earlier chunk; the first definition is kept")
        del own_sets[pl]
    B.number(scenes)
    _save_chunk(out, a.chunk, first, last, scenes, own_sets)   # saved even with errors, so `fix` can work on it
    return _report(a, out, sents, reg, a.chunk, first, last, scenes, own_sets)


def cmd_fix(a) -> int:
    out = _out(a)
    sents = _sentences(a, out)
    reg = _registry(a, out)
    first, last = _chunk_range(sents, a.chunk)
    p = _chunk_file(out, a.chunk)
    if not p.is_file():
        print("no saved result for this chunk; run `check` first")
        return 1
    saved = json.loads(p.read_text(encoding="utf-8"))
    scenes, own_sets = saved["scenes"], saved.get("sets", {})
    notes: list[str] = []
    new, problems = B.apply_fix(scenes, Path(a.reply).read_text(encoding="utf-8-sig"), sets=own_sets, notes=notes)
    for n in notes:
        print("note:", n)
    if problems:
        for x in problems:
            print("fix not applied:", x)
        return 1
    _save_chunk(out, a.chunk, first, last, new, own_sets)
    return _report(a, out, sents, reg, a.chunk, first, last, new, own_sets)


def cmd_assemble(a) -> int:
    out = _out(a)
    sents = _sentences(a, out)
    reg = _registry(a, out)
    parts, sets = [], {}
    for n in range(1, len(B.chunks(sents)) + 1):
        p = _chunk_file(out, n)
        if not p.is_file():
            print(f"chunk {n} has no saved result yet")
            return 1
        saved = json.loads(p.read_text(encoding="utf-8"))
        parts.append(saved["scenes"])
        B.merge_sets(sets, saved.get("sets", {}))
    plan = B.merge_chunks(parts)
    faults = B.validate_sets(sets, reg) + B.validate(plan, sents, B.add_new_places(reg, sets), min_hold=a.min_hold,
                                                    max_hold=a.max_hold, sets=sets, max_refs=a.max_refs,
                                                    stages=_stages(out),
                                                    max_wide_share=getattr(a, "max_wide_share", None))
    _print_faults(faults)
    if any(f["level"] == "error" for f in faults):
        return 1
    path = _save_direct(out, plan, sets)
    print(f"{len(plan)} scenes, {sum(len(s['shots']) for s in plan)} shots -> {path}")
    return 0


def cmd_export(a) -> int:
    from . import export as X
    out = _out(a)
    bp = out / B.BREAKDOWN_FILE
    if not bp.is_file():
        print("no breakdown.json yet: run assemble first")
        return 1
    sents = _sentences(a, out)
    reg = _registry(a, out)
    cues = align.parse_srt(_read(Path(a.production) / "subtitles.srt"))
    bd = json.loads(bp.read_text(encoding="utf-8"))
    try:
        shotlist, notes = X.export(bd, sents, cues, reg, style=_read(Path(a.production) / "style.md"),
                                   max_refs=a.max_refs, written=_all_written(out, bd),
                                   motion_codes=tuple(getattr(a, "motion_codes", None) or X.DEFAULT_MOTIONS),
                                   branch=getattr(a, "branch", True))
    except ValueError as exc:
        print(f"error: {exc}")
        return 1
    (out / "shotlist.json").write_text(json.dumps(shotlist, indent=1, ensure_ascii=False), encoding="utf-8")
    (out / "export_notes.txt").write_text("\n".join(notes) + "\n", encoding="utf-8")
    for n in notes:
        print("note:", n[:200])
    print(f"{len(shotlist['shots'])} shots, {len(shotlist['refs'])} refs -> {out / 'shotlist.json'}; {len(notes)} notes")
    return 0


def _written_file(out: Path, n: int) -> Path:
    return out / "written" / f"group_{n:02d}.json"


def _all_written(out: Path, bd: dict | None = None) -> dict:
    res: dict = {}
    wdir = out / "written"
    if not wdir.is_dir():
        return res
    if bd is not None:
        shots = [{"id": sh["id"], "scene": sc} for sc in bd.get("scenes", []) for sh in sc.get("shots", [])]
        for idx, grp in enumerate(W.group_shots(shots), 1):
            p = _written_file(out, idx)
            if not p.is_file():
                continue
            allowed = {it["id"] for it in grp}
            for k, v in json.loads(p.read_text(encoding="utf-8")).items():
                if k in allowed:
                    res[k] = v
        return res
    for p in sorted(wdir.glob("group_*.json")):
        res.update(json.loads(p.read_text(encoding="utf-8")))
    return res


def _writer_setup(a):
    out = _out(a)
    bp = out / B.BREAKDOWN_FILE
    if not bp.is_file():
        raise SystemExit("no breakdown.json yet: run assemble first")
    sents = _sentences(a, out)
    reg = _registry(a, out)
    style = _read(Path(a.production) / "style.md")
    bd = json.loads(bp.read_text(encoding="utf-8"))
    its, budget = W.items(bd, sents, reg, style=style, max_refs=a.max_refs,
                            branch=getattr(a, "branch", True))
    groups = W.group_shots(its)
    if not 1 <= a.group <= len(groups):
        raise SystemExit(f"group must be 1-{len(groups)}")
    return out, groups[a.group - 1], budget, len(groups)


def cmd_wprompt(a) -> int:
    out, group, budget, total = _writer_setup(a)
    text = W.build_prompt(group, budget)
    p = out / "prompts" / f"write_group_{a.group:02d}.txt"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    print(f"group {a.group} of {total}: {len(group)} shots ({group[0]['id']}-{group[-1]['id']}), "
          f"limit {budget} characters per prompt\n{p}")
    return 0


def _wreport(a, out, group, budget, written) -> int:
    by = {it["id"]: it for it in group}
    trimmed = []
    for sid, f in W.validate(group, written, budget).items():
        short = W.trim_to_budget(by[sid], written[sid], budget) if sid in by and sid in written else None
        if short:
            written[sid] = short
            trimmed.append(sid)
    if trimmed:
        note = out / "fallback_prompts.txt"
        with note.open("a", encoding="utf-8") as fh:
            fh.write(f"group {a.group}: articles taken out to fit the limit (nothing else changed): {', '.join(trimmed)}\n")
        print(f"trimmed to the limit (articles only): {', '.join(trimmed)}")
    faults = W.validate(group, written, budget)
    for sid, f in faults.items():
        for x in f:
            print(f"error: {sid}: {x}")
    print(f"{len(faults)} shots with faults of {len(group)}")
    p = _written_file(out, a.group)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(written, indent=1, ensure_ascii=False), encoding="utf-8")
    if faults:
        fp = out / "prompts" / f"write_fix_group_{a.group:02d}.txt"
        fp.write_text(W.build_fix_prompt(group, written, faults, budget), encoding="utf-8")
        print(f"fix prompt (only the faulty shots): {fp}")
        return 1
    print(f"group {a.group} is clean and saved: {p}")
    return 0


def cmd_wcheck(a) -> int:
    out, group, budget, _ = _writer_setup(a)
    try:
        written = W.parse_reply(Path(a.reply).read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        print("unreadable reply:", exc)
        return 1
    return _wreport(a, out, group, budget, written)


def cmd_wfix(a) -> int:
    out, group, budget, _ = _writer_setup(a)
    p = _written_file(out, a.group)
    if not p.is_file():
        print("no saved prompts for this group; run `wcheck` first")
        return 1
    written = json.loads(p.read_text(encoding="utf-8"))
    try:
        fixed = W.parse_reply(Path(a.reply).read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        print("error:", exc)
        return 1
    ids = {it["id"] for it in group}
    for k in fixed:
        if k not in ids:
            print(f"fix not applied: {k} is not in this group")
            return 1
    written.update(fixed)
    return _wreport(a, out, group, budget, written)


def cmd_wfallback(a) -> int:
    """After the fix rounds: a shot the writer could not get right gets the code's own draft, if the
    draft passes the same checks. The shots are listed in fallback_prompts.txt so they can be looked at."""
    out, group, budget, _ = _writer_setup(a)
    p = _written_file(out, a.group)
    written = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    faults = W.validate(group, written, budget)
    used, left = [], []
    for it in group:
        if it["id"] not in faults:
            continue
        if not W.check_prompt(it, it["draft"], budget):
            written[it["id"]] = it["draft"]
            used.append(it["id"])
        else:
            left.append(it["id"])
    if used:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(written, indent=1, ensure_ascii=False), encoding="utf-8")
        note = out / "fallback_prompts.txt"
        with note.open("a", encoding="utf-8") as fh:
            fh.write(f"group {a.group}: the writer could not fix these, the code's own draft is used: {', '.join(used)}\n")
        print(f"fallback: the code's own draft is used for {', '.join(used)} (listed in {note})")
    if left:
        why = {it["id"]: W.check_prompt(it, it["draft"], budget) for it in group if it["id"] in left}
        for sid, f in why.items():
            print(f"fallback: {sid}: no clean draft ({f[0][:150]})")
        print(f"fallback: no clean draft for {', '.join(left)}")
        return 1
    return 0


def cmd_wreview(a) -> int:
    """An OPTIONAL, separate semantic review of one group's written prompts (a model's reading of who does
    what and who sits where). Without a reply it writes the review prompt; with one it prints the objections.
    It is not run by the loop, is not a manual review and never approves an image."""
    out, group, _, total = _writer_setup(a)
    p = _written_file(out, a.group)
    if not p.is_file():
        print("no saved prompts for this group; run `wcheck` first")
        return 1
    written = json.loads(p.read_text(encoding="utf-8"))
    reply = getattr(a, "reply", None)
    if not reply:
        rp = out / "prompts" / f"review_group_{a.group:02d}.txt"
        rp.write_text(W.build_review_prompt(group, written), encoding="utf-8")
        print(f"review prompt for group {a.group} of {total}: {rp}")
        return 0
    try:
        found = W.parse_review(Path(reply).read_text(encoding="utf-8-sig"), [it["id"] for it in group])
    except ValueError as exc:
        print("unreadable reply:", exc)
        return 1
    rv = out / "reviews"
    rv.mkdir(exist_ok=True)
    (rv / f"group_{a.group:02d}.json").write_text(json.dumps(found, indent=1, ensure_ascii=False), encoding="utf-8")
    for sid, f in found.items():
        print(f"review: {sid}: " + "; ".join(f))
    print(f"{len(found)} of {len(group)} shots questioned by the reviewer. This is a model's reading, not a "
          f"check of the images; look at the generated images too.")
    return 0


def _save_direct(out: Path, plan: list[dict], sets: dict) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    p = out / B.BREAKDOWN_FILE
    p.write_text(json.dumps({"approved": False, "sets": sets, "scenes": plan}, indent=1, ensure_ascii=False),
                 encoding="utf-8")
    return p


def cmd_status(a) -> int:
    out = _out(a)
    sents = _sentences(a, out)
    cs = B.chunks(sents)
    for n, (f, l) in enumerate(cs, 1):
        state = "saved" if _chunk_file(out, n).is_file() else "todo"
        print(f"chunk {n}: sentences {f}-{l}  {state}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn, needs_chunk, needs_reply in (("prompt", cmd_prompt, True, False),
                                               ("check", cmd_check, True, True),
                                               ("fix", cmd_fix, True, True),
                                               ("assemble", cmd_assemble, False, False),
                                               ("status", cmd_status, False, False), ("export", cmd_export, False, False),
                                               ("wprompt", cmd_wprompt, "group", False),
                                               ("wcheck", cmd_wcheck, "group", True),
                                               ("wfix", cmd_wfix, "group", True),
                                               ("wfallback", cmd_wfallback, "group", False),
                                               ("wreview", cmd_wreview, "group", "optional")):
        sp = sub.add_parser(name)
        sp.add_argument("production")
        if needs_chunk == "group":
            sp.add_argument("--group", type=int, required=True)
        elif needs_chunk:
            sp.add_argument("--chunk", type=int, required=True)
        if needs_reply == "optional":
            sp.add_argument("reply", nargs="?")
        elif needs_reply:
            sp.add_argument("reply")
        sp.add_argument("--out", help="folder for all output (default <production>\\plan_v2)")
        sp.add_argument("--min-hold", type=float, default=B.DEFAULT_MIN_HOLD)
        sp.add_argument("--max-hold", type=float, default=B.DEFAULT_MAX_HOLD)
        sp.add_argument("--max-refs", type=int, default=6, help="refs per shot (export)")
        sp.add_argument("--max-wide-share", type=float, default=None,
                        help="share of wide shots above which the plan gets a warning (default 0.25)")
        sp.set_defaults(fn=fn)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
