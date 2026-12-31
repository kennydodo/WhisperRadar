"""Pass 2: Chunked, real-SRT-timestamped directing breakdown.

Splits the actual SRT cues into manageable chunks (default 50 cues per chunk,
real start/end seconds printed on every line) so the LLM NEVER counts word
estimates or guesses timing. The LLM outputs structured directing decisions
(NO raw Flow prose boilerplate): the deterministic compiler in ``compiler.py``
turns each decision into a locked, 2,420-char-safe Google Flow prompt.
"""
from __future__ import annotations

import json
import re

from .. import studio
from .bible_pass import bible_summary_for_prompt
from .policy import ChannelPolicy

BREAKDOWN_FILE = "director_breakdown.json"
DEFAULT_CHUNK_CUES = 48

# Flow-calibrated cinematography setups — every angle respects the 180-degree line.
CAMERA_SETUPS = (
    "WIDE_MASTER",       # Full room/street establishing shot (eye-level straight-on)
    "TWO_SHOT_MEDIUM",   # Waist-up 2-person shot across the 180-deg axis
    "OTS_LEFT_TO_RIGHT", # Over-the-shoulder from far left toward subject on right
    "OTS_RIGHT_TO_LEFT", # Over-the-shoulder from far right toward subject on left
    "MCU_SINGLE",        # Chest-up single subject on their locked side
    "CU_REACTION",       # Tight head-and-shoulders close-up + BG_*_CU crop
    "INSERT_DETAIL",     # Tight prop/document/hand insert + BG_*_CU crop
    "POV_HANDS",         # First-person hands-only downward angle
    "LOW_ANGLE_SCALE",   # Subtle low angle (exteriors/monuments/vehicles; not room dialogue)
    "HIGH_ANGLE_SURVEY", # Elevated overview (exteriors/crowds/landscapes)
    "TOP_DOWN_FLATLAY",  # 90-deg overhead tabletop layout
    "GRAPHIC_CLEAN",     # INF / PROC / OVR diagram (no CH/BG refs)
    "SPLIT_CMP",         # Left/right comparison (CMP)
    "REVEAL_SLICES",     # 2-4 equal slices or grid (ST only, brief_reveal channels)
)

_CAMERA_ALIASES = {
    "WIDE": "WIDE_MASTER",
    "ESTABLISHING": "WIDE_MASTER",
    "MEDIUM": "TWO_SHOT_MEDIUM",
    "TWO_SHOT": "TWO_SHOT_MEDIUM",
    "2SHOT": "TWO_SHOT_MEDIUM",
    "OTS": "OTS_LEFT_TO_RIGHT",
    "MCU": "MCU_SINGLE",
    "CU": "CU_REACTION",
    "CLOSE_UP": "CU_REACTION",
    "CLOSEUP": "CU_REACTION",
    "INSERT": "INSERT_DETAIL",
    "DETAIL": "INSERT_DETAIL",
    "POV": "POV_HANDS",
    "LOW_ANGLE": "LOW_ANGLE_SCALE",
    "HIGH_ANGLE": "HIGH_ANGLE_SURVEY",
    "OVERHEAD": "TOP_DOWN_FLATLAY",
    "FLATLAY": "TOP_DOWN_FLATLAY",
    "GRAPHIC": "GRAPHIC_CLEAN",
    "INFOGRAPHIC": "GRAPHIC_CLEAN",
    "SPLIT": "SPLIT_CMP",
    "REVEAL": "REVEAL_SLICES",
}


def normalize_camera(value: str | None) -> str:
    raw = re.sub(r"[\s\-]+", "_", str(value or "").strip().upper())
    if raw in CAMERA_SETUPS:
        return raw
    return _CAMERA_ALIASES.get(raw, "MCU_SINGLE")


def cue_seconds(cue: dict) -> tuple[float, float, float]:
    """(start_s, end_s, dur_s) from an SRT cue dict."""
    s = studio._srt_seconds(cue["start"]) if "start" in cue else float(cue.get("start_ms", 0)) / 1000.0
    e = studio._srt_seconds(cue["end"]) if "end" in cue else float(cue.get("end_ms", 0)) / 1000.0
    return s, e, max(0.0, e - s)


def chunk_cues(cues: list[dict], max_cues: int = DEFAULT_CHUNK_CUES) -> list[list[dict]]:
    """Split cues into chunks of ~``max_cues``, snapping cleanly to sentence ends."""
    if not cues:
        return []
    out: list[list[dict]] = []
    start = 0
    n = len(cues)
    while start < n:
        end = min(n, start + max_cues)
        if end < n:
            # Prefer a sentence boundary inside the last 12 cues of the window
            lo = max(start + max(10, max_cues // 2), end - 12)
            for k in range(end - 1, lo - 1, -1):
                if str(cues[k].get("text") or "").rstrip().endswith((".", "!", "?", '."', '?"', '!"')):
                    end = k + 1
                    break
        out.append(cues[start:end])
        start = end
    return out


def format_cue_block(cues: list[dict]) -> str:
    """Format SRT cues with exact cue index, start-end seconds, and duration."""
    lines = []
    for c in cues:
        s, e, d = cue_seconds(c)
        text = " ".join(str(c.get("text") or "").split())
        lines.append(f"[{int(c['index'])}] {s:.1f}s-{e:.1f}s ({d:.1f}s) {text}")
    return "\n".join(lines)


SHOT_SCHEMA = """{
  "shots": [
    {
      "cues": "1-3",
      "scene": 1,
      "type": "SCN",
      "motion": "ZI",
      "camera_setup": "TWO_SHOT_MEDIUM",
      "location": "BG_KITCHEN",
      "zone": "center",
      "status": "actual",
      "blocking": [
        {"id": "CH_NEIGHBOR", "side": "left", "depth": "midground", "posture": "seated", "expression": "hesitant", "hands": "holding closed white envelope in left hand"},
        {"id": "CH_HERO", "side": "right", "depth": "midground", "posture": "seated", "expression": "calm, attentive", "hands": "resting hands beside ceramic mug on left"}
      ],
      "scene_cast": ["CH_NEIGHBOR", "CH_HERO"],
      "offscreen": [],
      "entries": [],
      "exits": [],
      "props": ["OBJ_ENVELOPE"],
      "action": "Neighbor leans forward across the oak table holding the blank envelope toward Hero",
      "crowd": null,
      "crowd_change": null,
      "crowd_visible": null,
      "screen_lock": null,
      "figure_overlay": "$18,700",
      "transition": null,
      "land": null,
      "sfx": null,
      "wardrobe_override": null,
      "ai_motion": null,
      "reveal": null,
      "overlays": null
    }
  ]
}"""


def breakdown_prompt(chunk: list[dict], bible: dict, policy: ChannelPolicy, *,
                     chunk_idx: int = 1, total_chunks: int = 1,
                     previous_summary: str = "",
                     running_scene: int = 1) -> str:
    """Build the Pass 2 directing breakdown prompt for one SRT chunk."""
    first_cue = int(chunk[0]["index"])
    last_cue = int(chunk[-1]["index"])
    t_start, _, _ = cue_seconds(chunk[0])
    _, t_end, _ = cue_seconds(chunk[-1])

    opening_note = ""
    if t_start < 60.0:
        opening_note = (
            f"\nOPENING RETENTION RULE: Cues inside 0.0s-60.0s must be tightly paced "
            f"(target {policy.opening_min_shots}+ distinct shots in the first minute "
            f"unless the channel's min_hold prevents it). Cut on every new visual idea, "
            f"hook line, or key figure."
        )

    anim_note = ""
    if policy.animate_enabled and t_start < float(policy.animate_seconds):
        anim_note = (
            f"\nANIMATED OPENING WINDOW (0s-{policy.animate_seconds}s): Every shot starting "
            f"before {policy.animate_seconds}s MUST use motion ZI or ZO only, hold <= 8.0s, "
            f"include a 1-sentence `ai_motion` description (movement only), and set "
            f"`figure_overlay: null` and `overlays: null` (no text/charts in Veo clips)."
        )

    prev = f"\nPREVIOUS SHOT CONTEXT (keep scene continuity, do not repeat cues):\n{previous_summary}\n" if previous_summary else ""

    return (
        f"You are a Hollywood director breaking down chunk {chunk_idx} of {total_chunks} "
        f"(SRT cues {first_cue}-{last_cue}, {t_start:.1f}s to {t_end:.1f}s) into structured shot "
        "decisions for Google Flow. Do NOT write full style boilerplate — our Python compiler "
        "locks the style, camera line, furniture rules, physical-sense guards, and 2,420-char budget.\n\n"
        "CHANNEL POLICY:\n"
        f"{policy.prompt_rules_block()}"
        f"{opening_note}{anim_note}\n\n"
        "PRODUCTION BIBLE (use exact IDs, locked sides, locked wardrobes, never mix eras):\n"
        f"{bible_summary_for_prompt(bible)}\n"
        f"{prev}\n"
        "DIRECTING RULES:\n"
        f"- Cover EVERY cue from {first_cue} to {last_cue} EXACTLY ONCE, in order, with ZERO gaps "
        "or overlaps. Check the exact `(Ns)` durations on each cue line so NO shot exceeds "
        f"{policy.max_hold:g}s" + (f" or drops below {policy.min_hold:g}s." if policy.min_hold else ".") + "\n"
        "- Camera variety (obeying the 180-degree line): pick `camera_setup` from: "
        f"{', '.join(CAMERA_SETUPS)}. Vary framing across consecutive shots in the same room "
        "(e.g. WIDE_MASTER -> TWO_SHOT_MEDIUM -> OTS_LEFT_TO_RIGHT -> CU_REACTION -> INSERT_DETAIL).\n"
        "- Use LOW_ANGLE_SCALE / HIGH_ANGLE_SURVEY only on exteriors/architecture/vehicles/nature, "
        "never inside dialogue rooms where vertical angles warp walls.\n"
        "- `zone`: left | center | right (tells the compiler which BG_*_CU / BG_*_MED crop to attach).\n"
        "- `blocking`: list every character visibly in frame with exact `id`, DISTINCT `side` "
        "(choose from: far-left | left | center-left | center | center-right | right | far-right — "
        "NEVER pile two or more characters onto the exact same side slot in a group shot!), "
        "optional `depth` (`foreground` | `midground` | `background` — REQUIRED whenever characters "
        "occupy different planes, such as OTS foreground shoulder vs across-the-room presenters), "
        "exact `posture` matching the narration ('seated' vs 'standing' vs 'walking'), brief "
        "`expression`, and `hands` (what is in left/right hand).\n"
        "- DEPTH, OFFSCREEN & OTS STAGING: Establish one consistent room layout and match each camera "
        "setup to it. Keep non-wide shots focused on 1-2 visible subjects with a clean depth plane "
        "instead of packing 3+ named characters and props into every frame. Omit offscreen characters "
        "from `blocking` (e.g., omit the protagonist from presenter-only shots rather than crowding "
        "them onto the stage). On `OTS_LEFT_TO_RIGHT` / `OTS_RIGHT_TO_LEFT`, the over-the-shoulder "
        "character appears ONCE with `depth: \"foreground\"` and is never repeated in the background. "
        "On `MCU_SINGLE` / `CU_REACTION` / `INSERT_DETAIL`, never demand foreground/midground crowds "
        "or full rooms, and respect what is physically behind the character (e.g., back wall behind "
        "someone standing against the back wall).\n"
        "- `crowd`: optional short phrase for the room's consistent audience/extras state (e.g., "
        "'seated employees facing the front podium' or 'none' if empty). Keep it consistent across "
        "every shot in the same scene and location so an audience never vanishes mid-meeting.\n"
        "- `crowd_visible`: optional boolean (`true` / `false` / `null`) stating whether that room's "
        "audience is actually visible from THIS camera angle. Set `false` when facing the back wall or "
        "shooting away from the audience — the audience stays in the room, just outside this frame.\n"
        "- `screen_lock`: optional short phrase whenever a projection screen, whiteboard, map, or "
        "slide appears across multiple shots in a scene (e.g., 'map of Ohio and Indiana with red "
        "route lines'). Keep the exact same phrase across the scene so Flow never swaps slide art.\n"
        "- SCENE PRESENCE vs SHOT VISIBILITY (keep them strictly separate):\n"
        "  - `scene_cast`: ALL named characters physically present in this continuing room/event "
        "(keep them in `scene_cast` until the narration supports a departure; update via `entries` / `exits`).\n"
        "  - `blocking`: ONLY the characters visible in THIS camera frame (keep non-wide shots focused "
        "on 1-2 visible subjects with a clean depth plane; never force everyone into every shot).\n"
        "  - `offscreen`: participants from `scene_cast` who remain in the room but are outside this "
        "camera view (e.g., protagonist offscreen in a presenter-only shot). Never attach their refs.\n"
        "  - `entries` / `exits`: IDs who just entered or left the scene on these cues (empty list otherwise).\n"
        "- STRICT PRESENCE & CONTINUITY: ONLY place a character in `scene_cast` if the narration puts "
        "them in that room/moment. Never put an unintroduced character in the scene, never invent active "
        "tasks for a background coworker when the narration says the protagonist works alone, and do NOT "
        "silently drop a participant between wide shots without putting them in `offscreen` or `exits`.\n"
        "- MONTAGES: when narration spans multiple places or life stages (e.g. 'college, first "
        "apartment, every desk'), split them across distinct shots/locations instead of collapsing "
        "the montage into a single office.\n"
        "- `action`: ONE concrete, literal physical moment matching the spoken words during these cues. "
        "Never invent furniture, never put a person in the asphalt road.\n"
        "- `figure_overlay`: whenever figure mode is `transparent_overlay` OR `device_overlay` "
        "and the narration in these cues names a key money/stat figure (exact digits, e.g. "
        "'$1.8 million', '$18,700', '$850'). Otherwise null.\n"
        "- `scene`: integer >= " + str(running_scene) + ", incrementing only at major story beats.\n"
        "- `transition`: null for hard cuts (default); CROSSFADE/DIP sparingly at scene changes only.\n"
        "- `land`: for PL/PR/PU/PD only, integer 0-100 where the subject sits (PL/PU: 0-45; PR/PD: 55-100).\n"
        "- `wardrobe_override`: null unless the narration explicitly puts the character in a different "
        "outfit for this scene (e.g. heavy winter coat outdoors).\n\n"
        "OUTPUT: Reply with ONE valid raw JSON object inside a ```text block (NOT ```json, "
        "do NOT use an interactive JSON tree/viewer, no collapsed objects, no commentary):\n"
        f"{SHOT_SCHEMA}\n\n"
        f"SRT CUES ({first_cue}-{last_cue}):\n"
        f"{format_cue_block(chunk)}\n"
    )


def _extract_shots_json(text: str) -> list[dict] | None:
    cleaned = text or ""
    cleaned = re.sub(r"```(?:json|text)?", "", cleaned, flags=re.I)
    cleaned = re.sub(r"(?m)^\s*(?:json|copy code|copy|download)\s*$", "", cleaned, flags=re.I)
    cleaned = cleaned.replace("\u201c", '"').replace("\u201d", '"')
    best: tuple[int, list[dict]] | None = None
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
                                if isinstance(obj, dict) and isinstance(obj.get("shots"), list):
                                    best = (span, obj["shots"])
                                    break
                            except ValueError:
                                continue
                    break
    return best[1] if best else None


def normalize_shot(raw: dict, *, default_scene: int = 1, policy: ChannelPolicy | None = None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    cues_val = raw.get("cues")
    rng = studio.cue_range(cues_val)
    if rng is None:
        return None
    cues_str = str(rng[0]) if rng[0] == rng[1] else f"{rng[0]}-{rng[1]}"
    try:
        scene = max(1, int(raw.get("scene") or default_scene))
    except (TypeError, ValueError):
        scene = default_scene

    typ = str(raw.get("type") or "SCN").strip().upper()
    if policy and typ not in policy.allowed_types:
        typ = policy.allowed_types[0]

    mot = str(raw.get("motion") or "").strip().upper()
    if policy and mot not in policy.allowed_motions:
        mot = policy.allowed_motions[0]

    blocking = []
    for b in (raw.get("blocking") or []):
        if not isinstance(b, dict):
            continue
        cid = str(b.get("id") or "").strip()
        if not cid:
            continue
        side = str(b.get("side") or "").strip().lower()
        if side not in ("far-left", "left", "center-left", "center", "center-right", "right", "far-right"):
            side = ""
        depth = str(b.get("depth") or "").strip().lower()
        if depth not in ("foreground", "midground", "background"):
            depth = ""
        entry = {
            "id": cid,
            "side": side,
            "posture": str(b.get("posture") or "").strip().lower(),
            "expression": str(b.get("expression") or "").strip(),
            "hands": str(b.get("hands") or "").strip(),
        }
        if depth:
            entry["depth"] = depth
        blocking.append(entry)

    props = [str(p).strip() for p in (raw.get("props") or []) if str(p).strip()]
    zone = str(raw.get("zone") or "center").strip().lower()
    if zone not in ("left", "center", "right"):
        zone = "center"

    def _id_list(val) -> list[str]:
        if not isinstance(val, list):
            return []
        out_ids: list[str] = []
        for item in val:
            s_id = str(item.get("id") if isinstance(item, dict) else item or "").strip()
            if s_id and s_id not in out_ids:
                out_ids.append(s_id)
        return out_ids

    cv_raw = raw.get("crowd_visible")
    crowd_visible = cv_raw if isinstance(cv_raw, bool) else None

    cc_raw = raw.get("crowd_change")
    if isinstance(cc_raw, bool):
        crowd_change = cc_raw if cc_raw else None
    elif cc_raw not in (None, "", "null"):
        crowd_change = re.sub(r"\s+", " ", str(cc_raw)).strip() or None
    else:
        crowd_change = None

    shot = {
        "cues": cues_str,
        "scene": scene,
        "type": typ,
        "motion": mot or "ZI",
        "camera_setup": normalize_camera(raw.get("camera_setup")),
        "location": str(raw.get("location") or "").strip() or None,
        "zone": zone,
        "status": str(raw.get("status") or "actual").strip().lower() or "actual",
        "blocking": blocking,
        "scene_cast": _id_list(raw.get("scene_cast")),
        "offscreen": _id_list(raw.get("offscreen")),
        "entries": _id_list(raw.get("entries")),
        "exits": _id_list(raw.get("exits")),
        "props": props,
        "action": re.sub(r"\s+", " ", str(raw.get("action") or "")).strip(),
        "crowd": re.sub(r"\s+", " ", str(raw.get("crowd") or "")).strip() or None,
        "crowd_change": crowd_change,
        "crowd_visible": crowd_visible,
        "screen_lock": re.sub(r"\s+", " ", str(raw.get("screen_lock") or "")).strip() or None,
        "figure_overlay": str(raw.get("figure_overlay")).strip() if raw.get("figure_overlay") not in (None, "", "null") else None,
        "transition": str(raw.get("transition")).strip().upper() if raw.get("transition") not in (None, "", "null") else None,
        "land": int(raw["land"]) if isinstance(raw.get("land"), (int, float)) and not isinstance(raw.get("land"), bool) else None,
        "sfx": str(raw.get("sfx")).strip() if raw.get("sfx") not in (None, "", "null") else None,
        "wardrobe_override": str(raw.get("wardrobe_override")).strip() if raw.get("wardrobe_override") not in (None, "", "null") else None,
        "ai_motion": str(raw.get("ai_motion")).strip() if raw.get("ai_motion") not in (None, "", "null") else None,
        "reveal": raw.get("reveal") if isinstance(raw.get("reveal"), (list, dict)) else None,
        "overlays": raw.get("overlays") if isinstance(raw.get("overlays"), list) else None,
    }
    return shot


def parse_breakdown(reply: str, *, default_scene: int = 1, policy: ChannelPolicy | None = None) -> list[dict] | None:
    raw_shots = _extract_shots_json(reply)
    if not raw_shots:
        return None
    out: list[dict] = []
    cur_scene = default_scene
    for r in raw_shots:
        s = normalize_shot(r, default_scene=cur_scene, policy=policy)
        if s:
            cur_scene = s["scene"]
            out.append(s)
    return out or None


def merge_chunks(chunks_shots: list[list[dict]]) -> list[dict]:
    """Concatenate chunk shot lists, ensuring monotonic scene numbering."""
    out: list[dict] = []
    scene_offset = 0
    prev_raw_scene = 0
    for ch in chunks_shots:
        if not ch:
            continue
        first_scene = ch[0]["scene"]
        if out and first_scene < prev_raw_scene:
            scene_offset = out[-1]["scene"]
        for s in ch:
            sc = s["scene"] + (scene_offset if first_scene < prev_raw_scene else 0)
            s_copy = dict(s)
            s_copy["scene"] = max(out[-1]["scene"] if out else 1, sc)
            out.append(s_copy)
        prev_raw_scene = ch[-1]["scene"]
    return out
