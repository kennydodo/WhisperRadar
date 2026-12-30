"""Stage 5.5 Reference Pipeline upgrades for Google Flow.

Fixes the 5 reference failures discovered on live Flow productions:
  1. Kind-specific ref prompts:
     - CH_*: consistent knees-to-head scale, distinct silhouette, neutral gray backdrop
     - BG_* (interior): straight-on one-point perspective, level lines, no diagonal warp
     - BG_* (exterior_street / exterior_nature): FULL-BLEED environment, NO beige void!
     - BG_* (derived_from): attaches base BG ref for edit consistency
     - OBJ_*: isolated object, blank screen/paper, no hands
  2. Zero-credit local location cropping via ffmpeg: creates BG_*_CU_<ZONE> and
     BG_*_MED_<ZONE> sub-plates inside refs/ so close-ups stay tight.
  3. SHA-256 + 64-bit dHash duplicate ref detection via ffmpeg raw gray pixels
     (zero Pillow dependency).
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

from .policy import FLOW_MAX_CHARS, ChannelPolicy

_EXT_EXTERIOR_LEAD = (
    "REFERENCE IMAGE (FULL-BLEED EXTERIOR ENVIRONMENT): edge-to-edge outdoor scene with "
    "full sky, horizon, and continuous ground plane. NO blank, beige, white, or isolated "
    "void background. Eye-level straight-on camera, level horizon, no people, no readable text."
)

_INT_LEAD = (
    "REFERENCE IMAGE (EMPTY INTERIOR SET): eye-level straight-on one-point perspective, "
    "level horizontal floor and wall lines, no diagonal corner warp. Empty room with fixed "
    "furniture exactly as described, no people, no loose story props, no readable text."
)

_CHAR_LEAD = (
    "REFERENCE IMAGE (SINGLE CHARACTER): full-standing knees-to-head consistent framing, "
    "neutral relaxed front-facing pose, plain flat mid-gray studio background, no furniture, "
    "no other people, no props, no readable text."
)

_OBJ_LEAD = (
    "REFERENCE IMAGE (SINGLE ISOLATED OBJECT): centered on a plain flat mid-gray studio "
    "background, empty with blank screens/papers, no hands, no people, no scene, no readable text."
)


_RESIDENTIAL_RE = re.compile(
    r"\b(house|home|bungalow|colonial|porch|front lawn|front yard|backyard|neighbor|residential|driveway|cottage|townhouse|duplex)\b",
    re.I,
)
_REF_TOKEN_RE = re.compile(r"\s+\b(?:for|of|by|near|behind)\s+(?:CH|BG|OBJ)_[A-Z0-9_]+\b|\s*\((?:CH|BG|OBJ)_[A-Z0-9_]+\)|\b(?:CH|BG|OBJ)_[A-Z0-9_]+\b")


def clean_negative_furniture(text: str) -> str:
    """Strip raw CH_/BG_/OBJ_ ref IDs from room negative_furniture clauses."""
    out = _REF_TOKEN_RE.sub("", str(text or ""))
    out = re.sub(r"\s+,", ",", out)
    out = re.sub(r",\s*,+", ",", out)
    return re.sub(r"\s+", " ", out).strip(" ,.")


def is_residential_exterior(ref_id: str, entry: dict) -> bool:
    blob = " ".join([
        str(ref_id or ""),
        str(entry.get("name") or ""),
        str(entry.get("furniture_lock") or ""),
    ])
    return bool(_RESIDENTIAL_RE.search(blob))


def kind_ref_prompt(kind: str, ref_id: str, entry: dict, policy: ChannelPolicy | None = None) -> str:
    """Build a Flow-calibrated reference generation prompt for CH_ / BG_ / OBJ_."""
    k = str(kind or "").upper()
    max_body = 900
    if policy and policy.master_style:
        max_body = max(250, min(900, FLOW_MAX_CHARS - len(policy.master_style) - 40))

    if k == "CH":
        parts = [
            _CHAR_LEAD,
            f"Age: {entry.get('age_group') or 'adult'}." if entry.get("age_group") else "",
            f"Build: {entry.get('build')}." if entry.get("build") else "",
            f"Face: {entry.get('face_shape')}." if entry.get("face_shape") else "",
            f"Hair: {entry.get('hair')}." if entry.get("hair") else "",
            f"Skin tone: {entry.get('skin_tone')}." if entry.get("skin_tone") else "",
            f"Age markers: {entry.get('age_markers')}." if entry.get("age_markers") else "",
            f"Wardrobe: {entry.get('default_wardrobe')}." if entry.get("default_wardrobe") else "",
        ]
        if entry.get("base_character"):
            parts.append(
                f"Same bone structure and eye shape as ({entry['base_character']}), "
                f"clearly {entry.get('age_group') or 'different age'}."
            )
    elif k == "BG":
        loc_kind = str(entry.get("kind") or "interior").lower()
        derived = entry.get("derived_from")
        if derived:
            parts = [
                f"Edit of reference ({derived}): keep the exact same house architecture, "
                f"siding color, roofline, lot setback, lighting, and straight-on camera angle. "
                f"Add only: {entry.get('derived_change') or entry.get('furniture_lock')}. "
                f"Full-bleed environment, no beige void, no people, no readable text."
            ]
        elif loc_kind in ("exterior_street", "exterior_nature"):
            res_guard = (
                "Houses sit set back behind front lawn and concrete sidewalk, never at the curb."
                if (loc_kind == "exterior_street" and is_residential_exterior(ref_id, entry))
                else ""
            )
            parts = [
                _EXT_EXTERIOR_LEAD,
                str(entry.get("furniture_lock") or entry.get("name") or ref_id).rstrip(".") + ".",
                res_guard,
                f"Lighting: {entry.get('lighting')}." if entry.get("lighting") else "",
            ]
        else:
            neg = clean_negative_furniture(entry.get("negative_furniture") or "")
            parts = [
                _INT_LEAD,
                str(entry.get("furniture_lock") or entry.get("name") or ref_id).rstrip(".") + ".",
                f"Exactly as described: {neg}." if neg else "",
                f"Lighting: {entry.get('lighting')}." if entry.get("lighting") else "",
            ]
    else:
        parts = [
            _OBJ_LEAD,
            str(entry.get("description") or entry.get("name") or ref_id).rstrip(".") + ".",
        ]

    text = " ".join(p.strip() for p in parts if p and p.strip())
    if len(text) > max_body:
        text = text[:max_body].rsplit(" ", 1)[0].rstrip(" ,;:-") + "."
    return text


def ref_lead_for(ref_name: str, bible: dict | None = None) -> str:
    """Return the correct style lead for a single reference (fixes beige-void leak on exteriors)."""
    name = str(ref_name or "").upper()
    if name.startswith("CH_"):
        return _CHAR_LEAD
    if name.startswith("OBJ_"):
        return _OBJ_LEAD
    if name.startswith("BG_"):
        locs = (bible or {}).get("locations") or {}
        entry = locs.get(ref_name) or {}
        kind = str(entry.get("kind") or "").lower()
        if kind in ("exterior_street", "exterior_nature") or re.search(
            r"_(EXT|STREET|HOUSE|YARD|DRIVEWAY|PARK|ROAD|PORCH|OUTDOOR)\b", name
        ):
            return _EXT_EXTERIOR_LEAD
        return _INT_LEAD
    return _CHAR_LEAD


def _probe_size(path: Path) -> tuple[int, int] | None:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode != 0:
            return None
        w, h = r.stdout.strip().split("x")
        return int(w), int(h)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def dhash_file(path: str | Path) -> int | None:
    """Compute a 64-bit difference hash (dHash) using ffmpeg raw 9x8 grayscale output."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path),
             "-vf", "scale=9:8,format=gray", "-f", "rawvideo", "-"],
            capture_output=True, timeout=20,
        )
        if r.returncode != 0 or len(r.stdout) < 72:
            return None
        px = r.stdout[:72]
        bits = 0
        for row in range(8):
            off = row * 9
            for col in range(8):
                bits = (bits << 1) | (1 if px[off + col] > px[off + col + 1] else 0)
        return bits
    except (OSError, subprocess.SubprocessError):
        return None


def hamming_distance(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def find_duplicate_refs(refs_dir: str | Path, *, max_distance: int = 4) -> list[dict]:
    """Scan ``refs_dir`` for exact SHA-256 duplicates AND near-identical dHash files."""
    rdir = Path(refs_dir)
    if not rdir.is_dir():
        return []
    files = sorted(
        f for f in rdir.iterdir()
        if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
        # Ignore deliberately cropped sub-plates of a base BG_ ref
        and not re.search(r"_(CU|MED)_(LEFT|CENTER|RIGHT)$", f.stem, re.I)
    )
    sha_seen: dict[str, str] = {}
    hashes: list[tuple[str, int]] = []
    dupes: list[dict] = []

    for f in files:
        try:
            digest = hashlib.sha256(f.read_bytes()).hexdigest()
        except OSError:
            continue
        if digest in sha_seen:
            dupes.append({"kind": "exact", "a": sha_seen[digest], "b": f.name, "distance": 0})
            continue
        sha_seen[digest] = f.name
        dh = dhash_file(f)
        if dh is not None:
            for prev_name, prev_dh in hashes:
                dist = hamming_distance(dh, prev_dh)
                if dist <= max_distance:
                    dupes.append({"kind": "near", "a": prev_name, "b": f.name, "distance": dist})
            hashes.append((f.name, dh))
    return dupes


# Default normalized crop boxes [x, y, w, h] for MED (~62% width) and CU (~42% width)
_DEFAULT_MED_ZONES = {
    "LEFT": (0.00, 0.08, 0.62, 0.72),
    "CENTER": (0.19, 0.08, 0.62, 0.72),
    "RIGHT": (0.38, 0.08, 0.62, 0.72),
}
_DEFAULT_CU_ZONES = {
    "LEFT": (0.00, 0.12, 0.42, 0.56),
    "CENTER": (0.29, 0.12, 0.42, 0.56),
    "RIGHT": (0.58, 0.12, 0.42, 0.56),
}


def generate_location_crops(refs_dir: str | Path, shotlist: dict, *,
                            bible: dict | None = None,
                            overwrite: bool = False) -> dict:
    """Create local ffmpeg cropped BG_*_MED_<ZONE> / BG_*_CU_<ZONE> sub-plates.

    Only generates variants actually referenced by ``shotlist["images"]``.
    Zero Flow credits spent.
    """
    rdir = Path(refs_dir)
    if not rdir.is_dir():
        return {"created": [], "skipped": [], "missing_base": []}

    needed: set[str] = set()
    for im in (shotlist.get("images") or []):
        for r in (im.get("refs") or []):
            if re.match(r"^BG_[A-Z0-9_]+_(CU|MED)_(LEFT|CENTER|RIGHT)$", str(r)):
                needed.add(str(r))

    locs = (bible or {}).get("locations") or {}
    created, skipped, missing_base = [], [], []
    for name in sorted(needed):
        out_path = rdir / f"{name}.png"
        if out_path.is_file() and not overwrite:
            skipped.append(name)
            continue
        m = re.match(r"^(BG_[A-Z0-9_]+)_(CU|MED)_(LEFT|CENTER|RIGHT)$", name)
        if not m:
            continue
        base_id, scale, zone = m.group(1), m.group(2), m.group(3)
        base_file = next(
            (rdir / f"{base_id}{ext}" for ext in (".png", ".jpg", ".jpeg", ".webp")
             if (rdir / f"{base_id}{ext}").is_file()),
            None,
        )
        if base_file is None:
            missing_base.append(name)
            continue
        size = _probe_size(base_file)
        if not size:
            missing_base.append(name)
            continue
        iw, ih = size
        loc = locs.get(base_id) or {}
        if scale == "CU" and isinstance(loc.get("crop_zones"), dict) and zone.lower() in loc["crop_zones"]:
            fx, fy, fw, fh = loc["crop_zones"][zone.lower()]
        elif scale == "CU":
            fx, fy, fw, fh = _DEFAULT_CU_ZONES[zone]
        else:
            fx, fy, fw, fh = _DEFAULT_MED_ZONES[zone]
        cw = max(64, int(iw * fw) & ~1)
        ch = max(64, int(ih * fh) & ~1)
        cx = max(0, min(iw - cw, int(iw * fx)))
        cy = max(0, min(ih - ch, int(ih * fy)))
        try:
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(base_file),
                 "-vf", f"crop={cw}:{ch}:{cx}:{cy},scale={iw}:{ih}:flags=lanczos",
                 str(out_path)],
                capture_output=True, text=True, timeout=30,
            )
            if r.returncode == 0 and out_path.is_file():
                created.append(name)
            else:
                missing_base.append(name)
        except (OSError, subprocess.SubprocessError):
            missing_base.append(name)
    return {"created": created, "skipped": skipped, "missing_base": missing_base}
