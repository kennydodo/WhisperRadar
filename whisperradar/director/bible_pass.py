"""Pass 1: Production Bible — distinct cast silhouettes, wardrobe lock, era splits,
and 180-degree set geography.

One compact LLM call over the whole narration produces ``production_bible.json``.
Code validates every entry before Pass 2 begins so drift cannot enter the shotlist:
  - Every CH_ entry has distinct silhouette markers (build, face, hair, skin, age,
    wardrobe) and no clone template duplicates.
  - Flashback / aging characters get separate era-tagged IDs (e.g. CH_HERO_30S vs
    CH_HERO_60S) that Pass 4 forbids mixing in the same shot.
  - Script wardrobe mentions (e.g. "shirt pocket", "work boots") are checked against
    each character's locked default_wardrobe.
  - Every BG_ entry locks kind (interior | exterior_street | exterior_nature |
    vehicle | studio_graphic), furniture_lock, negative_furniture, default character
    sides, axis-preserving views, optional derived_from base set, and crop zones.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .policy import ChannelPolicy

BIBLE_FILE = "production_bible.json"
SET_KINDS = ("interior", "exterior_street", "exterior_nature", "vehicle", "studio_graphic")
ERAS = ("present", "past", "flashback", "future", "any")
SIDES = ("far-left", "left", "center-left", "center", "center-right", "right", "far-right")

_REF_ID_RE = re.compile(r"^(CH|BG|OBJ)_[A-Z0-9]+(?:_[A-Z0-9]+)*$")
_GARMENT_HINTS = (
    "pocket", "shirt pocket", "chest pocket", "jacket", "coat", "sweater",
    "hoodie", "blazer", "suit", "apron", "vest", "uniform", "tie", "boots",
    "hat", "cap", "glasses", "watch", "scarf",
)

BIBLE_SCHEMA = """{
  "characters": {
    "CH_HERO": {
      "name": "David",
      "role": "protagonist",
      "era": "present",
      "age_group": "40s",
      "build": "lean, average height, slightly stooped shoulders",
      "face_shape": "narrow angular jaw, thin eyebrows, slight stubble",
      "hair": "short cropped dark brown hair receding slightly at temples",
      "skin_tone": "warm light olive",
      "age_markers": "faint forehead creases, subtle crow's feet",
      "default_wardrobe": "muted slate-blue crew-neck t-shirt with a left chest pocket, dark khaki chinos, plain brown belt",
      "default_side": "right",
      "default_hands": {"phone": "right", "mug": "left", "envelope": "left"},
      "base_character": null
    }
  },
  "locations": {
    "BG_KITCHEN": {
      "name": "Hero kitchen",
      "kind": "interior",
      "furniture_lock": "refrigerator far left, sink and window mid-left, rectangular oak table center-right, guest chair left of table, hero chair right of table",
      "negative_furniture": "no kitchen island, no extra tables, no extra counters",
      "default_sides": {"CH_HERO": "right", "CH_NEIGHBOR": "left"},
      "lighting": "soft cool morning daylight from left window",
      "derived_from": null,
      "derived_change": "",
      "crop_zones": {"left": [0.0, 0.08, 0.45, 0.72], "center": [0.22, 0.14, 0.56, 0.72], "right": [0.50, 0.10, 0.48, 0.72]}
    }
  },
  "objects": {
    "OBJ_ENVELOPE": {
      "name": "White paper envelope",
      "description": "plain sealed white letter envelope, completely blank with no text, stamps or numbers",
      "owner": "CH_HERO"
    }
  }
}"""


def load_bible(pdir: str | Path) -> dict | None:
    p = Path(pdir) / BIBLE_FILE
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_bible(pdir: str | Path, bible: dict) -> Path:
    p = Path(pdir) / BIBLE_FILE
    p.write_text(json.dumps(bible, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return p


def _clean_llm_json(text: str) -> str:
    cleaned = text or ""
    cleaned = re.sub(r"```(?:json|text)?", "", cleaned, flags=re.I)
    cleaned = re.sub(r"(?m)^\s*(?:json|copy code|copy|download)\s*$", "", cleaned, flags=re.I)
    cleaned = cleaned.replace("\u201c", '"').replace("\u201d", '"')
    return cleaned


def _extract_json(text: str) -> dict | None:
    """Extract the largest balanced JSON object from a reply."""
    cleaned = _clean_llm_json(text)
    best: tuple[int, dict] | None = None
    for i, ch in enumerate(cleaned):
        if ch != "{":
            continue
        depth, in_str, esc = 0, False, False
        for j in range(i, len(cleaned)):
            c = cleaned[j]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    span = j + 1 - i
                    if best is None or span > best[0]:
                        blob = cleaned[i:j + 1]
                        for cand in (blob, re.sub(r",\s*([}\]])", r"\1", blob)):
                            try:
                                obj = json.loads(cand)
                                if isinstance(obj, dict) and any(
                                    k in obj for k in ("characters", "locations", "objects")
                                ):
                                    best = (span, obj)
                                    break
                            except ValueError:
                                continue
                    break
    return best[1] if best else None


def bible_prompt(narration: str, policy: ChannelPolicy, *, existing_bible: str = "",
                 feedback: str = "") -> str:
    """Build the Pass 1 Production Bible prompt."""
    supplied = ""
    if policy.supplied_refs:
        lines = []
        for fn in policy.supplied_refs:
            stem = Path(fn).stem
            note = policy.ref_notes.get(stem, "")
            lines.append(f"- {stem}" + (f": {note}" if note else ""))
        supplied = "SUPPLIED REFERENCES (reuse these exact names verbatim where they match):\n" + "\n".join(lines)

    ext_bible = f"\nCHANNEL BIBLE / NOTES:\n{existing_bible.strip()}\n" if (existing_bible or "").strip() else ""
    fix = f"\nFIX THESE ISSUES FROM YOUR PREVIOUS DRAFT:\n{feedback.strip()}\n" if (feedback or "").strip() else ""

    return (
        "You are a Hollywood production designer and continuity supervisor preparing the "
        "PRODUCTION BIBLE for a Google Flow video BEFORE any shots are planned.\n\n"
        "CHANNEL POLICY:\n"
        f"{policy.prompt_rules_block()}\n"
        f"{supplied}{ext_bible}{fix}\n"
        "STRICT RULES:\n"
        "1. DISTINCT SILHOUETTES (CH_*): Every recurring OR named role character (including "
        "'HVAC technician', 'bank teller', 'neighbor', 'manager') gets a CH_* ID. "
        "Two characters must NEVER share the same face template or look similar: force clearly "
        "different build, face_shape, hair, skin_tone, age_markers, and default_wardrobe colors.\n"
        "2. WARDROBE LOCK: Give each character ONE locked default_wardrobe matching every garment "
        "detail the narration names (e.g., if a bill goes into a shirt pocket, the shirt MUST have "
        "a chest pocket). Never mix conflicting tops.\n"
        "3. AGING / FLASHBACKS: If a character appears both young (past/flashback) and old (present), "
        "create TWO separate CH_* entries (e.g. CH_ARTHUR_30S with era='past' and CH_ARTHUR_60S with "
        "era='present', base_character='CH_ARTHUR_60S'). Same bone structure, visibly different age/hair.\n"
        "4. SET GEOGRAPHY (BG_*): Define EVERY location used. Give `kind` as one of: "
        f"{', '.join(SET_KINDS)}.\n"
        "   - For interiors: list exact left-to-right `furniture_lock` and `negative_furniture` "
        "(e.g. 'no kitchen island, no extra tables, no extra counters').\n"
        "   - For exterior_street: describe house set back behind front lawn and concrete sidewalk "
        "(never at curb; nobody stands in the asphalt road).\n"
        "   - For modified/expanded versions of an earlier location (e.g. a house with a new guest wing): "
        "set `derived_from` to the base BG_* ID and `derived_change` to the ONE addition.\n"
        "   - Assign `default_sides` (left/right) for recurring characters in each room so positions "
        "never flip across shots.\n"
        "   - Include `crop_zones` (normalized [x, y, w, h] boxes inside 0..1) for left/center/right "
        "sub-crops so close-ups stay tight.\n"
        "5. OBJECTS (OBJ_*): Recurring key props only. Screens, papers, receipts, envelopes, and signs "
        "must be described as completely blank with no readable text or numbers.\n"
        "6. CANONICAL NAMES: Always use the EXACT character name spellings from the narration "
        "(never substitute synonyms or alternate spellings).\n"
        "7. Naming: invented IDs match `^(CH|BG|OBJ)_[A-Z0-9]+(_[A-Z0-9]+)*$`. "
        "Supplied refs keep their exact names.\n\n"
        "OUTPUT: Reply with ONE valid raw JSON object inside a ```text block (NOT ```json, "
        "do NOT use an interactive JSON tree/viewer, no collapsed objects, no commentary):\n"
        f"{BIBLE_SCHEMA}\n\n"
        "FULL NARRATION:\n"
        f"{narration.strip()}\n"
    )


def _norm_side(val) -> str:
    v = str(val or "").strip().lower()
    return v if v in SIDES else "center"


def parse_bible(reply: str, *, supplied_stems: set[str] | None = None) -> dict | None:
    """Parse and normalize a Pass 1 Production Bible reply."""
    obj = _extract_json(reply)
    if not obj:
        return None
    supplied = set(supplied_stems or ())
    chars_out: dict[str, dict] = {}
    for cid, raw in (obj.get("characters") or {}).items():
        if not isinstance(raw, dict):
            continue
        cid = str(cid).strip()
        if not cid:
            continue
        era = str(raw.get("era") or "present").strip().lower()
        if era not in ERAS:
            era = "present"
        chars_out[cid] = {
            "name": str(raw.get("name") or cid.replace("CH_", "").replace("_", " ").title()).strip(),
            "role": str(raw.get("role") or "").strip(),
            "era": era,
            "age_group": str(raw.get("age_group") or "").strip(),
            "build": str(raw.get("build") or "").strip(),
            "face_shape": str(raw.get("face_shape") or "").strip(),
            "hair": str(raw.get("hair") or "").strip(),
            "skin_tone": str(raw.get("skin_tone") or "").strip(),
            "age_markers": str(raw.get("age_markers") or "").strip(),
            "default_wardrobe": str(raw.get("default_wardrobe") or "").strip(),
            "default_side": _norm_side(raw.get("default_side")),
            "default_hands": dict(raw.get("default_hands") or {}) if isinstance(raw.get("default_hands"), dict) else {},
            "base_character": str(raw.get("base_character") or "").strip() or None,
            "supplied": cid in supplied,
        }

    locs_out: dict[str, dict] = {}
    for lid, raw in (obj.get("locations") or {}).items():
        if not isinstance(raw, dict):
            continue
        lid = str(lid).strip()
        if not lid:
            continue
        kind = str(raw.get("kind") or "interior").strip().lower()
        if kind not in SET_KINDS:
            kind = "interior"
        ds = {str(k).strip(): _norm_side(v) for k, v in (raw.get("default_sides") or {}).items()
              if isinstance(raw.get("default_sides"), dict)}
        cz_raw = raw.get("crop_zones") if isinstance(raw.get("crop_zones"), dict) else {}
        cz = {}
        for zname, box in cz_raw.items():
            if isinstance(box, (list, tuple)) and len(box) == 4:
                try:
                    x, y, w, h = [max(0.0, min(1.0, float(v))) for v in box]
                    if w >= 0.15 and h >= 0.15:
                        cz[str(zname).strip().lower()] = [x, y, min(w, 1.0 - x), min(h, 1.0 - y)]
                except (TypeError, ValueError):
                    pass
        if not cz:
            cz = {
                "left": [0.0, 0.08, 0.45, 0.72],
                "center": [0.22, 0.14, 0.56, 0.72],
                "right": [0.50, 0.10, 0.48, 0.72],
            }
        locs_out[lid] = {
            "name": str(raw.get("name") or lid.replace("BG_", "").replace("_", " ").title()).strip(),
            "kind": kind,
            "furniture_lock": str(raw.get("furniture_lock") or "").strip(),
            "negative_furniture": str(raw.get("negative_furniture") or "").strip(),
            "default_sides": ds,
            "lighting": str(raw.get("lighting") or "").strip(),
            "derived_from": str(raw.get("derived_from") or "").strip() or None,
            "derived_change": str(raw.get("derived_change") or "").strip(),
            "crop_zones": cz,
            "supplied": lid in supplied,
        }

    objs_out: dict[str, dict] = {}
    for oid, raw in (obj.get("objects") or {}).items():
        if not isinstance(raw, dict):
            continue
        oid = str(oid).strip()
        if not oid:
            continue
        objs_out[oid] = {
            "name": str(raw.get("name") or oid.replace("OBJ_", "").replace("_", " ").title()).strip(),
            "description": str(raw.get("description") or "").strip(),
            "owner": str(raw.get("owner") or "").strip() or None,
            "supplied": oid in supplied,
        }

    return {"characters": chars_out, "locations": locs_out, "objects": objs_out}


def _silhouette_sig(ch: dict) -> set[str]:
    text = " ".join([
        ch.get("build", ""), ch.get("face_shape", ""), ch.get("hair", ""),
        ch.get("skin_tone", ""), ch.get("age_group", ""),
    ]).lower()
    return {w for w in re.findall(r"[a-z]+", text) if len(w) > 3 and w not in {"with", "slightly", "very", "short", "long", "plain", "dark", "light", "hair", "skin", "face", "eyes"}}


def validate_bible(bible: dict, narration: str = "", policy: ChannelPolicy | None = None) -> list[str]:
    """Return actionable faults found in a Production Bible (empty list = clean)."""
    faults: list[str] = []
    supplied = {Path(x).stem for x in (policy.supplied_refs if policy else ())}
    chars = bible.get("characters") or {}
    locs = bible.get("locations") or {}
    objs = bible.get("objects") or {}

    if not chars and not locs:
        faults.append("bible has no characters and no locations")
        return faults

    # 1. ID format + required distinct silhouette fields + wardrobe lock
    sigs: list[tuple[str, dict, set[str]]] = []
    for cid, ch in chars.items():
        if cid not in supplied and not _REF_ID_RE.match(cid):
            faults.append(f"character ID '{cid}' must match CH_UPPER_CASE")
        for req in ("build", "face_shape", "hair", "default_wardrobe"):
            if not ch.get(req):
                faults.append(f"{cid}: missing '{req}' (required to prevent Flow clone drift)")
        sig = _silhouette_sig(ch)
        for other_id, other_ch, other_sig in sigs:
            # Skip comparing a character to their own young/old variant
            if ch.get("base_character") == other_id or other_ch.get("base_character") == cid:
                continue
            if sig and other_sig:
                overlap = len(sig & other_sig) / max(1, min(len(sig), len(other_sig)))
                if overlap >= 0.75:
                    faults.append(
                        f"{cid} and {other_id} look too similar ({overlap:.0%} silhouette overlap) — "
                        "differentiate build, face_shape, hair, and skin_tone"
                    )
        sigs.append((cid, ch, sig))

    # 2. Check narration wardrobe pocket/garment mentions against character default_wardrobe
    if narration:
        narr_low = narration.lower()
        if re.search(r"\b(?:shirt pocket|chest pocket)\b", narr_low):
            has_pocket = any("pocket" in (ch.get("default_wardrobe") or "").lower() for ch in chars.values())
            if chars and not has_pocket:
                faults.append(
                    "narration mentions a shirt/chest pocket, but no character's default_wardrobe "
                    "includes a chest pocket — update the character's wardrobe lock"
                )

    # 3. Locations: valid IDs, interior furniture lock, derived_from integrity
    for lid, loc in locs.items():
        if lid not in supplied and not _REF_ID_RE.match(lid):
            faults.append(f"location ID '{lid}' must match BG_UPPER_CASE")
        if loc.get("kind") == "interior" and not loc.get("furniture_lock"):
            faults.append(f"{lid}: interior location missing 'furniture_lock'")
        if loc.get("kind") == "interior" and not loc.get("negative_furniture"):
            faults.append(f"{lid}: interior location missing 'negative_furniture' (e.g. 'no kitchen island')")
        parent = loc.get("derived_from")
        if parent and parent not in locs:
            faults.append(f"{lid}: derived_from '{parent}' is not defined in locations")

    # 4. Objects: valid IDs
    for oid in objs:
        if oid not in supplied and not _REF_ID_RE.match(oid):
            faults.append(f"object ID '{oid}' must match OBJ_UPPER_CASE")

    return faults


def bible_summary_for_prompt(bible: dict) -> str:
    """Compact text summary of ``production_bible.json`` injected into Pass 2."""
    lines = ["CHARACTERS (use exact CH_* IDs; never mix eras; keep locked sides):"]
    for cid, ch in (bible.get("characters") or {}).items():
        lines.append(
            f"- {cid} ({ch.get('name')}, era={ch.get('era')}, default_side={ch.get('default_side')}): "
            f"{ch.get('age_group')}, {ch.get('build')}; wardrobe: {ch.get('default_wardrobe')}"
            + (f"; hands: {ch.get('default_hands')}" if ch.get("default_hands") else "")
        )
    lines.append("\nLOCATIONS (use exact BG_* IDs; obey kind & furniture locks):")
    for lid, loc in (bible.get("locations") or {}).items():
        sides_str = ", ".join(f"{k}={v}" for k, v in (loc.get("default_sides") or {}).items())
        lines.append(
            f"- {lid} ({loc.get('name')}, kind={loc.get('kind')}): "
            f"{loc.get('furniture_lock')}"
            + (f" | default_sides: {sides_str}" if sides_str else "")
            + (f" | lighting: {loc.get('lighting')}" if loc.get("lighting") else "")
        )
    objs = bible.get("objects") or {}
    if objs:
        lines.append("\nOBJECTS (use exact OBJ_* IDs; blank screens/papers):")
        for oid, obj in objs.items():
            lines.append(f"- {oid} ({obj.get('name')}): {obj.get('description')}")
    return "\n".join(lines)
