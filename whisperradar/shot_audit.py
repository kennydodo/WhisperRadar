"""Post-shotlist mismatch auditor for characters (CH_), objects (OBJ_), and backgrounds (BG_).

Run after shotlist.json is complete (from the Stage 5 UI button or CLI) to flag
every prompt with missing, unreferenced, conflicting, or mismatched CH/OBJ/BG refs
and character Left/Right positions.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from . import lean_shots


def _strip_negated(text: str, phrase: str) -> str:
    """Remove negated, earlier-context, or off-screen mentions of a character/object phrase."""
    esc = re.escape(phrase)
    # e.g. "without Joe", "No invented visit or waiting Joe", "earlier whiteboard celebration"
    t = re.sub(
        rf"\b(?:without|no|not|absent|missing|never|after|before|earlier|previous|excluding|except|from)\b[^.;,\n]{{0,45}}\b{esc}\b",
        "",
        text,
        flags=re.I,
    )
    # e.g. "Joe is not present", "The letter is absent"
    t = re.sub(
        rf"\b{esc}(?:'s|’s)?\s+(?:is|are|was|were)\s+(?:not\s+present|absent|missing|away|gone)\b",
        "",
        t,
        flags=re.I,
    )
    # e.g. "Renata remains in the adjoining kitchen" (off-screen in another room)
    t = re.sub(
        rf"\b{esc}\b[^.;,\n]{{0,30}}\b(?:remains?|stays?)\s+(?:off[- ]screen|in\s+the\s+(?:adjoining|other|next)\s+\w+)",
        "",
        t,
        flags=re.I,
    )
    # e.g. "Amos's reply", "Joe's message" (off-screen reference)
    t = re.sub(
        rf"\b{esc}(?:'s|’s)\s+(?:reply|message|text|email|call|voice|note)\b",
        "",
        t,
        flags=re.I,
    )
    return t


def _obj_phrase(ref_id: str) -> str:
    """OBJ_PEWTER_COROLLA -> 'pewter corolla'."""
    s = re.sub(r"^OBJ_", "", ref_id.strip(), flags=re.I)
    s = re.sub(r"_\d+$", "", s)
    return s.replace("_", " ").strip().lower()


def _age_bucket(text: str) -> str:
    low = text.lower()
    if re.search(r"\b(child|kid|toddler|boy|girl|[4-9][- ]year[- ]old|1[0-2][- ]year[- ]old)\b", low):
        return "child"
    if re.search(r"\b(teen|teenager|teenage|adolescent|1[3-9][- ]year[- ]old)\b", low):
        return "teen"
    if re.search(r"\b(20s|twenties|2[0-9][- ]year[- ]old)\b", low):
        return "20s"
    if re.search(r"\b(30s|thirties|3[0-9][- ]year[- ]old|40s|forties|4[0-9][- ]year[- ]old)\b", low):
        return "30_40"
    if re.search(r"\b(50s|fifties|5[0-9][- ]year[- ]old|60s|sixties|6[0-9][- ]year[- ]old|elderly|old man|old woman)\b", low):
        return "50_plus"
    return ""


def _ref_age_bucket(ref_id: str) -> str:
    up = ref_id.upper()
    if re.search(r"_(?:YOUNG|KID|CHILD)\b", up):
        return "child"
    if re.search(r"_TEENS?\b", up):
        return "teen"
    if re.search(r"_20S?\b", up):
        return "20s"
    if re.search(r"_(?:30[-_]40|30S?|40S?)\b", up):
        return "30_40"
    if re.search(r"_(?:50S?|60S?|OLD|ELDERLY)\b", up):
        return "50_plus"
    return ""


def audit_shotlist(shotlist: dict, beats: dict | None = None,
                   catalog: dict | None = None) -> dict:
    """Audit a completed shotlist.json for CH/OBJ/BG and position mismatches.

    Returns {"total_shots", "total_images", "flagged_count", "findings": [...]}.
    """
    shots = shotlist.get("shots") or []
    images = shotlist.get("images") or []
    reg = shotlist.get("refs") or {}
    ref_prompts = shotlist.get("refPrompts") or {}
    cat_refs = (catalog or {}).get("refs") or {}

    cues_by_file: dict[str, list[str]] = {}
    for s in shots:
        asset = str(s.get("asset") or "")
        if asset:
            cues_by_file.setdefault(asset, []).append(str(s.get("cues") or ""))

    beat_by_prompt: dict[str, dict] = {}
    loc_bg_counts: dict[str, dict[str, int]] = {}
    for b in (beats or {}).get("beats") or []:
        pr_key = re.sub(r"\s+", " ", str(b.get("prompt") or "")).strip()
        if pr_key:
            beat_by_prompt[pr_key] = b
        loc = lean_shots.normalize_location(b.get("location"))
        if loc:
            for r in (b.get("refs") or []):
                if str(r).upper().startswith("BG_"):
                    loc_bg_counts.setdefault(loc, {})[r] = loc_bg_counts.get(loc, {}).get(r, 0) + 1

    loc_dominant_bg: dict[str, str] = {}
    for loc, counts in loc_bg_counts.items():
        if len(counts) == 1:
            bg, cnt = next(iter(counts.items()))
            if cnt >= 2:
                loc_dominant_bg[loc] = bg

    char_stems: dict[str, list[str]] = {}
    obj_phrases: dict[str, str] = {}
    for r in reg:
        up = str(r).upper()
        if up.startswith("CH_"):
            stem = lean_shots._char_stem(r)
            if len(stem) >= 3 and " " not in stem:
                char_stems.setdefault(stem, []).append(r)
        elif up.startswith("OBJ_"):
            phr = _obj_phrase(r)
            if len(phr) >= 5 and (" " in phr or len(phr) >= 6):
                obj_phrases[r] = phr

    findings: list[dict] = []

    def add(fname: str, kind: str, msg: str) -> None:
        findings.append({
            "file": fname,
            "cues": ", ".join(cues_by_file.get(fname, [])) or "?",
            "kind": kind,
            "message": msg,
        })

    for im in images:
        fname = str(im.get("file") or "")
        pr = str(im.get("prompt") or "")
        pr_low = pr.lower()
        irefs = list(im.get("refs") or [])

        for r in irefs:
            up = str(r).upper()
            kind = "CH" if up.startswith("CH_") else "OBJ" if up.startswith("OBJ_") else "BG" if up.startswith("BG_") else "REG"
            if r not in reg:
                add(fname, "REG", f"Ref '{r}' is attached to this prompt but missing from top-level refs.")
            elif reg[r] is None and not str(ref_prompts.get(r) or "").strip():
                add(fname, "REG", f"Ref '{r}' is null in top-level refs but has no entry in refPrompts.")
            if r not in pr:
                add(fname, kind, f"Ref '{r}' is attached in refs[] but not named in the prompt as Name ({r}).")

        bg_refs = [r for r in irefs if str(r).upper().startswith("BG_")]

        for r in irefs:
            desc = str(ref_prompts.get(r) or (cat_refs.get(r) or {}).get("description") or "").lower()
            if not desc:
                continue
            if ("interior" in desc and "exterior" not in desc
                    and "exterior" in pr_low and "interior" not in pr_low):
                add(fname, "BG", f"Ref '{r}' is an interior reference, but the prompt describes an exterior shot.")
            elif ("exterior" in desc and "interior" not in desc
                  and "interior" in pr_low and "exterior" not in pr_low):
                add(fname, "BG", f"Ref '{r}' is an exterior reference, but the prompt describes an interior shot.")

        for stem, c_refs in char_stems.items():
            pr_clean = _strip_negated(pr, stem)
            if re.search(rf"\b{re.escape(stem)}\b", pr_clean, re.I):
                attached = [r for r in irefs if r in c_refs]
                if not attached:
                    add(fname, "CH", f"Prompt mentions '{stem}' without attaching a character ref ({'/'.join(c_refs)}).")
                else:
                    pr_age = _age_bucket(pr)
                    if pr_age:
                        matching_age_refs = [r for r in c_refs if _ref_age_bucket(r) == pr_age]
                        if matching_age_refs and not any(r in matching_age_refs for r in attached):
                            add(fname, "CH",
                                f"Prompt describes '{stem}' in age '{pr_age}' while attaching {', '.join(attached)} "
                                f"(available: {', '.join(matching_age_refs)}).")

        for obj_ref, phr in obj_phrases.items():
            if obj_ref in irefs:
                continue
            pr_obj_clean = _strip_negated(pr_low, phr)
            m_obj = re.search(rf"\b{re.escape(phr)}\b", pr_obj_clean)
            if m_obj:
                after = pr_obj_clean[m_obj.end():m_obj.end() + 70]
                if re.match(r"\s*\(obj_", after):
                    continue
                if re.search(r"\([^)]*(?:integrated|pictured|existing|part of)\s+[^)]*bg_", after):
                    continue
                add(fname, "OBJ", f"Prompt mentions '{phr}' without attaching '{obj_ref}'.")

        b = beat_by_prompt.get(re.sub(r"\s+", " ", pr).strip())
        if b:
            loc = lean_shots.normalize_location(b.get("location"))
            dom_bg = loc_dominant_bg.get(loc)
            if dom_bg and bg_refs and dom_bg not in bg_refs:
                add(fname, "BG", f"Location '{b.get('location')}' normally uses '{dom_bg}', but this shot uses {', '.join(bg_refs)}.")
            pos = lean_shots.parse_positions(b.get("positions"))
            sides = set(pos.values())
            if "left" in sides and "right" in sides:
                if "left" not in pr_low or "right" not in pr_low:
                    add(fname, "POS", f"positions is '{b.get('positions')}', but prompt omits 'left' or 'right'.")
                else:
                    for name, side in pos.items():
                        opp = "right" if side == "left" else "left"
                        opp_pat = (
                            rf"\b{re.escape(name)}\b(?:\s*\([^)]*\))?\s+"
                            rf"(?:(?:is|stands|sits)\s+)?(?:(?:on|at)\s+(?:the\s+)?)?{opp}\b"
                        )
                        if re.search(opp_pat, pr_low):
                            add(fname, "POS", f"positions puts '{name}' on {side}, but prompt puts '{name}' on {opp}.")

    flagged_files = {f["file"] for f in findings}
    return {
        "total_shots": len(shots),
        "total_images": len(images),
        "flagged_count": len(flagged_files),
        "findings": findings,
    }


def audit_production(pdir: str | Path) -> dict:
    """Load shotlist.json (plus optional beats.json and refs_catalog.json) and audit."""
    p = Path(pdir)
    sl_path = p / "shotlist.json"
    if not sl_path.is_file():
        raise FileNotFoundError(f"No shotlist.json in {p}")
    sl = json.loads(sl_path.read_text(encoding="utf-8"))
    beats = None
    bt_path = p / "beats.json"
    if bt_path.is_file():
        try:
            beats = json.loads(bt_path.read_text(encoding="utf-8"))
        except ValueError:
            beats = None
    catalog = None
    for cand in (p / "refs_catalog.json", p / "_work" / "refs_catalog.json"):
        if cand.is_file():
            try:
                catalog = json.loads(cand.read_text(encoding="utf-8"))
                break
            except ValueError:
                pass
    return audit_shotlist(sl, beats=beats, catalog=catalog)


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print("Usage: python -m whisperradar.shot_audit <production_dir>")
        return 2
    res = audit_production(args[0])
    print(f"Shots: {res['total_shots']} | Images: {res['total_images']} | "
          f"Flagged prompts: {res['flagged_count']} | Findings: {len(res['findings'])}")
    for f in res["findings"]:
        print(f"  [{f['kind']}] {f['file']} (cues {f['cues']}): {f['message']}")
    return 1 if res["findings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
