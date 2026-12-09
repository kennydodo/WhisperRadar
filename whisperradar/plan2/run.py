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
                  + list(d.glob(f"{key}_retry*.txt"))) if d.is_dir() else []:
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
        code, text = self._cmd(C.cmd_assemble)
        if code:
            return {"status": "stuck", "at": "assemble", "detail": text}
        out, group, budget, total = C._writer_setup(self._ns(group=1))
        for g in range(1, total + 1):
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
        code, text = self._cmd(C.cmd_export)
        return {"status": "done" if code == 0 else "stuck", "at": "export", "shotlist": str(self.out / "shotlist.json"),
                "notes": text.strip().splitlines()[-3:]}
