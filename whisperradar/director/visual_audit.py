"""Stage 6 Post-Generation Visual Audit checklist & flagged-shot re-queue."""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

AUDIT_CHECKS = (
    ("positions", "L/R character positions locked & not swapped"),
    ("wardrobe", "Wardrobe matches locked character outfit"),
    ("road", "Nobody standing/walking in the asphalt road"),
    ("setback", "House set back behind lawn & sidewalk (not at curb)"),
    ("furniture", "No invented kitchen island / extra tables / counters"),
    ("beige_void", "No beige-void or blank neutral background leakage"),
    ("overlay_digits", "Transparent figure overlay exact & papers/screens blank"),
    ("distinct", "Characters look distinct (no clone faces / age mismatch)"),
)

AUDIT_FILE = "visual_audit.json"


def load_audit(pdir: str | Path) -> dict:
    p = Path(pdir) / AUDIT_FILE
    if not p.is_file():
        return {"flagged": {}, "checked": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"flagged": {}, "checked": []}
    except (OSError, ValueError):
        return {"flagged": {}, "checked": []}


def save_audit(pdir: str | Path, data: dict) -> Path:
    p = Path(pdir) / AUDIT_FILE
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return p


def queue_regeneration(pdir: str | Path, files: list[str], *, reasons: dict[str, str] | None = None) -> dict:
    """Move flagged PNGs into ``images_rejected/<timestamp>/`` so FlowBatch re-renders only them."""
    p = Path(pdir)
    img_dir = p / "images"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    rej_dir = p / "images_rejected" / stamp
    moved = []
    for raw in files:
        name = Path(str(raw)).name
        src = img_dir / name
        if src.is_file():
            rej_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(rej_dir / name))
            moved.append(name)
    audit = load_audit(p)
    flagged = dict(audit.get("flagged") or {})
    for name in moved:
        flagged.pop(name, None)
    audit["flagged"] = flagged
    if reasons:
        history = list(audit.get("history") or [])
        history.append({"at": stamp, "files": moved, "reasons": reasons})
        audit["history"] = history[-20:]
    save_audit(p, audit)
    return {"moved": moved, "rejected_dir": str(rej_dir) if moved else ""}
