"""The Studio stage for plan2: shaped like webstages.run_storyboard
(cfg, pid, transport, writer, log, should_stop, same_chats).

Everything is written under <production>\\plan_v2. The production's own shotlist.json,
refs and renders are never touched; a finished run leaves plan_v2\\shotlist.json for
you to look at and adopt on purpose.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from . import breakdown as B
from .run import FileAsk, Runner, Settings, archive
from .webroute import WebAsk


class Stopped(RuntimeError):
    """The user stopped the run between two prompts."""


def settings_for(profile, plan: dict | None = None, max_refs: int | None = None,
                 branch: bool = True, max_wide_share: float | None = None) -> Settings:
    """The channel's choices: hold limits and motion codes from its profile and plan
    (the plan's max_hold is the effective cap), refs per shot from the setting."""
    s = Settings.from_profile(profile, max_refs=max_refs)
    s.branch = bool(branch)
    if max_wide_share and not s.max_wide_share:             # the channel profile wins over the global setting
        s.max_wide_share = float(max_wide_share)
    cap = (plan or {}).get("max_hold")
    if cap:
        s.max_hold = float(cap)
    return s


class _Guarded:
    """An ask function that checks the stop button before every prompt."""
    def __init__(self, ask, should_stop):
        self.ask, self.should_stop = ask, should_stop

    def __call__(self, name: str, prompt: str) -> str:
        if self.should_stop():
            raise Stopped("Stopped by you.")
        return self.ask(name, prompt)


def run_in(pdir, ask, settings: Settings, log: Callable[[str], None] = print,
           should_stop: Callable[[], bool] = lambda: False) -> dict:
    """The whole loop for the production folder ``pdir``; resumable."""
    out = Path(pdir) / B.PLAN_DIR
    return Runner(pdir, out, _Guarded(ask, should_stop), settings, log).run()


def run_plan2(cfg, pid: int, transport, writer: str = "zai",
              log: Callable[[str], None] = print,
              should_stop: Callable[[], bool] = lambda: False,
              same_chats: bool = False) -> dict:
    """Plan the production through the web chat of ``writer``. Returns the runner's result
    ({"status": "done", "shotlist": path, ...}); raises StageFailed when a chunk or group
    stays faulty after its fix rounds."""
    from .. import external_prompts as ep, studio, webstages
    ctx = ep._context(cfg, pid)
    plan = ep._plan_inputs(cfg, pid, ctx)
    settings = settings_for(plan["profile"], plan, getattr(cfg, "max_refs_per_shot", None),
                            getattr(cfg, "plan2_branch", True), getattr(cfg, "plan2_max_wide_share", None))
    pdir = studio.prod_dir(cfg, pid)
    if (Path(pdir) / B.PLAN_DIR / "shotlist.json").is_file():       # the last plan finished: this is a new run
        archive(Path(pdir) / B.PLAN_DIR, log)
    res = run_in(pdir, WebAsk(transport, writer, log), settings, log, should_stop)
    if res["status"] != "done":
        raise webstages.StageFailed(f"plan2 stopped at {res.get('at') or res.get('name')}: "
                                    f"{res.get('detail') or res['status']}")
    log(f"plan2 done: {res['shotlist']}")
    return res


def run_plan2_copy_paste(cfg, pid: int, log: Callable[[str], None] = print) -> dict:
    """The copy-for-another-chat route. Returns {"status": "waiting", "name", "reply_path"}
    while a reply is missing (the prompt is in plan_v2\\chat\\inbox\\<name>.txt); call it again
    after saving the reply there, until the status is "done"."""
    from .. import external_prompts as ep, studio
    ctx = ep._context(cfg, pid)
    plan = ep._plan_inputs(cfg, pid, ctx)
    settings = settings_for(plan["profile"], plan, getattr(cfg, "max_refs_per_shot", None),
                            getattr(cfg, "plan2_branch", True), getattr(cfg, "plan2_max_wide_share", None))
    pdir = studio.prod_dir(cfg, pid)
    return run_in(pdir, FileAsk(Path(pdir) / B.PLAN_DIR / "chat"), settings, log)
