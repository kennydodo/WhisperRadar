"""plan2 step 3a: the reference registry and the optional variant timeline.

Built by code from the production's ``refs\\`` folder and the existing
``refcatalog`` (what exists, what each image shows). Nothing here knows any
name, age or place: a family is just refs that share a name prefix, and which
variant is active when comes only from ``stages.json`` (optional).

    python -m whisperradar.plan2.registry <production dir>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .. import refcatalog

PLAN_DIR = "plan_v2"
REGISTRY_FILE = "registry.json"
STAGES_FILE = "stages.json"
SEPARATE_KEY = "_separate"      # stages.json: ids that look like variants but are not


# ---- registry ----------------------------------------------------------------

def _families(ids: list[str]) -> dict[str, str]:
    """{id: family root}. The root is the shortest id of the same kind that the
    id continues after an underscore (X, X_A, X_A_B all belong to X)."""
    out = {}
    pool = sorted(ids, key=lambda s: (len(s), s))
    for i in ids:
        root = i
        for cand in pool:
            if cand != i and i.startswith(cand + "_") \
                    and refcatalog.kind_of(cand) == refcatalog.kind_of(i):
                root = cand
                break
        out[i] = root
    return out


def build(pdir, separate=()) -> dict:
    """The registry of a production: every image in refs\\ with kind, file,
    description, family and 'always'. Problems are listed, never raised.
    ``separate``: ids that only look like variants (same name start) but are
    their own thing; each becomes its own family."""
    pdir = Path(pdir)
    refs_dir = pdir / "refs"
    faults: list[dict] = []
    notes: list[str] = []
    if not refs_dir.is_dir():
        faults.append({"level": "error", "id": "", "msg": "no refs folder in the production"})
        return {"refs": {}, "families": {}, "faults": faults, "notes": notes}

    seen: dict[str, str] = {}
    for f in sorted(refs_dir.iterdir()):
        if f.is_file() and f.suffix.lower() in refcatalog.IMAGE_EXTS:
            if f.stem in seen:
                faults.append({"level": "warning", "id": f.stem,
                               "msg": f"two files share the id {f.stem} ({seen[f.stem]}, {f.name}); "
                                      f"{seen[f.stem]} is used"})
            else:
                seen[f.stem] = f.name

    has_cat = refcatalog.has_catalog(pdir)
    cat = refcatalog.catalog(pdir) if has_cat else {}
    if not has_cat:
        notes.append("no refs_catalog.json: descriptions are derived from the file names")

    # a variant the catalog declares but that has no picture yet (adult Leon next to a child Leon file) is kept
    # as a PENDING member of its family, so the timeline is checked against it and a shot that needs it waits
    # for its picture instead of silently using the version that exists
    pending = [s for s in cat if s not in seen and refcatalog.kind_of(s) in ("CH", "BG", "OBJ")]
    fam_all = _families(list(seen) + pending)
    pending = [s for s in pending if any(fam_all[s] == fam_all[r] for r in seen)]
    fam = _families(list(seen) + pending)
    for sid in separate:
        if sid in fam:
            fam[sid] = sid
        else:
            faults.append({"level": "warning", "id": sid,
                           "msg": "listed as separate in stages.json but not in refs"})
    refs: dict[str, dict] = {}
    for stem, name in seen.items():
        e = cat.get(stem) or {}
        kind = refcatalog.kind_of(stem)
        refs[stem] = {
            "kind": kind,
            "file": f"refs/{name}",
            "description": e.get("description") or refcatalog.derived_description(stem),
            "always": bool(e.get("always", kind == "other")),
            "family": fam[stem],
        }
        if kind == "other":
            faults.append({"level": "warning", "id": stem,
                           "msg": "name does not start with CH_, BG_ or OBJ_; treated as always available"})

    for stem in pending:
        e = cat.get(stem) or {}
        refs[stem] = {"kind": refcatalog.kind_of(stem), "file": None, "pending": True,
                      "description": e.get("description") or refcatalog.derived_description(stem),
                      "always": False, "family": fam[stem]}
        faults.append({"level": "warning", "id": stem,
                       "msg": f"{stem} is declared in refs_catalog.json but has no picture yet; it counts as a "
                              f"version of {fam[stem]}, and a shot that needs it waits until it is made"})
    families: dict[str, list[str]] = {}
    for stem, r in refs.items():
        families.setdefault(r["family"], []).append(stem)
    for root, members in families.items():
        members.sort(key=lambda s: (s != root, s))
    for stem in cat:
        if stem not in refs and stem not in pending:
            faults.append({"level": "warning", "id": stem,
                           "msg": "listed in refs_catalog.json but there is no image file for it"})
    return {"refs": refs, "families": families, "faults": faults, "notes": notes}


def multi_variant_families(reg: dict) -> list[str]:
    return sorted(r for r, m in reg["families"].items() if len(m) > 1)


# ---- stages (optional variant timeline) ----------------------------------------

def load_stages(pdir) -> dict:
    p = Path(pdir) / PLAN_DIR / STAGES_FILE
    if not p.is_file():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def validate_stages(reg: dict, stages: dict) -> list[dict]:
    """Faults in a stages file; each names the family and the entry."""
    out: list[dict] = []

    def f(level, fam, msg):
        out.append({"level": level, "id": fam, "msg": msg})

    for fam, entries in (stages or {}).items():
        if fam == SEPARATE_KEY:
            continue
        members = reg["families"].get(fam)
        if members is None:
            f("error", fam, f"family {fam} is not in the registry")
            continue
        if not isinstance(entries, list):
            f("error", fam, "entries must be a list")
            continue
        last = None
        for k, e in enumerate(entries):
            if not isinstance(e, dict):
                f("error", fam, f"entry {k + 1} is not an object")
                continue
            v = e.get("variant")
            if v not in members:
                f("error", fam, f"entry {k + 1}: variant {v!r} is not a member of {fam} "
                                f"(members: {', '.join(members)})")
            if "scene" in e:
                continue
            frm = e.get("from")
            if not isinstance(frm, int) or isinstance(frm, bool) or frm < 1:
                f("error", fam, f"entry {k + 1}: 'from' must be a sentence id (1 or more)")
                continue
            if last is not None and frm <= last:
                f("error", fam, f"entry {k + 1}: 'from' {frm} is not after the previous entry ({last})")
            last = frm
    for fam in multi_variant_families(reg):
        if fam not in (stages or {}):
            f("warning", fam, f"{fam} has {len(reg['families'][fam])} variants and no timeline; "
                              f"the base ref {fam} is used everywhere")
    return out


def resolve(reg: dict, stages: dict, ref_id: str, sentence: int, scene: str | None = None) -> str:
    """The ref to use for ``ref_id`` (any member of a family) at a sentence.
    A scene override wins; otherwise the last timeline entry with from <= sentence;
    before the first entry, or with no timeline, the family root."""
    info = reg["refs"].get(ref_id)
    if info is None:
        raise KeyError(ref_id)
    fam = info["family"]
    members = reg["families"][fam]
    if len(members) == 1:
        return members[0]
    entries = (stages or {}).get(fam) or []
    if scene is not None:
        for e in entries:
            if e.get("scene") == scene and e.get("variant") in members:
                return e["variant"]
    chosen = fam
    for e in entries:
        if "scene" in e:
            continue
        if isinstance(e.get("from"), int) and e["from"] <= sentence and e.get("variant") in members:
            chosen = e["variant"]
    return chosen


# ---- files and CLI -------------------------------------------------------------

def write(pdir, reg: dict) -> Path:
    out = Path(pdir) / PLAN_DIR
    out.mkdir(parents=True, exist_ok=True)
    p = out / REGISTRY_FILE
    p.write_text(json.dumps(reg, indent=1, ensure_ascii=False), encoding="utf-8")
    return p


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="plan2 step 3a: build the reference registry")
    ap.add_argument("production", help="production folder (has refs\\ inside)")
    ap.add_argument("--no-write", action="store_true", help="print only, write nothing")
    a = ap.parse_args(argv)
    reg = build(a.production, load_stages(a.production).get(SEPARATE_KEY, []))
    if not a.no_write and reg["refs"]:
        write(a.production, reg)
    kinds: dict[str, int] = {}
    for r in reg["refs"].values():
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    print(f"refs {len(reg['refs'])} {kinds}; families {len(reg['families'])}; "
          f"with several variants {len(multi_variant_families(reg))}")
    for n in reg["notes"]:
        print("note:", n)
    for f in reg["faults"]:
        print(f"{f['level']}: {f['id']}: {f['msg']}")
    return 1 if any(f["level"] == "error" for f in reg["faults"]) else 0


if __name__ == "__main__":
    sys.exit(main())
