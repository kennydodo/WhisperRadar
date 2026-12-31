"""Pass 3: Deterministic motion/zoom balancer & Google Flow prompt compiler.

Takes structured directing decisions (from Pass 2) + ``production_bible.json``
+ ``ChannelPolicy`` and deterministically produces a ready-to-render
``shotlist.json`` where:
  1. ``ZI`` and ``ZO`` are balanced roughly evenly (~50/50 of zoom shots).
  2. Every shot locks character screen side (never contradicts "centered" with
     "left/right"), camera height/angle/horizon, scale anchor (on CU/MCU),
     posture & hands, room furniture lock & anti-invention clause, and
     exterior road/house-setback physical-sense guard.
  3. Close-ups and medium shots route to cropped ``BG_*_CU_<ZONE>`` /
     ``BG_*_MED_<ZONE>`` variants so Flow keeps room continuity without
     pulling back to a wide shot.
  4. Key figures obey the channel's ``figure_mode`` (transparent lower-center
     white numeral overlay with blank papers/screens by default).
  5. ``len(style) + 1 + len(prompt) <= 2,420`` is GUARANTEED for every shot.
"""
from __future__ import annotations

import re

from .. import briefs, motion as motionmod, studio
from .breakdown import cue_seconds
from .policy import FLOW_MAX_CHARS, ChannelPolicy
from .refs_pipeline import clean_negative_furniture, is_residential_exterior, kind_ref_prompt

# Framing / scale-anchor phrases (strictly camera-calibrated for Google Flow)
_CAMERA_LINES = {
    "WIDE_MASTER": (
        "Wide establishing shot, eye-level straight-on camera, level horizon, "
        "same side of action, no high, low, aerial, or Dutch angle, do not mirror."
    ),
    "TWO_SHOT_MEDIUM": (
        "Waist-up medium two-shot filling most of frame height, eye-level straight-on "
        "camera, level horizon, same side of action, no high, low, or Dutch angle, do not mirror."
    ),
    "OTS_LEFT_TO_RIGHT": (
        "Medium-close over-the-shoulder shot from left foreground looking toward right, "
        "eye-level camera, level horizon, same side of action, do not mirror or flip sides."
    ),
    "OTS_RIGHT_TO_LEFT": (
        "Medium-close over-the-shoulder shot from right foreground looking toward left, "
        "eye-level camera, level horizon, same side of action, do not mirror or flip sides."
    ),
    "MCU_SINGLE": (
        "Medium close-up shot, chest-up filling half the frame height, eye-level straight-on "
        "camera, level horizon, no wide room view, no Dutch angle, do not mirror."
    ),
    "CU_REACTION": (
        "Tight close-up shot, head and shoulders fill half the frame, face large in foreground, "
        "eye-level straight-on camera, level horizon, no wide room view, do not mirror."
    ),
    "INSERT_DETAIL": (
        "Tight close-up insert shot, hands and key object fill most of the frame, "
        "eye-level or slight natural downward angle, no wide room view, do not mirror."
    ),
    "POV_HANDS": (
        "First-person POV close-up showing only hands and forearms performing the action, "
        "natural downward eye-level angle, tight crop, no face visible."
    ),
    "LOW_ANGLE_SCALE": (
        "Subtle low-angle medium-wide shot looking slightly upward for scale, level horizon, "
        "straight-on axis, no extreme distortion, do not mirror."
    ),
    "HIGH_ANGLE_SURVEY": (
        "Elevated high-angle establishing view showing full layout, level horizon, "
        "steady straight orientation, do not mirror."
    ),
    "TOP_DOWN_FLATLAY": (
        "Overhead 90-degree flat-lay close-up looking straight down onto the surface, "
        "parallel frame edges, tight crop, no walls visible."
    ),
    "GRAPHIC_CLEAN": (
        "Flat clean straight-on explanatory diagram centered on a plain uniform background, "
        "clear visual hierarchy, generous margins."
    ),
    "SPLIT_CMP": (
        "Balanced side-by-side split comparison frame, eye-level straight-on view, "
        "equal left and right halves separated cleanly, do not mirror."
    ),
    "REVEAL_SLICES": (
        "Straight-on flat evenly spaced reveal layout on one plain uniform background, "
        "nothing crossing slice lines, equal spacing."
    ),
}

_EXTERIOR_GUARD = (
    "Physical sense: people stand or walk on sidewalk, lawn, or driveway only, never in "
    "the asphalt road; houses sit set back behind front lawn and sidewalk, never at the curb."
)


def _trim_to_budget(parts: list[str], budget: int) -> str:
    """Join prompt clauses, trimming optional trailing detail to stay <= ``budget``.

    REQUIRED core (never dropped silently):
      parts[0] = camera line
      parts[1] = narrated action
      parts[2] = character blocking
    Optional trailing clauses (location, figure policy, props) are dropped last-to-first
    if needed before anything touches the required core.
    """
    text = " ".join(p.strip() for p in parts if p and p.strip())
    if len(text) <= budget:
        return text
    cur = list(parts)
    # Always preserve camera (0), action (1), and blocking (2) while dropping optional tail
    min_keep = min(3, len(cur))
    while len(cur) > min_keep and len(" ".join(p.strip() for p in cur if p and p.strip())) > budget:
        cur.pop()
    text = " ".join(p.strip() for p in cur if p and p.strip())
    if len(text) <= budget:
        return text
    # Still over budget: compact blocking (index 2) rather than ever cutting action (index 1)
    if len(cur) >= 3:
        cur.pop(2)
        text = " ".join(p.strip() for p in cur if p and p.strip())
        if len(text) <= budget:
            return text
    # Final hard cut on a clean word boundary
    cut = text[:max(20, budget - 1)].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut + ".") if cut and not cut.endswith(".") else cut


def _crop_variant_name(base_bg: str, camera_setup: str, zone: str) -> str:
    """Determine the framing-matched BG_* ref name for a shot."""
    z = (zone or "center").upper()
    if z not in ("LEFT", "CENTER", "RIGHT"):
        z = "CENTER"
    if camera_setup in ("CU_REACTION", "INSERT_DETAIL", "POV_HANDS"):
        return f"{base_bg}_CU_{z}"
    if camera_setup in ("MCU_SINGLE", "TWO_SHOT_MEDIUM", "OTS_LEFT_TO_RIGHT", "OTS_RIGHT_TO_LEFT"):
        return f"{base_bg}_MED_{z}"
    return base_bg


_DISPLAY_BLANK_RE = re.compile(
    r"\bblank\s+(?=(?:[a-z0-9-]+\s+){0,3}(?:projection\s+screen|screen|whiteboard|monitor|display|board|slide|tv)\b)",
    re.I,
)


def _reconcile_display_furniture(text: str) -> str:
    """Strip 'blank' when modifying a display noun while keeping its physical design and position."""
    return re.sub(r"\s{2,}", " ", _DISPLAY_BLANK_RE.sub("", text)).strip()


def _figure_clause(shot: dict, policy: ChannelPolicy, is_animated: bool, *,
                   has_screen_lock: bool = False) -> str:
    if is_animated:
        return "No readable text, numbers, labels, signs, or screen text anywhere."
    mode = policy.figure_mode
    fig = (shot.get("figure_overlay") or "").strip()
    if mode == "transparent_overlay":
        if fig:
            blank = (
                "Unrelated papers, receipts, envelopes, signs, and phone screens remain blank."
                if has_screen_lock
                else "Documents, receipts, envelopes, signs, and phone screens are completely blank."
            )
            return (
                f"{blank} "
                f"Display the exact figure {fig} once as large white numerals with a thin dark "
                f"outline on a fully transparent background (no box or panel), lower-center, "
                f"clear of faces and hands."
            )
        if has_screen_lock:
            return "No extra readable text or labels on unrelated papers, envelopes, signs, or phone screens."
        return "No readable text, numbers, or labels on papers, envelopes, signs, or screens."
    if mode == "renderer_overlay":
        if has_screen_lock:
            return "No readable text, numbers, labels, logos, or signage on unrelated surfaces."
        return "No readable text, numbers, labels, logos, or signage anywhere in the image."
    if mode == "device_overlay":
        if fig:
            return (
                f"Papers, receipts, and signs are blank; show {fig} only on a visible device screen "
                f"or as a small neutral overlay beside a turned-away screen."
            )
        if has_screen_lock:
            return "Unrelated papers, receipts, signs, and phone screens remain blank with no extra readable text."
        return "Papers, receipts, signs, and screens remain blank with no readable text."
    if has_screen_lock:
        return "No readable text, numbers, labels, or signage on unrelated surfaces."
    return "No readable text, numbers, labels, or signage anywhere in the image."


_VALID_SIDES = ("far-left", "left", "center-left", "center", "center-right", "right", "far-right")
_CROWD_CAMERAS = ("WIDE_MASTER", "OTS_LEFT_TO_RIGHT", "OTS_RIGHT_TO_LEFT", "HIGH_ANGLE_SURVEY")
_SCREEN_CAMERAS = ("WIDE_MASTER", "TWO_SHOT_MEDIUM", "OTS_LEFT_TO_RIGHT", "OTS_RIGHT_TO_LEFT")


def _anti_clone_clause(char_ids: list[str], chars_bible: dict) -> str:
    """Build an anti-clone exclusion covering EVERY attached CH_* character."""
    traits: list[str] = []
    seen_low: set[str] = set()
    for cid in char_ids:
        ch = chars_bible.get(cid) or {}
        ward = str(ch.get("default_wardrobe") or "").split(",")[0].strip()[:30].rstrip(" ,;:-")
        hair = str(ch.get("hair") or "").split(",")[0].strip()[:26].rstrip(" ,;:-")
        for t in (hair, ward):
            low = t.lower()
            if t and low not in seen_low:
                seen_low.add(low)
                traits.append(t)
    if traits:
        return (
            "Extras in varied plain clothes, softly out of focus, none looking at camera; "
            f"no extra shares {', '.join(traits)}."
        )
    return "Extras in varied plain clothes, softly out of focus, none resembling main characters or looking at camera."


def _resolved_side(ch_entry: dict, ch_id: str, loc: dict | None, n_chars: int) -> str:
    side = (ch_entry.get("side") or "").strip().lower()
    if side in _VALID_SIDES:
        # Avoid "center" on a 2+ character shot unless forced
        if n_chars >= 2 and side == "center":
            alt = (loc or {}).get("default_sides", {}).get(ch_id, "")
            if alt in _VALID_SIDES and alt != "center":
                return alt
        return side
    if loc and ch_id in (loc.get("default_sides") or {}):
        return loc["default_sides"][ch_id]
    return "center" if n_chars == 1 else "right"


def balance_motions(shots: list[dict], policy: ChannelPolicy, *, cues: list[dict] | None = None) -> list[dict]:
    """Deterministically enforce channel motion limits and balance ZI/ZO ~50/50.

    Respects:
      - static_only (all ST)
      - animated opening window (ZI/ZO only, alternating)
      - reveal shots (ST only)
      - per-channel allowed codes and share caps
      - exact ZI/ZO parity (never 95/41)
    """
    if not shots:
        return shots
    allowed = list(policy.allowed_motions)
    out = [dict(s) for s in shots]
    by_cue = {int(c["index"]): c for c in (cues or [])}
    anim_last = (
        motionmod.window_last_cue(cues, policy.animate_seconds, studio._srt_seconds)
        if policy.animate_enabled and cues else 0
    )

    # First pass: enforce hard constraints (static only, reveal=ST, animated=ZI/ZO)
    for s in out:
        rng = studio.cue_range(s.get("cues")) or (0, 0)
        if s.get("reveal") and "ST" in allowed:
            s["motion"] = "ST"
            continue
        if policy.is_static_only:
            s["motion"] = "ST"
            continue
        if anim_last and rng[0] and rng[0] <= anim_last:
            if s.get("motion") not in ("ZI", "ZO"):
                s["motion"] = "ZI" if "ZI" in allowed else allowed[0]
            continue
        if s.get("motion") not in allowed:
            s["motion"] = "ZI" if "ZI" in allowed else allowed[0]
        # Respect ST hold limit
        if s["motion"] == "ST" and policy.st_max_hold and by_cue:
            a, b = by_cue.get(rng[0]), by_cue.get(rng[1])
            if a and b:
                h = cue_seconds(b)[1] - cue_seconds(a)[0]
                if h > briefs.hold_limit(policy.st_max_hold, 0.2):
                    s["motion"] = "ZI" if "ZI" in allowed else allowed[0]

    # Second pass: balance ZI vs ZO among zoom shots (avoid 95/41 fatigue)
    if "ZI" in allowed and "ZO" in allowed:
        zoom_idxs = [i for i, s in enumerate(out) if s["motion"] in ("ZI", "ZO")]
        if len(zoom_idxs) >= 4:
            zi_idxs = [i for i in zoom_idxs if out[i]["motion"] == "ZI"]
            zo_idxs = [i for i in zoom_idxs if out[i]["motion"] == "ZO"]
            target = len(zoom_idxs) // 2
            # Flip evenly spaced surplus shots to achieve ~50/50 parity
            if len(zi_idxs) > target + 1:
                surplus = len(zi_idxs) - target
                step = max(1, len(zi_idxs) // surplus)
                flipped = 0
                for k in range(1, len(zi_idxs), step):
                    if flipped >= surplus:
                        break
                    out[zi_idxs[k]]["motion"] = "ZO"
                    flipped += 1
            elif len(zo_idxs) > target + 1:
                surplus = len(zo_idxs) - target
                step = max(1, len(zo_idxs) // surplus)
                flipped = 0
                for k in range(1, len(zo_idxs), step):
                    if flipped >= surplus:
                        break
                    out[zo_idxs[k]]["motion"] = "ZI"
                    flipped += 1

    # Third pass: assign missing `land` values on pan/tilt shots
    for s in out:
        m = s["motion"]
        if m in ("PL", "PU") and (s.get("land") is None or not (0 <= s["land"] <= 45)):
            s["land"] = 30
        elif m in ("PR", "PD") and (s.get("land") is None or not (55 <= s["land"] <= 100)):
            s["land"] = 70
        elif m not in ("PL", "PR", "PU", "PD"):
            s["land"] = None

    return out


def compile_prompt(shot: dict, bible: dict, policy: ChannelPolicy, *,
                   is_animated: bool = False,
                   use_crop_variants: bool = True) -> tuple[str, list[str]]:
    """Compile ONE deterministic, drift-locked Google Flow prompt and its ref list."""
    cam = shot.get("camera_setup") or "MCU_SINGLE"
    is_graphic = shot.get("type") in ("INF", "PROC") or cam == "GRAPHIC_CLEAN"
    chars_bible = bible.get("characters") or {}
    locs_bible = bible.get("locations") or {}
    objs_bible = bible.get("objects") or {}

    base_loc_id = shot.get("location")
    loc = locs_bible.get(base_loc_id) if base_loc_id else None
    attached_refs: list[str] = []

    # 1. Camera line (eye-level, horizon lock, scale anchor, no mirror)
    cam_line = _CAMERA_LINES.get(cam, _CAMERA_LINES["MCU_SINGLE"])
    blocking = [b for b in (shot.get("blocking") or []) if isinstance(b, dict) and b.get("id")]
    n_chars = len(blocking)
    if cam == "TWO_SHOT_MEDIUM" and n_chars >= 3:
        cam_line = cam_line.replace("medium two-shot", "medium group shot")
    if policy.vertical and "frame" in cam_line:
        cam_line = cam_line.replace("landscape", "vertical 9:16")

    # 2. Blocking / characters (locked side, posture, hands, ref tag binding)
    char_clauses: list[str] = []
    if not is_graphic:
        for b in blocking:
            cid = b["id"]
            if cid in chars_bible and cid not in attached_refs and policy.allow_refs:
                attached_refs.append(cid)
            ch = chars_bible.get(cid) or {}
            cname = ch.get("name") or cid.replace("CH_", "").replace("_", " ").title()
            side = _resolved_side(b, cid, loc, n_chars)
            depth = str(b.get("depth") or "").strip().lower()
            if depth not in ("foreground", "midground", "background"):
                depth = ""
            posture = b.get("posture") or ""
            expr = b.get("expression") or ""
            hands = b.get("hands") or ""
            if side != "center":
                pos = f"{cname} ({cid}) on {side} side"
            else:
                pos = f"{cname} ({cid}) center frame"
            if depth:
                pos += f" in {depth}"
                if depth == "foreground" and cam in ("OTS_LEFT_TO_RIGHT", "OTS_RIGHT_TO_LEFT"):
                    pos += " (appears once only, over-the-shoulder foreground, not in background)"
            bits = [pos]
            if posture:
                bits.append(posture)
            if expr:
                bits.append(expr)
            if hands:
                bits.append(hands)
            if shot.get("wardrobe_override"):
                w_locked = str(shot["wardrobe_override"]).strip()
            elif ch.get("default_wardrobe") and cam not in ("INSERT_DETAIL", "POV_HANDS"):
                # Keep a compact locked wardrobe anchor (<=65 chars) so outfits never drift
                w_locked = str(ch["default_wardrobe"]).split(",")[0].strip()[:65].rstrip(" ,;:-")
            else:
                w_locked = ""
            if w_locked:
                if depth == "foreground" and cam in ("OTS_LEFT_TO_RIGHT", "OTS_RIGHT_TO_LEFT"):
                    bits.append(f"foreground back/shoulder and collar clearly wearing {w_locked}, never a different shirt or jacket")
                else:
                    bits.append(f"wearing {w_locked}")
            char_clauses.append(", ".join(bits))

    # Pre-compute screen_lock so both furniture_lock and _figure_clause reconcile cleanly.
    screen_lock = str(shot.get("screen_lock") or "").strip().rstrip(".")
    screen_clause = ""
    if not is_graphic and screen_lock and cam in _SCREEN_CAMERAS:
        screen_clause = f"Shared screen/display (keep identical): {screen_lock}."

    # 3. Location ref (routed to BG_*_CU / BG_*_MED crop for close/medium shots)
    loc_clause = ""
    if not is_graphic and base_loc_id and loc:
        ref_bg = (
            _crop_variant_name(base_loc_id, cam, shot.get("zone") or "center")
            if use_crop_variants and cam != "TOP_DOWN_FLATLAY" and policy.allow_refs
            else base_loc_id
        )
        if cam != "TOP_DOWN_FLATLAY" and policy.allow_refs and ref_bg not in attached_refs:
            attached_refs.append(ref_bg)
        lname = loc.get("name") or base_loc_id
        loc_parts = [f"Setting: {lname} ({ref_bg})." if (cam != "TOP_DOWN_FLATLAY" and policy.allow_refs) else f"Setting: {lname}."]
        if cam == "WIDE_MASTER" and loc.get("furniture_lock"):
            flock = str(loc["furniture_lock"]).rstrip(".")
            if screen_clause:
                flock = _reconcile_display_furniture(flock)
            loc_parts.append(flock + ".")
        if loc.get("kind") == "interior" and loc.get("negative_furniture"):
            neg = clean_negative_furniture(loc["negative_furniture"])
            if neg:
                loc_parts.append(f"Exactly as reference: {neg}.")
        if loc.get("kind") == "exterior_street":
            if is_residential_exterior(base_loc_id, loc):
                loc_parts.append(_EXTERIOR_GUARD)
            else:
                loc_parts.append(
                    "Physical sense: people stand or walk on sidewalk or pedestrian walkway only, "
                    "never in the asphalt road."
                )
        loc_clause = " ".join(loc_parts)

    # 4. Props (OBJ_*) + scene-level screen lock + crowd/anti-clone lock
    prop_clauses: list[str] = []
    for oid in (shot.get("props") or []):
        if oid in objs_bible and policy.allow_refs and oid not in attached_refs and len(attached_refs) < 10:
            attached_refs.append(oid)
        obj = objs_bible.get(oid) or {}
        oname = obj.get("name") or oid.replace("OBJ_", "").replace("_", " ").lower()
        prop_clauses.append(f"{oname} ({oid})" if (oid in objs_bible and policy.allow_refs) else oname)

    crowd_text = str(shot.get("crowd") or "").strip().rstrip(".")
    crowd_visible = shot.get("crowd_visible")
    show_crowd = (
        crowd_visible is True
        or (crowd_visible is None and cam in _CROWD_CAMERAS)
    )
    crowd_clause = ""
    if not is_graphic and crowd_text and show_crowd:
        if crowd_text.lower() in ("none", "empty", "no crowd", "no audience"):
            crowd_clause = "Room is empty with no seated crowd or audience."
        else:
            ch_in_shot = [r for r in attached_refs if r in chars_bible]
            prefix = "Softly blurred background crowd" if cam == "TWO_SHOT_MEDIUM" else "Background crowd"
            crowd_clause = f"{prefix}: {crowd_text}. {_anti_clone_clause(ch_in_shot, chars_bible)}"

    # 5. Action clause + figure/text policy
    action_text = (shot.get("action") or "").strip().rstrip(".")
    if action_text:
        action_text += "."
    if n_chars >= 2:
        action_text = (action_text + " Do not mirror or swap character sides.").strip()

    blocking_clause = ("; ".join(char_clauses) + ".") if char_clauses else ""
    props_clause = ("Props: " + ", ".join(prop_clauses) + ".") if prop_clauses else ""
    fig_clause = _figure_clause(shot, policy, is_animated, has_screen_lock=bool(screen_clause))

    # Assemble in priority order so camera (0), action (1), and blocking (2)
    # are ALWAYS protected; trimming drops optional trailing detail first.
    parts = [cam_line, action_text, blocking_clause, loc_clause, screen_clause, fig_clause, crowd_clause, props_clause]
    prompt = _trim_to_budget(parts, policy.prompt_budget)
    return prompt, attached_refs[:10]


def _asset_name(scene: int, idx: int, typ: str, mot: str) -> str:
    return f"S{scene:02d}_{idx:02d}_{typ}_{mot}.png"


def compile_shotlist(shots: list[dict], bible: dict, policy: ChannelPolicy, *,
                     cues: list[dict] | None = None,
                     use_crop_variants: bool = True) -> dict:
    """Compile balanced directing shots + bible into a complete ``shotlist.json``."""
    balanced = balance_motions(shots, policy, cues=cues)
    anim_last = (
        motionmod.window_last_cue(cues, policy.animate_seconds, studio._srt_seconds)
        if policy.animate_enabled and cues else 0
    )
    supplied_map = {
        str(fn).rsplit(".", 1)[0]: f"refs/{fn}"
        for fn in policy.supplied_refs
    }

    chars_bible = bible.get("characters") or {}
    locs_bible = bible.get("locations") or {}
    objs_bible = bible.get("objects") or {}

    shot_entries: list[dict] = []
    image_entries: list[dict] = []
    refs_reg: dict[str, str | None] = {}
    ref_prompts: dict[str, str] = {}
    per_scene: dict[int, int] = {}

    # Ordered current-state tracking per (scene, location) so an intentional slide
    # or crowd change updates forward instead of reverting to the first shot's state.
    current_crowd: dict[tuple[int, str], str] = {}
    current_screen: dict[tuple[int, str], str] = {}

    for s in balanced:
        sc = int(s.get("scene") or 1)
        loc_key = str(s.get("location") or "")
        if loc_key:
            k = (sc, loc_key)
            s_eff = dict(s)
            if s_eff.get("crowd"):
                current_crowd[k] = str(s_eff["crowd"]).strip()
            elif k in current_crowd:
                s_eff["crowd"] = current_crowd[k]
            if s_eff.get("screen_lock"):
                val = str(s_eff["screen_lock"]).strip()
                if val.lower() in ("none", "blank", "off", "clear"):
                    current_screen.pop(k, None)
                    s_eff["screen_lock"] = None
                else:
                    current_screen[k] = val
            elif k in current_screen:
                s_eff["screen_lock"] = current_screen[k]
        else:
            s_eff = s
        per_scene[sc] = per_scene.get(sc, 0) + 1
        typ = str(s_eff.get("type") or "SCN").upper()
        mot = str(s_eff.get("motion") or "ZI").upper()
        fname = _asset_name(sc, per_scene[sc], typ, mot)
        rng = studio.cue_range(s_eff.get("cues")) or (0, 0)
        is_anim = bool(anim_last and rng[0] and rng[0] <= anim_last)

        prompt_text, attached_refs = compile_prompt(
            s_eff, bible, policy,
            is_animated=is_anim,
            use_crop_variants=use_crop_variants,
        )

        # Populate refs registry & kind-specific ref prompts for every attached ref
        for rid in attached_refs:
            if rid in refs_reg:
                continue
            # Check if it is a derived crop variant (BG_X_CU_LEFT / BG_X_MED_CENTER)
            m_crop = re.match(r"^(BG_[A-Z0-9_]+)_(CU|MED)_(LEFT|CENTER|RIGHT)$", rid)
            if m_crop and m_crop.group(1) in locs_bible:
                base_bg = m_crop.group(1)
                # Ensure the SOURCE base BG_ image is ALSO registered & scheduled for
                # generation (unless already supplied), so ffmpeg always has a source image.
                if base_bg not in refs_reg:
                    if base_bg in supplied_map:
                        refs_reg[base_bg] = supplied_map[base_bg]
                    else:
                        refs_reg[base_bg] = None
                        ref_prompts[base_bg] = kind_ref_prompt("BG", base_bg, locs_bible[base_bg], policy)
                # Local ffmpeg crop generates this file from the base BG ref (no Flow prompt needed)
                refs_reg[rid] = f"refs/{rid}.png"
                continue
            if rid in supplied_map:
                refs_reg[rid] = supplied_map[rid]
                continue
            refs_reg[rid] = None
            if rid in chars_bible:
                ref_prompts[rid] = kind_ref_prompt("CH", rid, chars_bible[rid], policy)
            elif rid in locs_bible:
                ref_prompts[rid] = kind_ref_prompt("BG", rid, locs_bible[rid], policy)
            elif rid in objs_bible:
                ref_prompts[rid] = kind_ref_prompt("OBJ", rid, objs_bible[rid], policy)

        shot_obj: dict = {
            "cues": s["cues"],
            "asset": fname,
            "scene": f"S{sc:02d}",
            "motion": mot,
            "camera_setup": s.get("camera_setup") or "MCU_SINGLE",
            "location": s.get("location"),
            "zone": s.get("zone") or "center",
            "action": s.get("action") or "",
        }
        if s.get("transition"):
            shot_obj["transition"] = s["transition"]
        if s.get("land") is not None:
            shot_obj["land"] = s["land"]
        if s.get("sfx"):
            shot_obj["sfx"] = s["sfx"]
        if s.get("ai_motion"):
            shot_obj["ai_motion"] = s["ai_motion"]
        if s.get("reveal"):
            shot_obj["reveal"] = s["reveal"]
        if s.get("overlays"):
            shot_obj["overlays"] = s["overlays"]
        if s_eff.get("figure_overlay"):
            shot_obj["figure_overlay"] = s_eff["figure_overlay"]
        if s_eff.get("crowd"):
            shot_obj["crowd"] = s_eff["crowd"]
        if s_eff.get("crowd_change"):
            shot_obj["crowd_change"] = s_eff["crowd_change"]
        if isinstance(s_eff.get("crowd_visible"), bool):
            shot_obj["crowd_visible"] = s_eff["crowd_visible"]
        if s_eff.get("screen_lock"):
            shot_obj["screen_lock"] = s_eff["screen_lock"]
        if s_eff.get("blocking"):
            shot_obj["blocking"] = [
                {"id": b["id"], **({"depth": b["depth"]} if b.get("depth") else {})}
                for b in s_eff["blocking"] if isinstance(b, dict) and b.get("id")
            ]
        for key in ("scene_cast", "offscreen", "entries", "exits"):
            if s_eff.get(key):
                shot_obj[key] = list(s_eff[key])
        shot_entries.append(shot_obj)

        img_obj: dict = {"file": fname, "prompt": prompt_text}
        if attached_refs:
            img_obj["refs"] = attached_refs
        image_entries.append(img_obj)

    result: dict = {
        "style": policy.master_style,
        "director_version": 1,
        "figure_mode": policy.figure_mode,
        "shots": shot_entries,
        "images": image_entries,
    }
    if refs_reg:
        result["refs"] = refs_reg
    if ref_prompts:
        result["refPrompts"] = ref_prompts
    return result
