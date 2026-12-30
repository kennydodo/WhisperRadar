"""Storyboard: decide WHAT each shot shows before any image prompt is written.

Pass 1 (this module + webstages.run_storyboard): from the subtitles the writer
returns one row per beat - where it starts in the narration, who is in it,
where, whether the event is actual / hypothetical / planned, and ONE action -
and no prompt. The app finds the cue range of every row, runs the checks below
(no LLM) and saves storyboard.json. You read and edit the rows, then approve.

Pass 2 (webstages.run_storyboard_prompts): only an APPROVED storyboard is turned
into prompts, refs and shotlist.json. A production without an approved
storyboard keeps the existing shotlist/beats flow untouched.

storyboard.json:
  {"style": str, "approved": bool, "rows": [row...], "faults": [...],
   "warnings": [...], "compiled": {asset: row-hash}}
row = {starts_with, scene, type, motion, who: [names], where, objects: [names], status, action,
       framing (optional: how the shot is framed), continuity (optional: what carries over
       from the row before), cues: "a-b" (derived), asset: filled when the shotlist is built}
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import beats as beatsmod

FILE = "storyboard.json"
STATUSES = ("actual", "hypothetical", "planned", "remembered", "imagined")
_STATUS_ALIASES = {"flashback": "remembered", "memory": "remembered",
                   "past": "remembered", "future": "planned",
                   "real": "actual", "metaphor": "imagined"}
EDITABLE = ("starts_with", "scene", "type", "motion", "who", "where", "objects", "status", "action",
            "framing", "continuity", "positions", "counts", "states", "layout", "versions",
            "screens", "doubt")
# short free text; absent when empty; approved. `positions` ("Vernon left, Joe right") and
# `counts` ("2 bins") are what must stay the same from row to row: the app compares them
# between neighbouring rows and with the written prompt (context_faults).
# `layout` is the room's furniture, stated once per place and repeated in every row of that
# place: how many tables / desks / counters there are, where they stand against the walls,
# where the chairs are, which side is staff and which is customers ("one table against the
# back wall, two chairs on the near side; straight counter, staff behind it"). A table that
# is part of the room's reference IS that table; a close shot shows more of it, never a
# second one.
# `versions` ("Joe: CH_JOE_TEEN; Hazel: CH_HAZEL_OLD") names, per person, WHICH reference
# (age or period version) this row shows; see person_refs. Only needed where the maps' version
# metadata cannot settle it. It is part of the approved row, so changing it unapproves the row.
# `states` is the temporary state or placement of listed objects in THIS row ("Joe's phone:
# face down; legal pad: open"): one value per object. It is not part of what the object IS
# (its owner and design are in its name and reference), so no state needs a reference image.
TEXT_OPTIONAL = ("framing", "continuity", "positions", "counts", "states", "layout", "versions")
# names of people who are only SHOWN INSIDE a screen or a photo (a picture on a phone), not in
# the room. They need their own reference like anyone in the image, so they are cast and
# attached like `who`, and the prompt must name them.
LIST_OPTIONAL = ("screens",)
# `doubt`: the planner's note that the MEANING of the narration is uncertain. It asks for a
# human look (a warning on the page) and is not part of the approved row, so it is not hashed.
NOTE_ONLY = ("doubt",)

# What a word or phrase means depends on the sentences around it. Used by the planner and
# the reviewer, so both read the narration the same way.
MEANING_RULES = (
    "READ THE MEANING BEFORE CHOOSING THE SCENE:\n"
    "- Words, idioms and figurative language mean what the surrounding narration says, not "
    "their most picturable sense. \"A pilot program\" is a trial initiative (people at work "
    "starting a trial), not an airline pilot; \"senior leadership\" is organisational rank, "
    "not elderly people; \"kept the department running\" is keeping operations going (people "
    "doing the work), not machinery or gears; \"hit a career ceiling\" is stalled "
    "advancement, not a physical ceiling.\n"
    "- The literal meaning stays right when the narration is literal: a pilot landing a "
    "plane is an airline pilot; an elderly senior citizen is elderly.\n"
    "- After the meaning is settled, choose a concrete scene the narration supports: people "
    "doing something visible in a believable place. Do not fall back on a dashboard, chart, "
    "symbol, metaphor object or invented event to stand for the meaning.\n"
    "- If the meaning is still uncertain after reading the sentences around it, do not guess: "
    "pick the most neutral supported scene and say what is unclear in the row's optional "
    "\"doubt\" field.")

# figurative phrase in the narration, the literal picture it must not be drawn as, and what
# in the narration would make the literal reading correct after all
_LITERAL_TRAPS = (
    (r"\bpilot (program|programme|project|study|test|phase|run|scheme|initiative)s?\b",
     r"\b(airline|cockpit|aircraft|airplane|plane|jet|flight deck|pilot'?s? (uniform|hat|cap))\b",
     r"\b(airline|aircraft|airplane|plane|flight|cockpit|airport|landed|landing)\b",
     "a pilot program is a trial initiative, not an airline pilot"),
    (r"\bsenior (leadership|management|executive|staff|team|manager|director)s?\b",
     r"\b(elderly|old man|old woman|grandfather|grandmother|white[- ]haired|grey[- ]haired|"
     r"gray[- ]haired|retiree|cane|walker)\b",
     r"\b(elderly|retire[de]?|pension|old age|grandparent|nursing home)\b",
     "senior leadership is organisational rank, not elderly people"),
    (r"\bkept (the|a|our|his|her|their) [a-z ]{0,25}(department|team|office|company|business|"
     r"operation|shop|store|place|show|lights on)s? running\b",
     r"\b(gear|gears|cog|cogs|machinery|machine|engine|motor|conveyor|assembly line)\b",
     r"\b(machine|machinery|engine|motor|factory|assembly line|conveyor)\b",
     "keeping a department running is maintaining operations, not machinery or gears"),
    (r"\b(career|glass|promotion|salary|pay) ceiling\b",
     r"\b(looks? up at the ceiling|stares? at the ceiling|ceiling (tile|light|fan)|"
     r"bump(s|ed)? (his|her|their) head|low ceiling|hits? the ceiling)\b",
     r"\b(roof|attic|plaster|paint(ed|ing)? the ceiling|ceiling (tile|fan|light))\b",
     "a career ceiling is limited advancement, not a physical ceiling"),
)


def meaning_warnings(narration: str, action: str) -> list[str]:
    """Advisory: the action draws the picturable sense of a figurative phrase in the row's
    own narration, and nothing in the narration makes the literal sense right."""
    out = []
    text, act = (narration or "").lower(), (action or "").lower()
    for phrase, trap, literal, why in _LITERAL_TRAPS:
        if re.search(phrase, text) and re.search(trap, act) and not re.search(literal, text):
            out.append(why)
    return out
OPTIONAL_MAX = 160
OPTIONAL_LIMITS = {"layout": 240}


def clean_optional(v) -> str:
    """A framing / continuity note: one line, spaces collapsed. NEVER shortened: a cut could
    drop an instruction or a negation, so a note over OPTIONAL_MAX is a fault for the person
    to shorten (see check_rows)."""
    return re.sub(r"\s+", " ", str(v or "")).strip()
PLACES = ("clinic", "hospital", "garage", "dealership", "store", "grocery",
          "bank", "office", "kitchen", "apartment", "gym", "school",
          "restaurant", "pharmacy", "warehouse", "airport", "church",
          "park", "gas station", "laundromat", "dentist", "vet")
SIT_RE = re.compile(r"\b(sits?|sitting|seated|sat)\b", re.I)
STAND_RE = re.compile(r"\b(stands?|standing)\b", re.I)
MAX_SAME_POSTURE_RUN = 4


# ---- rows -------------------------------------------------------------------------

def _names(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[,;/]", value)
    out = []
    for v in value or []:
        v = re.sub(r"\s+", " ", str(v)).strip()
        if v and v.lower() not in ("none", "nobody", "n/a") and v not in out:
            out.append(v)
    return out


def people(row: dict) -> list[str]:
    """Everyone the image shows: who is in the room, then the people only shown inside a
    screen or a photo (`screens`). Both are cast, named in the prompt and given a reference."""
    out = []
    for w in list(row.get("who") or []) + list(row.get("screens") or []):
        if w not in out:
            out.append(w)
    return out


def clean_status(value) -> str:
    s = str(value or "").strip().lower()
    s = _STATUS_ALIASES.get(s, s)
    return s if s in STATUSES else ""


def clean_row(raw, prev: dict | None = None, allowed=None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    sw = re.sub(r"\s+", " ", str(raw.get("starts_with") or "")).strip()
    action = re.sub(r"\s+", " ", str(raw.get("action") or "")).strip()
    if not sw:
        return None
    try:
        scene = int(raw.get("scene"))
    except (TypeError, ValueError):
        scene = int(prev["scene"]) if prev else 1
    typ = str(raw.get("type") or "SCN").strip().upper()
    if typ not in beatsmod.TYPE_CODES:
        typ = "SCN"
    row = {"starts_with": sw, "scene": max(1, scene), "type": typ,
           "motion": str(raw.get("motion") or "").strip().upper(),
           "who": _names(raw.get("who")),
           "where": re.sub(r"\s+", " ", str(raw.get("where") or "")).strip(),
           "objects": _names(raw.get("objects")),
           "status": clean_status(raw.get("status")), "action": action}
    for k in TEXT_OPTIONAL + NOTE_ONLY:
        v = clean_optional(raw.get(k))
        if v:
            row[k] = v
    for k in LIST_OPTIONAL:
        v = _names(raw.get(k))
        if v:
            row[k] = v
    for k in beatsmod.SHOT_FIELDS:
        if raw.get(k) not in (None, "", [], {}):
            row[k] = raw[k]
    return row


def parse(reply: str, allowed=None) -> dict | None:
    """{"style", "rows"} from a reply; None for a missing or cut-off object."""
    obj = beatsmod._object_with(reply, "rows")
    if not obj:
        return None
    rows, prev = [], None
    for raw in obj["rows"]:
        r = clean_row(raw, prev, allowed)
        if r:
            rows.append(r)
            prev = r
    if not rows:
        return None
    return {"style": str(obj.get("style") or "").strip(), "rows": rows}


def parse_many(text: str, allowed=None) -> dict | None:
    """Rows from a PASTED reply: one JSON object, or several (the LLM's first answer
    plus its answers to "continue"), in the order pasted. Cut-off objects are skipped.
    None when no row can be read."""
    text = re.sub(r"```[a-z]*", "", text or "")
    raw_rows, style, i = [], "", 0
    while i < len(text):
        if text[i] != "{":
            i += 1
            continue
        end = beatsmod._balanced_end(text, i)
        obj = None
        if end is not None:
            try:
                obj = json.loads(text[i:end])
            except ValueError:
                obj = None
        if isinstance(obj, dict) and isinstance(obj.get("rows"), list):
            raw_rows += obj["rows"]
            style = style or str(obj.get("style") or "").strip()
            i = end
        else:
            i += 1
    rows, prev = [], None
    for raw in raw_rows:
        r = clean_row(raw, prev, allowed)
        if r:
            rows.append(r)
            prev = r
    return {"style": style, "rows": rows} if rows else None


def row_hash(row: dict) -> str:
    parts = [row.get("who"), row.get("where"), row.get("status"), row.get("action")]
    if row.get("objects"):          # added later: rows without objects keep their old hash
        parts.append(row["objects"])
    for k in TEXT_OPTIONAL + LIST_OPTIONAL:   # approval covers them; rows without them keep their hash
        if row.get(k):
            parts.append([k, row[k]])
    key = json.dumps(parts, ensure_ascii=False)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


# What a row's approval covers, field by field. `compiled_fields` keeps a short hash of each at
# the time the prompt was written, so a later edit can be named, and so refreshing a row's
# fingerprint can tell a changed RECORD (its prompt may now be wrong) from a changed note.
RECORD_FIELDS = ("who", "where", "status", "action", "objects") + TEXT_OPTIONAL + LIST_OPTIONAL
NOTE_ONLY_FIELDS = ("framing", "continuity")      # composition notes: the prompt keeps its facts


def field_hashes(row: dict) -> dict:
    """{field: short hash} of every approved field the row has a value for."""
    out = {}
    for k in RECORD_FIELDS:
        v = row.get(k)
        if v:
            out[k] = hashlib.sha1(json.dumps(v, ensure_ascii=False).encode("utf-8")).hexdigest()[:8]
    return out


def changed_fields(row: dict, before: dict) -> list[str]:
    """The approved fields whose value is not the one the prompt was written for."""
    now = field_hashes(row)
    return [k for k in RECORD_FIELDS if now.get(k) != (before or {}).get(k)]


def note_for(row: dict) -> str:
    """The judge-only note a shot carries: who, where, status."""
    bits = [", ".join(row.get("who") or []) or "nobody",
            row.get("where") or "", row.get("status") or ""]
    return ", ".join(b for b in bits if b)


# ---- checks (no LLM) ------------------------------------------------------------------

def row_ids(rows) -> list[str]:
    """The shot id of each row as the asset names use it (S02_05): scene number and
    the position inside that scene. This is how the person refers to a shot."""
    count: dict = {}
    out = []
    for r in rows:
        try:
            sc = int(r.get("scene"))
        except (TypeError, ValueError):
            sc = 0
        count[sc] = count.get(sc, 0) + 1
        out.append(f"S{sc:02d}_{count[sc]:02d}")
    return out


def relabel(text, ids) -> str:
    """Replace 'row 33' / 'beat 33' in a message by the shot id (S04_07)."""
    def one(m):
        n = int(m.group(2))
        return ids[n - 1] if 1 <= n <= len(ids) else m.group(0)
    return re.sub(r"\b(row|beat) (\d+)\b", one, str(text))


def check_rows(rows, cues, allowed, cap_s, tol, profile=None, allow_reveal=False,
               known_names=None):
    """(starts, ranges, faults, warnings). Faults block approval; warnings are
    advice for the reader."""
    starts, ranges, faults = beatsmod.check(rows, cues, allowed, cap_s, tol,
                                            allow_reveal=allow_reveal, profile=profile)
    warnings: list[str] = []
    # fragmentation: more rows than the channel allows covering a single subtitle line
    share = getattr(profile, "single_cue_share", None) if profile is not None else None
    if share is not None and not getattr(profile, "per_cue", False) and len(rows) > 1:
        one = [n for n, (a, z) in enumerate(ranges, 1) if a and a == z]
        cap = beatsmod.briefs.pacing_share_cap(profile, "single_cue")
        if len(one) / len(rows) > cap + 1e-9:
            faults.append(
                f"{len(one)} of {len(rows)} rows cover a single subtitle line (the channel allows "
                f"{cap * 100:g}%): changing the image more often than the idea changes is "
                f"fragmentation. Join neighbouring rows of one idea: rows "
                + ", ".join(str(n) for n in one[:30]) + ".")
    by = {int(c["index"]): c.get("text", "") for c in cues}
    known = {n.lower() for n in (known_names or [])}
    prev_action = ""
    run_kind, run_len = "", 0
    prev_key, prev_words = None, set()
    for n, (r, (a, z)) in enumerate(zip(rows, ranges), 1):
        if not r.get("action"):
            faults.append(f"row {n}: write one action (what the viewer sees).")
        if not r.get("status"):
            faults.append(f"row {n}: status must be one of {', '.join(STATUSES)}.")
        for k in TEXT_OPTIONAL:
            cap = OPTIONAL_LIMITS.get(k, OPTIONAL_MAX)
            if len(r.get(k) or "") > cap:
                faults.append(f"row {n}: {k} is {len(r[k])} characters; shorten it to "
                              f"{cap} or fewer (it is kept as written, not cut).")
        if not r.get("where"):
            warnings.append(f"row {n}: no place given.")
        if known:
            bad = [w for w in people(r) if w.lower() not in known]
            if bad:
                faults.append(f"row {n}: unknown character {', '.join(bad)} "
                              f"(known: {', '.join(sorted(known_names))}).")
        text = " ".join(by.get(c, "") for c in range(a, z + 1)) if a else ""
        if a and z > a and cap_s:
            held = beatsmod.hold(cues, a, z)
            if held > cap_s + 1e-9:        # over the cap but inside the tolerance: advice
                warnings.append(f"row {n}: holds {held:.1f}s, over the {cap_s:g}s cap - split "
                                "it where a new fact, person, place or action begins if it "
                                "can be.")
        for why in meaning_warnings(text, r.get("action") or ""):
            warnings.append(f"row {n}: the action may take the narration literally - {why}. "
                            "Check the surrounding narration.")
        if r.get("doubt"):
            warnings.append(f"row {n}: the planner is unsure of the meaning - {r['doubt']} "
                            "(clear the note once resolved).")
        named = [p for p in PLACES if re.search(r"\b" + re.escape(p) + r"s?\b", text.lower())]
        where = (r.get("where") or "").lower() + " " + (r.get("action") or "").lower()
        missing = [p for p in named if p not in where]
        if missing:
            warnings.append(f"row {n}: the narration names {', '.join(missing)} "
                            f"but the row does not show it.")
        act = (r.get("action") or "").strip().lower()
        if act and prev_action and act != prev_action:
            wa, wb = set(re.findall(r"[a-z']+", act)), set(re.findall(r"[a-z']+", prev_action))
            if len(wa) >= 6 and len(wb) >= 6 and len(wa & wb) / len(wa | wb) >= 0.8:
                warnings.append(f"row {n}: nearly the same wording as row {n - 1} - check "
                                f"it adds something new for the viewer (advisory).")
        if act and act == prev_action:
            warnings.append(f"row {n}: same action as the previous row.")
        prev_action = act or prev_action
        kind = "sit" if SIT_RE.search(act) else "stand" if STAND_RE.search(act) else ""
        # A posture alone is not a problem (a conversation can stay seated): a row only extends
        # a "stale" run when the same people in the same place do almost the same thing.
        words = set(re.findall(r"[a-z']+", act))
        key = (tuple(sorted(w.lower() for w in r.get("who") or [])),
               (r.get("where") or "").strip().lower())
        same_beat = bool(words and prev_words and key == prev_key
                         and len(words & prev_words) / len(words | prev_words) >= 0.5)
        if kind and kind == run_kind and same_beat:
            run_len += 1
        else:
            run_kind, run_len = kind, 1 if kind else 0
        prev_key, prev_words = key, words
        if kind and run_len == MAX_SAME_POSTURE_RUN + 1:
            ing = "sitting" if kind == "sit" else "standing"
            warnings.append(f"row {n}: {run_len} {ing} rows in a row with the same people, "
                            f"place and almost the same action - check each one adds "
                            f"something new (a reaction, a result, a different person in "
                            f"focus).")
    faults.extend(layout_faults(rows, [f"row {i}" for i in range(1, len(rows) + 1)]))
    faults.extend(state_row_faults(rows, [f"row {i}" for i in range(1, len(rows) + 1)]))
    return starts, ranges, faults, warnings


# ---- the pass-1 prompt ----------------------------------------------------------------

FRAMING_RULE = (
    "Framing follows the information. "
    "Use wide shots only when the environment or spatial relationship is necessary to understand the scene. "
    "Otherwise, frame characters and actions closely. "
    "A location reference establishes continuity; it does not require the entire room to remain visible.")


def prompt(script: str, elements_md: str, style: str, bible: str, allowed: list[str],
           cap_s: float, max_words: int, channel_context: str = "",
           min_words: int = 0, animation_note: str = "",
           min_hold_s: float = 0, timing: str = "") -> str:
    codes = ", ".join(allowed)
    types = "; ".join(f"{k} = {v}" for k, v in beatsmod.briefs.TYPE_CODES.items())
    el = ((elements_md or "").strip()
          or "(none - name recurring characters and places the same way each time yourself)")
    blocks = [
        "You are the STORYBOARD artist of a narrated video. Read the NARRATION below and "
        "split it into ROWS. One row = ONE image that stays on screen while its part of "
        "the narration is spoken. You decide what the viewer SEES in each row. You do NOT "
        "write image prompts: another step does that after a person approves your rows.",
        "HOW ROWS WORK:\n"
        "- Rows follow the script in order and together cover ALL of it, first word to last. "
        "No gaps.\n"
        f"- `starts_with`: the first {beatsmod.QUOTE_WORDS} words of the script where this row "
        "begins, copied EXACTLY as written. A row lasts until the next row's `starts_with`. "
        "You never write subtitle cue numbers.\n"
        f"- A row is spoken in at most {cap_s:g} seconds (about {max_words} words). Split "
        "where the idea, the subject or the example changes."
        + (f" A row should last at least {min_hold_s:g} seconds"
           + (f" (about {min_words} words)" if min_words else "")
           + ": join very short ideas to a neighbour." if min_hold_s else
           (f" A row should carry at least about {min_words} words." if min_words else "")),
        "EACH ROW HAS:\n"
        '- "starts_with": see above.\n'
        '- "scene": a whole number; rows of one part of the story share it; it only goes up.\n'
        f'- "type": one of {types}. Use CU for a row whose action turns on a detail (a hand '
        'doing the thing, a paper, a phone screen, a key object, a face at an emotional beat): '
        'only where that detail or expression is what the beat is about; never a filler close-up '
        'to fill a quota, rarely two in a row, and never against the channel rules (which may cap '
        'or ban them). Every other row keeps the type that fits its purpose '
        '(SCN for a scene, INF, CMP, PROC, HYB or OVR for a diagram or comparison).\n'
        f'- "motion": one of {codes}. Vary it. {beatsmod.motion_hint(allowed)}\n'
        '- "who": the characters visible in this image, by the exact names of the bible or '
        'elements below ([] when nobody; the presenter is a character like any other). When '
        'the same person appears at clearly different ages or versions (a child, a younger '
        'or older self), use the separate name the elements give each version, never one '
        'name for all of them.\n'
        '- "screens" (optional list of names): people who are only SHOWN INSIDE a screen or a '
        'photo (a picture of a person on a phone), not in the room. They are not in `who`; '
        'name them here so they get their own reference. Omit it when no one is.\n'
        '- "where": the place, in a few words (kitchen, clinic waiting area, parking lot).\n'
        '- "framing" (optional, at most one short phrase): how the shot is composed when the '
        'beat needs it (over the shoulder from Mia, wide with the table in front, close on the '
        'hands). Omit it when the type and action already say it. Never a camera move, and '
        'never anything the channel rules forbid. ' + FRAMING_RULE + ' Choose a wide shot (type '
        'SCN, framing "wide ...") ONLY when the environment, the distance or the spatial '
        'relationship between people and things is information the viewer needs for this '
        'beat; otherwise plan a medium close-up or close-up on the face, the action and the '
        'prop that matter (framing "medium close on ...").\n'
        '- "doubt" (optional, one short sentence): only when the meaning of the narration '
        'stays uncertain after reading the sentences around it; leave it out otherwise.\n'
        '- "continuity" (optional, one short phrase): what must stay the same as the row before '
        'when the same people stay in the same place (who sits on which side, where the cup '
        'is, coat on or off). Omit it when nothing carries over. When something DOES change '
        'from the row before, say what changed ("Vernon moves to the right").\n'
        '- "positions" (optional, one short phrase): which side of the frame each person '
        'and each listed prop is on when two or more things share the image ("Vernon left, '
        'Joe right, bin right"). Keep it the '
        'same in every row of the same place unless the people move; the app compares it '
        'between rows and with the written prompt.\n'
        '- "counts" (optional, one short phrase): how many of a thing are visible when the '
        'number matters ("2 bins"). Keep it the same in every row of the same place unless the '
        'narration changes it.\n'
        '- "states" (optional, one short phrase per object, separated by ";"): the temporary '
        'state or placement of a listed object in THIS row when it matters ("Joe\'s phone: '
        'face down; legal pad: open"). A phone, laptop or tablet has one orientation: screen '
        'toward the viewer (face up) or turned away (face down). The state is not part of the '
        'object (its owner and design are in its name and reference), so it never needs a '
        'reference of its own. Only objects listed in "objects".\n'
        '- "layout" (optional, at most 240 characters): the furniture of the place, for any '
        'place that has a table, desk or counter the action uses: how many (one table), where '
        'it stands against the walls, where the chairs are, which side is staff and which is '
        'customers, whether a counter is straight. Write it ONCE per place and repeat it '
        'exactly in every row of that place. A table or desk that is part of the place\'s '
        'reference image is THE working table: do not plan a second surface or an extra '
        'table in front of it; when the action needs detail, plan a closer view of the same '
        'table (type CU, framing). Camera angle is not a reason to turn or move furniture.\n'
        '- "objects": the recurring objects clearly visible in this image (a car, a table, a '
        'mug, a document), by their exact names from the elements below, or one short name '
        'you use the SAME way every time; [] when none. An object that appears in 3 or more '
        'rows gets a reference image so it looks identical each time, so list it in every row '
        'where it is visible. Do not list one-off props or things only mentioned. When '
        'two people have the same kind of object, name each with its owner ("Marisol\'s phone", '
        '"Joe\'s phone") and use that exact name every time.\n'
        f'- "status": one of {", ".join(STATUSES)}. `actual` = it happens in the story; '
        "`hypothetical` = the narration says what WOULD happen or what someone could do; "
        "`planned` = decided but not yet done; `remembered` = an earlier event that DID happen, "
        "told as backstory; `imagined` = a character pictures it. `actual` and `remembered` "
        "are shown as events that happened (a remembered one at its earlier time); "
        "`hypothetical`, `planned` and `imagined` show the described event itself, including "
        "a finished result when the narration describes one, but it did not happen in the "
        "story.\n"
        '- "action": ONE sentence in the present tense: what the character visibly DOES in '
        "this moment.",
        MEANING_RULES,
        "RULES FOR THE ACTION:\n"
        "- A believable everyday action that matches the narration: someone doing the thing "
        "the narration is about, in the place it names. If the narration names a place "
        "(clinic, hospital, garage, store, bank, office...), the row shows that place.\n"
        "- No invented metaphors, symbols or stand-in props (a seesaw for a budget, a bridge "
        "for a plan). Charts, screens and papers may support an action; they are not the action.\n"
        "- Neighbouring rows must each give the viewer something new: a new fact, a new "
        "reaction, a change of place, a different person in focus or the result of the last "
        "action. Do not invent walking, carrying or phone-checking only to vary the verb: "
        "people in one continuous conversation may stay seated at the same table while the "
        "speaker, the listener and the reaction change. Do not default to sitting at a desk or "
        "standing and holding a phone or papers when the narration shows something else.\n"
        "- Only what a viewer can SEE: show hesitation, worry or a decision through posture, "
        "gaze, expression or gesture. Never write what a character is thinking or "
        "considering.\n"
        "- Do not invent story events, meetings or participants that the narration does not "
        "state. Ordinary setting details needed to show the narrated action are fine.\n"
        "- One depictable moment per row. Never write commentary about the image or about what "
        "it should \"convey\".\n"
        "- Follow the CHANNEL RULES for who appears (a presenter, a narrator on screen, "
        "recurring characters) and for text on screen.",
        "ELEMENTS (recurring characters, places and objects, each with ONE fixed look):\n" + el,
    ]
    if animation_note:
        blocks.append(animation_note)
    if channel_context:
        blocks.insert(1, "CHANNEL RULES (this channel's rules for what the images show: they "
                      "apply to the rows you write; ignore any mention of a shotlist, shots, image files, "
                      "cue numbers or sections and blocks that are not included here - you write a STORYBOARD, in rows):\n" + channel_context)
    style = (style or "").strip()
    if style:
        blocks.append("CHANNEL VISUAL STYLE (the images will be drawn in this style):\n" + style)
    if (bible or "").strip():
        blocks.append("CHARACTER / REFERENCE BIBLE:\n" + bible.strip())
    else:
        blocks.append("There is no character bible for this channel. Do not ask for one.")
    blocks.append(
        "OUTPUT: reply with ONE JSON object in ONE ```json block, as text in this chat (no "
        "file, no canvas, no download), and nothing after it:\n"
        '{"rows": [{"starts_with": "...", "scene": 1, "type": "SCN", "motion": "ZI", '
        '"who": ["Name"], "where": "place", "objects": [], "status": "actual", "action": "...", '
        '"framing": "optional", "continuity": "optional", "positions": "optional", '
        '"counts": "optional", "states": "optional", "layout": "optional", "screens": ["optional"]}]}\n'
        "If you reach your output limit, stop after the last COMPLETE row. When I reply "
        '"continue", output ONLY the remaining rows in a new ```json block, no repetition, '
        "finishing the object.")
    if timing.strip():
        blocks.append(
            "NARRATION (the script exactly as the voice says it, one sentence per line. Plan "
            "your rows from these sentences and use their opening words as `starts_with`):\n"
            + (script or "").strip())
        hold = (f" every row must also hold at least {min_hold_s:g}s." if min_hold_s else "")
        blocks.append(
            "AUDIO TIMING (the same narration as subtitle cues, `N: text (seconds)`; the "
            "seconds are how long each cue is spoken). Use it ONLY to check how long a row "
            "lasts: a row lasts the sum of the seconds of the cues it covers, so add them up and "
            f"keep every row under {cap_s:g}s;{hold} A cue is a timing unit, not a row: never "
            "make one row per cue, and do not write cue numbers in your reply. A row starts "
            "where a cue starts, so start it at the beginning of a sentence unless the "
            "sentence alone is longer than the maximum. If the sentences and the cues "
            "spell a word differently, the cues match the audio: follow them.\n" + timing.strip())
    else:
        blocks.append("NARRATION (the script exactly as the voice says it, one sentence per line. It is a script, not a subtitle file: there are no cue numbers or timings; use the opening words as `starts_with`):\n"
                      + (script or "").strip())
    return "\n\n".join(blocks) + "\n"


def fix_prompt(faults: list[str], rows: list[dict]) -> str:
    """Ask for the WHOLE corrected storyboard when a hard fault remains."""
    keep = json.dumps({"rows": rows}, ensure_ascii=False)
    return ("Your storyboard has faults the app found. Fix ONLY what they name, keep every "
            "other row exactly as it is, and reply with the COMPLETE corrected object in ONE "
            "```json block (same format, `rows` only).\n\nFAULTS:\n- "
            + "\n- ".join(faults[:40]) + "\n\nYOUR STORYBOARD:\n" + keep + "\n")


# ---- the pass-2 prompt ----------------------------------------------------------------

# ---- declared context: sides, counts, undeclared props, rows that carry over ---------------
# One set of checks for every path that produces or accepts prompts: the app's own writer,
# a reply pasted from an external LLM, a hand-edited shotlist. Nothing here names a person,
# a channel or a product: it only compares what the approved rows declare with what the
# prompt (and the neighbouring rows) say.

_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
              "eight": 8, "nine": 9, "ten": 10, "single": 1, "a": 1, "an": 1, "both": 2,
              "pair": 2}
_SIDE_FILLER = {"on", "at", "to", "in", "the", "is", "are", "stands", "sits", "side", "of",
                "frame", "screen", "image", "seated", "standing", "still", "stays", "stay"}
# words in a row's `continuity` that say something DID change from the row before
_CHANGE_RE = re.compile(r"\b(?:mov(?:e|es|ed|ing)|chang(?:e|es|ed|ing)|swap(?:s|ped)?|"
                        r"switch(?:es|ed)?|now|leav(?:e|es|ing)|left the|enter(?:s|ed)?|"
                        r"add(?:s|ed)?|remov(?:e|es|ed)|pick(?:s|ed)?|put(?:s)?|tak(?:e|es|en)|"
                        r"took|open(?:s|ed)?|clos(?:e|es|ed)|new)\b", re.I)


def _singular(word: str) -> str:
    w = word.lower()
    if len(w) > 3 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def parse_positions(text) -> dict:
    """{name (lower case): "left"|"right"} from "Vernon left, Joe right" or "Joe on the
    right". A part without a side is ignored."""
    out: dict = {}
    for part in re.split(r"[;,]", str(text or "")):
        m = re.search(r"\b(left|right)\b", part, re.I)
        if not m:
            continue
        rest = part[:m.start()] + " " + part[m.end():]
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z']*", rest)
                 if w.lower() not in _SIDE_FILLER]
        if words:
            out[" ".join(words).lower()] = m.group(1).lower()
    return out


def parse_counts(text) -> dict:
    """{singular noun: number} from "2 bins", "two blue bins, one check". The noun is the
    last word of the phrase."""
    out: dict = {}
    alt = "|".join(_NUM_WORDS)
    for part in re.split(r"[;,]|\band\b", str(text or ""), flags=re.I):
        m = re.search(r"\b(\d+|" + alt + r")\b\s+([A-Za-z][A-Za-z' -]*)", part, re.I)
        if not m:
            continue
        num = int(m.group(1)) if m.group(1).isdigit() else _NUM_WORDS[m.group(1).lower()]
        words = re.findall(r"[a-z]+", m.group(2).lower())
        if words:
            out[_singular(words[-1])] = num
    return out


def _quantities(low: str, noun: str) -> list[int]:
    """The numbers a prompt writes in front of `noun` ("two bins", "2 blue bins")."""
    alt = "|".join(_NUM_WORDS)
    pat = r"\b(\d+|" + alt + r")\s+(?:[a-z'-]+\s+){0,2}" + re.escape(noun) + r"(?:s|es)?\b"
    out = []
    for m in re.finditer(pat, low):
        g = m.group(1)
        out.append(int(g) if g.isdigit() else _NUM_WORDS[g])
    return out


def _nearest_side(low: str, m, stop: list[str]) -> str:
    """The side word that belongs to the name found at match `m`: the first one after it
    (not past another person's name), else the last one just before it."""
    tail = low[m.end(): m.end() + 70]
    cut = len(tail)
    for other in stop:
        o = re.search(r"\b" + re.escape(other) + r"(?:s|es)?\b", tail)
        if o:
            cut = min(cut, o.start())
    after = re.search(r"\b(left|right)\b", tail[:cut])
    if after:
        return after.group(1)
    head = low[max(0, m.start() - 40): m.start()]
    head = re.split(r"[,.;]", head)[-1]                 # only the same clause
    for other in stop:
        for o in re.finditer(r"\b" + re.escape(other) + r"(?:s|es)?\b", head):
            head = head[o.end():]                       # not past another name
    before = list(re.finditer(r"\b(left|right)\b", head))
    return before[-1].group(1) if before else ""


def _object_head(name: str) -> str:
    """The noun that names the prop: the last word, or the word before "of" ("plastic bin of
    drawings" is a bin)."""
    text = re.split(r"\s+(?:of|with|for)\s+", re.sub(r"['’]s\b", "", str(name).lower()))[0]
    words = re.findall(r"[a-z]+", text)
    return _singular(words[-1]) if words else ""


def _has_word(low: str, head: str) -> bool:
    return bool(head) and bool(re.search(r"\b" + re.escape(head) + r"(?:s|es)?\b", low))


_FURNITURE = ("table", "desk", "counter")
_LAYOUT_NUMS = dict(_NUM_WORDS, a=1, an=1, single=1, sole=1)


def layout_counts(layout) -> dict:
    """{"table": 1, "counter": 1} from a row's `layout` ("one table against the back wall;
    a straight counter"). Only tables, desks and counters are counted."""
    low = str(layout or "").lower()
    alt = "|".join(_LAYOUT_NUMS)
    out: dict = {}
    for noun in _FURNITURE:
        m = re.search(r"\b(\d+|" + alt + r")\s+(?:[a-z'-]+\s+){0,2}" + noun + r"(?:s|es)?\b",
                      low)
        if m:
            g = m.group(1)
            out[noun] = int(g) if g.isdigit() else _LAYOUT_NUMS[g]
    return out


_FURN_WORDS = ("table", "desk", "counter", "chair", "furniture", "layout", "room", "bench",
               "shelf", "shelves", "sofa", "couch", "bed")
_NEG_WORD = r"(?:no|not|without|never|nor|neither|avoid\w*|\w+n't)"
# words that may stand between a negator and the thing it denies ("not IN THE middle of the
# room", "without A second table"): articles and prepositions only. Anything else ("no apron
# AT another table") means the negator belongs to a different phrase.
_NEG_GLUE = {"a", "an", "the", "any", "in", "at", "on", "against", "by", "near", "beside",
             "along", "of", "to", "into", "onto", "across", "as", "like", "than", "from",
             # describing words of the SAME denied phrase ("no extra foreground table")
             "second", "extra", "another", "additional", "separate", "spare", "new", "other",
             "further", "more", "large", "big", "huge", "single", "foreground", "wide",
             "long", "small"}
_NEG_TAIL = re.compile(r"\b" + _NEG_WORD + r"\s+((?:[a-z'-]+\s+){0,3})$")


def _negated(low: str, start: int) -> bool:
    """True when a negator directly governs what starts at `start`: only articles or
    prepositions sit between them, in the same clause ("no second table", "not in the middle
    of the room", "is not rotated"). "wears no apron at another table" is NOT negated: the
    "no" belongs to the apron."""
    head = re.split(r"[,.;:()]", low[max(0, start - 40): start])[-1]
    m = _NEG_TAIL.search(head)
    return bool(m) and all(w in _NEG_GLUE for w in m.group(1).split())


# what a continuity note must SAY to excuse a change: a verb of that kind of change, next to
# the thing that changed, not denied ("the table does not move")
# a change of HOW MANY (a table is added, brought in, removed) is not a change of WHERE or
# which way (moved, pushed, rotated)
_FURN_COUNT_VERB = (r"add\w*|remov\w+|bring\w*|brought|appear\w*|second|extra|another|"
                    r"additional|new|two|three|four|dispos\w+|install\w*|join\w*|split|"
                    r"fetch\w*|wheel\w*|set up|take\w* away|taken away|clear\w*|"
                    r"fold\w*|replac\w+")
_FURN_PLACE_VERB = (r"mov\w+|push\w*|pull\w*|drag\w*|shift\w*|rotat\w+|turn\w*|"
                    r"reloc\w+|slid\w+|rearrang\w+|swap\w*|switch\w*|reposition\w*|"
                    r"replac\w+")
_COUNT_VERB = (_FURN_COUNT_VERB
               + r"|pick\w*|tak\w+|took|put\w*|drop\w*|fill\w*|empt\w+|stack\w*")
_POS_VERB = (r"mov\w+|swap\w*|switch\w*|chang\w+|sit\w*|sat|stand\w*|stood|go\w*|went|"
             r"walk\w*|cross\w*|shift\w*|slid\w+|trad\w+|lean\w*|step\w*|rotat\w+|turn\w*|"
             r"take\w* the seat|taking the seat")


_AUX = (r"(?:is|are|was|were|be|been|being|gets?|got|has|have|had|now|also|all|both|then|"
        r"will|just|again|together|each)")
_OBJ_GLUE = (r"(?:in|out|up|a|an|the|another|second|extra|new|additional|spare|one|two|three|"
             r"any|that|this|these|those|more|some)")


def _says_change(note, keys, verbs: str, person_keys=()) -> bool:
    """True when `note` says the thing named by one of `keys` itself changes: the key is the
    SUBJECT of a change verb ("the tables are moved", "a second table appears") or its direct
    OBJECT ("adds a second table", "pushes the counter"), and the verb is not denied. A
    person doing something near the furniture ("Joe moves closer to the table", "Joe carries
    his bag to the table") does not change it. `person_keys` are people: for them the
    person is the subject ("Vernon and Joe swap seats") with up to four words between."""
    text = str(note or "").lower()
    for clause in re.split(r"[.;,]| but | while ", text):
        for k in keys:
            if not k:
                continue
            K = r"\b" + re.escape(k) + r"(?:s|es)?\b"
            if k in person_keys:
                pats = [K + r"(?:\s+[a-z'-]+){0,4}?\s+(" + verbs + r")\b"]
            else:
                pats = [K + r"(?:\s+" + _AUX + r"){0,3}\s+(" + verbs + r")\b",
                        r"\b(" + verbs + r")\s+(?:" + _OBJ_GLUE + r"\s+){0,3}(?:[a-z-]+\s+)?"
                        + K]
            for pat in pats:
                for m in re.finditer(pat, clause):
                    if not _negated(clause, m.start(1)):
                        return True
    return False


def _change_names(note, keys) -> bool:
    """A `counts` change is excused only by a note that changes HOW MANY of the thing."""
    furn = {"table", "desk", "counter", "chair", "bench", "shelf", "sofa", "couch", "bed"}
    return _says_change(note, keys, _FURN_COUNT_VERB if set(keys) & furn else _COUNT_VERB)


def _layout_diff(base: str, mine: str) -> list[tuple]:
    """[(furniture, "count"|"place")] where two layouts differ; [] when the difference is
    only in the wording."""
    ca, cb = layout_counts(base), layout_counts(mine)
    out = [(n, "count") for n in _FURNITURE if ca.get(n) != cb.get(n)]
    for n in _FURNITURE:
        pa = next((_place_groups(c) for c in re.split(r"[;,]", base.lower())
                   if re.search(r"\b" + n, c)), set())
        pb = next((_place_groups(c) for c in re.split(r"[;,]", mine.lower())
                   if re.search(r"\b" + n, c)), set())
        if pa != pb:
            out.append((n, "place"))
    return out


def _layout_change_explained(note, base: str, mine: str) -> bool:
    """Every difference between two layouts must be explained by the continuity note, by the
    right kind of change: a different NUMBER of tables needs an added / removed / brought-in
    table, a different PLACE needs a moved / pushed / rotated one. Moving the table does not
    explain a second table."""
    diff = _layout_diff(base, mine)
    if not diff:
        return _says_change(note, list(_FURN_WORDS), _FURN_COUNT_VERB + "|" + _FURN_PLACE_VERB)
    return all(_says_change(note, [noun], _FURN_COUNT_VERB if kind == "count"
                            else _FURN_PLACE_VERB) for noun, kind in diff)


def _furniture_change(continuity) -> bool:
    """A row that drops the layout must at least say the furniture changed."""
    return _says_change(continuity, list(_FURN_WORDS),
                        _FURN_COUNT_VERB + "|" + _FURN_PLACE_VERB)


def layout_faults(rows, labels) -> list[str]:
    """Rows in the same place state the same layout. A row with none where the place has one,
    or a layout that differs from the CURRENT one of that place, is a fault unless the row's
    `continuity` says the furniture changed. After an allowed change the new layout is the
    one later rows are compared with."""
    out = []
    cur: dict = {}                       # place -> (row index, layout now in force)
    for n, r in enumerate(rows):
        where = (r.get("where") or "").strip().lower()
        if not where:
            continue
        mine = str(r.get("layout") or "").strip()
        if where not in cur or not cur[where][1]:
            cur[where] = (n, mine)
            continue
        base_n, base = cur[where]
        if not mine:
            if not _furniture_change(r.get("continuity")):
                out.append(f"{labels[n]}: the place \"{r.get('where')}\" has a layout in "
                           f"{labels[base_n]}; repeat it in this row so the furniture stays "
                           f"the same.")
        elif mine.lower() != base.lower():
            if _layout_change_explained(r.get("continuity"), base, mine):
                cur[where] = (n, mine)     # a stated change: later rows follow the new layout
            else:
                out.append(f"{labels[n]}: the layout differs from {labels[base_n]} in the same "
                           f"place. If the furniture really changes, say so in this row's "
                           f"continuity (name the table, desk or counter and what changed); "
                           f"otherwise make the layouts match.")
    return out


_EXTRA_RE = re.compile(r"\b(?:second|another|extra|additional|separate|spare)\s+"
                       r"(?:[a-z'-]+\s+){0,2}(table|desk)s?\b")
_FOREGROUND_RE = re.compile(r"\b(?:foreground|in front of (?:the )?(?:camera|viewer|lens))\s+"
                            r"(?:[a-z'-]+\s+){0,2}(table|desk)\b|\b(table|desk)s?\s+"
                            r"(?:in|across|at) the foreground\b")
_RETURN_RE = re.compile(r"\b(l-shaped|l shaped|u-shaped|u shaped|return|perpendicular|"
                        r"extension|extends?\s+(?:into|toward|towards|out)|corner counter|"
                        r"wraps? around)\b")
# where a piece of furniture stands in the ROOM (not on the frame: "left" alone is a side of
# the picture, so a wall must be named)
_PLACE_PATTERNS = (
    ("back wall", r"\b(?:back|rear|far)\s+wall\b|\bback of the (?:room|shop|office|store)\b"),
    ("left wall", r"\bleft(?:-hand)?\s+wall\b"),
    ("right wall", r"\bright(?:-hand)?\s+wall\b"),
    ("front wall", r"\b(?:front|near)\s+wall\b"),
    ("centre", r"\b(?:middle|centre|center) of the (?!frame\b|image\b|shot\b|picture\b|"
               r"scene\b)|\bin the (?:middle|centre|center)\b(?! of the (?:frame|image|"
               r"shot|picture))|\bfree-?standing\b"),
    ("corner", r"\bcorner\b"),
    ("window", r"\bwindow\b"),
    ("door", r"\bdoor\b"),
)
_DIAGONAL_RE = r"(?:diagonal|diagonally|askew|skewed|slanted|rotated|floating)"


def _place_groups(text: str) -> set:
    return {g for g, pat in _PLACE_PATTERNS if re.search(pat, text)}


_ANCHOR_FURN = ("table", "desk", "counter", "chair", "bench", "shelf", "sofa", "couch", "bed")


def _clauses_with(low: str, noun: str) -> list[str]:
    return [c for c in re.split(r"[.;]", low)
            if re.search(r"\b" + noun + r"(?:s|es)?\b", c)]


def _noun_places(low: str, noun: str, actors) -> tuple[set, bool]:
    """(place groups, rotated) the prompt gives to `noun`. Each place phrase belongs to the
    nearest subject before it in its sentence (the furniture, a person, a pronoun), so "the
    table stands against the back wall, while Joe stands in the middle of the room" puts
    the wall on the table and the middle of the room on Joe."""
    names = [a.lower() for a in actors if a]
    alt = "|".join([r"(?:" + "|".join(_ANCHOR_FURN) + r")(?:s|es)?"]
                   + [re.escape(a) for a in names] + [r"he|she|they|everyone|both"])
    groups: set = set()
    turned = False
    for sent in re.split(r"[.;]", low):
        anchors = [(m.start(), _singular(m.group(0)))
                   for m in re.finditer(r"\b(?:" + alt + r")\b", sent)]
        if not any(lab == noun for _, lab in anchors):
            continue

        def owner(pos):
            before = [lab for a, lab in anchors if a < pos]
            if before:
                return before[-1]
            after = [lab for a, lab in anchors if a >= pos]
            return after[0] if after else ""
        for g, pat in _PLACE_PATTERNS:
            for m in re.finditer(pat, sent):
                if owner(m.start()) == noun and not _negated(sent, m.start()):
                    groups.add(g)
        for m in re.finditer(r"\b" + _DIAGONAL_RE + r"\b", sent):
            if owner(m.start()) == noun and not _negated(sent, m.start()):
                turned = True
    return groups, turned


def furniture_layout_faults(r: dict, nm: str, low: str) -> list[str]:
    """The prompt against the row's `layout`. These are WORD checks on the prompt: they catch
    a second table written into it, a foreground surface, a count that differs, a straight
    counter given a return, the table put somewhere else in the room, or the layout never
    being stated. A phrase that denies the fault ("no second table", "without a return") is
    not one. They do not show that a drawn picture is geometrically right."""
    lay = str(r.get("layout") or "").strip()
    if not lay:
        return []
    llow = lay.lower()
    counts = layout_counts(lay)
    out = []
    for m in _EXTRA_RE.finditer(low):
        noun = m.group(1)
        if _negated(low, m.start()):
            continue
        if counts.get(noun, 1) <= 1 or noun not in counts:
            out.append(f"{nm}: the prompt adds \"{m.group(0)}\", but the approved layout has "
                       f"{counts.get(noun, 1)} {noun}. The existing {noun} is the working "
                       f"surface: show more of it, do not add another.")
    alt = "|".join(_LAYOUT_NUMS)
    for noun in ("table", "desk"):
        if noun not in counts:
            continue
        for m in re.finditer(r"\b(\d+|" + alt + r")\s+(?:[a-z'-]+\s+){0,2}" + noun
                             + r"(?:s|es)\b", low):
            g = m.group(1)
            q = int(g) if g.isdigit() else _LAYOUT_NUMS[g]
            if q != counts[noun] and not _negated(low, m.start()):
                out.append(f"{nm}: the prompt shows {q} {noun}s; the approved layout has "
                           f"{counts[noun]}.")
    if "foreground" not in llow:
        for m in _FOREGROUND_RE.finditer(low):
            if not _negated(low, m.start()):
                out.append(f"{nm}: the prompt puts a {m.group(1) or m.group(2)} in the "
                           f"foreground, which the approved layout does not have; the room's "
                           f"own table is the working surface.")
    if "straight" in llow and "counter" in counts and \
            not re.search(r"l-shaped|l shaped|u-shaped", llow):
        for m in _RETURN_RE.finditer(low):
            near = low[max(0, m.start() - 50): m.end() + 50]
            if "counter" in near and not _negated(low, m.start()):
                out.append(f"{nm}: the approved layout has a straight counter; the prompt "
                           f"writes \"{m.group(0)}\" beside it.")
                break
    # the furniture the row uses must be NAMED and kept WHERE the layout puts it
    used = " ".join([str(r.get("action") or ""), " ".join(r.get("objects") or []),
                     str(r.get("framing") or "")]).lower()
    closeup = (r.get("type") == "CU") or "close" in str(r.get("framing") or "").lower()
    for noun in counts:
        lclause = next((c for c in re.split(r"[;,]", llow)
                        if re.search(r"\b" + noun + r"(?:s|es)?\b", c)), llow)
        want = _place_groups(lclause)
        mentioned = _clauses_with(low, noun)
        if re.search(r"\b" + noun + r"(?:s|es)?\b", used) and not mentioned:
            out.append(f"{nm}: the row uses the {noun} from its layout, but the prompt never "
                       f"states it. Add one short sentence with the number and place of the "
                       f"{noun}.")
            continue
        if not mentioned:
            continue
        said, turned = _noun_places(low, noun, people(r))
        wrong = {g for g in said - want if g not in ("window", "door")} if want else set()
        if turned:
            wrong.add("diagonal")
        if wrong:
            out.append(f"{nm}: the approved layout puts the {noun} \"{lclause.strip()}\"; the "
                       f"prompt puts it at {', '.join(sorted(wrong))}. Keep it where the layout "
                       f"says.")
        elif want and not closeup and not (said & want) and re.search(
                r"\b" + noun + r"(?:s|es)?\b", used):
            out.append(f"{nm}: the prompt names the {noun} but not where it stands; the "
                       f"approved layout says \"{lclause.strip()}\". State that place.")
    return out


def carry_over_faults(rows, labels) -> list[str]:
    """Rows that follow each other in the same place must keep the declared sides and counts
    unless the later row's `continuity` says what changed."""
    out = layout_faults(rows, labels)
    for n in range(1, len(rows)):
        a, b = rows[n - 1], rows[n]
        where = (b.get("where") or "").strip().lower()
        if not where or where != (a.get("where") or "").strip().lower():
            continue
        note = b.get("continuity")
        pa, pb = parse_positions(a.get("positions")), parse_positions(b.get("positions"))
        # a change is excused only when the note says the change and names that very thing
        diff = [f"{k} {pa[k]} -> {pb[k]}" for k in pa if k in pb and pa[k] != pb[k]
                and not _says_change(
                    note, [k, _object_head(k), "they", "both", "everyone"], _POS_VERB,
                    person_keys=[w.lower() for w in people(a) + people(b)]
                    + ["they", "both", "everyone"])]
        ca, cb = parse_counts(a.get("counts")), parse_counts(b.get("counts"))
        diff += [f"{k}: {ca[k]} -> {cb[k]}" for k in ca if k in cb and ca[k] != cb[k]
                 and not _change_names(note, [k])]
        if diff:
            out.append(f"{labels[n]}: {'; '.join(diff)} compared with the row before in the "
                       f"same place. If that is meant, say what changed in this row's "
                       f"continuity (moves, swaps, adds...); otherwise correct the row.")
    return out


# ---- object states and device orientation -------------------------------------------------
# A device is shown with its screen toward the viewer or turned away; the prompt says it ONE way.
# These are phrase checks on the final prompt: they find an orientation that contradicts the
# row's `states`, or a device given two orientations.
_TOWARD_PATTERNS = (
    r"\bface[- ]?up\b",
    r"\bscreen\s+(?:\w+\s+)?(?:facing|toward|towards|to)\s+(?:the\s+)?(?:viewer|camera|lens)\b",
    r"\b(?:visible|lit|glowing)\s+screen\b|\bscreen\s+(?:is\s+)?(?:visible|lit|glowing)\b")
_AWAY_PATTERNS = (
    r"\bface[- ]?down\b",
    r"\bscreen\s+(?:\w+\s+){0,2}away\b",
    r"\bback\s+of\s+(?:the|his|her|their|a|an|its)\s+(?:\w+\s+)?(?:phone|smartphone|laptop|tablet|computer|device)\b",
    r"\bback\s+(?:\w+\s+)?(?:toward|towards|to|facing)\s+(?:the\s+)?(?:viewer|camera|lens)\b",
    r"\b(?:hidden\s+screen|screen\s+(?:is\s+)?(?:hidden|not\s+visible))\b")
_DEVICE_NOUNS = ("phone", "smartphone", "laptop", "tablet", "computer", "calculator")


def _orientation_spans(low: str) -> list[tuple[str, str, int]]:
    """[(kind, text, start)] of the orientation phrases in `low` that are not denied."""
    out = []
    for kind, pats in (("toward", _TOWARD_PATTERNS), ("away", _AWAY_PATTERNS)):
        for pat in pats:
            for m in re.finditer(pat, low):
                if not _negated(low, m.start()):
                    out.append((kind, m.group(0), m.start()))
    return out


def orientations(low: str) -> dict:
    """{"toward"|"away": the matching text} for the orientation phrases in `low` that are not
    denied ("not face down")."""
    out: dict = {}
    for kind, text, _at in _orientation_spans(low):
        out.setdefault(kind, text)
    return out


def parse_states(text) -> list[tuple[str, str]]:
    """[(object, state)] from a row's `states` ("Joe's phone: face down; legal pad: open")."""
    out = []
    for part in re.split(r"[;\n]", str(text or "")):
        key, sep, val = part.partition(":")
        if sep and key.strip() and val.strip():
            out.append((key.strip(), val.strip()))
    return out


def _state_object(key: str, objects) -> str:
    """The row's listed object a state is about ("phone" or "Joe's phone" for "Joe's phone")."""
    k = " ".join(str(key).lower().split())
    for o in objects or []:
        ol = " ".join(str(o).lower().split())
        if ol == k or ol in k or k in ol:
            return o
    return ""


def state_row_faults(rows, labels) -> list[str]:
    """`states` may only describe objects the row lists, one state per object."""
    out = []
    for n, r in enumerate(rows):
        seen: dict = {}
        for key, val in parse_states(r.get("states")):
            obj = _state_object(key, r.get("objects"))
            if not obj:
                out.append(f"{labels[n]}: states describes \"{key}\", which is not one of the "
                           f"row's objects ({', '.join(r.get('objects') or []) or 'none'}).")
                continue
            if obj in seen and seen[obj] != val:
                out.append(f"{labels[n]}: states gives \"{obj}\" two states (\"{seen[obj]}\" and "
                           f"\"{val}\"); one object has one state in a row.")
            seen.setdefault(obj, val)
    return out


def _device_orientations(low: str, noun: str) -> dict:
    """The orientations the prompt gives the device `noun`. Each phrase belongs to the nearest
    device word in its sentence (the one before it when equally near), so "a phone face down
    beside a laptop whose screen is visible" gives the phone one and the laptop the other."""
    found: dict = {}
    for sent in re.split(r"(?<=[.!?])\s+|\n", low):
        hits = [(m.start(), d) for d in _DEVICE_NOUNS
                for m in re.finditer(r"\b" + d + r"s?\b", sent)]
        if not any(d == noun for _at, d in hits):
            continue
        for kind, text, at in _orientation_spans(sent):
            nearest = min(hits, key=lambda h: (abs(h[0] - at), h[0] > at))
            if nearest[1] == noun:
                found.setdefault(kind, text)
    return found


# ---- the finished prompt against the approved record --------------------------------------
# Checks on the text the generator receives (the channel style, then the prompt) and on the
# references attached, against the approved row: who and which version, the place, whose object
# it is and what state it is in, and the prompt not contradicting itself. They are phrase
# checks, so each fault names the phrase and the row's own words. Sitting sides (`positions`)
# are checked elsewhere and not here.

_AGE_RE = re.compile(r"\b(\d{1,3})[- ]year[- ]old\b|\baged?\s+(\d{1,3})\b")
_STATE_PAIRS = (("open", ("open", "opened")), ("closed", ("closed", "shut")),
                ("empty", ("empty",)), ("full", ("full", "overflowing")),
                ("lit", ("lit", "glowing", "switched on")), ("unlit", ("unlit", "dark", "switched off")),
                ("upright", ("upright", "standing up")),
                ("tipped", ("tipped over", "overturned", "knocked over", "fallen")),
                ("folded", ("folded",)), ("unfolded", ("unfolded", "spread out")))
_OPPOSITE = {"open": "closed", "closed": "open", "empty": "full", "full": "empty",
             "lit": "unlit", "unlit": "lit", "upright": "tipped", "tipped": "upright",
             "folded": "unfolded", "unfolded": "folded"}


def _state_sides(text: str, noun: str) -> dict:
    """{side: phrase} of the state words that stand next to `noun` in `text` (within two words,
    either order, not denied)."""
    out: dict = {}
    n = r"\b" + re.escape(noun) + r"(?:s|es)?\b"
    for side, words in _STATE_PAIRS:
        for w in words:
            for pat in (r"\b" + re.escape(w) + r"\s+(?:[a-z'-]+\s+){0,2}" + n,
                        n + r"\s+(?:(?:is|are|was|lies|lay|stands|sits|stays|remains|left)\s+)?(?:[a-z'-]+\s+){0,1}"
                        + re.escape(w) + r"\b"):
                for m in re.finditer(pat, text):
                    if not _negated(text, m.start()):
                        out.setdefault(side, m.group(0))
    return out


def _owner_of(obj: str) -> str:
    m = re.match(r"(?i)^(\w+)['\u2019]s\s+", str(obj).strip())
    return m.group(1) if m else ""


def record_faults(rows, names, prompts_by_n: dict, characters: dict | None = None,
                  ref_versions: dict | None = None, locations: dict | None = None,
                  style: str = "") -> list[str]:
    """The finished prompt against the approved row (see the block comment above): the age a
    prompt gives a person against the age of the version the row attaches, another place the
    prompt shows instead of the row's, another person's name on an owned object, and an
    object shown in two opposite states or in one other than the row's `states`."""
    faults = []
    for n, (r, nm) in enumerate(zip(rows, names), 1):
        prompt = str((prompts_by_n.get(n) or {}).get("prompt", ""))
        if not prompt.strip():
            continue
        low = prompt.lower()
        said = " ".join(str(r.get(k) or "") for k in ("action", "where", "continuity")).lower()
        # person and version: a number the prompt gives next to a person against the age of the
        # version this row attaches (explicit `age` metadata only, never guessed from names)
        for w in people(r):
            refs, problem = person_refs(r, w, (characters or {}).get(w) or [], ref_versions)
            ages = {x: (ref_versions or {}).get(x, {}).get("age") for x in refs}
            ages = {x: a for x, a in ages.items() if a}
            if problem or len(ages) != 1:
                continue
            ref, age = next(iter(ages.items()))
            tag = "|".join([re.escape(w.lower())] + [re.escape(x.lower()) for x in
                                                      (characters or {}).get(w) or []])
            for sent in re.split(r"(?<=[.!?])\s+|\n", low):
                own = [m.start() for m in re.finditer(r"\b(?:" + tag + r")\b", sent)]
                if not own:
                    continue
                others = [m.start() for x in people(r) if x != w
                          for m in re.finditer(r"\b" + re.escape(x.lower()) + r"\b", sent)]
                for m in _AGE_RE.finditer(sent):
                    got = m.group(1) or m.group(2)
                    mine = [a for a in own if a < m.start()]
                    if not mine or got == str(age):
                        continue
                    if any(mine[-1] < o < m.start() for o in others):
                        continue                      # the nearest name before it is someone else's
                    faults.append(f"{nm}: the prompt gives {w} the age {got} (\"{m.group(0)}\"), "
                                  f"but the version this row attaches ({ref}) is age {age}.")
        # place: another known place of the production shown instead of this row's
        own_where = str(r.get("where") or "").lower()
        for other in sorted(locations or {}):
            ol = str(other).lower()
            if not ol or ol == own_where or not (locations or {}).get(other):
                continue
            ow = set(re.findall(r"[a-z]{4,}", ol)) - set(_GENERIC_PLACE_WORDS)
            if not ow or ow & set(re.findall(r"[a-z]{4,}", own_where)) or \
                    any(re.search(r"\b" + re.escape(w) + r"\b", said) for w in ow):
                continue
            hit = next((w for w in sorted(ow) if re.search(
                r"\b" + re.escape(w) + r"(?:s|es)?\b", low)), "")
            if hit:
                faults.append(f"{nm}: the row is set in \"{r.get('where')}\", but the prompt "
                              f"shows \"{hit}\" ({other}), another place of this production. "
                              "Keep this row's place only.")
        # ownership: an owned object named with a different owner
        objs = list(r.get("objects") or [])
        for o in objs:
            owner = _owner_of(o)
            head = _object_head(o)
            if not owner or not head or sum(1 for x in objs if _object_head(x) == head) > 1:
                continue
            for m in re.finditer(r"\b([a-z]+)['\u2019]s\s+(?:[a-z-]+\s+){0,2}" + re.escape(head)
                                 + r"(?:s|es)?\b", low):
                who = m.group(1)
                known = {str(c).split()[0].lower() for c in (characters or {})} | \
                    {x.split()[0].lower() for x in people(r)}
                if who != owner.lower() and who in known:
                    faults.append(f"{nm}: the prompt gives the {head} to {who.title()} "
                                  f"(\"{m.group(0)}\"), but the row's object is \"{o}\".")
        # state: an object shown two ways, or not the way the row's `states` say
        declared = {}
        for key, val in parse_states(r.get("states")):
            obj = _state_object(key, objs)
            if obj:
                declared[obj] = val.lower()
        for o in objs:
            head = _object_head(o)
            if not head or head in _DEVICE_NOUNS or sum(1 for x in objs if _object_head(x) == head) > 1:
                continue
            sides = _state_sides(low, head)
            if len(sides) > 1 and any(_OPPOSITE.get(a) == b for a in sides for b in sides):
                a, b = next((a, b) for a in sides for b in sides if _OPPOSITE.get(a) == b)
                faults.append(f"{nm}: the prompt shows the {head} both \"{sides[a]}\" and "
                              f"\"{sides[b]}\". An object has one state in a row"
                              + (f"; the row says: {declared[o]}." if o in declared else "."))
                continue
            want = declared.get(o)
            if want:
                for side in sides:
                    mine = _state_sides(f"{want} {head}", head)
                    if mine and side not in mine and any(_OPPOSITE.get(side) == k for k in mine):
                        faults.append(f"{nm}: the row's states say {o}: {declared[o]}, but the "
                                      f"prompt shows \"{sides[side]}\". Use the row's.")
    return faults


def add_declared_states(prompt: str, row: dict) -> str:
    """The prompt with the row's declared device orientation written in, from the record, when
    the prompt says nothing about that device's orientation ("Joe's phone lies face down."). A
    prompt that already gives the device an orientation, right or wrong, is left alone: a
    contradiction is reported by state_faults, never patched over. Two devices of one kind in
    a row are left to their own wording."""
    out = str(prompt or "")
    if not out.strip():
        return out
    objs = list(row.get("objects") or [])
    for key, val in parse_states(row.get("states")):
        obj = _state_object(key, objs)
        noun = _object_head(obj) if obj else ""
        if noun not in _DEVICE_NOUNS or sum(1 for o in objs if _object_head(o) == noun) > 1:
            continue
        if len(orientations(val.lower())) != 1 or _device_orientations(out.lower(), noun):
            continue
        sentence = f"{obj[:1].upper()}{obj[1:]} {val.strip().rstrip('.')}."
        out = out.rstrip() + ("" if out.rstrip().endswith((".", "!", "?")) else ".") + " " + sentence
    return out


def state_faults(rows, names, prompts_by_n: dict, style: str = "") -> list[str]:
    """The prompt against the row's device states: a device has one orientation, the one the
    row's `states` give, and the prompt says it. Two devices of one kind in a row are left to
    their own states. `style` is the channel style the generator receives in front of the
    prompt: a device orientation it gives must agree with the prompt too."""
    faults = []
    for n, (r, nm) in enumerate(zip(rows, names), 1):
        prompt_low = str((prompts_by_n.get(n) or {}).get("prompt", "")).lower()
        if not prompt_low:
            continue
        low = (str(style or "").lower() + "\n" + prompt_low) if str(style or "").strip() \
            else prompt_low
        objs = list(r.get("objects") or [])
        states = parse_states(r.get("states"))
        for noun in _DEVICE_NOUNS:
            devs = [o for o in objs if _object_head(o) == noun]
            if len(devs) > 1:
                continue
            shown = _device_orientations(low, noun)
            declared = ""
            if devs:
                for key, val in states:
                    if _state_object(key, devs) and len(orientations(val.lower())) == 1:
                        declared = next(iter(orientations(val.lower())))
                        said = val
            if len(shown) > 1:
                faults.append(f"{nm}: the prompt gives the {noun} two orientations "
                              f"(\"{shown['toward']}\" and \"{shown['away']}\"). A device has one: "
                              f"say it once{f', as the row says: {said}' if declared else ''}.")
            elif declared and shown and declared not in shown:
                faults.append(f"{nm}: the row's states say {devs[0]}: {said}, but the prompt "
                              f"says \"{next(iter(shown.values()))}\". Use the row's.")
            elif declared and not shown:
                faults.append(f"{nm}: the row's states say {devs[0]}: {said}; the prompt must "
                              f"say so in words next to the {noun}.")
    return faults


# words that may stand before an object name without making it a different object
_PROP_FILLER = frozenset((
    "a", "an", "the", "his", "her", "their", "its", "my", "your", "our", "of", "and", "with",
    "some", "one", "two", "three", "four", "five", "six", "pair", "both", "each", "every",
    "another", "other", "same", "old", "new", "small", "large", "big", "little", "spare",
    "extra", "single", "worn", "rusty", "shiny", "heavy", "open", "closed", "broken",
    "empty", "full"))


def prop_shown(name: str, ref: str, low: str) -> str:
    """How the lower-cased prompt `low` shows the prop `name` (whose reference is `ref`):
    "named" (its whole multi-word name, or a bare name whose word before it belongs to the
    reference), "bare" (a one-word name with nothing before it that changes its meaning), or
    "" (not shown). A one-word name behind another noun is a different thing: "calculator
    keys" and "keyboard keys" are not the door keys, "door keys" is when the reference is
    the door keys."""
    n = str(name or "").strip().lower()
    if not n:
        return ""
    own = set(re.findall(r"[a-z]+", n)) | set(re.findall(r"[a-z]+", str(ref).lower()))
    one_word = len(re.findall(r"[a-z]+", n)) == 1
    found = ""
    for m in re.finditer(r"\b" + re.escape(n) + r"(?:s|es)?\b", low):
        if not one_word:
            return "named"
        mod = re.search(r"([a-z']+)\s+$", low[:m.start()])
        word = mod.group(1) if mod else ""
        if not word or word in _PROP_FILLER:
            found = found or "bare"
        elif word in own:
            return "named"
    return found


def context_faults(rows, names, prompts_by_n: dict, characters: dict | None = None,
                   objects: dict | None = None, row_refs=None, style: str = "") -> list[str]:
    """What the approved rows declare against what the prompts say, and against each other:
    a prop the row does not list but the prompt shows (it has a reference), a listed prop the
    prompt never shows, a side or a count that differs from `positions` / `counts`, and
    sides or counts that change between neighbouring rows with nothing to say why."""
    faults = []
    for n, (r, nm) in enumerate(zip(rows, names), 1):
        p = (prompts_by_n.get(n) or {}).get("prompt", "")
        if not p:
            continue
        low = p.lower()
        declared = [o for o in (r.get("objects") or [])]
        dlow = [o.lower() for o in declared]
        # a prop the prompt shows that the row does not list (only props with a reference)
        for o, ref in sorted((objects or {}).items()):
            if not ref or not o.strip() or o.lower() in dlow:
                continue
            if any(o.lower() in d for d in dlow):          # "phone" inside the listed "Joe's phone"
                continue
            how = prop_shown(o, ref, low)
            if how:
                hint = (f" A bare \"{o}\" can mean something else: if it is another thing, "
                        f"write it with its own word (\"calculator {o}\").") if how == "bare" else ""
                faults.append(f"{nm}: the prompt shows \"{o}\" ({ref}), which the approved row "
                              f"does not list in objects. Add it to the row (and its reference), "
                              f"or take it out of the prompt.{hint}")
        faults.extend(furniture_layout_faults(r, nm, low))
        # a listed prop the prompt never shows
        for o in declared:
            head = _object_head(o)
            if head and not _has_word(low, head):
                faults.append(f"{nm}: the approved row lists \"{o}\" but the prompt never shows "
                              f"it.")
        # a person the prompt shows who is not in this row
        here = {w.lower() for w in people(r)}
        said = " ".join(str(r.get(k) or "") for k in ("action", "where", "continuity")).lower()
        for cname in sorted(characters or {}):
            c = str(cname).strip().lower()
            if not c or c in here or any(c == h.split()[0] for h in here):
                continue
            if re.search(r"\b" + re.escape(c) + r"\b", low) and \
                    not re.search(r"\b" + re.escape(c) + r"\b", said):
                faults.append(f"{nm}: the prompt shows {cname}, who is not in this row (not in "
                              f"who or screens, and the action does not mention them). Add them "
                              f"to the row or take them out of the prompt.")
        # sides
        pos = parse_positions(r.get("positions"))
        for name, side in pos.items():
            others = [k for k in pos if k != name]
            seen, ok, bad = False, False, ""
            for m in re.finditer(r"\b" + re.escape(name) + r"(?:s|es)?\b", low):
                seen = True
                got = _nearest_side(low, m, others)
                if got == side:
                    ok = True
                elif got:
                    bad = got
            if not seen:
                continue
            if bad and not ok:
                faults.append(f"{nm}: the approved row puts {name} on the {side} of the frame; "
                              f"the prompt puts them on the {bad}.")
            elif not ok:
                faults.append(f"{nm}: the approved row puts {name} on the {side} of the frame; "
                              f"the prompt must say so in words next to their name.")
        # counts
        for noun, num in parse_counts(r.get("counts")).items():
            seen = _quantities(low, noun)
            if seen and any(q != num for q in seen):
                faults.append(f"{nm}: the approved row has {num} {noun}(s); the prompt says "
                              f"{', '.join(str(q) for q in sorted(set(seen)))}.")
            elif not seen and num > 1 and _has_word(low, noun):
                faults.append(f"{nm}: the approved row has {num} {noun}s; the prompt must state "
                              f"the number.")
            elif not seen and num > 1:
                faults.append(f"{nm}: the approved row has {num} {noun}s; the prompt never "
                              f"shows them.")
    faults.extend(state_faults(rows, names, prompts_by_n, style))
    faults.extend(carry_over_faults(rows, names))
    return faults


def shotlist_context_faults(sb: dict, data: dict) -> list[str]:
    """The same checks on a finished shotlist (pasted by hand, from an external LLM or
    re-read from disk) against the saved storyboard rows. [] when the storyboard is not
    there or not approved, or none of its rows has an asset. Every approved row needs its
    image, every image (a reveal's own images excepted) needs an approved row, and no image
    file may appear twice, so renaming an asset cannot skip the checks."""
    if not sb or not sb.get("approved") or not isinstance(data, dict):
        return []
    rows = [r for r in sb.get("rows") or [] if r.get("asset")]
    if not rows:
        return []
    images = [i for i in data.get("images") or [] if isinstance(i, dict)]
    imgs = {}
    faults = []
    for i in images:
        f = i.get("file")
        if f in imgs:
            faults.append(f"{f}: the image file appears more than once in the shotlist.")
        imgs.setdefault(f, i)
    reveal = set()
    for sh in data.get("shots") or []:
        rv = sh.get("reveal") if isinstance(sh, dict) else None
        if isinstance(rv, dict):
            reveal.update(rv.get("assets") or [])
    assets = {r["asset"] for r in rows}
    for r in rows:
        if r["asset"] not in imgs:
            faults.append(f"{r['asset']}: the approved row has no image in the shotlist.")
    for f in imgs:
        if f not in assets and f not in reveal:
            faults.append(f"{f}: this image matches no approved row (renamed or extra).")
    pairs = [(r, imgs[r["asset"]]) for r in rows if r["asset"] in imgs]
    if not pairs:
        return faults
    chars, locs, objs = sb.get("characters"), sb.get("locations"), sb.get("objects")
    rv = sb.get("ref_versions")
    mrows = [r for r, _ in pairs]
    names = [r["asset"] for r in mrows]
    by_n = {n: {"prompt": str(i.get("prompt") or "")} for n, (_, i) in enumerate(pairs, 1)}
    refs = [list(i.get("refs") or []) for _, i in pairs]
    faults += consistency_faults(mrows, names, by_n, chars, refs)
    style = str(data.get("style") or "")
    faults += context_faults(mrows, names, by_n, chars, objs, refs, style)
    faults += version_faults(mrows, names, chars, rv)
    faults += record_faults(mrows, names, by_n, chars, rv, locs, style)
    for r, i in pairs:
        want = expected_refs(r, chars, locs, objs, rv)
        have = list(i.get("refs") or [])
        missing = [x for x in want if x not in have]
        if missing:
            faults.append(f"{r['asset']}: the approved maps attach {', '.join(missing)} to this "
                          f"row and the shotlist image does not carry it.")
        # a place or person the row does not have (a kitchen reference on a pharmacy row).
        # Only OBJ_ may be extra: the prompt writer adds those on its own (final_refs).
        extra = [x for x in have if x not in want and str(x).startswith(("BG_", "CH_"))]
        if extra:
            faults.append(f"{r['asset']}: the shotlist image carries {', '.join(extra)}, which the "
                          f"approved maps do not attach to this row (place: "
                          f"{(r.get('where') or 'none').strip()}; people: "
                          f"{', '.join(people(r)) or 'none'}). Remove it, or correct the row.")
    return faults



def duplicate_image_faults(sb: dict | None, image_dir) -> list[str]:
    """Image files that are byte-for-byte the same but assigned to different assets, for a
    person to review. The same people in the same place do NOT make a reuse intentional (one
    shot signs the document, another photographs it): identical bytes are accepted silently
    only when both assets are rows with the same approved scene (people, place, objects,
    action, type, framing, layout, positions and counts). Any other pair, or an asset the
    storyboard does not know, is reported with what differs. Nothing is deleted or
    regenerated."""
    d = Path(image_dir)
    if not d.is_dir():
        return []
    by_row = {r.get("asset"): r for r in (sb or {}).get("rows") or [] if r.get("asset")}
    groups: dict = {}
    for p in sorted(d.iterdir()):
        if not p.is_file() or p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
            continue
        try:
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            continue
        groups.setdefault(digest, []).append(p.name)

    def scene(r):
        return {"people": sorted(w.lower() for w in people(r)),
                "place": (r.get("where") or "").strip().lower(),
                "objects": sorted(o.lower() for o in r.get("objects") or []),
                "action": re.sub(r"\s+", " ", str(r.get("action") or "")).strip().lower(),
                "type": r.get("type"), "framing": str(r.get("framing") or "").lower(),
                "layout": str(r.get("layout") or "").lower(),
                "positions": str(r.get("positions") or "").lower(),
                "counts": str(r.get("counts") or "").lower()}
    out = []
    for names in groups.values():
        if len(names) < 2:
            continue
        rows = [by_row.get(n) for n in names]
        unknown = [n for n, r in zip(names, rows) if r is None]
        if unknown:
            why = "no approved row for " + ", ".join(unknown)
        else:
            sc = [scene(r) for r in rows]
            diff = sorted({k for s_ in sc[1:] for k in s_ if s_[k] != sc[0][k]})
            if not diff:
                continue
            why = "the rows differ in " + ", ".join(diff)
        out.append(f"{', '.join(names)}: identical image files assigned to different assets "
                   f"({why}). Compare the picture with each asset's cues before keeping it; "
                   f"nothing was deleted or regenerated.")
    return out


def prompt_fingerprint(rows, narrations, style: str, row_refs, ref_defs=None, bible: str = "",
                       judge: str = "") -> str:
    """What a saved prompt candidate was written FROM: the approved rows (every optional
    note included), the narration each row covers, the style and the bible, the references
    attached to each row and what each reference shows, and whether a review is set. A saved
    candidate is reused only while all of it is the same."""
    key = json.dumps([rows, list(narrations or []), style, bible, row_refs,
                      dict(ref_defs or {}), judge], ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def refresh_reviewed(sb: dict, data: dict) -> dict:
    """Which stale rows may have their fingerprint refreshed: a row whose saved prompt and
    attached references pass every check against the approved row. Nothing is written here.
    {"refresh": [asset...], "held": {asset: [fault...]}, "compiled": {...},
     "compiled_refs": {...}} - `compiled` and `compiled_refs` are the NEW values (the old ones
    for rows that stay stale). A row that fails stays stale, so a mismatch is never hidden."""
    stale = set(out_of_date(sb))
    compiled = dict(sb.get("compiled") or {})
    recorded = dict(sb.get("compiled_refs") or {})
    chars, locs, objs = sb.get("characters"), sb.get("locations"), sb.get("objects")
    rv = sb.get("ref_versions")
    snap = dict(sb.get("compiled_fields") or {})
    faults = shotlist_context_faults(dict(sb, approved=True), data)
    by_asset: dict = {}
    for f in faults:
        by_asset.setdefault(f.split(":", 1)[0], []).append(f)
    imgs = {i.get("file"): i for i in (data or {}).get("images") or [] if isinstance(i, dict)}
    refresh, held = [], {}
    for r in sb.get("rows") or []:
        a = r.get("asset")
        if a not in stale:
            continue
        changed = ([k for k in changed_fields(r, snap[a]) if k not in NOTE_ONLY_FIELDS]
                   if a in snap else [])
        if a not in imgs:
            held[a] = [f"{a}: the shotlist has no image for this row."]
        elif changed:
            # the record changed after the prompt was written: the saved prompt cannot be
            # accepted as written for the new record just because it passes the phrase checks
            held[a] = [f"{a}: the row's {', '.join(changed)} changed after its prompt was "
                       "written, so the prompt is not accepted as it stands. Write the prompt "
                       "again for this row (the prompt stage)."]
        elif by_asset.get(a):
            held[a] = by_asset[a]
        else:
            refresh.append(a)
            compiled[a] = row_hash(r)
            if a in snap:
                snap[a] = field_hashes(r)
            if a in recorded or sb.get("compiled_refs") is not None:
                recorded[a] = expected_refs(r, chars, locs, objs, rv)
    return {"refresh": refresh, "held": held, "compiled": compiled, "compiled_refs": recorded,
            "compiled_fields": snap}


def write_fingerprints(pdir, compiled: dict, compiled_refs: dict, compiled_fields=None) -> bool:
    """Store refreshed fingerprints and nothing else (rows, maps and prompts stay as they
    are). False when the storyboard file cannot be read."""
    def apply(d):
        d["compiled"] = dict(compiled)
        d["compiled_refs"] = dict(compiled_refs)
        if compiled_fields:
            d["compiled_fields"] = dict(compiled_fields)
    return _rw(pdir, apply)



PROMPT_REVIEW_CRITERIA = (
    "You are an independent reviewer of finished image prompts. Each item below gives the "
    "APPROVED row (who, where, objects, status, action, refs), the narration it covers and "
    "the prompt that was written for it. Judge ONLY whether the prompt shows the right "
    "thing, not its style or wording taste. Check, for every row:\n"
    "1. WHO DOES WHAT: the person who performs the row's action in the prompt is the person "
    "the row (and narration) gives it to, and the person who receives it receives it. Flag any "
    "reversed or swapped roles, or an action handed to someone else in the frame.\n"
    "2. OWNERSHIP AND HOLDING: each object belongs to and is held or worn by the right person "
    "and is where the narration puts it (in a pocket, on the table, in a hand). A reference "
    "made for one person's object must not stand for another person's object of the same kind.\n"
    "3. NAMES AND REFERENCES: every name in the prompt, its reference tag and the reference "
    "attached belong to the same person; nobody is named or shown who the row does not place "
    "in the shot.\n"
    "4. CONTINUITY: rows that follow each other in the same scene keep the same clothing, "
    "seating sides, positions, props, quantities and room; each item carries the previous "
    "row's prompt when it is in the same place, and the row's own `positions`, `counts` and "
    "`continuity`. Flag a row that drops or changes them without the narration saying so.\n"
    "5. FIT: nothing in the prompt contradicts the narration, the approved row, the style, the "
    "character bible or the channel rules given below.\n"
    "6. REFERENCE FIT: each attached reference's definition (REFERENCE DEFINITIONS below) must "
    "match how the prompt uses it: the person's age or version at that moment of the story, "
    "an object's state (new or worn, whole or torn), a place's interior or exterior. Flag a "
    "reference that shows a different age, state or version than the prompt and narration "
    "need.\n"
    "7. DECLARED AND SHOWN: the prompt shows every person in the row's `who` and `screens` and "
    "every listed object, and no recurring person or object the row does not list. A person "
    "who is only in a photo or on a screen (`screens`) is drawn only inside that screen, "
    "never in the room. A person who is only mentioned is not shown.\n"
    "8. OWNER AND SIDE: an object named with an owner (\"Marisol's phone\") is the owner's, "
    "never another person's of the same kind; sides and counts match `positions` and "
    "`counts`.\n"
    "9. FURNITURE LAYOUT: when a row has `layout`, the prompt keeps exactly that room: the "
    "same number of tables, desks and counters, standing where `layout` puts them, chairs "
    "where it puts them, staff and customers on their own sides of a single counter, a "
    "straight counter staying straight (no return or extension into the aisle). Flag a "
    "second or extra table or desk, a foreground surface added in front of the one in the "
    "room's reference, a furniture arrangement that differs from the row before in the same "
    "place, people whose seat, knees or feet do not fit the table, and props out of reach or "
    "not resting on the working surface. You read text only: say what the prompt promises, "
    "never that a picture is geometrically correct.\n"
    "10. FRAMING FOLLOWS THE INFORMATION: " + FRAMING_RULE + " Flag a wide or establishing "
    "composition (the whole room, a long view, a crowd of furniture or background) for a row "
    "whose action, face or prop is the point and where the environment, the distance or the "
    "spatial relationship is not needed to understand it; fix: a medium close-up or "
    "close-up that names the face, the action and the prop. Do not flag a wide shot the row's "
    "`framing` asks for or one the narration needs (an arrival, a distance, who stands where).\n"
    "11. PERSON VERSION: when PERSON VERSIONS is given below, the version a row shows is the "
    "one its `versions` names, else the one whose `when` fits its `status` (remembered = past, "
    "actual = present). The age, build and clothes the prompt gives a person, and the reference "
    "attached, must be that version's. Say which person, which version the row needs and what "
    "the prompt shows instead.\n"
    "12. OBJECT STATE AND DEVICE ORIENTATION: every entry of the row's `states` is shown once, "
    "as written, on that object; a phone, laptop or tablet has ONE orientation (screen toward "
    "the viewer, or turned away); an object has one state (open or closed, not both); an "
    "owned object (\"Marisol's phone\") keeps its owner. A state is placement: it never "
    "needs its own reference.\n"
    "13. ONE INSTRUCTION: the prompt is sent right after the CHANNEL VISUAL STYLE, as one text. "
    "Flag a prompt that contradicts itself or that style (two places, two ages for one person, "
    "an object in two states, a wide shot and a close-up of the same subject). Do not flag "
    "`positions` or sides here. For every fault name the row, the exact words and the row "
    "field they disagree with.\n"
    "Do not fault style, length or phrasing. Reply with ONE ```json block: {\"pass\": true|false, "
    "\"faults\": [{\"n\": ROW_NUMBER, \"problem\": \"what is wrong\", \"fix\": \"the "
    "corrected detail\"}]}. \"faults\" is empty when every row is right; \"pass\" is true only "
    "then.")


def row_context(r: dict, n: int, narration: str, ref_names=None) -> dict:
    """ONE description of an approved row, used by the prompt writer, the reviewer and the
    exports, so every reader gets the same facts: who, where, objects, status, action, type,
    motion, and every optional note (framing, continuity, positions, counts, screens)."""
    item = {"n": n, "narration": narration, "who": r.get("who") or [],
            "where": r.get("where") or "", "objects": r.get("objects") or [],
            "status": r.get("status"), "action": r.get("action"),
            "type": r.get("type") or "SCN"}
    if r.get("motion"):
        item["motion"] = r["motion"]
    for k in TEXT_OPTIONAL + LIST_OPTIONAL:
        if r.get(k):
            item[k] = r[k]
    if ref_names is not None:
        item["refs"] = ref_names
    return item


def ref_definitions_block(ref_defs, wanted=None) -> str:
    """REFERENCE DEFINITIONS: what each reference image shows (its refPrompts), for the
    references in use. "" when there are none."""
    defs = {k: str(v).strip() for k, v in (ref_defs or {}).items()
            if isinstance(v, str) and v.strip() and (wanted is None or k in wanted)}
    if not defs:
        return ""
    return ("\n\nREFERENCE DEFINITIONS (what each attached reference image shows):\n"
            + "\n".join(f"- {k}: {defs[k]}" for k in sorted(defs)))


def prompt_review_prompt(rows, ranges, cues, names, by_n, row_refs=None,
                         channel_context: str = "", style: str = "", bible: str = "",
                         ref_defs=None, ref_versions=None) -> str:
    """The independent review of finished prompts: the approved rows next to what was
    written, so the reviewer can see who does what to whom. The writer's own checks are
    not shown to it. The reviewer gets the same context as the writer (every approved note,
    the style, the bible, the reference definitions) and the previous row's prompt when the
    two rows share a place, so a side or a count that changed is visible."""
    lines = []
    used: set = set()
    for n, r in enumerate(rows, 1):
        narr = " ".join(c["text"] for c in cues
                        if ranges[n - 1][0] <= int(c["index"]) <= ranges[n - 1][1])
        item = row_context(r, n, narr, row_refs[n - 1] if row_refs else None)
        item = {"n": n, "asset": names[n - 1], **{k: v for k, v in item.items() if k != "n"}}
        if row_refs:
            used.update(row_refs[n - 1])
        if n > 1 and (r.get("where") or "").strip().lower() == (rows[n - 2].get("where") or "").strip().lower():
            item["previous_prompt"] = (by_n.get(n - 1) or {}).get("prompt", "")
        item["prompt"] = (by_n.get(n) or {}).get("prompt", "")
        lines.append(json.dumps(item, ensure_ascii=False))
    ctx = ("\n\nCHANNEL RULES:\n" + channel_context.strip()) if channel_context.strip() else ""
    if (style or "").strip():
        ctx += "\n\nCHANNEL VISUAL STYLE:\n" + style.strip()
    if (bible or "").strip():
        ctx += "\n\nCHARACTER / REFERENCE BIBLE:\n" + bible.strip()
    ctx += ref_definitions_block(ref_defs, used if row_refs else None)
    if ref_versions:
        ctx += ("\n\nPERSON VERSIONS (reference: when it is shown, age):\n"
                + "\n".join(f"- {k}: {v.get('when')}" + (f", age {v['age']}" if v.get("age") else "")
                            for k, v in sorted(ref_versions.items())
                            if not row_refs or k in used))
    return PROMPT_REVIEW_CRITERIA + ctx + "\n\nROWS:\n" + "\n".join(lines) + "\n"


def review_faults(verdict: dict, names) -> list[str]:
    """The reviewer's faults as strings that start with the asset name, so the existing
    per-row correction finds the rows to rewrite."""
    out = []
    for f in verdict.get("faults") or []:
        if isinstance(f, dict):
            try:
                n = int(f.get("n"))
            except (TypeError, ValueError):
                n = 0
            who = names[n - 1] if 1 <= n <= len(names) else "review"
            text = str(f.get("problem") or "").strip()
            fix = str(f.get("fix") or "").strip()
            out.append(f"{who}: {text}" + (f" Fix: {fix}" if fix else ""))
        elif str(f).strip():
            out.append(f"review: {str(f).strip()}")
    return out


def prompts_prompt(rows: list[dict], ranges, cues, style: str, bible: str,
                   channel_context: str = "", refs_note: str = "",
                   ref_budget: int = 0, row_refs=None, ref_defs=None) -> str:
    """Prompts for an APPROVED storyboard. The casting, place, status and action of
    every row are decisions already taken."""
    from . import studio as _studio
    room = _studio.FLOWBATCH_MAX_PROMPT_CHARS - (len(style) + 1 if (style or "").strip() else 0)
    budget_note = (f"Style plus prompt must fit {_studio.FLOWBATCH_MAX_PROMPT_CHARS} characters, "
                   f"so each prompt is at most {room} characters.")
    by = {int(c["index"]): c.get("text", "") for c in cues}
    lines = []
    for n, (r, (a, z)) in enumerate(zip(rows, ranges), 1):
        narr = " ".join(by.get(c, "") for c in range(a, z + 1)).strip()
        lines.append(json.dumps(
            row_context(r, n, narr, row_refs[n - 1] if row_refs else None),
            ensure_ascii=False))
    blocks = [
        "A person has APPROVED the storyboard below. Write the finished image PROMPT for "
        "every row. Do not change who is in a row, where it is, its status or its action: "
        "describe exactly that moment. Do not add people, places, props or actions that the "
        "row does not have; do not merge, split or reorder rows.",
        "EACH PROMPT:\n"
        "- The one thing the viewer sees, who is in it (by name), the place, the composition. "
        f"{budget_note}\n"
        "- Names every character in the row's `who` and shows the row's `where`.\n"
        "- Shows every object in the row's `objects` (it is part of the approved row, with its "
        "own look, owner and state from the narration) and adds no other recurring object.\n"
        "- When the row has `refs`, writes each ref's exact name in parentheses right after the "
        "words that describe it, e.g. Name (CH_NAME), the place (BG_PLACE), the item "
        "(OBJ_ITEM); a ref is never left unnamed and no other name is written.\n"
        "- Optional `continues`: when the narration keeps the SAME people in the SAME place and "
        "arrangement as an earlier row (still seated at the same table, still standing at the "
        "same counter), give that earlier row's `n` so people do not swap sides or posture. Use "
        "it only then (most rows omit it), point at the first row of the run, never at a row "
        "that itself continues, and still state each person's side of the frame in words.\n"
        "- When the row has `framing`, composes the shot that way; when it has `continuity`, "
        "keeps what it says the same as the row before (each person on the same side, the same "
        "posture and objects in the same place). Both are part of the approved row: do not "
        "add, drop or contradict them.\n"
        "- When the row has `positions` (who or what stands or sits on which side), writes "
        "each person's and prop's side in words next to its name, exactly as given; when it has `counts` "
        "(how many of a thing), writes that number in front of the thing. Never a different "
        "side or number, and the same wording as the row before when it is the same place.\n"
        "- When the row has `states` (an object's temporary state, for example \"Joe's phone: face "
        "down\"), writes each state once, in words next to that object, exactly as given. A "
        "phone, laptop or tablet has ONE orientation in the prompt: never describe it two ways "
        "(face up and the back toward the viewer). A state is placement, not a new object.\n"
        "- When the row has `layout`, writes ONE short sentence in the prompt that states that "
        "room: the number of tables, desks or counters and where they stand, where the chairs "
        "are, which side is staff and which customers. Describe the arrangement you want; do "
        "not list what to avoid. A table or desk shown in the place's reference image is the "
        "same, only table: a closer shot shows more of it and never adds a second one. A "
        "straight counter stays straight. People sit at the table's height with their feet "
        "supported and knees clear; props rest on that same surface within reach. Keep the "
        "same furniture count and positions as the row before in the same place.\n"
        "- When the row has `screens`, those people appear ONLY inside the phone, laptop or "
        "photo that the row shows, never standing in the room; name each next to its "
        "reference like any other person.\n"
        "- An object with an owner in its name (\"Marisol's phone\") is that owner's: never "
        "give it to someone else, and do not use another owner's reference for it.\n"
        "- A reference's definition (REFERENCE DEFINITIONS below, when given) is what it shows: "
        "write what the story needs at that moment (age, state, condition) consistent with it, "
        "and never describe the person or object differently from their reference.\n"
        "- Frames the shot by the row's `type`: CU opens with \"Close-up of\" and is framed close "
        "on the face, hands or key object (the place still shows behind it); SCN is framed by "
        "the rule below and does not open with a plain, tight or extreme close-up; INF, CMP, "
        "PROC, HYB and OVR keep their own diagram, comparison or overview framing.\n"
        "- " + FRAMING_RULE + " Write a wide shot only when the row's `framing` asks for one or "
        "the narration needs the room, the distance or the spatial relationship to be seen. "
        "Otherwise open an SCN prompt with \"Medium close-up of\" and say explicitly what is in "
        "frame: the face (expression), the action and the relevant prop; the place appears only "
        "as the part of the reference that sits behind them (its named furniture stays where "
        "the reference puts it). Do not describe the whole room.\n"
        "- Shows the status correctly: `actual` as happening; `remembered` as something that "
        "happened at an earlier time; `hypothetical`, `planned` and `imagined` show the "
        "described event itself (including a finished result if the narration describes one) "
        "as something that did not actually happen in the story.\n"
        "- Do NOT repeat the style (it is added separately). No commentary about the image. "
        "No readable text or numbers unless the channel text policy allows them.",
    ]
    if channel_context:
        blocks.insert(0, "CHANNEL RULES FOR THE PROMPTS:\n" + channel_context)
        blocks.insert(1, "PROMPT ADAPTER - the rules above are only those for writing a picture "
                      "(composition, text, content policy, references). The storyboard rows "
                      "below are approved and fixed: you only write the prompts.")
    if (style or "").strip():
        blocks.append("CHANNEL VISUAL STYLE:\n" + style.strip())
    if (bible or "").strip():
        blocks.append("CHARACTER / REFERENCE BIBLE:\n" + bible.strip())
    if refs_note:
        blocks.append(refs_note + (
            f"\nA reference description (refPrompts) must be at most {ref_budget} characters."
            if ref_budget else ""))
    defs_block = ref_definitions_block(
        ref_defs, {x for rr in (row_refs or []) for x in rr} if row_refs else None).strip()
    if defs_block:
        blocks.append(defs_block)
    blocks.append(
        "OUTPUT: ONE JSON object in ONE ```json block, as text in this chat, nothing after it:\n"
        '{"prompts": [{"n": 1, "prompt": "...", "refs": ["CH_NAME"], "continues": 0}]} '
        '(`continues` only on a row that keeps an earlier row\'s arrangement; omit it otherwise; '
        '`flag`, a short sentence, only where the narration and the approved row contradict) '
        '(plus top-level "refs" / "refPrompts" only for NEW references, as described above)\n'
        "`refs` lists only the reference images visible in that image, when the channel uses "
        "references. If you reach your output limit, stop after the last COMPLETE prompt; "
        'when I reply "continue", output ONLY the remaining prompts.')
    blocks.append("APPROVED STORYBOARD (one JSON row per line):\n" + "\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def parse_prompts(reply: str) -> tuple[dict[int, dict], dict]:
    """({n: {"prompt", "refs"?}}, {"refs": {...}, "refPrompts": {...}}) from a
    reply (possibly cut off); empty results when nothing complete is there."""
    obj = beatsmod._object_with(reply, "prompts")
    out: dict[int, dict] = {}
    if not obj:
        return out, {}
    for item in obj["prompts"]:
        if not isinstance(item, dict):
            continue
        try:
            n = int(item.get("n"))
        except (TypeError, ValueError):
            continue
        p = re.sub(r"\s+", " ", str(item.get("prompt") or "")).strip()
        if p:
            d = {"prompt": p}
            if isinstance(item.get("refs"), list):
                d["refs"] = [str(x) for x in item["refs"]]
            try:
                c = int(item.get("continues"))
            except (TypeError, ValueError):
                c = 0
            if c > 0:
                d["continues"] = c      # row number of the earlier row whose arrangement this keeps
            flag = re.sub(r"\s+", " ", str(item.get("flag") or "")).strip()
            if flag:
                d["flag"] = flag        # the writer saw the narration and the row disagree
            out[n] = d
    return out, beatsmod.metadata(obj)


# how a CU prompt must open: the framing phrase comes first ("Close-up of", "A tight
# close-up of", "Extreme close-up of", "Medium close-up of"); "a closed laptop" later in a
# wide shot is not a close-up
CLOSE_UP_OPENING = re.compile(r"\s*(?:an?\s+)?(?:(?:extreme|tight|medium)\s+)?close[- ]?up\b")
# an SCN row may open as a medium close-up (framing follows the information)
MEDIUM_CLOSE_OPENING = re.compile(r"\s*(?:an?\s+)?medium\s+close[- ]?up\b")


# words of a place name that say WHERE IN a place, not WHICH place: "pharmacy counter" and
# "kitchen counter" share "counter", so "counter" alone never shows either one
_GENERIC_PLACE_WORDS = frozenset((
    "counter", "table", "desk", "room", "area", "side", "corner", "front", "back", "floor",
    "wall", "inside", "outside", "near", "behind", "above", "below", "next", "with", "from",
    "that", "this", "into", "onto", "over", "area", "space", "zone", "part"))


def place_shown(where, low: str) -> bool:
    """True when the lower-cased prompt `low` shows the row's place. Whole words only
    ("counter" is not "countersunk"), and the words that name WHICH place count before the
    generic ones; a place made only of generic words falls back to all of its words."""
    words = re.findall(r"[a-z]{4,}", str(where or "").lower())
    if not words:
        return True
    key = [w for w in words if w not in _GENERIC_PLACE_WORDS] or words
    return any(re.search(r"\b" + re.escape(w) + r"(?:s|es)?\b", low) for w in key)


def consistency_faults(rows, names, prompts_by_n: dict[int, dict],
                       characters: dict | None = None, row_refs=None) -> list[str]:
    """Faults naming the asset: the prompt must keep the approved casting and place."""
    faults = []
    for n, (r, nm) in enumerate(zip(rows, names), 1):
        p = (prompts_by_n.get(n) or {}).get("prompt", "")
        if not p:
            faults.append(f"{nm}: no prompt was written for row {n}.")
            continue
        low = p.lower()
        miss = []
        for w in people(r):
            if w.lower() in low:
                continue
            groups = required_words(w, (characters or {}).get(w))
            if not all(any(re.search(r"\b" + re.escape(x) + r"s?\b", low) for x in g)
                       for g in groups):
                miss.append(w)
        if miss:
            faults.append(f"{nm}: the approved storyboard has {', '.join(miss)} in this image; "
                          f"the prompt must name them.")
        if not place_shown(r.get("where"), low):
            faults.append(f"{nm}: the approved place ({r['where']}) is not shown in the prompt.")
        typ = str(r.get("type") or "").upper()
        opens_close = bool(CLOSE_UP_OPENING.match(low))
        if typ == "CU" and not opens_close:
            faults.append(f"{nm}: this is a CU (close-up) image; the prompt must open with its "
                          f"framing, \"Close-up of ...\" (or extreme, tight or medium close-up).")
        elif typ == "SCN" and opens_close and not MEDIUM_CLOSE_OPENING.match(low):
            faults.append(f"{nm}: this is an SCN image, but the prompt opens as a close-up; "
                          f"open it as a medium close-up or wider, or make the row CU.")
        if row_refs:
            unnamed = [x for x in row_refs[n - 1] if f"({x})" not in p]
            if unnamed:
                faults.append(f"{nm}: the prompt must write each attached reference's name in "
                              f"parentheses right after the words describing it; missing: "
                              f"{', '.join(unnamed)}.")
            stray = sorted({x for x in re.findall(r"\(((?:CH|BG|OBJ)_[A-Z0-9_]+)\)", p)
                            if x not in row_refs[n - 1]})
            if stray:
                faults.append(f"{nm}: the prompt names reference(s) that are not attached to "
                              f"this image: {', '.join(stray)}. Remove the name, or add the "
                              f"reference to this row's refs.")
        c = (prompts_by_n.get(n) or {}).get("continues")
        if c:
            if not (1 <= int(c) < n):
                faults.append(f"{nm}: \"continues\" must be the number of an EARLIER row, not {c}.")
            elif (prompts_by_n.get(int(c)) or {}).get("continues"):
                faults.append(f"{nm}: \"continues\" {c} itself continues another row; point at the "
                              f"first row of the run.")
    return faults


def accept_corrections(fixed: dict, targeted, meta: dict | None = None,
                       known_defs: dict | None = None) -> tuple[dict, list[int], dict]:
    """What a correction reply may change. A correction names the rows it was asked about:
    an entry for any other row is dropped (its prompt, refs and flags stay as they were), and
    a reference definition the reply restates is not allowed to replace the one already in
    use. Returns (accepted entries, the row numbers dropped, accepted metadata)."""
    want = {int(n) for n in targeted}
    accepted = {n: v for n, v in (fixed or {}).items() if n in want}
    dropped = sorted(n for n in (fixed or {}) if n not in want)
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (meta or {}).items()}
    if isinstance(out.get("refPrompts"), dict):
        have = known_defs or {}
        out["refPrompts"] = {k: v for k, v in out["refPrompts"].items() if k not in have}
    return accepted, dropped, out


def name_refs(prompt: str, row: dict, refs, characters: dict | None = None,
              locations: dict | None = None, objects: dict | None = None) -> str:
    """The prompt with each of the row's refs written in parentheses after the first words
    that describe it ("Name (CH_NAME)", "the place (BG_PLACE)", "the item
    (OBJ_ITEM)"). A ref already named, or whose subject the prompt never mentions, is left
    as it is (consistency_faults then reports the missing ones)."""
    out = prompt
    todo = list(refs or [])

    def put(pattern: str, ref: str) -> None:
        nonlocal out
        if ref not in todo or f"({ref})" in out:
            return
        m = re.search(pattern, out, re.I)
        if m:
            out = out[:m.end()] + f" ({ref})" + out[m.end():]

    for w in people(row):
        crefs = [x for x in ((characters or {}).get(w) or []) if x in todo]
        if not crefs:
            continue
        groups = required_words(w, crefs)
        for i, ref in enumerate(crefs):
            if len(groups) == len(crefs):
                words = groups[i]
            elif i == 0:
                words = groups[0]
            else:
                continue
            if i == 0 and len(crefs) == 1 and w.lower() in out.lower():
                pat = r"\b" + re.escape(w) + r"\b"
            else:
                pat = r"\b(?:" + "|".join(re.escape(x) for x in sorted(words, key=len, reverse=True)) + r")\b"
            put(pat, ref)
    where = (row.get("where") or "").strip()
    bg = ((locations or {}).get(where) or "").strip()
    if bg and where:
        tail = re.findall(r"[a-z]{3,}", where.lower())
        put(r"\b" + re.escape(where) + r"\b" if where.lower() in out.lower()
            else (r"\b" + re.escape(tail[-1]) + r"\b" if tail else r"$^"), bg)
    for o in row.get("objects") or []:
        ref = ((objects or {}).get(o) or "").strip()
        if ref:
            put(r"\b" + re.escape(o) + r"\b", ref)
    for ref in todo:                  # an OBJ_ the writer added: named by its own words
        if ref.startswith("OBJ_") and f"({ref})" not in out:
            words = [w.lower() for w in ref[4:].split("_") if w and not w.isdigit()]
            if words:
                put(r"\b" + r"\s+".join(map(re.escape, words)) + r"\b", ref)
                put(r"\b" + re.escape(words[-1]) + r"\b", ref)
    return out


# ---- reference maps: who -> character refs, where -> background ref ---------------------

MIN_PLACE_ROWS = 3        # a place shown this often is offered as a background reference (the reviewer and the briefs say 3 too)
MIN_OBJECT_ROWS = 3       # an object shown in this many rows (or more) needs a reference
_ROLE_WORDS = {"parents": ("FATHER", "MOTHER"), "parent": ("PARENT",)}


def _slug(text: str) -> str:
    text = re.sub(r"['\u2019]s\b", "", str(text))          # frieda's kitchen -> FRIEDA_KITCHEN
    return re.sub(r"[^A-Z0-9]+", "_", text.upper()).strip("_")


def default_character_refs(name: str, known=()) -> list[str]:
    """A first guess at the reference(s) of a character name, for the person to correct.
    Exact first-name matches keep their supplied ref; 'X's parents' becomes two refs."""
    known = set(known or ())
    n = " ".join(str(name).split())
    if not n:
        return []
    exact = f"CH_{_slug(n)}"
    if exact in known:
        return [exact]
    m = re.match(r"(?i)^(\w+)'s\s+(.+)$", n)
    if m:
        owner, role = m.group(1), m.group(2)
        words = [_slug(w) for w in role.split() if w]
        if words and words[-1].lower() in _ROLE_WORDS:
            lead = "_".join(words[:-1])
            return [f"CH_{_slug(owner)}_" + (lead + "_" if lead else "") + x
                    for x in _ROLE_WORDS[words[-1].lower()]]
        return [f"CH_{_slug(owner)}_{'_'.join(words)}"]
    return [exact]


def library_refs(pdir) -> dict[str, list[str]]:
    """{stem: [aliases]} of the reference images this production can use as they are: every
    supplied image in its refs\\ folder (not only the ones the story text suggests) with the
    aliases its catalog entry carries. {} when there is none or it cannot be read."""
    try:
        from . import refcatalog, studio
        names = studio.find_supplied_refs(Path(pdir), active_only=False)
        cat = refcatalog.catalog(pdir) if refcatalog.has_catalog(pdir) else {}
    except Exception:
        return {}
    out = {Path(f).stem: [] for f in names}
    for stem, entry in cat.items():
        if stem in out:
            out[stem] = [str(a) for a in (entry.get("aliases") or [])]
    return out


def _norm_words(text: str) -> list[str]:
    """Plain lower-case words, a possessive and a plural folded away: "Sam's apartments"
    and "joes apartment" give the same list."""
    text = re.sub(r"['\u2019]s\b", "s", str(text).lower())
    words = [w for w in re.findall(r"[a-z0-9]+", text) if w not in ("the", "a", "an")]
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words]


def match_library(kind: str, name: str, library) -> str:
    """The library stem (CH_/BG_/OBJ_ + kind) that IS this name, or "". Only unmistakable
    matches count: the same words in any order, an alias of the entry, or a single compound
    word that ends in the entry's one word ("bookshelf" is OBJ_SHELF). Two candidates are
    no match at all - the person decides then."""
    words = _norm_words(name)
    if not words or not library:
        return ""
    prefix = kind.upper() + "_"
    found: list[str] = []
    for stem, aliases in library.items():
        if not stem.startswith(prefix):
            continue
        toks = _norm_words(stem[len(prefix):].replace("_", " "))
        hit = sorted(toks) == sorted(words) or any(
            sorted(_norm_words(a)) == sorted(words) for a in aliases or [])
        if not hit and len(words) == 1 and len(toks) == 1 and len(toks[0]) >= 4 \
                and words[0].endswith(toks[0]):
            hit = True
        if hit:
            found.append(stem)
    return found[0] if len(found) == 1 else ""


def sync_characters(rows, current=None, known=(), library=None) -> dict:
    """{who-name: [CH_ref, ...]} for every name in the rows. Entries the person already
    set are kept as they are (an empty list means: no reference for that character). A name
    that is a supplied library character (or one of its aliases) gets that image."""
    cur = {k: list(v) for k, v in (current or {}).items() if isinstance(v, (list, tuple))}
    out: dict = {}
    for r in rows:
        for w in people(r):
            if w not in out:
                if w in cur:
                    out[w] = cur[w]
                else:
                    lib = match_library("CH", w, library)
                    out[w] = [lib] if lib else default_character_refs(w, known)
    return out


def sync_locations(rows, current=None, library=None) -> dict:
    """{where: BG_id or ""} for every place in the rows. A place shown in at least
    MIN_PLACE_ROWS rows gets a suggested id, and a place that is a supplied library
    background gets that image however few rows show it; the person edits, merges (same id
    for two spellings) or clears it."""
    cur = dict(current or {})
    count: dict = {}
    for r in rows:
        w = (r.get("where") or "").strip()
        if w:
            count[w] = count.get(w, 0) + 1
    out: dict = {}
    for w, n in count.items():
        if w in cur:
            out[w] = str(cur[w] or "")
        else:
            out[w] = match_library("BG", w, library) or (
                f"BG_{_slug(w)}" if n >= MIN_PLACE_ROWS else "")
    return out


def sync_objects(rows, current=None, library=None) -> dict:
    """{object name: OBJ_id or ""} for every object listed in the rows. An object shown
    in MIN_OBJECT_ROWS or more rows gets an OBJ_ reference (so it looks the same each
    time), and an object that is a supplied library image gets that image however few rows
    show it; the rest get none unless the person set one. The person edits, merges or
    clears entries; what they set is kept."""
    cur = dict(current or {})
    count: dict = {}
    for r in rows:
        for o in r.get("objects") or []:
            count[o] = count.get(o, 0) + 1
    out: dict = {}
    for o, n in count.items():
        if o in cur:
            out[o] = str(cur[o] or "")
        elif match_library("OBJ", o, library):
            out[o] = match_library("OBJ", o, library)
        elif n >= MIN_OBJECT_ROWS:
            slug = _slug(o)
            out[o] = slug if slug.startswith("OBJ_") else f"OBJ_{slug}"
        else:
            out[o] = ""
    return out


def apply_object_map(form: dict):
    """{object name: OBJ_id} from the Review page form, or None when the form has no
    objects table."""
    names = [k for k in form if re.fullmatch(r"obj_name_\d+", k)]
    if not names:
        return None
    out = {}
    for k in sorted(names, key=lambda x: int(x.rsplit("_", 1)[1])):
        i = k.rsplit("_", 1)[1]
        ref = str(form.get(f"obj_id_{i}", "")).strip()
        if ref:
            slug = _slug(ref)
            ref = slug if slug.startswith("OBJ_") else f"OBJ_{slug}"
        out[str(form[k])] = ref
    return out


def apply_maps(form: dict):
    """(characters, locations) from the Review page form, or (None, None) when the form
    carries neither table. Names are tidied into CH_ / BG_ form."""
    chars, locs = None, None
    names = [k for k in form if re.fullmatch(r"char_name_\d+", k)]
    if names:
        chars = {}
        for k in sorted(names, key=lambda x: int(x.rsplit("_", 1)[1])):
            i = k.rsplit("_", 1)[1]
            refs = []
            for part in str(form.get(f"char_refs_{i}", "")).split(","):
                part = part.strip()
                if not part:
                    continue
                slug = _slug(part)
                ref = slug if slug.startswith(("CH_", "OBJ_")) else f"CH_{slug}"
                if ref not in refs:
                    refs.append(ref)
            chars[str(form[k])] = refs
    places = [k for k in form if re.fullmatch(r"loc_where_\d+", k)]
    if places:
        locs = {}
        for k in places:
            i = k.rsplit("_", 1)[1]
            bg = str(form.get(f"loc_id_{i}", "")).strip()
            if bg:
                slug = _slug(bg)
                bg = slug if slug.startswith("BG_") else f"BG_{slug}"
            locs[str(form[k])] = bg
    return chars, locs


VERSION_WHEN = ("past", "present", "any")
# the story time a row's status puts its people in; other statuses (planned, hypothetical,
# imagined) say nothing about which age is shown
_WHEN_OF_STATUS = {"remembered": "past", "actual": "present"}


def clean_ref_versions(raw) -> dict:
    """{ref: {"when": "past"|"present"|"any", "age": "15"}} from the reviewed metadata. Only
    references that say what version they are belong here."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for ref, v in raw.items():
        ref = str(ref).strip()
        if not ref or not isinstance(v, dict):
            continue
        when = str(v.get("when") or "any").strip().lower()
        if when not in VERSION_WHEN:
            when = "any"
        entry = {"when": when}
        age = re.sub(r"\s+", " ", str(v.get("age") or "")).strip()
        if age:
            entry["age"] = age
        out[ref] = entry
    return out


def parse_versions(text) -> dict:
    """{"joe": "CH_JOE_TEEN"} from a row's `versions` ("Joe: CH_JOE_TEEN; Hazel: CH_HAZEL_OLD")."""
    out: dict = {}
    for part in re.split(r"[;\n]", str(text or "")):
        m = re.match(r"\s*([^:=]+?)\s*[:=]\s*((?:CH|OBJ)_[A-Za-z0-9_]+)\s*\.?\s*$", part, re.I)
        if m:
            out[m.group(1).strip().lower()] = m.group(2).upper()
    return out


def format_ref_versions(refs, ref_versions) -> str:
    """The metadata of these references as the Review page shows it: "CH_JOE_TEEN: past, 15"."""
    parts = []
    for ref in refs or []:
        m = (ref_versions or {}).get(ref)
        if m:
            parts.append(f"{ref}: {m['when']}" + (f", {m['age']}" if m.get("age") else ""))
    return "; ".join(parts)


def parse_ref_versions(text) -> dict:
    """{ref: {"when", "age"}} from "CH_JOE_TEEN: past, 15; CH_JOE_ADULT: present, 40". The
    time is past, present or any; the age is free text and optional."""
    raw: dict = {}
    for part in re.split(r"[;\n]", str(text or "")):
        m = re.match(r"\s*((?:CH|OBJ)_[A-Za-z0-9_]+)\s*[:=]\s*([A-Za-z]+)\s*(?:[,\s]\s*(.+?))?\s*$", part)
        if m:
            raw[m.group(1).upper()] = {"when": m.group(2), "age": m.group(3) or ""}
    return clean_ref_versions(raw)


def apply_ref_versions(form: dict):
    """The version metadata from the Review page form, or None when the form carries no
    version cell (nothing is changed then)."""
    keys = [k for k in form if re.fullmatch(r"ver_\d+", k)]
    if not keys:
        return None
    out: dict = {}
    for k in sorted(keys, key=lambda x: int(x.split("_")[1])):
        out.update(parse_ref_versions(form[k]))
    return out


def person_refs(row: dict, name: str, refs, ref_versions=None) -> tuple[list[str], str]:
    """(the references of this person that THIS row attaches, a problem or ""). A reference
    without version metadata is always attached, as before. Of those WITH metadata (the age or
    period versions) exactly one is attached: the one the row names in `versions`, else the
    one whose `when` matches the row's status (remembered = past, actual = present; "any"
    fits every row). The choice is never guessed from reference names: when no version, or
    more than one, fits, nothing of the versions is attached and the problem says why."""
    refs = [x for x in (refs or []) if x]
    meta = {x: (ref_versions or {})[x] for x in refs if x in (ref_versions or {})}
    if not meta:
        return refs, ""
    fixed = [x for x in refs if x not in meta]
    when = _WHEN_OF_STATUS.get(str(row.get("status") or "").lower())
    chosen = parse_versions(row.get("versions")).get(str(name).strip().lower())
    if chosen:
        if chosen not in meta:
            return fixed, (f"the row's versions name {chosen} for {name}, which is not one of "
                           f"{name}'s versions ({', '.join(meta)})")
        w = meta[chosen]["when"]
        if when and w not in ("any", when):
            return fixed, (f"the row is {row.get('status')} (story time: {when}) but its "
                           f"versions name {chosen}, a {w} version of {name}")
        return fixed + [chosen], ""
    fits = [x for x, m in meta.items() if when is None or m["when"] in ("any", when)]
    if len(fits) == 1:
        return fixed + fits, ""
    if not fits:
        return fixed, f"no version of {name} is marked {when}; name one in the row's versions"
    return fixed, (f"{len(fits)} versions of {name} fit this row ({', '.join(fits)}); name "
                   f"the one shown in the row's versions")


def version_faults(rows, names, characters, ref_versions=None) -> list[str]:
    """Rows whose person has age or period versions that cannot be resolved to one."""
    out = []
    for n, r in enumerate(rows):
        for w in people(r):
            _refs, problem = person_refs(r, w, (characters or {}).get(w) or [], ref_versions)
            if problem:
                out.append(f"{names[n]}: {problem}.")
    return out


def expected_refs(row: dict, characters: dict, locations: dict, objects: dict | None = None,
                  ref_versions: dict | None = None) -> list[str]:
    """The reference names the row's image must carry: its people, its place, then its
    recurring objects."""
    out: list[str] = []
    for w in people(row):
        for ref in person_refs(row, w, (characters or {}).get(w) or [], ref_versions)[0]:
            if ref and ref not in out:
                out.append(ref)
    bg = ((locations or {}).get((row.get("where") or "").strip()) or "").strip()
    if bg and bg not in out:
        out.append(bg)
    for o in row.get("objects") or []:
        ref = ((objects or {}).get(o) or "").strip()
        if ref and ref not in out:
            out.append(ref)
    return out


_SYNONYMS = {"mother": ("mom", "mum", "mama"), "father": ("dad", "papa"),
             "parents": ("mother", "father", "mom", "dad")}


def required_words(name: str, refs=None) -> list[set]:
    """What the prompt must contain to show this character: a list of word groups, EVERY
    group needing one of its words. A plain name needs the name; "Sam's mother" needs the
    role (mother / mom), not "Sam"; "Sam's parents" needs both a mother and a father (or
    the word parents); "clinic receptionist" needs receptionist, not "clinic"."""
    n = " ".join(str(name).split())
    m = re.match(r"(?i)^(\w+)['\u2019]s\s+(.+)$", n)
    words = re.findall(r"[a-z]+", (m.group(2) if m else n).lower())
    if not words:
        return [set()]
    head = words[-1]
    if head == "parents":
        have = {x.lower() for ref in (refs or []) for x in str(ref)[3:].split("_")}
        both = {"father", "mother"} <= have or not have & {"father", "mother"}
        if both:
            return [{"father", "dad", "parents", "parent"}, {"mother", "mom", "mum", "parents", "parent"}]
        return [{"parents", "parent"} | (have & {"father", "mother"})
                | {s for x in have & {"father", "mother"} for s in _SYNONYMS.get(x, ())}]
    group = {head, head.rstrip("s")} | set(_SYNONYMS.get(head, ()))
    return [group]


# ---- file -----------------------------------------------------------------------------

def path(pdir) -> Path:
    return Path(pdir) / FILE


def load(pdir) -> dict | None:
    p = path(pdir)
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return None
    return d if isinstance(d, dict) and isinstance(d.get("rows"), list) else None


def set_prompt_faults(pdir, faults) -> None:
    """Remember the problems of the last prompt run so the Review page can show which
    shot each belongs to. An empty list clears them."""
    p = path(pdir)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(d, dict):
        return
    d["prompt_faults"] = [str(f) for f in faults]
    p.write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def _rw(pdir, fn) -> bool:
    p = path(pdir)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(d, dict):
        return False
    fn(d)
    p.write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return True


def set_prompt_flags(pdir, flags) -> None:
    """Contradictions the prompt writer reported between the narration and an approved row.
    Each is {"asset": shot id, "hash": row_hash of the row as approved, "flag": text}.
    They hold the candidate shotlist back until the person resolves or acknowledges them."""
    clean = [{"id": str(f.get("id", "")), "hash": str(f.get("hash", "")),
              "flag": str(f.get("flag", "")), "key": str(f.get("key", ""))}
             for f in flags or []]
    _rw(pdir, lambda d: d.__setitem__("prompt_flags", clean))


def _norm(t) -> str:
    return re.sub(r"\s+", " ", str(t or "")).strip().lower()


def flag_key(row_id, row_version, narration, flag) -> str:
    """What an acknowledgement covers: this shot (its id in the storyboard, which exists
    before any prompt is compiled), this version of the row, the narration assigned to it
    and this exact contradiction. A different conflict, a changed row or other narration
    is a different key and needs a new review."""
    raw = json.dumps([str(row_id), str(row_version), _norm(narration), _norm(flag)],
                     ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def make_flag(row_id, row, narration, flag) -> dict:
    h = row_hash(row)
    return {"id": str(row_id), "hash": h, "flag": str(flag),
            "key": flag_key(row_id, h, narration, flag)}


def pending_flags(sb) -> list:
    """The stored writer flags that still hold the candidate back: not acknowledged (by
    key) and whose row, found by its storyboard id, is still the version that was flagged.
    A row edited since has been dealt with; the next prompt run checks it again."""
    ok = {str(a.get("key")) for a in (sb or {}).get("flags_ok") or []}
    rows = [r for r in (sb or {}).get("rows") or [] if isinstance(r, dict)]
    now = dict(zip(row_ids(rows), (row_hash(r) for r in rows)))
    return [f for f in (sb or {}).get("prompt_flags") or []
            if f.get("key") not in ok and now.get(f.get("id")) == f.get("hash")]


def acknowledge_flags(pdir) -> int:
    """The person has read the flagged contradictions and wants the prompts used as written
    (or has edited the row). Records them per (shot, row hash), so a changed row is asked
    about again. Returns how many were acknowledged."""
    n = [0]

    def go(d):
        ok = list(d.get("flags_ok") or [])
        have = {str(a.get("key")) for a in ok}
        for f in d.get("prompt_flags") or []:
            k = str(f.get("key"))
            if k and k not in have:
                ok.append({"key": k, "id": f.get("id"), "flag": f.get("flag")})
                have.add(k)
                n[0] += 1
        d["flags_ok"] = ok
    _rw(pdir, go)
    return n[0]


def prompt_faults_by_id(faults) -> tuple[dict, list]:
    """({shot id: [problem text]}, [problems without a shot id]) from the stored faults.
    A list fault ("14 images ...: S01_08_CU_ZI.png: CH_X; S02_01_SCN_ZO.png: CH_Y") is
    split so every shot gets its own line, headed by what the fault says."""
    id_re = re.compile(r"\bS\d{2}_\d{2}(?!\d)")
    by_id: dict = {}
    general: list = []
    for f in faults or []:
        f = str(f)
        first = id_re.search(f)
        if not first:
            general.append(f)
            continue
        header = f[:first.start()].strip().rstrip(":").strip()
        for seg in f[first.start():].split("; "):
            m = id_re.match(seg.strip())
            if not m:
                continue
            detail = re.sub(r"^\S+?:\s*", "", seg.strip(), count=1) if ":" in seg else ""
            text = " - ".join(x for x in (header[:110], detail) if x) or seg
            by_id.setdefault(m.group(0), []).append(text)
    return by_id, general


def save(pdir, rows, ranges, style="", faults=(), warnings=(), approved=False,
         compiled=None, characters=None, locations=None, objects=None,
         compiled_refs=None, ref_versions=None, compiled_fields=None) -> dict:
    """characters / locations: the reviewed reference maps. None keeps what the file
    already has; the maps are filled for any new who/where either way."""
    prev = load(pdir) or {}
    if characters is None:
        characters = prev.get("characters")
    if locations is None:
        locations = prev.get("locations")
    if objects is None:
        objects = prev.get("objects")
    if compiled_refs is None:
        compiled_refs = prev.get("compiled_refs")
    if ref_versions is None:
        ref_versions = prev.get("ref_versions")
    if compiled_fields is None:
        compiled_fields = prev.get("compiled_fields")
    ref_versions = clean_ref_versions(ref_versions)
    lib = library_refs(pdir)
    characters = sync_characters(rows, characters, library=lib)
    locations = sync_locations(rows, locations, library=lib)
    objects = sync_objects(rows, objects, library=lib)
    out_rows = []
    for r, (a, z) in zip(rows, ranges):
        d = dict(r)
        d["cues"] = (f"{a}" if a == z else f"{a}-{z}") if a else ""
        out_rows.append(d)
    data = {"style": style, "approved": bool(approved), "rows": out_rows,
            "faults": list(faults), "warnings": list(warnings),
            "compiled": dict(compiled or {}),
            "characters": characters, "locations": locations, "objects": objects,
            "compiled_refs": dict(compiled_refs or {}),
            "prompt_faults": list(prev.get("prompt_faults") or []),
            "prompt_flags": list(prev.get("prompt_flags") or []),
            "flags_ok": list(prev.get("flags_ok") or [])}
    if ref_versions:                  # only productions that use versions carry the key
        data["ref_versions"] = ref_versions
    if compiled_fields:               # per-field fingerprints of the rows' prompts
        data["compiled_fields"] = dict(compiled_fields)
    path(pdir).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n",
                          encoding="utf-8")
    return data


def apply_edits(rows: list[dict], form: dict) -> list[dict]:
    """New rows from edited cells. `form` maps "<field>_<n>" (n from 1) to text.
    Fields the form does not carry keep their value; a row never changes its
    optional shot fields (overlays, ai_motion...)."""
    out = []
    for n, r in enumerate(rows, 1):
        d = dict(r)
        for f in EDITABLE:
            key = f"{f}_{n}"
            if key not in form:
                continue
            v = form[key]
            if f in LIST_OPTIONAL:
                names_ = _names(v)
                if names_:
                    d[f] = names_
                else:
                    d.pop(f, None)
            elif f in ("who", "objects"):
                d[f] = _names(v)
            elif f == "status":
                d["status"] = clean_status(v)
            elif f == "scene":
                try:
                    d["scene"] = max(1, int(v))
                except (TypeError, ValueError):
                    pass
            elif f in ("type", "motion"):
                d[f] = str(v or "").strip().upper()
            elif f in TEXT_OPTIONAL + NOTE_ONLY:
                t = clean_optional(v)
                if t:
                    d[f] = t
                else:
                    d.pop(f, None)
            else:
                d[f] = re.sub(r"\s+", " ", str(v or "")).strip()
        if d.get("type") not in beatsmod.TYPE_CODES:
            d["type"] = "SCN"
        out.append(d)
    return out


def out_of_date(sb: dict) -> list[str]:
    """Assets whose row, or whose attached references (the reviewed maps), changed after
    their prompt was written. Storyboards written before references were recorded only
    compare the row."""
    compiled = sb.get("compiled") or {}
    recorded = sb.get("compiled_refs") or {}
    chars, locs, objs = sb.get("characters"), sb.get("locations"), sb.get("objects")
    rv = sb.get("ref_versions")
    out = []
    for r in sb.get("rows", []):
        a = r.get("asset")
        if a not in compiled:
            continue
        if compiled[a] != row_hash(r):
            out.append(a)
        elif a in recorded and list(recorded[a]) != expected_refs(r, chars, locs, objs, rv):
            out.append(a)
    return out


# ---- cut-off replies --------------------------------------------------------------------

def join_continuation(body: str, chunk: str, key: str, ident) -> str:
    """Join a 'continue' reply onto a cut-off JSON reply whose list is `key`.
    `ident(item)` is a hashable id of an entry (starts_with words, or n); an entry
    the writer repeats is kept once. Works like beats.join_continuation."""
    decoder = json.JSONDecoder()

    def parts(text):
        match = re.search(r'"' + re.escape(key) + r'"\s*:\s*\[', text)
        start = match.end() if match else 0
        prefix = text[:start] if match else ""
        items, pos = [], start
        while pos < len(text):
            while pos < len(text) and (text[pos].isspace() or text[pos] == ","):
                pos += 1
            if pos == len(text) or text[pos] == "]":
                return prefix, items, pos, pos < len(text)
            try:
                item, end = decoder.raw_decode(text, pos)
            except ValueError:
                return prefix, items, pos, False
            if not isinstance(item, dict):
                return prefix, items, pos, False
            items.append(item)
            pos = end
        return prefix, items, pos, False

    prefix, old, _, _ = parts(body)
    _, new, tail, closed = parts(chunk)
    if not prefix or not new:
        return body + "\n" + chunk
    anchor = ident(new[0])
    for i in range(len(old) - 1, -1, -1):
        if ident(old[i]) == anchor:
            old = old[:i]
            break
    merged = prefix + "\n" + ",\n".join(json.dumps(b, ensure_ascii=False) for b in old + new)
    if closed:
        return merged + chunk[tail:]
    return merged + ",\n" + chunk[tail:]


def row_ident(item) -> tuple:
    return tuple(beatsmod.tokens(str(item.get("starts_with", ""))))


def prompt_ident(item):
    return str(item.get("n"))
