"""The planner routes for the runner: the webchat with the selected LLM, or copy-paste.

The Studio dropdown lists ``route_choices()``; ``open_ask`` turns the chosen one into the
``ask(name, prompt) -> reply`` function the runner needs. Both routes get the same prompts.
"""
from __future__ import annotations

import contextlib
from pathlib import Path

from . import breakdown as B
from .run import FileAsk

COPY_PASTE = "copy-paste"
READY_WAIT = 20.0          # seconds a reply may sit without valid JSON before the chat is nudged


def json_ready(text: str) -> bool:
    """A reply is finished when it holds a JSON object the parser can read."""
    try:
        return isinstance(B.extract_json(text or ""), dict)
    except Exception:
        return False


json_ready.ready_wait = READY_WAIT


class WebAsk:
    """``ask(name, prompt)`` over a webchat transport: ONE chat per stage (all the breakdown
    chunks share one, all the writer groups share another), so a production leaves a couple of
    chats behind instead of dozens. A fix round continues the chat of its unit. A stage chat is
    replaced after ``MAX_ASKS`` prompts (a long one drifts) or when it was lost (window closed)."""

    MAX_ASKS = 8

    def __init__(self, transport, site: str, log=print, max_asks: int | None = None):
        self.transport, self.site, self.log = transport, site, log
        self.max_asks = max_asks or self.MAX_ASKS
        self._chat: dict[str, dict] = {}        # stage -> {"url": ..., "asks": n}

    @staticmethod
    def stage_of(name: str) -> str:
        """``chunk_03`` / ``chunk_03_fix1`` -> ``chunk``; ``group_02_retry1`` -> ``group``."""
        return name.split("_", 1)[0] or name

    def __call__(self, name: str, prompt: str) -> str:
        from ..webchat import ChatLost
        stage = self.stage_of(name)
        cur = self._chat.get(stage)
        cont = bool(cur and cur["url"] and cur["asks"] < self.max_asks)
        self.log(f"{name}: asking {self.site} ({len(prompt):,} characters, "
                 f"{'same chat as ' + stage if cont else 'new chat'})")
        if cont:
            self.transport.adopt(self.site, cur["url"])
            try:
                reply = self.transport.ask(self.site, prompt, new_chat=False, ready=json_ready)
            except ChatLost:
                # the prompt was not sent: start the stage's chat again with the same prompt
                self.log(f"{name}: the {stage} chat is not open any more; opening a new one")
                cont = False
        if not cont:
            reply = self.transport.ask(self.site, prompt, new_chat=True, ready=json_ready)
            cur = self._chat[stage] = {"url": None, "asks": 0}
        cur["asks"] += 1
        cur["url"] = (self.transport.urls() or {}).get(self.site) or cur["url"]
        return reply


def route_choices(builtin_keys=()) -> list[str]:
    """What the dropdown offers: the webchat sites, then copy-paste."""
    return [*builtin_keys, COPY_PASTE]


@contextlib.contextmanager
def open_ask(route: str, *, cfg=None, folder=None, log=print):
    """Yields the ask function for ``route`` (a webchat site key, or ``copy-paste``)."""
    if route == COPY_PASTE:
        if folder is None:
            raise ValueError("copy-paste needs a folder for the inbox and replies")
        yield FileAsk(Path(folder))
        return
    from .. import webstages            # only the webchat routes need the browser stack
    with webstages.web_transport(cfg, log) as transport:
        yield WebAsk(transport, route, log)
