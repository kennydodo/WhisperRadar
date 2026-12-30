"""Lean Stage 5 shotlist planner (no brief_template.md).

Plans shots directly from timestamped narration sentences using the channel's
existing MotionProfile pacing/motion limits, visual style, and active refs,
enforcing:
  1. Pacing within the channel's hold range (including the first 60s),
  2. No consecutive identical framing in the same location,
  3. Consistent Left/Right screen direction for 2-character scenes,
  4. Existing WhisperRadar transition policy (hard cuts by default; transitions
     only at main-beat boundaries, never on the last shot).

Compiles to the standard ``shotlist.json`` via ``beats.build_shotlist``.
"""
from __future__ import annotations

import json
import re

from . import beats as beatsmod, briefs

FRAMINGS = (
    "TWO_SHOT",
    "WIDE_PEOPLE",
    "WIDE_ENV",
    "OVER_DESK",
    "MEDIUM",
    "CLOSE_UP",
    "GRAPHIC",
)

_FRAMING_ALIASES = {
    "WIDE": "WIDE_ENV",
    "WIDE_SHOT": "WIDE_ENV",
    "ESTABLISHING": "WIDE_ENV",
    "ENV_WIDE": "WIDE_ENV",
    "WIDE_2SHOT": "TWO_SHOT",
    "2SHOT": "TWO_SHOT",
    "2_SHOT": "TWO_SHOT",
    "GROUP": "WIDE_PEOPLE",
    "GROUP_WIDE": "WIDE_PEOPLE",
    "WIDE_GROUP": "WIDE_PEOPLE",
    "CROWD": "WIDE_PEOPLE",
    "OVER_THE_SHOULDER": "OVER_DESK",
    "OTS": "OVER_DESK",
    "CU": "CLOSE_UP",
    "CLOSEUP": "CLOSE_UP",
    "TIGHT": "CLOSE_UP",
    "INF": "GRAPHIC",
    "INFOGRAPHIC": "GRAPHIC",
    "CHART": "GRAPHIC",
    "WHITEBOARD": "GRAPHIC",
    "DIAGRAM": "GRAPHIC",
    "MED": "MEDIUM",
    "MCU": "MEDIUM",
}

_SIDE_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9_ '.-]{0,30}?)\s+(?:on\s+(?:the\s+)?)?(left|right)\b",
    re.I,
)


def normalize_framing(value: str | None) -> str:
    """Normalize a framing label to one of FRAMINGS, or '' if empty."""
    raw = re.sub(r"[\s\-]+", "_", str(value or "").strip().upper())
    if not raw:
        return ""
    if raw in FRAMINGS:
        return raw
    return _FRAMING_ALIASES.get(raw, raw)


def normalize_location(value: str | None) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def parse_positions(text: str | None) -> dict[str, str]:
    """Extract {character_lower: 'left' | 'right'} from a positions string."""
    out: dict[str, str] = {}
    for m in _SIDE_RE.finditer(str(text or "")):
        name = re.sub(r"\s+", " ", m.group(1)).strip(" ,;:-").lower()
        side = m.group(2).lower()
        if name:
            out[name] = side
    return out


def _cue_sec(cue: dict, key: str, ms_key: str) -> float:
    if key in cue:
        return beatsmod._secs(str(cue[key]))
    return float(cue.get(ms_key, 0)) / 1000.0


def timestamped_narration(cues: list[dict]) -> str:
    """Format SRT cues as timestamped lines so the LLM never counts cue numbers."""
    lines = []
    for c in cues:
        start_s = _cue_sec(c, "start", "start_ms")
        end_s = _cue_sec(c, "end", "end_ms")
        text = re.sub(r"\s+", " ", str(c.get("text", "")).strip())
        if text:
            lines.append(f"[{start_s:.1f}s-{end_s:.1f}s] {text}")
    return "\n".join(lines)


def clean_beat(raw, prev: dict | None = None, allowed=None,
               allow_ai_motion: bool = True) -> dict | None:
    """Clean a beat dict, preserving lean_shots framing/location/positions metadata."""
    base = beatsmod._clean_beat(raw, prev, allowed)
    if not base:
        return None
    if (base["starts_with"].strip(" .") == "" or base["prompt"].strip(" .") == ""
            or (base["starts_with"].startswith("<") and base["starts_with"].endswith(">"))
            or (base["prompt"].startswith("<") and base["prompt"].endswith(">"))):
        return None
    if not allow_ai_motion:
        base.pop("ai_motion", None)
    loc = re.sub(r"\s+", " ", str(raw.get("location") or "")).strip()
    if loc:
        base["location"] = loc
    frm = normalize_framing(raw.get("framing"))
    if frm:
        base["framing"] = frm
    pos = re.sub(r"\s+", " ", str(raw.get("positions") or "")).strip()
    if pos:
        base["positions"] = pos
    return base


def _extract_beat_objects(text: str) -> tuple[list[dict], bool]:
    """Extract all complete beat dicts (having 'starts_with') from a reply chunk,
    whether wrapped in {"beats": [...]} or a bare [...] array. Returns (items, closed)."""
    decoder = json.JSONDecoder()
    items: list[dict] = []
    pos = 0
    n = len(text)
    in_array = False
    closed = False
    m = re.search(r'"beats"\s*:\s*\[', text)
    if m:
        pos = m.end()
        in_array = True
    else:
        bm = re.search(r"^\s*\[", text, re.M)
        if bm:
            pos = bm.end()
            in_array = True
    while pos < n:
        while pos < n and (text[pos].isspace() or text[pos] == ","):
            pos += 1
        if pos >= n:
            break
        if in_array and text[pos] == "]":
            closed = True
            break
        if text[pos] != "{":
            pos += 1
            continue
        try:
            obj, end = decoder.raw_decode(text, pos)
        except ValueError:
            break
        if isinstance(obj, dict) and "starts_with" in obj:
            items.append(obj)
            pos = end
        elif isinstance(obj, dict) and isinstance(obj.get("beats"), list):
            for b in obj["beats"]:
                if isinstance(b, dict) and "starts_with" in b:
                    items.append(b)
            closed = True
            break
        else:
            pos = end
    return items, closed


def _extract_top_map(text: str, key: str) -> dict:
    """Extract a top-level JSON object field (e.g. 'refs', 'refPrompts') from text."""
    decoder = json.JSONDecoder()
    out: dict = {}
    for m in re.finditer(rf'"{re.escape(key)}"\s*:\s*\{{', text):
        try:
            obj, _ = decoder.raw_decode(text, m.end() - 1)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.update(obj)
    return out


def join_continuation(body: str, chunk: str) -> str:
    """Merge a cut-off beats reply with a continuation chunk (supports both
    {"beats": [...]} and bare [...] replies), preserving refs and refPrompts."""
    old_items, _ = _extract_beat_objects(body)
    new_items, closed = _extract_beat_objects(chunk)
    if not old_items or not new_items:
        return body + "\n" + chunk
    anchor = beatsmod.tokens(str(new_items[0].get("starts_with", "")))
    for i in range(len(old_items) - 1, -1, -1):
        if beatsmod.tokens(str(old_items[i].get("starts_with", ""))) == anchor:
            old_items = old_items[:i]
            break
    merged = old_items + new_items
    style_m = re.search(r'"style"\s*:\s*"((?:\\.|[^"\\])*)"', body)
    style = json.loads(f'"{style_m.group(1)}"') if style_m else ""
    meta: dict = {}
    for k in beatsmod.PLAN_MAPS:
        combined = _extract_top_map(body, k)
        combined.update(_extract_top_map(chunk, k))
        if combined:
            meta[k] = combined
    if closed:
        return json.dumps({"style": style, **meta, "beats": merged}, ensure_ascii=False)
    head = json.dumps({"style": style, **meta}, ensure_ascii=False)[:-1]
    prefix = f'{head}, "beats": ['
    return prefix + ",\n".join(json.dumps(b, ensure_ascii=False) for b in merged)


def _merge_blocks(reply: str) -> str:
    """If a single reply contains a cut-off JSON block followed by a restarted
    ```json block, merge them via join_continuation instead of dropping the first."""
    parts = [p for p in re.split(r"```(?:json)?", reply or "", flags=re.I) if p.strip()]
    beat_parts = [p for p in parts if '"starts_with"' in p]
    if len(beat_parts) >= 2:
        merged = beat_parts[0]
        for nxt in beat_parts[1:]:
            merged = join_continuation(merged, nxt)
        return merged
    return reply


def parse(reply: str, allowed=None, allow_ai_motion: bool = True) -> dict | None:
    """Parse {"style", "beats", ...} from a web-chat reply."""
    obj = beatsmod._object_with(_merge_blocks(reply), "beats")
    if not obj:
        return None
    beats, prev = [], None
    for raw in obj["beats"]:
        b = clean_beat(raw, prev, allowed, allow_ai_motion=allow_ai_motion)
        if b:
            beats.append(b)
            prev = b
    if not beats:
        return None
    return {"style": str(obj.get("style") or "").strip(), "beats": beats,
            **beatsmod.metadata(obj)}


def parse_fix(reply: str, allowed=None, allow_ai_motion: bool = True) -> dict | None:
    """Like beats.parse_fix, but uses clean_beat so location/framing/positions are kept."""
    obj = beatsmod._object_with(reply, "replace")
    if not obj:
        return None
    out = []
    targets = {}
    provided = {}
    through = {}
    for r in obj["replace"]:
        if not isinstance(r, dict):
            continue
        try:
            n = int(r.get("beat"))
            end = int(r.get("through", n))
        except (TypeError, ValueError):
            continue
        with_ = r.get("with")
        if isinstance(with_, dict):
            with_ = [with_]
        new, prev = [], None
        for raw in with_ or []:
            b = clean_beat(raw, prev, allowed, allow_ai_motion=allow_ai_motion)
            if b:
                new.append(b)
                prev = b
        if new:
            out.append((n, new))
            targets[n] = str(r.get("original_starts_with") or "")
            through[n] = end
            provided[n] = [
                set(raw) for raw in with_
                if isinstance(raw, dict) and clean_beat(raw, None, allowed, allow_ai_motion=allow_ai_motion)
            ]
    if not out and not beatsmod.metadata(obj) and not str(obj.get("style") or "").strip():
        return None
    return {"replace": out, "targets": targets, "provided": provided, "through": through,
            "style": str(obj.get("style") or "").strip(), **beatsmod.metadata(obj)}


def allowed_type_codes(types_spec=None) -> list[str]:
    """Shot type codes allowed by the channel's types spec."""
    spec = briefs.normalize_types(types_spec)
    if not spec:
        return list(briefs.TYPE_CODES.keys())
    caps = spec.get("max") or {}
    gmax = spec.get("graphics_max")
    out = []
    for code in briefs.TYPE_CODES:
        if caps.get(code) == 0:
            continue
        if gmax == 0 and code in briefs.GRAPHIC_CODES:
            continue
        out.append(code)
    return out or list(briefs.TYPE_CODES.keys())


def prompt(cues: list[dict], style: str, bible: str, allowed: list[str],
           cap_s: float, min_hold: float = 0.0, presentation: str = "",
           allow_refs: bool = True, supplied_refs: dict | None = None,
           animation_note: str = "", types_spec=None) -> str:
    """Build the lean Stage 5 prompt (no brief_template.md)."""
    codes = ", ".join(allowed)
    allowed_types = allowed_type_codes(types_spec)
    types = ", ".join(allowed_types)
    spec = briefs.normalize_types(types_spec) or {}
    no_graphics = spec.get("graphics_max") == 0 or all(
        c not in allowed_types for c in briefs.GRAPHIC_CODES
    )
    framings_list = [f for f in FRAMINGS if not (no_graphics and f == "GRAPHIC")]
    framings = " | ".join(framings_list)
    types_note = briefs.types_text(types_spec)
    pacing_line = (
        f"Apply across the ENTIRE video (every beat from start to finish): "
        f"hold each beat {min_hold:g}-{cap_s:g}s (hard max {cap_s:g}s)."
        if min_hold else
        f"Apply across the ENTIRE video (every beat from start to finish, not just the opening 60s): "
        f"keep EVERY beat under {cap_s:g}s (split on new ideas, numbers, or dialogue turns)."
    )

    ai_motion_line = (
        ""
        if (animation_note or "").strip() else
        '- Do NOT include "ai_motion" (animated opening is turned off for this channel).\n'
    )

    blocks = [
        "Plan the visual beats for this narrated video from the timestamped lines below.",
        "PACING & VISUAL RULES:\n"
        f"- {pacing_line}\n"
        "- Cover the narration in order from the very first word to the last, with no gaps. "
        "Copy `starts_with` (the first ~6-8 words where the beat begins) EXACTLY as written.\n"
        f"- Never repeat the same `framing` twice in a row in the same `location`. "
        f"Choose `framing` from: {framings}.\n"
        "- Framing guide: `TWO_SHOT` = 2 people waist-up/medium (no wide room unless needed); "
        "`WIDE_PEOPLE` = 3+ people/group; `WIDE_ENV` = wide shot ONLY to establish a location or distance/scale; "
        "`OVER_DESK`/`MEDIUM`/`CLOSE_UP` = solo action, dialogue, or detail.\n"
        "- In 2-character scenes, keep `positions` (Left / Right screen direction) consistent across the scene "
        "(e.g. \"Protagonist left, Boss right\"), AND write `left` and `right` explicitly inside `prompt`.\n"
        f"- `type`: one of {types}. `motion`: one of {codes} (vary motion; match composition).\n"
        "- `transition`: omit for hard cuts (default). Allowed: CROSSFADE, DIP, DIP_WHITE, "
        "SLIDE_LEFT, SLIDE_RIGHT, SLIDE_UP, SLIDE_DOWN — use sparingly at main-beat boundaries only, never on the last beat.\n"
        f"{ai_motion_line}"
        "- `prompt`: content-only image prompt (40-90 words; do NOT repeat the master style). "
        "Show real everyday scenes and literal objects (or clear supporting graphics if allowed)—no surreal or literalized metaphors.",
    ]

    if (types_note or "").strip():
        blocks.append("SHOT TYPE RULES:\n" + types_note.strip())
    if (presentation or "").strip():
        blocks.append("CHANNEL PRESENTATION:\n" + presentation.strip())
    if (animation_note or "").strip():
        blocks.append(animation_note.strip())
    if (style or "").strip():
        blocks.append("CHANNEL VISUAL STYLE (compact into top-level `style` under 1400 chars):\n" + style.strip())

    if allow_refs:
        ref_lines = [
            "For every subject/location with a ref that appears in a beat: attach its name in the beat's `refs` "
            "AND write it in `prompt` as `Name (REF_ID)` (e.g. `Joe (CH_JOE_30-40)`, `parking lot (BG_ALDER_PARKING)`). "
            "Never mention a character in `prompt` without attaching their `CH_` ref; use the matching age/version ref when supplied.",
            "For any recurring character, location, or object appearing in 3+ beats that has no supplied ref: "
            "invent a CH_/BG_/OBJ_ name, set it to null in top-level `refs`, write a subject-only generation "
            "prompt in top-level `refPrompts` (plain neutral background, no story props), and attach that name "
            "in `refs` on every beat where it appears."
        ]
        if supplied_refs:
            ref_lines.insert(0, "Supplied refs (copy exact name/path into top-level `refs` if used): "
                             + ", ".join(f"{k}={v}" for k, v in sorted(supplied_refs.items())))
        if (bible or "").strip():
            ref_lines.append(bible.strip())
        blocks.append("REFERENCES (attach `refs` per beat only for subjects visible in that beat):\n"
                      + "\n".join(ref_lines))
    else:
        blocks.append("References are disabled for this channel: omit `refs` and `refPrompts` everywhere.")

    blocks.append(
        "OUTPUT: reply with ONE JSON object in ONE ```json block, as text in this chat "
        "(no file, no canvas, no artifact, no download), and nothing after it:\n"
        '{"style": "<compact master style>", "beats": [{"starts_with": "<exact first 6-8 words from narration>", "scene": 1, '
        '"location": "<short room/place name>", "framing": "<FRAMING>", "positions": "<optional: CharA left, CharB right (only for 2-person scenes)>", '
        '"type": "<TYPE>", "motion": "<MOTION>", "prompt": "<40-90 word concrete scene prompt>"}]}'
    )
    blocks.append("TIMESTAMPED NARRATION:\n" + timestamped_narration(cues))
    return "\n\n".join(blocks) + "\n"


def framing_faults(beats: list[dict]) -> list[str]:
    """Flag consecutive beats in the same location that share the same framing."""
    faults: list[str] = []
    for i in range(1, len(beats)):
        prev, cur = beats[i - 1], beats[i]
        loc_a = normalize_location(prev.get("location"))
        loc_b = normalize_location(cur.get("location"))
        frm_a = normalize_framing(prev.get("framing"))
        frm_b = normalize_framing(cur.get("framing"))
        if loc_a and loc_a == loc_b and frm_a and frm_a == frm_b:
            faults.append(
                f"beat {i} and beat {i + 1}: same framing ({frm_b}) twice in a row "
                f"in '{cur.get('location')}'. Change beat {i + 1}'s \"framing\" field "
                f"(and composition if needed) to a different framing (e.g. TWO_SHOT, OVER_DESK, MEDIUM, CLOSE_UP, WIDE_ENV)."
            )
    return faults


def screen_direction_faults(beats: list[dict]) -> list[str]:
    """Flag Left/Right character side swaps within a continuous stay in the same
    location (even if `scene` increments mid-conversation). Resets when the
    location changes so a later scene returning to the room can re-seat."""
    faults: list[str] = []
    active_loc = ""
    seen: dict[str, str] = {}
    for idx, b in enumerate(beats, 1):
        loc = normalize_location(b.get("location"))
        if not loc:
            continue
        if loc != active_loc:
            active_loc = loc
            seen = {}
        pos = parse_positions(b.get("positions"))
        for name, side in pos.items():
            if name in seen and seen[name] != side:
                faults.append(
                    f"beat {idx}: screen-direction flip in '{b.get('location')}' — "
                    f"'{name}' switched from {seen[name]} to {side}. Keep Left/Right sides locked."
                )
            elif name not in seen:
                seen[name] = side
    return faults


def type_faults(beats: list[dict], profile=None) -> list[str]:
    """Enforce the channel's shot-type caps (e.g. max={'INF': 0} or graphics_max=0)."""
    spec = briefs.normalize_types(getattr(profile, "types", None))
    if not spec or not beats:
        return []
    faults: list[str] = []
    tol = getattr(profile, "share_tolerance", briefs.SHARE_TOLERANCE)
    total = len(beats)
    for code, pct in (spec.get("max") or {}).items():
        bad = [str(i) for i, b in enumerate(beats, 1) if b.get("type") == code]
        if pct == 0 and bad:
            faults.append(
                f"beat(s) {', '.join(bad[:20])}: type '{code}' is not allowed on this channel "
                f"(0% max). Use an allowed type instead."
            )
        elif pct > 0 and len(bad) / total > (pct / 100.0) + tol:
            faults.append(
                f"type '{code}' is {len(bad)}/{total} ({len(bad) / total:.0%}), over the {pct}% channel limit."
            )
    if "graphics_max" in spec:
        gmax = spec["graphics_max"]
        g_bad = [str(i) for i, b in enumerate(beats, 1) if b.get("type") in briefs.GRAPHIC_CODES]
        if gmax == 0 and g_bad:
            faults.append(
                f"beat(s) {', '.join(g_bad[:20])}: graphic/diagram types ({'/'.join(briefs.GRAPHIC_CODES)}) "
                f"are not allowed on this channel. Show concrete scenes or close-ups instead."
            )
        elif gmax > 0 and len(g_bad) / total > (gmax / 100.0) + tol:
            faults.append(
                f"graphic/diagram types are {len(g_bad)}/{total} ({len(g_bad) / total:.0%}), over the {gmax}% channel limit."
            )
    return faults


def _char_stem(ref_id: str) -> str:
    """Extract base character name from CH_JOE_30-40 -> 'joe'."""
    s = re.sub(r"^CH_", "", ref_id.strip(), flags=re.I)
    s = re.sub(r"_(?:\d+[-_]\d+|\d+S?|YOUNG|TEEN|OLD|KID|ELDERLY)$", "", s, flags=re.I)
    return s.replace("_", " ").strip().lower()


def ref_and_position_faults(beats: list[dict], plan_meta: dict | None = None) -> list[str]:
    """Catch missing top-level refs/refPrompts, unattached characters, unnamed refs, and missing L/R in prompts."""
    faults: list[str] = []
    meta = plan_meta or {}
    reg = meta.get("refs") or {}
    ref_prompts = meta.get("refPrompts") or {}

    missing_reg: set[str] = set()
    missing_prompts: set[str] = set()
    for b in beats:
        for r in (b.get("refs") or []):
            if r not in reg:
                missing_reg.add(r)
            elif reg[r] is None and not str(ref_prompts.get(r) or "").strip():
                missing_prompts.add(r)
    if missing_reg:
        faults.append(
            "Top-level `refs` / `refPrompts` is missing these refs used on beats: "
            + ", ".join(sorted(missing_reg))
            + ". Add each to top-level `refs` (as null) and write its subject-only prompt in `refPrompts`."
        )
    if missing_prompts:
        faults.append(
            "Top-level `refPrompts` is missing prompts for null refs: "
            + ", ".join(sorted(missing_prompts)) + "."
        )

    char_stems = {}
    for r in reg:
        if r.upper().startswith("CH_"):
            stem = _char_stem(r)
            if len(stem) >= 3 and " " not in stem:
                char_stems.setdefault(stem, []).append(r)

    for idx, b in enumerate(beats, 1):
        pr = str(b.get("prompt") or "")
        irefs = list(b.get("refs") or [])
        unnamed = [r for r in irefs if r not in pr]
        if unnamed:
            faults.append(
                f"beat {idx}: attached ref(s) {', '.join(unnamed)} must be named in `prompt` as `Name (REF_ID)`."
            )
        for stem, c_refs in char_stems.items():
            esc = re.escape(stem)
            pr_clean = re.sub(
                rf"\b(?:without|no|not|absent|missing|never|after|before|excluding|except|from)\s+(?:[a-z]+\s+){{0,3}}{esc}\b",
                "", pr, flags=re.I,
            )
            pr_clean = re.sub(
                rf"\b{esc}(?:'s|’s)?\s+(?:is|are|was|were)\s+(?:not\s+present|absent|missing|away|gone)\b",
                "", pr_clean, flags=re.I,
            )
            pr_clean = re.sub(
                rf"\b{esc}(?:'s|’s)\s+(?:reply|message|text|email|call|voice|note)\b",
                "", pr_clean, flags=re.I,
            )
            if re.search(rf"\b{esc}\b", pr_clean, re.I):
                if not any(r in irefs for r in c_refs):
                    faults.append(
                        f"beat {idx}: prompt mentions '{stem}' without attaching their ref ({'/'.join(c_refs)})."
                    )
        pos = parse_positions(b.get("positions"))
        sides = set(pos.values())
        if "left" in sides and "right" in sides:
            low = pr.lower()
            if "left" not in low or "right" not in low:
                faults.append(
                    f"beat {idx}: `positions` is '{b.get('positions')}', so `prompt` must state both `left` and `right`."
                )
            else:
                for name, side in pos.items():
                    opp = "right" if side == "left" else "left"
                    opp_pat = (
                        rf"\b{re.escape(name)}\b(?:\s*\([^)]*\))?\s+"
                        rf"(?:(?:is|stands|sits)\s+)?(?:(?:on|at)\s+(?:the\s+)?)?{opp}\b"
                    )
                    if re.search(opp_pat, low):
                        faults.append(
                            f"beat {idx}: `positions` puts '{name}' on the {side}, but `prompt` puts '{name}' on the {opp}."
                        )
        for r in irefs:
            rp = str(ref_prompts.get(r) or "").lower()
            if not rp:
                continue
            pr_low = pr.lower()
            if ("interior" in rp and "exterior" not in rp
                    and "exterior" in pr_low and "interior" not in pr_low):
                faults.append(
                    f"beat {idx}: ref '{r}' is an interior reference, but `prompt` describes an exterior shot."
                )
            elif ("exterior" in rp and "interior" not in rp
                  and "interior" in pr_low and "exterior" not in pr_low):
                faults.append(
                    f"beat {idx}: ref '{r}' is an exterior reference, but `prompt` describes an interior shot."
                )
    return faults


def check(beats: list[dict], cues: list[dict], allowed, cap_s: float, tol: float,
          allow_reveal: bool = False, profile=None, plan_meta: dict | None = None) -> tuple[list[int], list[tuple[int, int]], list[str]]:
    """Run cue-coverage, pacing, shot-type, ref/position, consecutive-framing, and L/R checks."""
    starts, ranges, faults = beatsmod.check(
        beats, cues, allowed, cap_s, tol, allow_reveal=allow_reveal, profile=profile
    )
    faults = (
        list(faults)
        + type_faults(beats, profile=profile)
        + ref_and_position_faults(beats, plan_meta=plan_meta)
        + framing_faults(beats)
        + screen_direction_faults(beats)
    )
    return starts, ranges, faults
