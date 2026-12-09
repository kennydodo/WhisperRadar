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
    """``ask(name, prompt)`` over a webchat transport: a NEW chat per prompt, so a long
    run never drifts on an old conversation, and a reply is accepted once it parses."""

    def __init__(self, transport, site: str, log=print):
        self.transport, self.site, self.log = transport, site, log

    def __call__(self, name: str, prompt: str) -> str:
        self.log(f"{name}: asking {self.site} ({len(prompt):,} characters)")
        return self.transport.ask(self.site, prompt, new_chat=True, ready=json_ready)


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
