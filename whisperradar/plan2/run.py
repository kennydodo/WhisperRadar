"""Headless runner: the whole plan2 loop for one production, with any model.

``ask(name, prompt) -> reply text`` is the only thing that differs between routes:
the webchat with the selected LLM, a copy-paste chat, or a test double. The runner
writes the same files as the manual commands, so a run can be stopped and resumed
(or finished by hand) at any point.

    runner = Runner(production, out, ask, Settings(...))
    result = runner.run()           # {"status": "done" | "waiting" | "stuck", ...}
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import breakdown as B, cli as C, export as X, writer as W


@dataclass
class Settings:
    """What a channel decides. ``from_profile`` reads a briefs.MotionProfile."""
    max_refs: int = X.DEFAULT_MAX_REFS
    min_hold: float = B.DEFAULT_MIN_HOLD
    max_hold: float = B.DEFAULT_MAX_HOLD
    motion_codes: tuple = X.DEFAULT_MOTIONS
    max_rounds: int = 3          # fix rounds per chunk or group before giving up
    branch: bool = True          # later shots of a scene continue an approved master image
    max_wide_share: float | None = None   # None: the default of breakdown.MAX_WIDE_SHARE
    semantic_review: bool = True          # automatic narration-aware semantic review after each writer group

    @classmethod
    def from_profile(cls, profile, *, max_refs: int | None = None, allows=None) -> "Settings":
        s = cls()
        if getattr(profile, "min_hold", None):
            s.min_hold = float(profile.min_hold)
        if getattr(profile, "max_hold", None):
            s.max_hold = float(profile.max_hold)
        if getattr(profile, "max_wide_share", None):          # a channel that sets its own share
            s.max_wide_share = float(profile.max_wide_share)
        if allows is None:
            try:
                from .. import briefs
                allows = lambda c: briefs._allows(profile, c)
            except Exception:
                allows = lambda c: True
        codes = tuple(c for c in ("ZI", "ZO") if allows(c))
        s.motion_codes = codes or X.DEFAULT_MOTIONS
        if max_refs:
            s.max_refs = int(max_refs)
        return s


def input_hash(prod) -> str:
    """A fingerprint of what the plan is built from: the script and the SRT."""
    h = hashlib.sha1()
    for name in ("script.md", "subtitles.srt"):
        p = Path(prod) / name
        h.update(p.read_bytes() if p.is_file() else b"")
        h.update(b"\0")
    return h.hexdigest()


# what the creator writes by hand: direction for the planner and reference-family exceptions.
# A new run keeps them in place; everything the run produced is archived.
INPUT_FILES = ("notes.txt", "stages.json")


def archive(out, log: Callable[[str], None] = print) -> Path | None:
    """Move what a run produced in ``out`` into previous_<time>/ so the next run starts clean.
    The creator's own inputs (INPUT_FILES) stay. Nothing is deleted, and earlier previous_*
    folders stay where they are."""
    out = Path(out)
    items = ([p for p in out.iterdir() if not p.name.startswith("previous_") and p.name not in INPUT_FILES]
             if out.is_dir() else [])
    if not items:
        return None
    dest = out / f"previous_{time.strftime('%Y%m%d_%H%M%S')}"
    dest.mkdir(parents=True, exist_ok=True)
    for p in items:
        shutil.move(str(p), str(dest / p.name))
    log(f"earlier plan moved to {dest}")
    return dest


class WaitingForReply(Exception):
    """The route has no reply yet (copy-paste): ``name`` says which prompt it is for."""
    def __init__(self, name: str, path: Path):
        super().__init__(f"waiting for a reply to {name}: {path}")
        self.name, self.path = name, path


class FileAsk:
    """Copy-paste route: the prompt goes to <dir>/inbox/<name>.txt, the reply is read
    from <dir>/replies/<name>.txt. No reply yet = WaitingForReply (the run is resumable)."""
    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def __call__(self, name: str, prompt: str) -> str:
        inbox = self.folder / "inbox" / f"{name}.txt"
        reply = self.folder / "replies" / f"{name}.txt"
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(prompt, encoding="utf-8")
        if not reply.is_file():
            raise WaitingForReply(name, reply)
        text = reply.read_text(encoding="utf-8-sig")
        reply.rename(reply.with_suffix(f".used{len(list(reply.parent.glob(name + '.used*'))) + 1}"))
        return text


class Runner:
    def __init__(self, production, out, ask: Callable[[str, str], str], settings: Settings | None = None,
                 log: Callable[[str], None] = print):
        self.prod, self.out = Path(production), Path(out)
        self.ask, self.s, self.log = ask, settings or Settings(), log

    # -- plumbing: reuse the cli commands with a namespace --------------------------
    def _ns(self, **kw) -> argparse.Namespace:
        return argparse.Namespace(production=str(self.prod), out=str(self.out), min_hold=self.s.min_hold,
                                  max_hold=self.s.max_hold, max_refs=self.s.max_refs, max_wide_share=self.s.max_wide_share,
                                  motion_codes=self.s.motion_codes, branch=self.s.branch, **kw)

    def _cmd(self, fn, **kw) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = fn(self._ns(**kw))
        return code, buf.getvalue()

    def _tmp(self, name: str, text: str) -> Path:
        p = self.out / "replies_in" / f"{name}.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def _state(self) -> dict:
        p = self.out / "run_state.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}

    def _write_state(self, st: dict) -> None:
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "run_state.json").write_text(json.dumps(st, indent=1), encoding="utf-8")

    def _mark(self, key: str) -> None:
        st = self._state()
        st[key] = True
        self._write_state(st)

    def _check_inputs(self) -> None:
        """A changed script or SRT makes every saved step stale: archive them and start over.
        A run saved before this check existed has no fingerprint and is taken as current."""
        st, now = self._state(), input_hash(self.prod)
        old = st.get("input_hash")
        if old and old != now:
            self.log("the script or subtitles changed since this plan was started; starting over")
            archive(self.out, self.log)
            st = {}
        if st.get("input_hash") != now:
            st["input_hash"] = now
            self._write_state(st)

    def _reply(self, name: str, prompt: str) -> str:
        """The saved reply to ``name`` if there is one (a resumed run does not ask twice), else ask."""
        p = self.out / "replies_in" / f"{name}.txt"
        if p.is_file() and p.read_text(encoding="utf-8").strip():
            return p.read_text(encoding="utf-8")
        return self.ask(name, prompt)

    def _forget(self, key: str) -> None:
        """Drop the saved replies of a unit that could not be fixed, so the next run asks again."""
        d = self.out / "replies_in"
        for p in (list(d.glob(f"{key}.txt")) + list(d.glob(f"{key}_fix*.txt"))
                  + list(d.glob(f"{key}_mechfix*.txt"))
                  + list(d.glob(f"{key}_retry*.txt")) + list(d.glob(f"{key}_round*.txt"))) if d.is_dir() else []:
            p.unlink()

    # -- the loop for one unit (a chunk or a group) --------------------------------
    def _unit(self, key: str, kind: str, n: int, prompt_fn, check_fn, fix_fn, fix_file, fallback_fn=None) -> str:
        """Returns "done" or "stuck" (a model that cannot get it right in max_rounds fixes)."""
        if self._state().get(key):
            return "done"
        code, _ = prompt_fn()
        prompt = (self.out / "prompts" / f"{kind}_{n:02d}.txt").read_text(encoding="utf-8")
        reply = self._reply(f"{key}", prompt)
        code, text = check_fn(self._tmp(key, reply))
        reading = True                           # the last reply was a first answer, not a fix
        for rnd in range(1, self.s.max_rounds + 1):
            if code == 0:
                self._mark(key)
                self.log(f"{key}: clean")
                return "done"
            if reading and text.lstrip().startswith("unreadable reply:"):
                # the reply could not be read at all, so there is nothing to fix yet: ask again
                self.log(f"{key}: unreadable reply, asking again (round {rnd})")
                again = (prompt + "\n\nYour previous reply could not be read (" + text.strip() + "). "
                         "Reply again with only the JSON, in exactly the format asked for above.")
                reply = self._reply(f"{key}_retry{rnd}", again)
                code, text = check_fn(self._tmp(f"{key}_retry{rnd}", reply))
                continue
            self.log(f"{key}: fix round {rnd}")
            fp = fix_file(n)
            reply = self._reply(f"{key}_fix{rnd}", fp.read_text(encoding="utf-8"))
            code, text = fix_fn(self._tmp(f"{key}_fix{rnd}", reply))
            reading = False
        if code != 0 and fallback_fn:
            fcode, ftext = fallback_fn()
            self.log(f"{key}: {ftext.strip()}")
            code = fcode
        if code == 0:
            self._mark(key)
            return "done"
        self.log(f"{key}: still faulty after {self.s.max_rounds} fix rounds\n{text}")
        self._forget(key)
        return "stuck"

    def run(self) -> dict:
        try:
            return self._run()
        except WaitingForReply as w:
            return {"status": "waiting", "name": w.name, "reply_path": str(w.path)}

    @staticmethod
    def _file_hash(p: Path) -> str:
        return hashlib.sha1(p.read_bytes()).hexdigest() if p.is_file() else ""

    def _replan_shots(self, plan_faults: dict[str, list[str]], rnd: int) -> bool:
        """Route narration/plan errors back to the breakdown chunks that own those shots, then re-assemble."""
        sents = C._sentences(self._ns(), self.out)
        reg = C._registry(self._ns(), self.out)
        bd_path = self.out / "breakdown.json"
        if not bd_path.is_file():
            return False
        bd = json.loads(bd_path.read_text(encoding="utf-8"))
        shot_span = {sh["id"]: (sh["from"], sh["to"], sc["id"])
                     for sc in bd.get("scenes", []) for sh in sc.get("shots", [])}
        chunk_list = B.chunks(sents)
        by_chunk: dict[int, list[tuple[str, list[str]]]] = {}
        for sid, msgs in plan_faults.items():
            if sid not in shot_span:
                continue
            s_from = shot_span[sid][0]
            for idx, (a, b) in enumerate(chunk_list, 1):
                if a <= s_from <= b:
                    by_chunk.setdefault(idx, []).append((sid, msgs))
                    break
        if not by_chunk:
            return False
        bd_hash = self._file_hash(bd_path)
        checkpoints: dict[Path, bytes] = {}
        tmp_replies: list[Path] = []
        def _rollback() -> None:
            for path, raw in checkpoints.items():
                path.write_bytes(raw)
            for tp in tmp_replies:
                if tp.is_file():
                    tp.unlink()
        for n, items in sorted(by_chunk.items()):
            cp = C._chunk_file(self.out, n)
            if not cp.is_file():
                _rollback()
                return False
            checkpoints[cp] = cp.read_bytes()
            chunk_data = json.loads(cp.read_text(encoding="utf-8"))
            scenes = chunk_data.get("scenes", [])
            all_sets = C._earlier_sets(self.out, n)
            B.merge_sets(all_sets, chunk_data.get("sets") or {})
            reg_all = B.add_new_places(reg, all_sets)
            # Map global shot ids back to chunk-local shot/scene ids by sentence start
            local_by_from = {sh["from"]: (sh["id"], sc["id"])
                             for sc in scenes for sh in sc.get("shots", [])}
            faults = []
            for sid, msgs in items:
                s_from = shot_span[sid][0]
                lsid, lsc = local_by_from.get(s_from, (sid, shot_span[sid][2]))
                for m in msgs:
                    faults.append({"level": "error", "where": lsid, "msg": f"{lsid}: {m}",
                                   "shots": [lsid], "scenes": [lsc]})
            fp = self.out / "prompts" / f"fix_chunk_{n:02d}.txt"
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(B.build_fix_prompt(scenes, faults, sents, reg_all,
                                             min_hold=self.s.min_hold, max_hold=self.s.max_hold,
                                             sets=all_sets, stages=C._stages(self.out)),
                          encoding="utf-8")
            sig = hashlib.sha1((bd_hash + "|" + json.dumps(sorted(items))).encode("utf-8")).hexdigest()[:8]
            rkey = f"replan_chunk_{n:02d}_{sig}_r{rnd}"
            reply = self._reply(rkey, fp.read_text(encoding="utf-8"))
            tp = self._tmp(rkey, reply)
            tmp_replies.append(tp)
            code, text = self._cmd(C.cmd_fix, chunk=n, reply=str(tp))
            if code != 0:
                self.log(f"replan chunk_{n:02d}: failed breakdown fix (rolling back checkpoint):\n{text}")
                _rollback()
                return False
        code, text = self._cmd(C.cmd_assemble)
        if code != 0:
            self.log(f"replan assemble failed (rolling back checkpoint):\n{text}")
            _rollback()
            return False
        return True

    def _invalidate_groups_from(self, g: int = 1) -> None:
        """Invalidate group/review state, stale replies, and written group files from group g onward."""
        st = self._state()
        for k in [k for k in list(st) if k.startswith(("group_", "review_group_"))]:
            num = int(k.rsplit("_", 1)[1])
            if num >= g:
                st.pop(k, None)
                self._forget(k)
        wdir = self.out / "written"
        if wdir.is_dir():
            for wp in sorted(wdir.glob("group_*.json")):
                try:
                    num = int(wp.stem.rsplit("_", 1)[1])
                except ValueError:
                    continue
                if num >= g:
                    wp.unlink()
        self._forget(f"group_{g:02d}")
        self._forget(f"review_group_{g:02d}")
        self._write_state(st)

    def _review_group(self, g: int) -> str:
        """Automatic narration-aware semantic review of one written group.
        Requires BOTH mechanical validation and semantic review to pass on the exact same saved prompt hash.
        Routes narration/plan errors back to the breakdown before rewriting affected prompts."""
        key = f"review_group_{g:02d}"
        out, group, budget, _ = C._writer_setup(self._ns(group=g))
        p = C._written_file(out, g)
        cur_hash = self._file_hash(p)
        written = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        if cur_hash and self._state().get(key) == cur_hash and not W.validate(group, written, budget):
            return "done"
        if self._state().get(key) and self._state().get(key) != cur_hash:
            # Prompt file changed after previous approval: invalidate cached review replies
            self._forget(key)
        expected = [it["id"] for it in group]
        for rnd in range(1, self.s.max_rounds + 1):
            written = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
            mech = W.validate(group, written, budget)
            if mech:
                self.log(f"{key}: mechanical check failed before review (round {rnd}); repairing")
                fp = self.out / "prompts" / f"write_fix_group_{g:02d}.txt"
                fp.write_text(W.build_fix_prompt(group, written, mech, budget), encoding="utf-8")
                fix_reply = self._reply(f"{key}_mechfix{rnd}", fp.read_text(encoding="utf-8"))
                self._cmd(C.cmd_wfix, group=g, reply=str(self._tmp(f"{key}_mechfix{rnd}", fix_reply)))
                continue
            self._cmd(C.cmd_wreview, group=g)
            rp = self.out / "prompts" / f"review_group_{g:02d}.txt"
            rname = key if rnd == 1 else f"{key}_round{rnd}"
            reply = self._reply(rname, rp.read_text(encoding="utf-8"))
            try:
                found = W.parse_review(reply, expected)
            except ValueError as exc:
                self.log(f"{key}: unreadable review ({exc}), retrying")
                continue
            self._cmd(C.cmd_wreview, group=g, reply=str(self._tmp(rname, reply)))
            if not found:
                # Re-verify mechanical validation on the exact saved revision before approving
                written = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
                if not W.validate(group, written, budget):
                    st = self._state()
                    st[key] = self._file_hash(p)
                    self._write_state(st)
                    self.log(f"{key}: clean")
                    return "done"
                self.log(f"{key}: review clean but mechanical validation failed; continuing repair")
                continue
            plan_faults = {sid: [m for m in msgs if m.startswith("narration not ok:")]
                           for sid, msgs in found.items()}
            plan_faults = {sid: msgs for sid, msgs in plan_faults.items() if msgs}
            if plan_faults:
                self.log(f"{key}: {len(plan_faults)} shot(s) failed narration check; routing to breakdown replan (round {rnd})")
                if not self._replan_shots(plan_faults, rnd):
                    break
                # Invalidate this and any downstream groups/reviews and remove obsolete written group files
                self._invalidate_groups_from(g)
                return "replan"
            self.log(f"{key}: {len(found)} shot(s) flagged by semantic review (round {rnd})")
            fp = self.out / "prompts" / f"write_fix_group_{g:02d}.txt"
            fp.write_text(W.build_fix_prompt(group, written, found, budget), encoding="utf-8")
            fix_reply = self._reply(f"{key}_fix{rnd}", fp.read_text(encoding="utf-8"))
            code, text = self._cmd(C.cmd_wfix, group=g, reply=str(self._tmp(f"{key}_fix{rnd}", fix_reply)))
            if code != 0:
                self.log(f"{key}: fix round {rnd} failed mechanical checks:\n{text}")
        self.log(f"{key}: semantic review still objects after {self.s.max_rounds} rounds")
        self._forget(key)
        return "stuck"

    def _assemble_with_repair(self) -> tuple[int, str]:
        """Run assemble; if cross-chunk validation errors occur, route them back to their owning chunks."""
        code, text = self._cmd(C.cmd_assemble)
        if code == 0:
            return 0, text
        sents = C._sentences(self._ns(), self.out)
        reg = C._registry(self._ns(), self.out)
        chunk_list = B.chunks(sents)
        for rnd in range(1, self.s.max_rounds + 1):
            all_scenes, all_sets = [], {}
            for n in range(1, len(chunk_list) + 1):
                cp = C._chunk_file(self.out, n)
                if not cp.is_file():
                    return code, text
                d = json.loads(cp.read_text(encoding="utf-8"))
                all_scenes.extend(d.get("scenes", []))
                B.merge_sets(all_sets, d.get("sets") or {})
            numbered = B.number(all_scenes)
            reg_all = B.add_new_places(reg, all_sets)
            faults = B.validate(numbered, sents, reg_all, min_hold=self.s.min_hold, max_hold=self.s.max_hold,
                                sets=all_sets, max_refs=self.s.max_refs, stages=C._stages(self.out),
                                max_wide_share=self.s.max_wide_share)
            errors = [f for f in faults if f["level"] == "error"]
            if not errors:
                return code, text
            shot_span = {sh["id"]: (sh["from"], sh["to"], sc["id"])
                         for sc in numbered for sh in sc.get("shots", [])}
            scene_first = {sc["id"]: sc["shots"][0]["from"] for sc in numbered if sc.get("shots")}
            by_chunk: dict[int, list[tuple[list[str], str]]] = {}
            for err in errors:
                sids = err.get("shots") or []
                s_from = shot_span[sids[0]][0] if sids and sids[0] in shot_span else (
                    scene_first.get((err.get("scenes") or [""])[0]))
                if s_from is None:
                    continue
                for idx, (a, b) in enumerate(chunk_list, 1):
                    if a <= s_from <= b:
                        by_chunk.setdefault(idx, []).append((sids, err["msg"]))
                        break
            if not by_chunk:
                return code, text
            checkpoints: dict[Path, bytes] = {}
            tmp_replies: list[Path] = []
            def _rollback() -> None:
                for path, raw in checkpoints.items():
                    path.write_bytes(raw)
                for tp in tmp_replies:
                    if tp.is_file():
                        tp.unlink()
            repaired_all = True
            for n, items in sorted(by_chunk.items()):
                cp = C._chunk_file(self.out, n)
                checkpoints[cp] = cp.read_bytes()
                chunk_data = json.loads(cp.read_text(encoding="utf-8"))
                scenes = chunk_data.get("scenes", [])
                c_sets = C._earlier_sets(self.out, n)
                B.merge_sets(c_sets, chunk_data.get("sets") or {})
                c_reg = B.add_new_places(reg, c_sets)
                local_by_from = {sh["from"]: (sh["id"], sc["id"])
                                 for sc in scenes for sh in sc.get("shots", [])}
                c_faults = []
                for sids, msg in items:
                    lsids, lscs = [], []
                    for sid in sids:
                        if sid in shot_span and shot_span[sid][0] in local_by_from:
                            lsid, lsc = local_by_from[shot_span[sid][0]]
                            lsids.append(lsid)
                            if lsc not in lscs:
                                lscs.append(lsc)
                    if not lsids and scenes and scenes[0].get("shots"):
                        lsids = [scenes[0]["shots"][0]["id"]]
                        lscs = [scenes[0]["id"]]
                    c_faults.append({"level": "error", "where": lsids[0], "msg": msg, "shots": lsids, "scenes": lscs})
                fp = self.out / "prompts" / f"fix_chunk_{n:02d}.txt"
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(B.build_fix_prompt(scenes, c_faults, sents, c_reg,
                                                 min_hold=self.s.min_hold, max_hold=self.s.max_hold,
                                                 sets=c_sets, stages=C._stages(self.out)),
                              encoding="utf-8")
                sig = hashlib.sha1((self._file_hash(cp) + "|" + json.dumps(items)).encode("utf-8")).hexdigest()[:8]
                rkey = f"assemble_fix_chunk_{n:02d}_{sig}_r{rnd}"
                reply = self._reply(rkey, fp.read_text(encoding="utf-8"))
                tp = self._tmp(rkey, reply)
                tmp_replies.append(tp)
                fcode, ftext = self._cmd(C.cmd_fix, chunk=n, reply=str(tp))
                if fcode != 0:
                    self.log(f"assemble fix chunk_{n:02d}: failed (rolling back):\n{ftext}")
                    _rollback()
                    repaired_all = False
                    break
            if not repaired_all:
                continue
            code, text = self._cmd(C.cmd_assemble)
            if code == 0:
                self._invalidate_groups_from(1)
                return 0, text
            _rollback()
        return code, text

    def _run(self) -> dict:
        self._check_inputs()
        sents = C._sentences(self._ns(), self.out)
        for n in range(1, len(B.chunks(sents)) + 1):
            key = f"chunk_{n:02d}"
            res = self._unit(
                key, "breakdown_chunk", n,
                lambda n=n: self._cmd(C.cmd_prompt, chunk=n),
                lambda p, n=n: self._cmd(C.cmd_check, chunk=n, reply=str(p)),
                lambda p, n=n: self._cmd(C.cmd_fix, chunk=n, reply=str(p)),
                lambda n: self.out / "prompts" / f"fix_chunk_{n:02d}.txt")
            if res != "done":
                return {"status": "stuck", "at": key}
        code, text = self._assemble_with_repair()
        if code:
            return {"status": "stuck", "at": "assemble", "detail": text}
        out, group, budget, total = C._writer_setup(self._ns(group=1))
        g = 1
        replan_counts: dict[int, int] = {}
        while g <= total:
            key = f"group_{g:02d}"
            res = self._unit(
                key, "write_group", g,
                lambda g=g: self._cmd(C.cmd_wprompt, group=g),
                lambda p, g=g: self._cmd(C.cmd_wcheck, group=g, reply=str(p)),
                lambda p, g=g: self._cmd(C.cmd_wfix, group=g, reply=str(p)),
                lambda g: self.out / "prompts" / f"write_fix_group_{g:02d}.txt",
                lambda g=g: self._cmd(C.cmd_wfallback, group=g))
            if res != "done":
                return {"status": "stuck", "at": key}
            if self.s.semantic_review:
                rres = self._review_group(g)
                if rres == "replan":
                    replan_counts[g] = replan_counts.get(g, 0) + 1
                    if replan_counts[g] > self.s.max_rounds:
                        return {"status": "stuck", "at": f"review_{key}"}
                    _, _, _, total = C._writer_setup(self._ns(group=1))
                    continue
                if rres != "done":
                    return {"status": "stuck", "at": f"review_{key}"}
            g += 1
        code, text = self._cmd(C.cmd_export)
        return {"status": "done" if code == 0 else "stuck", "at": "export", "shotlist": str(self.out / "shotlist.json"),
                "notes": text.strip().splitlines()[-3:]}
