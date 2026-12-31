"""Pass 4: 18 deterministic pre-flight quality gates + scorecard + micro-repair.

Runs BEFORE a single Google Flow credit is spent. Every gate is pure Python,
fast (<100ms for 200 shots), and produces structured faults naming the exact
shot file/cue range so targeted repairs never rewrite good shots.
"""
from __future__ import annotations

import json
import re

from .. import briefs, motion as motionmod, studio
from .breakdown import cue_seconds
from .policy import FLOW_MAX_CHARS, ChannelPolicy

_CENTER_SIDE_CONFLICT = re.compile(
    r"\bcentered\b.{0,40}\b(left|right)\s+side\b|\b(left|right)\s+side\b.{0,40}\bcentered\b",
    re.I,
)
_ROAD_STANDING = re.compile(
    r"\b(stands?|standing|walks?|walking|sits?|sitting)\b.{0,30}\b(middle of the road|in the road|in the street|on the asphalt)\b",
    re.I,
)
_GARMENT_WORDS = (
    "sweater", "hoodie", "blazer", "tuxedo", "cardigan", "polo shirt",
    "button-down", "flannel", "trench coat", "leather jacket", "denim jacket",
)
_CAMERA_TOKENS = (
    "wide", "medium", "close-up", "insert", "pov", "low-angle", "high-angle",
    "flat-lay", "diagram", "split", "over-the-shoulder", "reveal",
)
_ERA_PAST = ("past", "flashback")
_ERA_PRESENT = ("present", "future")
_TIGHT_CROWD_CONFLICT = re.compile(
    r"\b(?:foreground\s+and\s+midground|foreground\s*:|midground\s*:).{0,60}"
    r"\b(?:employees|crowd|audience|seated\s+at\s+(?:the\s+)?(?:cafeteria\s+)?tables|people\s+seated)\b",
    re.I,
)
_TWO_SHOT_RE = re.compile(r"\btwo[\s-]shot\b", re.I)
_NUM_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
}
_CROWD_COUNT_RE = re.compile(
    r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty)\s+"
    r"(?:(?:background|seated|adult|standing|blurred|plain-clothes)\s+){0,2}"
    r"(?:employees|people|workers|executives|extras|audience|staff|members|guests|coworkers|colleagues)\b",
    re.I,
)
_CROWD_CLAUSE_RE = re.compile(
    r"\b(?:softly\s+blurred\s+)?background\s+crowd:\s*([^.]+)|\bbackground:\s*([^.]+)",
    re.I,
)
_PROMPT_CROWD_RE = re.compile(
    r"\bbackground\s+crowd:|\bsoftly\s+blurred\s+background\s+crowd:|"
    r"\bbackground:\s*(?:six|five|four|seven|eight|several|multiple|\d+)\b|"
    r"\bleadership-team\s+members\b|\bseated\s+executives\b|\bexecutives\s+listen\b|"
    r"\b(?:\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty)\s+"
    r"(?:background|extras|audience)\s+"
    r"(?:employees|people|workers|executives|extras|audience|staff|members|guests|coworkers|colleagues)\b",
    re.I,
)


def _extract_crowd_count(text: str) -> int | None:
    m = _CROWD_COUNT_RE.search(text or "")
    if not m:
        return None
    tok = m.group(1).lower()
    if tok.isdigit():
        return int(tok)
    return _NUM_WORDS.get(tok)


def _extract_prompt_crowd_count(prompt: str) -> int | None:
    """Only inspect explicit Background:/Background crowd: clauses, never general action prose."""
    m = _CROWD_CLAUSE_RE.search(prompt or "")
    if not m:
        return None
    return _extract_crowd_count(m.group(1) or m.group(2) or "")
_ROOM_CROWD_CAMERAS = ("WIDE_MASTER", "OTS_LEFT_TO_RIGHT", "OTS_RIGHT_TO_LEFT", "HIGH_ANGLE_SURVEY")


def _shot_hold(shot: dict, by_cue: dict[int, dict]) -> tuple[float, int]:
    rng = studio.cue_range(shot.get("cues"))
    if not rng or rng[0] not in by_cue or rng[1] not in by_cue:
        return 0.0, 0
    return cue_seconds(by_cue[rng[1]])[1] - cue_seconds(by_cue[rng[0]])[0], rng[1] - rng[0] + 1


def check_shotlist(shotlist: dict, cues: list[dict], policy: ChannelPolicy, *,
                   bible: dict | None = None,
                   strict_opening: bool = True) -> list[str]:
    """Run all 18 deterministic Flow Director gates. Empty list = ready to render."""
    faults: list[str] = []
    shots = [s for s in (shotlist.get("shots") or []) if isinstance(s, dict)]
    images = [i for i in (shotlist.get("images") or []) if isinstance(i, dict)]
    by_file = {str(i.get("file") or ""): i for i in images}
    by_cue = {int(c["index"]): c for c in cues}
    style = str(shotlist.get("style") or "").strip()
    chars_bible = (bible or {}).get("characters") or {}
    locs_bible = (bible or {}).get("locations") or {}
    reg = shotlist.get("refs") or {}

    if not shots:
        return ["no shots in shotlist"]

    # Gate 1: Exact SRT cue coverage (1..N, no gaps/overlaps/out-of-order)
    faults.extend(studio.shotlist_cue_faults(shots, len(cues)))

    # Gate 2: Real-timestamp hold ceiling & floor
    for s in shots:
        h, n_cues = _shot_hold(s, by_cue)
        top = briefs.row_hold_limit(policy.max_hold, n_cues, policy.profile)
        if h > top + 1e-6:
            faults.append(f"{s.get('asset')}: hold {h:.1f}s exceeds {top:.1f}s limit (real SRT cues {s.get('cues')})")

    # Gate 3: Opening 60-second retention density
    if strict_opening and cues:
        total_s = cue_seconds(cues[-1])[1] - cue_seconds(cues[0])[0]
        target_open = policy.opening_target(total_s)
        open_count = sum(
            1 for s in shots
            if (rng := studio.cue_range(s.get("cues"))) and rng[0] in by_cue and cue_seconds(by_cue[rng[0]])[0] < 60.0
        )
        if open_count < target_open:
            faults.append(
                f"opening retention: only {open_count} shot(s) in first 60s (target >= {target_open})"
            )

    # Gate 4: Hard 2,420-char combined budget (style + prompt)
    budget = FLOW_MAX_CHARS - (len(style) + 1 if style else 0)
    if budget < 200:
        faults.append(f"style too long ({len(style)} chars) — leaves only {budget} chars per prompt of {FLOW_MAX_CHARS}")
    for im in images:
        p = str(im.get("prompt") or "")
        total = (len(style) + 1 if style else 0) + len(p)
        if total > FLOW_MAX_CHARS:
            faults.append(f"{im.get('file')}: style+prompt is {total} chars (limit {FLOW_MAX_CHARS})")

    # Gate 5: Motion mix & ZI/ZO balance
    motions = [str(s.get("motion") or "").upper() for s in shots]
    banned = [f"{s.get('asset')}({m})" for s, m in zip(shots, motions) if m not in policy.allowed_motions]
    if banned:
        faults.append(f"disallowed motion code(s): {', '.join(banned[:6])}")
    zi = sum(1 for m in motions if m == "ZI")
    zo = sum(1 for m in motions if m == "ZO")
    if zi + zo >= 8:
        zi_share = zi / (zi + zo)
        if zi_share < 0.30 or zi_share > 0.70:
            faults.append(f"zoom imbalance: ZI={zi}, ZO={zo} ({zi_share:.0%} ZI) — target 35%-65%")

    # Gate 6: Framing variety (no 4+ identical framings in a row inside one location)
    run_len, prev_key = 0, ("", "")
    for s in shots:
        key = (str(s.get("location") or ""), str(s.get("camera_setup") or ""))
        if key[0] and key == prev_key:
            run_len += 1
            if run_len >= 4:
                faults.append(f"{s.get('asset')}: {run_len} consecutive {key[1]} shots in {key[0]}")
        else:
            run_len, prev_key = 1, key

    # Gates 7-15: Per-image prompt & ref checks
    seen_sides: dict[tuple[str, str], str] = {}
    seen_crowd_state: dict[tuple[str, str], tuple[str, int | None, str]] = {}
    crowd_segment_by_scene: dict[tuple[str, str], int] = {}
    prompt_crowd_by_scene: dict[tuple[str, str, int], tuple[list[str], list[str]]] = {}
    scene_participants: dict[tuple[str, str], set[str]] = {}
    for s in shots:
        fname = str(s.get("asset") or "")
        im = by_file.get(fname) or {}
        prompt = str(im.get("prompt") or "")
        plow = prompt.lower()
        irefs = list(im.get("refs") or [])

        # Gate 7: Zero "centered" + "left/right side" contradiction
        if _CENTER_SIDE_CONFLICT.search(prompt):
            faults.append(f"{fname}: contradictory positioning ('centered' + left/right side)")

        # Gate 7b: Scene-level crowd state & headcount continuity (room audience present vs empty)
        crowd_raw = str(s.get("crowd") or "").strip().lower()
        sc_loc_key = (str(s.get("scene") or ""), str(s.get("location") or ""))
        crowd_is_empty = crowd_raw in ("none", "empty", "no crowd", "no audience")
        has_crowd_change = bool(s.get("crowd_change") or s.get("entries") or s.get("exits"))
        c_count = None
        if crowd_raw and not crowd_is_empty:
            c_count = _extract_crowd_count(crowd_raw)
        if c_count is None:
            c_count = _extract_prompt_crowd_count(prompt)
        if sc_loc_key[0] and sc_loc_key[1] and has_crowd_change:
            crowd_segment_by_scene[sc_loc_key] = crowd_segment_by_scene.get(sc_loc_key, 0) + 1
        if sc_loc_key[0] and sc_loc_key[1] and (crowd_raw or c_count is not None):
            c_state = "empty" if crowd_is_empty else "present"
            if sc_loc_key in seen_crowd_state:
                prev_state, prev_count, prev_fname = seen_crowd_state[sc_loc_key]
                if prev_state != c_state:
                    if has_crowd_change:
                        seen_crowd_state[sc_loc_key] = (c_state, c_count, fname)
                    else:
                        faults.append(
                            f"{fname}: crowd state '{c_state}' conflicts with {prev_fname} "
                            f"('{prev_state}') in {sc_loc_key[0]}/{sc_loc_key[1]}"
                        )
                elif (
                    c_state == "present"
                    and prev_count is not None
                    and c_count is not None
                    and c_count != prev_count
                    and not has_crowd_change
                ):
                    faults.append(
                        f"{fname}: crowd size changed from {prev_count} ({prev_fname}) to {c_count} "
                        f"in {sc_loc_key[0]}/{sc_loc_key[1]} without an arrival/departure"
                    )
                elif c_count is not None and (prev_count is None or has_crowd_change):
                    seen_crowd_state[sc_loc_key] = (c_state, c_count, fname)
            else:
                seen_crowd_state[sc_loc_key] = (c_state, c_count, fname)
            if c_state == "empty" and s.get("crowd_visible") is True:
                faults.append(f"{fname}: crowd_visible is true but scene crowd is '{c_state}'")
        if (
            sc_loc_key[0] and sc_loc_key[1]
            and str(s.get("camera_setup") or "") in _ROOM_CROWD_CAMERAS
            and s.get("crowd_visible") is not False
        ):
            seg_idx = crowd_segment_by_scene.get(sc_loc_key, 0)
            seg_key = (sc_loc_key[0], sc_loc_key[1], seg_idx)
            with_c, without_c = prompt_crowd_by_scene.setdefault(seg_key, ([], []))
            if _PROMPT_CROWD_RE.search(prompt):
                with_c.append(fname)
            else:
                without_c.append(fname)

        # Gate 7d: Named scene-cast continuity + Gate 7e: blocking/offscreen vs prompt & refs
        if sc_loc_key[0] and sc_loc_key[1]:
            participants = scene_participants.setdefault(sc_loc_key, set())
            ch_refs_attached = {str(r) for r in irefs if str(r).startswith("CH_")}
            blocking_ids = {
                str(b.get("id")) for b in (s.get("blocking") or [])
                if isinstance(b, dict) and b.get("id")
            }
            offscreen_ids = {str(cid) for cid in (s.get("offscreen") or []) if cid}
            exits_ids = {str(cid) for cid in (s.get("exits") or []) if cid}
            entries_ids = {str(cid) for cid in (s.get("entries") or []) if cid}
            declared_cast = {str(cid) for cid in (s.get("scene_cast") or []) if cid}

            # Gate 7e: Metadata must match actual attached refs and prompt text
            overlap_vis_off = sorted(blocking_ids & offscreen_ids)
            if overlap_vis_off:
                faults.append(
                    f"{fname}: character(s) {', '.join(overlap_vis_off)} listed in both blocking and offscreen"
                )
            offscreen_attached = sorted(offscreen_ids & ch_refs_attached)
            if offscreen_attached:
                faults.append(
                    f"{fname}: offscreen character(s) {', '.join(offscreen_attached)} must not have refs attached"
                )
            missing_vis_ref: list[str] = []
            missing_vis_prompt: list[str] = []
            for cid in sorted(blocking_ids):
                if policy.allow_refs and cid not in ch_refs_attached:
                    missing_vis_ref.append(cid)
                if f"({cid})" not in prompt and cid not in prompt:
                    missing_vis_prompt.append(cid)
            if missing_vis_ref:
                faults.append(
                    f"{fname}: visible blocking character(s) {', '.join(missing_vis_ref)} missing attached ref"
                )
            if missing_vis_prompt:
                faults.append(
                    f"{fname}: visible blocking character(s) {', '.join(missing_vis_prompt)} not named in prompt"
                )

            # Gate 7d: Wide shot continuity uses verified visible refs (not unattached metadata)
            ch_visible = ch_refs_attached if policy.allow_refs else (blocking_ids - set(missing_vis_prompt))
            expected_now = (participants | declared_cast | entries_ids) - exits_ids
            if str(s.get("camera_setup") or "") == "WIDE_MASTER" and expected_now:
                missing_cast = sorted(expected_now - ch_visible - offscreen_ids)
                if missing_cast:
                    faults.append(
                        f"{fname}: wide shot drops scene participant(s) {', '.join(missing_cast)} "
                        "without listing them in offscreen or exits"
                    )
            participants.clear()
            participants.update((expected_now | ch_visible) - exits_ids)

        # Gate 8: Camera line & shot size present
        if not any(tok in plow for tok in _CAMERA_TOKENS):
            faults.append(f"{fname}: missing explicit shot size / camera line")

        # Gate 8b: Framing contradictions (tight shot demanding foreground/midground crowd, or two-shot with 3+ chars)
        cam_setup = str(s.get("camera_setup") or "")
        is_tight = (
            cam_setup in ("CU_REACTION", "MCU_SINGLE", "INSERT_DETAIL", "POV_HANDS")
            or "no wide room view" in plow
            or "tight close-up" in plow
            or "medium close-up" in plow
        )
        if is_tight and _TIGHT_CROWD_CONFLICT.search(prompt):
            faults.append(
                f"{fname}: tight shot framing contradicts foreground/midground crowd clause (will force Flow to pull wide)"
            )
        ch_refs = [r for r in irefs if str(r).startswith("CH_")]
        if len(ch_refs) >= 3 and _TWO_SHOT_RE.search(prompt):
            faults.append(
                f"{fname}: prompt says 'two-shot' but attaches {len(ch_refs)} character refs ({', '.join(ch_refs)})"
            )

        # Gate 8c: Enforce policy foreground character density limit (replan/split, never silently delete)
        max_fg = int(policy.density_limits.get("max_chars") or 0)
        if max_fg > 0:
            if isinstance(s.get("blocking"), list) and s["blocking"]:
                fg_chars = [
                    b["id"] for b in s["blocking"]
                    if isinstance(b, dict) and b.get("id") and str(b.get("depth") or "").lower() != "background"
                ]
            else:
                fg_chars = ch_refs
            if len(fg_chars) > max_fg:
                faults.append(
                    f"{fname}: {len(fg_chars)} foreground character(s) exceeds visual_density "
                    f"'{policy.visual_density}' limit of {max_fg} (replan or split shot)"
                )

        # Gate 8d: Enforce policy extras allowance (no background crowd when extras=False)
        if not policy.density_limits.get("extras", True):
            has_extras_meta = bool(crowd_raw and not crowd_is_empty)
            has_extras_prompt = bool(_PROMPT_CROWD_RE.search(prompt))
            if has_extras_meta or has_extras_prompt:
                faults.append(
                    f"{fname}: background extras/crowd not allowed under visual_density "
                    f"'{policy.visual_density}' (extras=False)"
                )

        # Gate 9: Ref completeness & tag binding + <= 10 refs max
        if len(irefs) > 10:
            faults.append(f"{fname}: {len(irefs)} refs attached (Flow max is 10)")
        for r in irefs:
            if r not in reg:
                faults.append(f"{fname}: ref '{r}' not declared in shotlist refs registry")
            if f"({r})" not in prompt and r not in prompt:
                faults.append(f"{fname}: ref '{r}' attached but not named in prompt as Name ({r})")

        # Gate 10: Era mixing (never young + old variant of same character in one shot)
        eras_present = set()
        for r in irefs:
            if r in chars_bible:
                era = chars_bible[r].get("era")
                if era in _ERA_PAST:
                    eras_present.add("past")
                elif era in _ERA_PRESENT:
                    eras_present.add("present")
        if "past" in eras_present and "present" in eras_present:
            faults.append(f"{fname}: mixes past/young and present/old character refs in one shot")

        # Gate 11: Wardrobe conflict check against locked bible outfit
        if chars_bible and not s.get("wardrobe_override"):
            locked_text = " ".join(
                (chars_bible[r].get("default_wardrobe") or "").lower()
                for r in irefs if r in chars_bible
            )
            if locked_text:
                for g in _GARMENT_WORDS:
                    if re.search(rf"\b{re.escape(g)}\b", plow) and g not in locked_text:
                        faults.append(f"{fname}: garment '{g}' conflicts with locked character wardrobe")

        # Gate 12: Exterior physical sense (nobody standing in the road)
        if _ROAD_STANDING.search(prompt):
            faults.append(f"{fname}: character described standing/walking in the road")

        # Gate 13: Interior anti-invented-furniture check
        loc_id = s.get("location")
        loc = locs_bible.get(loc_id) if loc_id else None
        if loc and loc.get("kind") == "interior" and loc.get("negative_furniture"):
            if "no " not in plow and "without " not in plow:
                faults.append(f"{fname}: interior shot missing anti-invented-furniture lock")

        # Gate 14: Character screen-side lock inside same scene + no side pile-ups
        sc_id = str(s.get("scene") or "")
        slot_owners: dict[str, list[str]] = {}
        for r in irefs:
            if r in chars_bible:
                m_side = re.search(
                    rf"\({re.escape(r)}\)\s+(?:on\s+)?(far-left|center-left|center-right|far-right|left|right)\s+side",
                    prompt, re.I,
                )
                if m_side:
                    side = m_side.group(1).lower()
                    slot_owners.setdefault(side, []).append(r)
                    k = (sc_id, r)
                    if k in seen_sides and seen_sides[k] != side:
                        faults.append(f"{fname}: {r} switched sides inside {sc_id} ({seen_sides[k]} -> {side})")
                    else:
                        seen_sides[k] = side
        for side, owners in slot_owners.items():
            if len(owners) >= 2:
                faults.append(
                    f"{fname}: side pile-up — {', '.join(owners)} all assigned '{side}'; "
                    "use distinct slots (far-left, center-left, center, center-right, far-right)"
                )

        # Gate 15: Single-source figure overlay + narration dollar completeness
        if s.get("figure_overlay") and policy.figure_mode in ("transparent_overlay", "device_overlay"):
            fig = str(s["figure_overlay"])
            if fig not in prompt:
                faults.append(f"{fname}: figure_overlay '{fig}' missing from compiled prompt")
        elif policy.figure_mode in ("transparent_overlay", "device_overlay"):
            rng_f = studio.cue_range(s.get("cues"))
            if rng_f:
                cue_txt = " ".join(str(by_cue[c].get("text") or "") for c in range(rng_f[0], rng_f[1] + 1) if c in by_cue)
                spoken_dollars = re.findall(r"\$\d[\d,.]*(?:\s*(?:million|thousand|billion))?", cue_txt, re.I)
                if spoken_dollars and not any(tok in prompt for tok in spoken_dollars):
                    faults.append(
                        f"{fname}: narration mentions {', '.join(spoken_dollars[:2])} "
                        f"but figure_overlay is empty ({policy.figure_mode})"
                    )

        # Gate 15b: Narrated action must survive budget trimming (never silently deleted)
        act = str(s.get("action") or "").strip().rstrip(".")
        if act:
            stop = {"with", "from", "into", "that", "this", "while", "over", "beside", "across", "toward"}
            char_names = {
                w for r in irefs if r in chars_bible
                for w in re.findall(r"[a-z]{4,}", str(chars_bible[r].get("name") or "").lower())
            }
            act_words = [w for w in re.findall(r"[a-z]{4,}", act.lower()) if w not in stop and w not in char_names]
            if act_words:
                hits = sum(1 for w in act_words if w in plow)
                if hits < max(1, (len(act_words) + 1) // 2):
                    faults.append(f"{fname}: narrated action missing from compiled prompt (budget trim likely dropped it)")

    # Gate 7c: Catch prompt-level crowd pop-in/pop-out inside the same (scene, location) segment
    for (sc_id, loc_id, _seg), (with_c, without_c) in prompt_crowd_by_scene.items():
        if with_c and without_c:
            faults.append(
                f"{sc_id}/{loc_id}: inconsistent background crowd across room shots — "
                f"{len(with_c)} with crowd (e.g. {with_c[0]}) vs {len(without_c)} without (e.g. {without_c[0]})"
            )

    # Gate 16: Channel shot types & visual density
    faults.extend(studio.shotlist_type_faults(shotlist, policy.profile))

    # Gate 17: Reveals & SFX
    names = {str(i.get("file")) for i in images if i.get("file")}
    faults.extend(studio.shotlist_reveal_faults(shots, names))
    faults.extend(studio.shotlist_sfx_faults(shots))

    # Gate 18: Animated opening (Veo 3.1)
    if policy.animate_enabled and cues:
        a_faults, _a_warns, _a_assets = motionmod.window_check(
            shotlist, cues, policy.animate_seconds, studio._srt_seconds
        )
        faults.extend(a_faults)

    return faults


def scorecard(shotlist: dict, cues: list[dict], policy: ChannelPolicy, *,
              bible: dict | None = None) -> dict:
    """Compute a live Stage 5 pre-flight scorecard dict for the UI."""
    shots = [s for s in (shotlist.get("shots") or []) if isinstance(s, dict)]
    images = [i for i in (shotlist.get("images") or []) if isinstance(i, dict)]
    by_cue = {int(c["index"]): c for c in cues}
    style = str(shotlist.get("style") or "").strip()
    style_len = len(style)
    max_prompt = max((len(str(i.get("prompt") or "")) for i in images), default=0)
    max_total = (style_len + 1 if style_len else 0) + max_prompt
    holds = [_shot_hold(s, by_cue)[0] for s in shots]
    max_h = max(holds) if holds else 0.0
    zi = sum(1 for s in shots if str(s.get("motion") or "").upper() == "ZI")
    zo = sum(1 for s in shots if str(s.get("motion") or "").upper() == "ZO")
    open_count = sum(
        1 for s in shots
        if (rng := studio.cue_range(s.get("cues"))) and rng[0] in by_cue and cue_seconds(by_cue[rng[0]])[0] < 60.0
    )
    faults = check_shotlist(shotlist, cues, policy, bible=bible)
    return {
        "shots": len(shots),
        "images": len(images),
        "cues": len(cues),
        "style_chars": style_len,
        "max_prompt_chars": max_prompt,
        "max_total_chars": max_total,
        "flow_limit": FLOW_MAX_CHARS,
        "budget_ok": max_total <= FLOW_MAX_CHARS,
        "max_hold_s": round(max_h, 1),
        "zi_count": zi,
        "zo_count": zo,
        "opening_shots": open_count,
        "refs_count": len(shotlist.get("refs") or {}),
        "fault_count": len(faults),
        "faults": faults,
    }


def repair_prompt(faults: list[str], shots_by_asset: dict[str, dict], cues: list[dict],
                  policy: ChannelPolicy) -> str:
    """Build a targeted micro-repair prompt containing ONLY flagged shots."""
    lines = [
        "Fix ONLY the flagged shot records below. Keep every other field and shot unchanged.",
        f"Rules:\n{policy.prompt_rules_block()}",
        "\nFAULTS TO FIX:",
    ]
    lines.extend(f"- {f}" for f in faults[:20])
    if shots_by_asset:
        lines.append("\nCURRENT FLAGGED SHOTS (return updated JSON {\"shots\": [...]} for these):")
        lines.append(json.dumps(list(shots_by_asset.values()), indent=2, ensure_ascii=False))
    return "\n".join(lines)
