"""Images already on disk that no longer match the shotlist being adopted.

Generation skips any file that already exists, so a shot whose prompt or refs changed
(or whose id moved to a different picture) would silently keep its old image. A new
channel style does the same: every existing image would stay in the old look.
"""
from __future__ import annotations

from pathlib import Path


def _key(entry: dict) -> tuple:
    return (entry.get("prompt"), list(entry.get("refs") or []))


def stale_images(old: dict | None, new: dict, *dirs) -> list[str]:
    """Names of the shots whose picture is already on disk (in any of ``dirs``, e.g. images\\
    and FlowBatch's flow_images\\, whose files may carry a tier suffix) but whose prompt or refs
    differ from ``old``, whose shot is gone from ``new``, or - when the style changed - all of them.
    Nothing is touched; the caller tells the user."""
    if not old:
        return []
    restyled = (old.get("style") or "") != (new.get("style") or "")
    was = {i["file"]: _key(i) for i in old.get("images", []) if i.get("file")}
    now = {i["file"]: _key(i) for i in new.get("images", []) if i.get("file")}
    stems = {name.rpartition(".")[0] or name: name for name in was}
    out: set[str] = set()
    for d in dirs:
        d = Path(d)
        if not d.is_dir():
            continue
        for p in d.iterdir():
            if not p.is_file():
                continue
            name = stems.get(p.stem)
            if name is None:                                  # FlowBatch tier file: <stem>_<tier>.png
                name = next((n for s, n in stems.items() if p.stem.startswith(s + "_")), None)
            if name and (restyled or now.get(name) != was[name]):
                out.add(name)
    return sorted(out)
