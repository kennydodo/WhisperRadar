"""plan2 step 4a: the BREAKDOWN - the first planner step.

The planner (any model, webchat or a pasted chat - same prompt, same parser)
splits the narration into scenes and shots. It reads the script sentences with
their timing (from the SRT alignment, step 2); the SRT's own words never appear.

The same reply also says WHERE people are (named slots of the place) and HOW each
shot is framed (wide, medium, tight). Code owns what can be checked: coverage, ids,
holds, refs, slots, positions and framing. The model owns only what to show. Faults name exact ids, and a fix prompt carries only the faulty
items. Nothing here knows a story, a name, an age or a place.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

PLAN_DIR = "plan_v2"
BREAKDOWN_FILE = "breakdown.json"
DEFAULT_MIN_HOLD = 2.5
DEFAULT_MAX_HOLD = 12.0
CHUNK_SENTENCES = 60
ACTION_WARN_CHARS = 260
FRAMINGS = ("wide", "medium", "tight")
MAX_SEATED_RUN = 6            # more than this many seated shots in a row is an error (4 is the aim)
NEW_REF_MAX = 450             # a reference prompt shares Flow's limit with the style
NEW_PLACE_ID = re.compile(r"^BG_[A-Z0-9]+(?:_[A-Z0-9]+)*$")
NEW_CHARACTER_ID = re.compile(r"^CH_[A-Z0-9]+(?:_[A-Z0-9]+)*$")
NEW_OBJECT_ID = re.compile(r"^OBJ_[A-Z0-9]+(?:_[A-Z0-9]+)*$")
MAX_SEATED_SHARE = 0.4        # more than this share of all shots seated is a warning
MAX_WIDE_SHARE = 0.25          # the DEFAULT share of wide shots above which a plan gets a warning; the real limit is
                               # Settings.max_wide_share (config studio.plan2_max_wide_share, or the channel profile)
VAGUE_PURPOSE = re.compile(r"^(?:\W*(?:make|makes|making|feel|feels|add|adds|create|creates|be|is|show|shows)?\W*"
                           r"(?:it|this|the (?:scene|shot|moment))?\W*"
                           r"(?:more |very |really )?(?:emotional|dramatic|powerful|impactful|tense|moving|interesting|"
                           r"cinematic|engaging|compelling|intense|atmospheric)\W*)+$", re.I)
SAME_FRAMING_RUN = 5          # more than this many identical framings in a row is a warning


# ---- chunking ------------------------------------------------------------------

def chunks(sentences: list[dict], max_sentences: int = CHUNK_SENTENCES) -> list[tuple[int, int]]:
    """Inclusive (first_id, last_id) ranges of at most ``max_sentences``, cut at
    paragraph boundaries when one is near, so a chat reply stays a reasonable size."""
    n = len(sentences)
    out, start = [], 0
    while start < n:
        end = min(start + max_sentences, n)
        if end < n:
            lo = start + max_sentences // 2
            for k in range(end, lo, -1):          # last paragraph start inside the window
                if sentences[k]["paragraph"] != sentences[k - 1]["paragraph"]:
                    end = k
                    break
        out.append((sentences[start]["id"], sentences[end - 1]["id"]))
        start = end
    return out


# ---- the prompt ------------------------------------------------------------------

SCHEMA = """{
  "sets": {
    "BG_... place id (ONLY places that have no set yet)": {
      "lighting": "optional default light of this place; a scene can override it",
      "layout": "one sentence: the fixed furniture and where it stands, e.g. 'one long table against the left wall, three chairs on its near side' (words only: no figures, sizes, prices or other digits)",
      "slots": [ {"id": "driver", "label": "driver seat"}, {"id": "passenger", "label": "front passenger seat"} ],
      "views": [ {"id": "front", "label": "from the dashboard looking back", "left_to_right": ["passenger", "driver"]} ],
      "new_ref": "ONLY for a NEW place that is not in the PLACES list: one sentence describing the EMPTY place for its reference picture"
    }
  },
  "characters": {
    "CH_... id of a NEW person (ONLY a person who has no id in the CHARACTERS list)": {
      "new_ref": "one or two sentences: how this person looks for their reference picture (sex, age range, build, hair, face, clothing)"
    }
  },
  "objects": {
    "OBJ_... id of a NEW recurring object (ONLY a key object not in the OBJECTS list)": {
      "new_ref": "one sentence: how this object looks for its reference picture (shape, material, color, condition; no people, no hands, no readable text)"
    }
  },
  "scenes": [
    {
      "place": "BG_... id from the list, or null when no place needs to be shown",
      "summary": "one line: what happens in this scene",
      "status": "actual | remembered | hypothetical | imagined",
      "lighting": "one short phrase: the light of this scene (time of day, source, mood), e.g. 'warm low evening sun through the window'; leave out to use the place's default",
      "background": "established people who stay in the room (e.g. 'two customers at the far table'); leave out when there are none",
      "shots": [
        {
          "from": 1,
          "to": 3,
          "purpose": "what the picture must make the viewer see, as one visible storytelling decision (e.g. 'show Joe handing the check back to Leon'), never a mood word",
          "framing": "wide | medium | tight",
          "view": "view id of the place (leave out for the first view)",
          "action": "ONE visible action, plain words, present tense",
          "who": ["CH_... ids in the picture"],
          "positions": {"slot id": "CH_... id sitting or standing there"},
          "moved": ["CH_... ids that changed slot since the previous shot of this scene"],
          "objects": ["OBJ_... ids in the picture"],
          "props": {"OBJ_... id": "who holds it or where it is, and its state (only when the narration says so)"}
        }
      ]
    }
  ]
}"""

FRAMING_GUIDE = """CAMERA FRAMING (every shot has one):
- wide: the whole place is visible and people are small. Use it only when the surroundings carry something the narration needs: who sits where, how a room or street is laid out, or someone moving through the space. Keep it rare: about one shot in five at most. When a person is in a wide shot, keep them in the foreground or midground rather than a tiny speck in the far distance. NEVER open a scene with two consecutive empty (who: []) wide shots — bring the hero, action, or key prop into frame immediately.
- medium: people from about the waist up filling most of the frame height, with their gestures and the objects between them. This is the normal choice for one to three people talking or doing something together — keep conversations visually connected with two-person or group compositions. Vary camera angles across consecutive shots in the same place (front, side two-shot, over-the-shoulder, opposite side) using distinct views in "sets" instead of repeating one wide angle.
- tight: one face (chest-up), a pair of hands, or one meaningful detail fills the frame with a tightly cropped background. Use close-ups for real story beats and emotional details (a hand on a shoulder, tightening a jacket, keys sliding across a table, a strong reaction) rather than repetitive phone screens or blank paper. Show ONE subject; at most two people. Use pure tight inserts (`who: []`, `framing: "tight"`) only when the narration focuses on a key physical detail, tool, or device screen without needing a face.
Mix them, leaning on medium and tight. A new place does not need a wide opening shot; open it with whatever the narration shows. Do not use the same framing more than five times in a row."""

PLACEMENT_GUIDE = """PLACES, SLOTS AND POSITIONS:
- A slot is a named seat or fixed spot in a place (a seat, a stool, a doorway). Define the slots of each place ONCE in "sets", the first time the place appears. Places listed under ALREADY DEFINED keep their slots; do not define them again.
- A view is a camera angle on the place. "left_to_right" lists the slots in the order they appear from that angle. Never write "left" or "right" in an action; the code works that out from the view. For places with furniture or multiple seats/spots, define 2 to 3 distinct views (e.g., front, side, over_shoulder, reverse) so consecutive medium shots in the same room switch camera angles instead of repeating one static angle.
- In every shot, "positions" says which slot each person in "who" is in. People stay in their slot from shot to shot of a scene. If someone changes slot, put them in "moved" in the first shot where they are in the new slot. Never force a person into a seat or bleacher slot that contradicts the action (e.g. if someone is playing on a grass field or standing in a yard, give the set a matching field/yard slot instead of putting them on a bench).
- SEPARATE SCENES FOR SEPARATE PLACES: never cram a different workplace, a flashback/memory, or the other end of a phone call into the current scene's "place" and "slots". Start a NEW scene with its own "place" whenever the narration shifts to a different workplace, a memory cutaway, or a remote caller on the other end of a phone line.
- A place with no seats or fixed spots (open ground, an abstract scene) gets "slots": [] and no positions.
- A place with seats also gets standing slots (a counter, a doorway, a window, a spot by a door or a wall), so people can stand there.

VARIETY: people are not seated shot after shot. Show each narrated action where and how it happens: standing, walking, carrying, leaning, working with their hands, in a doorway, in the yard, on the street, in a car, at work, at a shop or office, whenever the narration says or suggests it. Use the standing slots of a place before its seats. Aim for no more than four shots in a row where most people are seated (six at most, and only when the narration stays on a conversation at a table); then change the slot, the place or the action. A scene that happens indoors still needs standing and moving shots. Use a different place whenever the narration moves there (outside the house, the street, a car, the workplace) instead of keeping the scene at a table."""

NEW_PLACES_GUIDE = """NEW PLACES: when the narration is somewhere that is not in the PLACES list (the front yard, a street, a shop, a library, a studio, another house, a room of a house), define a NEW place in "sets" and use it as the scene's place. Give it a BG_ id built from the real location and the part of it, in capital letters, digits and underscores only, like the existing ones (BG_<LOCATION>_<PART>); when it is another version of a place that exists (night, empty, winter), add one word to that place's id. Give the new set a "new_ref": one plain sentence describing the EMPTY place as a reference picture (what it looks like and where its fixed furniture stands, with no people, no readable text and no numbers; at most 400 characters). For any car interior, describe the view from the front windshield/dashboard looking back toward the two empty front seats and rear window (or a side-window view into the empty cabin) — never from the back seat looking forward at the dashboard, so characters' faces can be shown without double-windshield distortion. Reuse a new place that an earlier part or this part already defined instead of making a similar one. Use null as the place only when no place is shown at all."""

PURPOSE_GUIDE = """PURPOSE, LIGHT AND WHO IS PRESENT:
- Every shot has a "purpose": the one thing the picture must make the viewer see, written as a visible decision ("show Joe handing the check back to Leon", "show how far the car is from the house"). It is not the framing, not the camera view and not a mood ("make it emotional" is not a purpose). It guides the composition and is never printed in the image.
- A scene may give "lighting" (time of day, source, mood). Every shot of the scene inherits it, so the same room can be morning daylight in one scene and night in another. The channel's palette and drawing style stay as they are; lighting only says when and how the room is lit.
- "background" lists people who are established in the room and stay there (customers at a table, a clerk at the counter). A closer crop may leave them out of frame, but a table that is occupied stays occupied wherever it is visible.
- "props" says who holds or owns each object in the shot and its state, only when the narration says so. Do not invent it.
- Never turn an abstract idea into a decorative object (padlocks, piles of cash, stacks of paperwork).
- NO INVENTED FIGURES: a set's layout, lighting and new_ref, and a shot's action and props, may contain a figure (an amount, percentage, rate, date or size such as "1,100-square-foot") only when the narration of that shot says it. These texts are copied into the picture prompts, which must never show an invented figure. Describe sizes and amounts in words ("a small cottage", "a modest house"), and put a figure the narration does say only where it is said."""

NEW_CHARACTERS_GUIDE = """NEW PEOPLE: every person pictured needs an id in "who". Whenever the narration of a shot places a person in the action, on a phone call, or in a dedicated memory/comparison cutaway (like "Not Greg..." or "Your mother Evelyn slipped..."), SHOW THAT PERSON on screen — and if they are NOT in the current room, start a separate scene with their own "place" (and status "remembered" or "imagined" when appropriate); never put a remote caller or remembered person inside the current room, car, or parking lot. If a person is merely spoken of in someone else's private dialogue (like "Diane and I can float it. Nobody has to know"), do NOT invent them standing in the room. When a pictured person is not in the CHARACTERS list, define a NEW person in "characters" and use the id in "who" and in "positions" like any other. Give it a CH_ id in capital letters, digits and underscores only: CH_<NAME> from the name the narration uses (CH_CLAIRE, CH_UNCLE_RAY), or from the role when the narration gives no name (CH_CASHIER). Never make a new person who is another version of someone in the list (older, younger, other clothes): use the version ids of that person. Give the new person a "new_ref": one or two plain sentences for the reference picture, with the sex, an age range in words, the build, the hair, the face and the everyday clothing that the narration says or suggests, and nothing else (no place, no props, no action, no readable text, no figures that the narration does not say). Define each person ONCE: a person that an earlier part or this part already defined is in the CHARACTERS list and is not defined again."""

NEW_OBJECTS_GUIDE = """NEW OBJECTS: when the narration names a concrete object (a thermos, a legal pad, a phone, a credit card, a check, a specific car or truck, a tool bag), SHOW THAT OBJECT on screen in that shot (in "objects" and "action", often in the character's hands or as a tight insert). Let the narration carry routine financial figures — do NOT invent a smartphone, laptop, or blank-paper close-up just to display a dollar amount or percentage unless the narration explicitly puts a device screen in the scene. If a concrete object is recurring or story-critical and not in the OBJECTS list, define it ONCE in "objects" and use its OBJ_ id in "objects" and "props" like any other. Give it an OBJ_ id in capital letters, digits and underscores only: OBJ_<NAME> (OBJ_STEEL_THERMOS, OBJ_YELLOW_PAD). Give it a "new_ref": one plain sentence describing ONLY the isolated object (shape, material, color, worn condition; for vehicles, show a clean front three-quarter or side profile; no people, no hands, no background, no readable text, no invented figures; at most 400 characters). Reuse an object an earlier part already defined."""

PLACEMENT_GUIDE = PLACEMENT_GUIDE + "\n\n" + NEW_PLACES_GUIDE + "\n\n" + NEW_CHARACTERS_GUIDE + "\n\n" + NEW_OBJECTS_GUIDE + "\n\n" + PURPOSE_GUIDE

SELF_CHECK = """BEFORE YOU REPLY, CHECK EACH OF THESE AND FIX ANYTHING THAT FAILS:
1. Every sentence number in the range appears in exactly one shot: no gap, no overlap, in order.
2. Each shot's "from" is the previous shot's "to" plus 1. The first starts at the first number given and the last ends at the last number given.
3. No shot is longer than the MAX HOLD or shorter than the MIN HOLD, unless it is a single sentence that cannot be split or joined.
4. Every id in "who", "objects" and "place" is copied exactly from the lists given above in this message. Do not invent ids.
5. A shot shows ONE visible action. If the narration changes who is doing what, where it happens or what is on screen, start a new shot.
6. Sentences that carry the same idea in the same place and keep the same visual subject (same people and key prop/cutaway) are ONE shot, not one shot per sentence. Split whenever the visual subject, mentioned person, key object/insert, or memory cutaway changes.
7. Every shot has a framing (wide, medium or tight). Wide is rare: use it only when the surroundings or seating matter to the narration.
8. Every place used has a set (here or already defined). In every shot each person in "who" has a slot in "positions", no slot holds two people, and nobody changes slot without being listed in "moved".
9. Every shot has a purpose that is a visible decision, not a mood. Every id in "props" is also in "objects". Every version id in "who" follows the VERSION TIMELINE when one is given.
10. No set layout, lighting or new_ref, and no action or props, contains a figure (an amount, percentage, date or size) that the narration of that shot does not say.
11. Every person the narration puts in a picture has an id in "who": from the CHARACTERS list, or defined as a NEW person in "characters". Show physically present characters, remote callers (in their own scene/place), and cutaway memories (in their own scene/place) — do not cram a remote caller, second workplace, or memory into the current room, and do not invent someone who is only spoken of in private dialogue. Let narration carry routine financial figures instead of inventing phone screens. Nobody is shown only through the words of an action.
12. The reply is the JSON object only."""


def _ref_lines(reg: dict) -> tuple[list[str], list[str], list[str]]:
    ch, bg, ob = [], [], []
    for fam, members in sorted(reg["families"].items()):
        info = reg["refs"][fam]
        extra = f" (also: {', '.join(m for m in members if m != fam)})" if len(members) > 1 else ""
        no_picture = [m for m in members if reg["refs"].get(m, {}).get("pending")]
        line = (f"- {fam}{extra}: {info['description']}" + (({"CH": " [new person: its picture will be made]",
                                                              "OBJ": " [new object: its picture will be made]"}.get(
                                                                  info["kind"], " [new place: its picture will be made]"))
                                           if info.get("new_ref") else "")
                + (f" [no picture yet: {', '.join(no_picture)}; use it only where the story needs that version]" if no_picture else ""))
        {"CH": ch, "BG": bg, "OBJ": ob}.get(info["kind"], ch).append(line)
    return ch, bg, ob


def describe_timeline(reg: dict, stages: dict | None) -> str:
    """The version timeline of every person or thing that has versions, as the planner must follow it."""
    from . import registry as R
    lines = []
    for fam, members in sorted(reg["families"].items()):
        if len(members) < 2:
            continue
        entries = (stages or {}).get(fam)
        if not isinstance(entries, list) or not entries:
            lines.append(f"- {fam}: versions {', '.join(members)}; no timeline given, so use {fam} unless the "
                         f"narration clearly says otherwise")
            continue
        steps = []
        for e in entries:
            if not isinstance(e, dict):
                continue
            where = f"scene {e['scene']}" if "scene" in e else f"from sentence {e.get('from')}"
            steps.append(f"{e.get('variant')} ({where})")
        lines.append(f"- {fam}: {fam} before the first entry, then " + ", ".join(steps))
    return ("VERSION TIMELINE (use exactly the version the timeline gives for the sentences of a shot; never "
            "swap an adult for a child version or the reverse):\n" + "\n".join(lines)) if lines else ""


FIRST_NAME_ALIASES: set[str] = set()   # short forms: only matched when capitalised


def _name_patterns(reg: dict) -> tuple[re.Pattern | None, dict]:
    """One regex over every family's name (longest first) and name -> id."""
    names: dict[str, str] = {}
    for fam in reg["families"]:
        desc = str(reg["refs"][fam].get("description") or "").strip().lower()
        for n in {desc, re.sub(r"^\d+\s+", "", desc)}:
            if n and n not in names:
                names[n] = fam
    # first name of a multi-word person, when only one person has it
    firsts: dict[str, list[str]] = {}
    for n, fam in list(names.items()):
        if reg["refs"][fam]["kind"] == "CH" and " " in n:
            firsts.setdefault(n.split()[0], []).append(fam)
    for w, fams in firsts.items():
        if len(fams) == 1 and w not in names and len(w) > 2:
            names[w] = fams[0]
            FIRST_NAME_ALIASES.add(w)
    for n, fam in list(names.items()):  # "joe sedan" also as "joe's sedan"
        w = n.split(" ", 1)
        if len(w) == 2:
            for q in ("'", "\u2019"):
                names.setdefault(f"{w[0]}{q}s {w[1]}", fam)
    if not names:
        return None, names
    alt = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(r"(?<![\w\[])(" + alt + r")(?!\w)", re.I), names


def tag_names(text: str, reg: dict) -> str:
    """Put the id after every name that belongs to a registry id: "Joe" ->
    "Joe [CH_JOE]". The longest name wins ("Joe sedan" is the sedan, not Joe)."""
    pat, names = _name_patterns(reg)
    if not pat or not text:
        return text
    def put(m):
        word = m.group(1)
        if word.lower() in FIRST_NAME_ALIASES and word[0].islower():
            return word          # "soccer game" is not the person "Soccer Dad"
        return f"{word} [{names[word.lower()]}]"
    return pat.sub(put, text)


def build_prompt(sentences: list[dict], first: int, last: int, reg: dict, *,
                 style: str = "", bible: str = "", notes: str = "",
                 min_hold: float = DEFAULT_MIN_HOLD, max_hold: float = DEFAULT_MAX_HOLD,
                 previous: str = "", sets: dict | None = None, stages: dict | None = None) -> str:
    """The self-contained prompt for sentences first..last (ids, inclusive).
    ``sets``: places already defined by earlier chunks."""
    ch, bg, ob = _ref_lines(reg)
    rows = []
    for s in sentences:
        if first <= s["id"] <= last:
            dur = (s["end_ms"] - s["start_ms"]) / 1000
            rows.append(f"[{s['id']}] ({dur:.1f}s) {tag_names(s['text'], reg)}")
    parts = [
        "You are planning the pictures of a narrated video. Split the NARRATION below into "
        "SCENES (one place, one stretch of story time) and SHOTS (one image each, held on "
        "screen while its sentences are spoken). You decide WHAT each shot shows. You do not "
        "write image prompts.",
        f"HOLD LIMITS: a shot stays on screen at least {min_hold:g}s and at most {max_hold:g}s. "
        "Each sentence below shows its spoken length in seconds; a shot's hold is the sum of its "
        "sentences.",
        "GROUPING: merge neighbouring sentences into one shot while they carry the same idea in "
        "the same place. Start a new shot when the action, the person, the place or the point "
        "changes. Start a new scene when the place or the time changes.",
    ]
    if notes.strip():
        parts.append("CREATOR DIRECTION (follow it):\n" + tag_names(notes.strip(), reg))
    if style.strip():
        parts.append("VISUAL STYLE (for context only):\n" + style.strip())
    if bible.strip():
        parts.append("BIBLE (who and what exists in this story):\n" + bible.strip())
    parts.append("CHARACTERS AND PEOPLE (use these ids in \"who\"):\n" + ("\n".join(ch) or "(none)"))
    parts.append("PLACES (use these ids in \"place\"):\n" + ("\n".join(bg) or "(none)"))
    parts.append("OBJECTS (use these ids in \"objects\"):\n" + ("\n".join(ob) or "(none)"))
    parts.append("NAMES AND IDS: in the direction, the narration and the notes below, a name that "
                 "is in the lists above is followed by its id in square brackets, e.g. \"Joe [CH_JOE]\". "
                 "Use exactly that id for that name; never pick another person, place or object. When "
                 "the id has versions (listed as \"also\"), choose the version that fits the time of the story.")
    tl = describe_timeline(reg, stages)
    if tl:
        parts.append(tl)
    parts.append(FRAMING_GUIDE)
    parts.append(PLACEMENT_GUIDE)
    if sets and any(not str(k).startswith("CH_") for k in sets):
        parts.append("ALREADY DEFINED PLACES (reuse their slots and views; do not define them again):\n"
                     + tag_names(describe_sets(sets), reg))
    if previous.strip():
        parts.append("WHAT WAS ALREADY PLANNED BEFORE THIS PART (do not repeat it; continue from it):\n"
                     + tag_names(previous.strip(), reg))
    parts.append(f"NARRATION, sentences {first} to {last} (each line: [number] (seconds) text):\n"
                 + "\n".join(rows))
    parts.append("REPLY FORMAT: one JSON object, nothing else. The text below only shows the SHAPE: every value in it is a "
                 "placeholder that you replace with real values from the narration above; never send the placeholders back.\n"
                 + SCHEMA)
    parts.append(SELF_CHECK)
    return "\n\n".join(parts)


# ---- parsing ---------------------------------------------------------------------

# phrases that only the reply-format examples of the prompts contain. A reply that still holds them is the
# empty template (the model echoed it, or the chat capture picked up the prompt), never a real answer.
TEMPLATE_MARKERS = ("ONE visible action, plain words, present tense", "wide | medium | tight",
                    "BG_... id from the list", "ONLY places that have no set yet",
                    "only for a NEW place", "ONLY a person who has no id", "ONLY a key object not in the OBJECTS list", "one line: what happens in this scene",
                    "the KEY is the slot id and the VALUE is the person id")
_WRITER_TEMPLATE = re.compile(r'"prompt"\s*:\s*"\.\.\."')


def is_template(obj) -> bool:
    """True when a JSON object (parsed, or its raw text) is one of the prompts' reply-format examples,
    not an answer."""
    try:
        dumped = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    except (TypeError, ValueError):
        return False
    return any(m in dumped for m in TEMPLATE_MARKERS) or bool(_WRITER_TEMPLATE.search(dumped))


def extract_json(text: str):
    """The first complete JSON object in a chat reply (code fences and chat
    text around it are ignored). A reply-format template echoed from the prompt is skipped; when it is
    all there is, ValueError says so. Raises ValueError when there is none."""
    text = re.sub(r"```(?:json)?", "", text)
    start = text.find("{")
    echoed = False
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    if is_template(text[start:i + 1]):          # the whole example, nested parts included
                        echoed = True
                        start = i
                        break
                    try:
                        obj = json.loads(text[start:i + 1])
                    except ValueError:
                        break
                    return obj
        start = text.find("{", start + 1)
    if echoed:
        raise ValueError("the reply is the empty reply-format template from the prompt, not an answer")
    raise ValueError("no JSON object found in the reply")


def _clean_ids(v) -> list[str]:
    if isinstance(v, str):
        v = [v]
    return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []


def _clean_shot(sh: dict) -> dict:
    pos = sh.get("positions")
    pos = {str(k).strip(): str(v).strip() for k, v in pos.items() if str(k).strip() and str(v).strip()} \
        if isinstance(pos, dict) else {}
    out = {"from": sh.get("from"), "to": sh.get("to"),
           "framing": str(sh.get("framing") or "").strip().lower(),
           "action": str(sh.get("action") or "").strip(),
           "who": _clean_ids(sh.get("who")), "positions": pos,
           "moved": _clean_ids(sh.get("moved")), "objects": _clean_ids(sh.get("objects"))}
    purpose = str(sh.get("purpose") or "").strip()
    if purpose:
        out["purpose"] = purpose
    props = sh.get("props")
    if isinstance(props, dict):
        props = {str(k).strip(): str(v).strip() for k, v in props.items() if str(k).strip() and str(v).strip()}
        if props:
            out["props"] = props
    view = str(sh.get("view") or "").strip()
    if view:
        out["view"] = view
    return out


def parse_characters(data) -> dict:
    """The NEW people of a reply ('characters'): {CH_ id: {layout, slots, views, new_ref}}. They live in the same
    dict as the places, so chunk files, the assembled plan and the registry carry them without extra plumbing;
    a person is told apart by the CH_ prefix and has no slots or views."""
    raw = data.get("characters") if isinstance(data, dict) else None
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for ident, st in raw.items():
        if isinstance(st, str):
            st = {"new_ref": st}
        if not isinstance(st, dict):
            raise ValueError(f"character {ident}: it must be an object {{\"new_ref\": ...}}")
        text = str(st.get("new_ref") or st.get("description") or st.get("look") or "").strip()
        out[str(ident).strip()] = {"layout": "", "slots": [], "views": [], **({"new_ref": text} if text else {})}
    return out


def parse_objects(data) -> dict:
    """The NEW objects of a reply ('objects'): {OBJ_ id: {layout, slots, views, new_ref}}. Stored in the same
    sets dict as places and characters, distinguished by the OBJ_ prefix."""
    raw = data.get("objects") if isinstance(data, dict) else None
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for ident, st in raw.items():
        if isinstance(st, str):
            st = {"new_ref": st}
        if not isinstance(st, dict):
            raise ValueError(f"object {ident}: it must be an object {{\"new_ref\": ...}}")
        text = str(st.get("new_ref") or st.get("description") or st.get("look") or "").strip()
        out[str(ident).strip()] = {"layout": "", "slots": [], "views": [], **({"new_ref": text} if text else {})}
    return out


def parse_sets(data) -> dict:
    """The 'sets' of a reply: {place id: {layout, slots, views}}, tolerant of shape."""
    raw = data.get("sets") if isinstance(data, dict) else None
    out: dict = parse_characters(data)
    out.update(parse_objects(data))
    if not isinstance(raw, dict):
        return out
    for place, st in raw.items():
        if not isinstance(st, dict):
            continue
        for key in ("slots", "views"):
            if any(not isinstance(x, dict) for x in st.get(key) or []):
                raise ValueError(f"set {place}: every entry of '{key}' must be an object "
                                 + ('{"id": ..., "label": ...}' if key == "slots"
                                    else '{"id": ..., "label": ..., "left_to_right": [slot ids]}'))
        slots = [{"id": str(x.get("id") or "").strip(), "label": str(x.get("label") or "").strip()}
                 for x in st.get("slots") or []]
        views = [{"id": str(x.get("id") or "").strip(), "label": str(x.get("label") or "").strip(),
                  "left_to_right": _clean_ids(x.get("left_to_right"))}
                 for x in st.get("views") or []]
        item = {"layout": str(st.get("layout") or "").strip(), "slots": slots, "views": views}
        if str(st.get("lighting") or "").strip():
            item["lighting"] = str(st["lighting"]).strip()
        if str(st.get("new_ref") or "").strip():
            item["new_ref"] = str(st["new_ref"]).strip()
        out[str(place).strip()] = item
    return out


def parse_reply(text: str, with_sets: bool = False):
    """Scenes from a reply (without ids; the code assigns them). With
    ``with_sets`` returns (scenes, sets)."""
    data = extract_json(text)
    scenes = data.get("scenes") if isinstance(data, dict) else None
    if not isinstance(scenes, list) or not scenes:
        raise ValueError("the reply has no scenes[]")
    out = []
    for sc in scenes:
        if not isinstance(sc, dict) or not isinstance(sc.get("shots"), list):
            raise ValueError("every scene needs a shots[] list")
        shots = []
        for sh in sc["shots"]:
            if not isinstance(sh, dict):
                raise ValueError("a shot is not an object")
            shots.append(_clean_shot(sh))
        place = sc.get("place")
        scene = {"place": (str(place).strip() or None) if place else None,
                 "summary": str(sc.get("summary") or "").strip(),
                 "status": str(sc.get("status") or "actual").strip().lower(),
                 "shots": shots}
        for key in ("lighting", "background"):
            if str(sc.get(key) or "").strip():
                scene[key] = str(sc[key]).strip()
        out.append(scene)
    return (out, parse_sets(data)) if with_sets else out


def number(scenes: list[dict], first_scene: int = 1) -> list[dict]:
    """Assign ids: scenes S01.., shots S01_01.. (code owns ids)."""
    for i, sc in enumerate(scenes, first_scene):
        sc["id"] = f"S{i:02d}"
        for j, sh in enumerate(sc["shots"], 1):
            sh["id"] = f"{sc['id']}_{j:02d}"
    return scenes


def merge_chunks(parts: list[list[dict]]) -> list[dict]:
    """Chunk results (each parsed, unnumbered) into one numbered plan."""
    return number([sc for part in parts for sc in part])


# ---- sets and placement -----------------------------------------------------------------

def describe_sets(sets: dict) -> str:
    lines = []
    for place, st in sorted(sets.items()):
        if place.startswith(("CH_", "OBJ_")):
            continue                     # a new person or object, not a place: the registry lists them separately
        slots = ", ".join(f"{x['id']} ({x['label']})" if x["label"] else x["id"] for x in st["slots"]) or "none"
        views = "; ".join(f"{v['id']}: {' | '.join(v['left_to_right'])}" for v in st["views"]) or "none"
        lines.append(f"- {place}: slots: {slots}. views (left to right): {views}. layout: {st['layout'] or '-'}")
    return "\n".join(lines)


def character_name(ident: str) -> str:
    """'CH_UNCLE_RAY' -> 'uncle ray': the name the narration is matched against."""
    return re.sub(r"^CH_", "", ident).replace("_", " ").lower()


def place_name(ident: str) -> str:
    """'BG_MAIN_STREET_CROSSWALK' -> 'main street crosswalk' (the same style the registry uses)."""
    return re.sub(r"^BG_", "", ident).replace("_", " ").lower()


def object_name(ident: str) -> str:
    """'OBJ_STEEL_THERMOS' -> 'steel thermos'."""
    return re.sub(r"^OBJ_", "", ident).replace("_", " ").lower()


def add_new_places(reg: dict, sets: dict | None) -> dict:
    """A copy of the registry that also lists the places, people and objects the planner proposed
    (entries with a ``new_ref`` whose id the registry does not have)."""
    out = {**reg, "refs": dict(reg["refs"]), "families": dict(reg["families"])}
    for place, st in (sets or {}).items():
        if isinstance(st, dict) and st.get("new_ref") and place not in out["refs"]:
            if place.startswith("CH_"):
                kind, desc = "CH", character_name(place)
            elif place.startswith("OBJ_"):
                kind, desc = "OBJ", object_name(place)
            else:
                kind, desc = "BG", place_name(place)
            out["refs"][place] = {"kind": kind,
                                  "description": desc,
                                  "always": False,
                                  "family": place, "file": None, "new_ref": st["new_ref"]}
            out["families"][place] = [place]
    return out


def merge_sets(base: dict, new: dict) -> list[str]:
    """Add the places of ``new`` that ``base`` does not have. Returns the places
    the reply defined a second time (kept as first defined)."""
    again = []
    for place, st in new.items():
        if place in base:
            again.append(place)
        else:
            base[place] = st
    return again


def _figures_in(text: str) -> set[str]:
    """Figures (amounts, percentages, dates, comma or decimal numbers) in a text. The writer owns the
    definition and imports this module, so it is imported late."""
    from . import writer as W
    return W._figures(text or "")


def _figures_said(text: str) -> set[str]:
    """Figures the narration says, as digits or in words."""
    from . import writer as W
    return W._said(text or "")


def _list_figs(figs) -> str:
    return ", ".join(sorted(figs))


def _validate_character(ident: str, st: dict, reg: dict | None, f) -> None:
    """A NEW person: a proper CH_ id, a picture sentence, and not a version of someone who exists."""
    if reg is None:
        return
    if ident in reg["refs"]:
        if st.get("new_ref") and not reg["refs"][ident].get("new_ref"):
            f("warning", f"character {ident}: new_ref is ignored because this person already exists")
        return
    if not st.get("new_ref"):
        f("error", f"character {ident}: not in the CHARACTERS list. For a new person add a \"new_ref\" with how "
                   f"they look, or use a person from the list")
    elif not NEW_CHARACTER_ID.match(ident):
        f("error", f"character {ident}: a new person id must be CH_ followed by capital letters, digits and "
                   f"underscores only")
    elif len(st["new_ref"]) > NEW_REF_MAX:
        f("error", f"character {ident}: new_ref is {len(st['new_ref'])} characters; at most {NEW_REF_MAX}")
    fam = next((r for r in reg["refs"] if reg["refs"][r]["kind"] == "CH" and ident.startswith(r + "_")), None)
    if fam:
        f("error", f"character {ident}: this looks like a version of {fam}. Use the version ids of {fam} from the "
                   f"CHARACTERS list, or give the new person a name of their own")


def _validate_object(ident: str, st: dict, reg: dict | None, f) -> None:
    """A NEW object: a proper OBJ_ id, a picture sentence, and not a version of an existing object."""
    if reg is None:
        return
    if ident in reg["refs"]:
        if st.get("new_ref") and not reg["refs"][ident].get("new_ref"):
            f("warning", f"object {ident}: new_ref is ignored because this object already exists")
        return
    if not st.get("new_ref"):
        f("error", f"object {ident}: not in the OBJECTS list. For a new object add a \"new_ref\" describing it, "
                   f"or use an object from the list")
    elif not NEW_OBJECT_ID.match(ident):
        f("error", f"object {ident}: a new object id must be OBJ_ followed by capital letters, digits and "
                   f"underscores only")
    elif len(st["new_ref"]) > NEW_REF_MAX:
        f("error", f"object {ident}: new_ref is {len(st['new_ref'])} characters; at most {NEW_REF_MAX}")


def validate_sets(sets: dict, reg: dict | None = None) -> list[dict]:
    faults = []
    for place, st in sets.items():
        def f(level, msg):
            faults.append({"level": level, "id": place, "msg": msg, "shots": [], "scenes": []})
        if place.startswith("CH_"):
            _validate_character(place, st, reg, f)
            continue
        if place.startswith("OBJ_"):
            _validate_object(place, st, reg, f)
            continue
        if reg is not None and place not in reg["refs"]:
            if not st.get("new_ref"):
                f("error", f"set {place}: not in the PLACES list. For a new place add a \"new_ref\" sentence "
                           f"describing the empty place, or use a place from the list")
            elif not NEW_PLACE_ID.match(place):
                f("error", f"set {place}: a new place id must be BG_ followed by capital letters, digits and "
                           f"underscores only")
            elif len(st["new_ref"]) > NEW_REF_MAX:
                f("error", f"set {place}: new_ref is {len(st['new_ref'])} characters; at most {NEW_REF_MAX}")
        elif reg is not None and reg["refs"][place]["kind"] != "BG":
            f("error", f"set {place}: not a BG_ reference in the registry")
        if st.get("new_ref") and (reg is None or place in reg["refs"]) and reg is not None \
                and not reg["refs"][place].get("new_ref"):
            f("warning", f"set {place}: new_ref is ignored because this place already exists")
        ids = [x["id"] for x in st["slots"]]
        if any(not i for i in ids) or len(set(ids)) != len(ids):
            f("error", f"set {place}: slot ids must be present and different")
        if not st["layout"]:
            f("warning", f"set {place}: no layout sentence")
        # A set's text is copied into the picture prompt of every shot in the place, where a figure may only
        # be one the narration says. A set belongs to no single shot, so it may carry none at all.
        for field in ("layout", "lighting", "new_ref"):
            figs = _figures_in(st.get(field) or "")
            if figs:
                f("error", f"set {place}: the {field} contains the figure {_list_figs(figs)}. A set's text is copied "
                           f"into the picture prompt of every shot in this place, where a figure the narration does "
                           f"not say is never allowed. Say it in words instead (\"a small cottage\", not \"a "
                           f"1,100-square-foot cottage\")")
        if st["slots"] and not st["views"]:
            f("error", f"set {place}: has slots but no view (needed to say left and right)")
        for v in st["views"]:
            if not v["id"] or any(x not in ids for x in v["left_to_right"]):
                f("error", f"set {place}: view {v['id']!r} lists a slot that is not defined")
    return faults


def describe_placement(st: dict, view_id: str | None, positions: dict) -> str:
    """Words for a shot's placement, e.g. 'front passenger seat: CH_B (left of frame); driver seat: CH_A (right)'.
    Left and right come from the view, never from the model."""
    view = next((v for v in st["views"] if v["id"] == view_id), None) or (st["views"][0] if st["views"] else None)
    label = {x["id"]: (x["label"] or x["id"]) for x in st["slots"]}
    order = [x for x in (view["left_to_right"] if view else []) if x in positions]
    n = len(order)
    names = {2: ["left", "right"], 3: ["left", "centre", "right"]}
    out = []
    for i, slot in enumerate(order):
        if n == 1:
            out.append(f"{label.get(slot, slot)}: {positions[slot]}")
            continue
        side = names.get(n, [f"{k + 1} of {n} from the left" for k in range(n)])[i]
        out.append(f"{label.get(slot, slot)}: {positions[slot]} ({side} of frame)")
    out += [f"{label.get(sl, sl)}: {who}" for sl, who in positions.items() if sl not in order]
    return "; ".join(out)


# ---- validation --------------------------------------------------------------------

def variant_faults(sh: dict, sc: dict, reg: dict, stages: dict) -> list[dict]:
    """A person or object with versions (adult and child Leon, a house before and after) must be the
    version the timeline gives for the shot's sentences; a shot that spans a change must be split."""
    from . import registry as R
    out = []
    a, b = sh.get("from"), sh.get("to")
    if not (isinstance(a, int) and isinstance(b, int)):
        return out
    for ref in sh.get("who", []) + list(sh.get("objects") or []):
        info = reg["refs"].get(ref)
        if not info or len(reg["families"].get(info["family"], [])) < 2 or info["family"] not in stages:
            continue
        seq: list[tuple[int, str]] = []                      # (sentence, version) at every change inside the shot
        for s in range(a, b + 1):
            v = R.resolve(reg, stages, ref, s, sc.get("id"))
            if not seq or seq[-1][1] != v:
                seq.append((s, v))
        first = seq[0][1]
        if len(seq) > 1:
            path = ", ".join(f"{v} from {s}" for s, v in seq)
            out.append(_fault("error", sh["id"], f"{sh['id']}: {info['family']} changes version inside the shot "
                              f"(sentences {a}-{b}: {path}); split the shot at every change",
                              [sh["id"]], [sc["id"]]))
        elif ref != first:
            out.append(_fault("error", sh["id"], f"{sh['id']}: uses {ref} for sentences {a}-{b}, but the timeline "
                              f"gives {first} there; use {first}", [sh["id"]], [sc["id"]]))
    return out


def _fault(level, ident, msg, shots=(), scenes=()):
    return {"level": level, "id": ident, "msg": msg,
            "shots": list(shots), "scenes": list(scenes)}


def validate(scenes: list[dict], sentences: list[dict], reg: dict | None = None, *,
             min_hold: float = DEFAULT_MIN_HOLD, max_hold: float = DEFAULT_MAX_HOLD,
             first: int | None = None, last: int | None = None,
             sets: dict | None = None, max_refs: int | None = None,
             stages: dict | None = None, max_wide_share: float | None = None) -> list[dict]:
    """Faults of a numbered plan. Each fault names ids so a fix can target them.
    ``first``/``last`` limit coverage to a chunk (default: the whole script).
    ``sets`` (places defined so far) switches on the slot and position checks.
    ``max_refs`` makes a shot that needs more references than that an error."""
    by_id = {s["id"]: s for s in sentences}
    first = first if first is not None else sentences[0]["id"]
    last = last if last is not None else sentences[-1]["id"]
    faults: list[dict] = []
    nxt = first
    prev_id = None
    refs = (reg or {}).get("refs", {})
    run_framing, run_len, prev_place = None, 0, "\0"
    place_slot_owner: dict[tuple[str, str], tuple[str, str, str]] = {}
    ch_subject_checks: list[tuple[str, str, re.Pattern, re.Pattern]] = []
    if reg is not None:
        raw_names: list[tuple[str, str]] = []
        last_counts: dict[str, int] = {}
        for fam in sorted(reg.get("families", {})):
            if refs.get(fam, {}).get("kind") == "CH":
                full = character_name(fam)
                if len(full) >= 3:
                    raw_names.append((fam, full))
                    parts = full.split()
                    if len(parts) > 1 and len(parts[-1]) >= 3:
                        last_counts[parts[-1]] = last_counts.get(parts[-1], 0) + 1
        generic_skip = {"man", "woman", "boy", "girl", "child", "kid", "dad", "mom", "boss", "clerk", "driver"}
        seen_pairs: set[tuple[str, str]] = set()
        for fam, full in raw_names:
            cands = [full]
            parts = full.split()
            if len(parts) > 1 and last_counts.get(parts[-1]) == 1 and parts[-1] not in generic_skip:
                cands.append(parts[-1])
            for nm in cands:
                if (fam, nm) not in seen_pairs:
                    seen_pairs.add((fam, nm))
                    ch_subject_checks.append((
                        fam, nm,
                        re.compile(rf"^\s*{re.escape(nm)}\b", re.I),
                        re.compile(rf"\bshow\s+{re.escape(nm)}\b", re.I),
                    ))
    for sc in scenes:
        slot_of: dict[str, str] = {}
        scene_slot_owner: dict[str, tuple[str, str]] = {}
        scene_variants: dict[str, set] = {}
        mix_warned = False
        st = (sets or {}).get(sc.get("place")) if sets is not None and sc.get("place") else None
        if sets is not None and sc.get("place") and st is None and any(sh.get("who") for sh in sc["shots"]):
            faults.append(_fault("error", sc["id"], f"scene {sc['id']}: place {sc['place']} has no set "
                                                    f"(define its slots and views in 'sets')", scenes=[sc["id"]]))
        if not sc.get("place") and any(sh.get("who") for sh in sc["shots"]):
            faults.append(_fault("error", sc["id"], f"scene {sc['id']}: people are shown but the scene has no place. "
                                 f"Pick the place from the PLACES list or define a NEW place in \"sets\" (with a "
                                 f"\"new_ref\"), make it the scene's place, and give every person a slot in "
                                 f"positions in every shot of the scene. Replace the shots {', '.join(sh['id'] for sh in sc['shots'])} "
                                 f"with the same sentences", [sh["id"] for sh in sc["shots"]], [sc["id"]]))
        new_place = sc.get("place") != prev_place
        prev_place = sc.get("place")
        if not sc["shots"]:
            faults.append(_fault("error", sc["id"], f"scene {sc['id']} has no shots", scenes=[sc["id"]]))
        place = sc.get("place")
        if place and reg is not None:
            r = refs.get(place)
            if r is None:
                faults.append(_fault("error", sc["id"], f"scene {sc['id']}: place {place} is not in the registry",
                                     scenes=[sc["id"]]))
            elif r["kind"] != "BG":
                faults.append(_fault("error", sc["id"], f"scene {sc['id']}: place {place} is not a BG_ reference",
                                     scenes=[sc["id"]]))
        for sh in sc["shots"]:
            sid = sh["id"]
            a, b = sh.get("from"), sh.get("to")
            ok = all(isinstance(v, int) and not isinstance(v, bool) for v in (a, b))
            if not ok or a > b or a < first or b > last or a not in by_id or b not in by_id:
                faults.append(_fault("error", sid, f"{sid}: from/to must be sentence numbers {first}-{last} with from <= to "
                                                   f"(got {a!r}-{b!r})", [sid], [sc["id"]]))
                prev_id = sid
                continue
            if a != nxt:
                kind = "gap" if a > nxt else "overlap"
                lo, hi = (nxt, a - 1) if a > nxt else (a, nxt - 1)
                faults.append(_fault("error", sid, f"{kind} at sentences {lo}-{hi} before {sid}"
                                                   + (f" (after {prev_id})" if prev_id else ""),
                                     [x for x in (prev_id, sid) if x], [sc["id"]]))
            nxt = b + 1
            prev_id = sid
            hold = (by_id[b]["end_ms"] - by_id[a]["start_ms"]) / 1000
            n_sent = b - a + 1
            if hold > max_hold:
                lvl = "error" if n_sent > 1 else "warning"
                faults.append(_fault(lvl, sid, f"{sid}: holds {hold:.1f}s, over the {max_hold:g}s limit"
                                               + (" - split it between sentences" if n_sent > 1
                                                  else " (one sentence; cannot be split)"), [sid], [sc["id"]]))
            elif hold < min_hold:
                faults.append(_fault("warning", sid, f"{sid}: holds {hold:.1f}s, under the {min_hold:g}s minimum - "
                                                     f"join it to a neighbour if the idea is the same", [sid], [sc["id"]]))
            pur = sh.get("purpose", "")
            if not pur:
                faults.append(_fault("warning", sid, f"{sid}: no purpose (what the picture must make the viewer see)",
                                     [sid], [sc["id"]]))
            elif len(pur.split()) < 3 or VAGUE_PURPOSE.match(pur):
                faults.append(_fault("warning", sid, f"{sid}: the purpose {pur!r} is a mood, not a visible decision; "
                                                     f"say what the picture must show", [sid], [sc["id"]]))
            said = _figures_said(" ".join(by_id[i].get("text", "") for i in range(a, b + 1) if i in by_id))
            # the action and props are copied into the picture prompt; the purpose only guides the composition
            for label, text in (("action", sh.get("action", "")),) + tuple(
                    (f"props {k}", v) for k, v in (sh.get("props") or {}).items()):
                extra = _figures_in(text) - said
                if extra:
                    faults.append(_fault("warning", sid, f"{sid}: the {label} contains the figure {_list_figs(extra)}, "
                                                         f"which the narration of this shot does not say. Never invent "
                                                         f"figures: say sizes and amounts in words (\"a small cottage\") "
                                                         f"or leave them out", [sid], [sc["id"]]))
            for o in (sh.get("props") or {}):
                if o not in (sh.get("objects") or []):
                    faults.append(_fault("error", sid, f"{sid}: props names {o}, which is not in this shot's objects",
                                         [sid], [sc["id"]]))
            if reg is not None and stages is not None:
                faults += variant_faults(sh, sc, reg, stages)
            if not sh.get("action"):
                faults.append(_fault("error", sid, f"{sid}: no action", [sid], [sc["id"]]))
            elif len(sh["action"]) > ACTION_WARN_CHARS:
                faults.append(_fault("warning", sid, f"{sid}: action is {len(sh['action'])} characters; "
                                                     f"keep it to ONE visible action", [sid], [sc["id"]]))
            if reg is not None:
                nar_text = " ".join(by_id[k].get("text", "") for k in range(a, b + 1))
                who_fams = {refs.get(r, {}).get("family", r) for r in sh.get("who", [])}
                obj_fams = {refs.get(r, {}).get("family", r) for r in sh.get("objects", [])}
                act_low = (sh.get("action") or "").lower()
                # Confirmed remote-caller co-location (blocking error):
                # Trigger ONLY when two separate phones are active in the same place (e.g. both people
                # holding/speaking on phones), never when one person takes a call while a companion listens nearby.
                if len(sh.get("who", [])) >= 2 and sc.get("place") and re.search(
                        r"\b(?:on the phone|calls?|call him|call her|phone rings|hang up)\b", nar_text, re.I):
                    phone_mentions = len(re.findall(r"\b(?:phone|cellphone|smartphone|receiver|handset)s?\b", act_low))
                    both_on_phone = bool(re.search(r"\b(?:both|each)\b.{0,25}\b(?:phone|cellphone|smartphone)s?\b", act_low))
                    if phone_mentions >= 2 or both_on_phone:
                        faults.append(_fault("error", sid, f"{sid}: narration describes a remote phone call but {len(sh['who'])} people share one place ({sc.get('place')}); "
                                                           f"split remote callers into separate scenes/places", [sid], [sc["id"]]))
                st_cur = (sets or {}).get(sc.get("place")) if sc.get("place") else None
                if st_cur and sh.get("positions") and re.search(r"\b(?:soccer field|grass field|on the field|in the field)\b", act_low):
                    slot_labels = {x["id"]: str(x.get("label") or x["id"]) for x in st_cur.get("slots", []) if isinstance(x, dict)}
                    if len(sh["positions"]) >= 2 and all(re.search(r"\b(?:bleacher|bench|chair|seat|stool)\b", slot_labels.get(k, k), re.I) for k in sh["positions"]):
                        faults.append(_fault("error", sid, f"{sid}: action describes someone on the field, but every person in 'positions' is assigned a seat/bleacher slot; "
                                                           f"add a matching field spot instead of putting them on a bench", [sid], [sc["id"]]))
                for fam in reg.get("families", {}):
                    info = refs.get(fam, {})
                    kind = info.get("kind")
                    if kind == "CH":
                        cname = character_name(fam)
                        if len(cname) >= 3 and re.search(rf"\b{re.escape(cname)}\b", nar_text, re.I) and fam not in who_fams:
                            # Do not demand a character who is merely spoken of in someone else's dialogue
                            # (e.g. "Diane and I can float it, he said") or cited as a possessive reference ("Uncle Ray's recommendation").
                            merely_discussed = bool(
                                re.search(r"\b(?:he|she|you|i)\s+(?:said|says|say|asked|asks|told|tells|whispered|whispers)\b", nar_text, re.I)
                                or re.search(rf"\b{re.escape(cname)}(?:'s|\s+and\s+i)\b", nar_text, re.I)
                            )
                            if not merely_discussed:
                                faults.append(_fault("warning", sid, f"{sid}: narration mentions {cname.title()} ({fam}) who is not in 'who'; "
                                                                     f"show the mentioned character on screen", [sid], [sc["id"]]))
                    elif kind == "OBJ":
                        oname = object_name(fam)
                        if len(oname) >= 3 and re.search(rf"\b{re.escape(oname)}\b", nar_text, re.I) and fam not in obj_fams and oname not in act_low:
                            faults.append(_fault("warning", sid, f"{sid}: narration mentions {oname} ({fam}) which is not in 'objects' or 'action'; "
                                                                 f"show the mentioned object on screen", [sid], [sc["id"]]))
                fams: dict[str, set] = {}
                for ref in sh.get("who", []):
                    if ref in refs:
                        fams.setdefault(refs[ref]["family"], set()).add(ref)
                        scene_variants.setdefault(refs[ref]["family"], set()).add(ref)
                for fam, ids in fams.items():
                    if len(ids) > 1:
                        faults.append(_fault("warning", sid, f"{sid}: {' and '.join(sorted(ids))} are versions of the "
                                                             f"same person but both are in one shot", [sid], [sc["id"]]))
                if not mix_warned:
                    for fam, ids in scene_variants.items():
                        if len(ids) > 1:
                            faults.append(_fault("warning", sid, f"scene {sc['id']}: {' and '.join(sorted(ids))} both "
                                                                 f"appear; check the version is right in every shot",
                                                 [sid], [sc["id"]]))
                            mix_warned = True
                            break
            if max_refs:
                place_needed = ([sc["place"]] if sc.get("place")
                                and not (sh.get("framing") == "tight"
                                         and (sh.get("who") or sh.get("objects"))) else [])
                need = list(dict.fromkeys(list(sh.get("who", [])) + place_needed
                                          + list(sh.get("objects", []))))
                if len(need) > max_refs:
                    faults.append(_fault("error", sid, f"{sid}: needs {len(need)} references ({', '.join(need)}) but "
                                                       f"at most {max_refs} fit; drop an object or split the shot",
                                         [sid], [sc["id"]]))
            fr = sh.get("framing")
            if fr not in FRAMINGS:
                faults.append(_fault("error", sid, f"{sid}: framing must be wide, medium or tight (got {fr!r})",
                                     [sid], [sc["id"]]))
            else:
                if fr == "tight" and len(sh.get("who", [])) > 2:
                    faults.append(_fault("warning", sid, f"{sid}: tight framing with {len(sh['who'])} people; "
                                                         f"tight shows one subject, at most two", [sid], [sc["id"]]))
                run_len = run_len + 1 if fr == run_framing else 1
                run_framing = fr
                if run_len == SAME_FRAMING_RUN + 1:
                    faults.append(_fault("warning", sid, f"{sid}: more than {SAME_FRAMING_RUN} {fr} shots in a row; "
                                                         f"vary the framing", [sid], [sc["id"]]))
            if (len(sc["shots"]) >= 2 and sh is sc["shots"][1]
                    and sc["shots"][0].get("framing") == "wide" and fr == "wide"
                    and not sc["shots"][0].get("who") and not sh.get("who")):
                faults.append(_fault("warning", sid, f"{sc['id']}: opens with two consecutive empty wide shots "
                                                     f"({sc['shots'][0]['id']} and {sid}); bring a person, action, "
                                                     f"or key prop into frame sooner",
                                     [sc["shots"][0]["id"], sid], [sc["id"]]))
            if st is not None and not st["slots"] and sh.get("positions"):
                faults.append(_fault("error", sid, f"{sid}: positions are given but {sc['place']} has no slots; "
                                                   f"define its slots in 'sets' or leave positions empty",
                                     [sid], [sc["id"]]))
            if st is not None and st["slots"]:
                ids = [x["id"] for x in st["slots"]]
                pos, moved = sh.get("positions", {}), set(sh.get("moved", []))
                if sh.get("view") and sh["view"] not in [v["id"] for v in st["views"]]:
                    faults.append(_fault("error", sid, f"{sid}: view {sh['view']!r} is not a view of {sc['place']}",
                                         [sid], [sc["id"]]))
                for slot in pos:
                    if slot not in ids:
                        faults.append(_fault("error", sid, f"{sid}: slot {slot!r} is not a slot of {sc['place']} "
                                                           f"(slots: {', '.join(ids)})", [sid], [sc["id"]]))
                who = sh.get("who", [])
                holders = list(pos.values())
                for person in who:
                    if person not in holders:
                        faults.append(_fault("error", sid, f"{sid}: {person} is in the shot but has no slot in positions",
                                             [sid], [sc["id"]]))
                for person in set(holders):
                    if person not in who:
                        faults.append(_fault("error", sid, f"{sid}: {person} has a slot but is not in 'who'",
                                             [sid], [sc["id"]]))
                    if holders.count(person) > 1:
                        faults.append(_fault("error", sid, f"{sid}: {person} is in more than one slot",
                                             [sid], [sc["id"]]))
                for slot, person in pos.items():
                    before = slot_of.get(person)
                    if before and before != slot and person not in moved:
                        faults.append(_fault("error", sid, f"{sid}: {person} changes from slot {before} to {slot} "
                                                           f"but is not listed in 'moved'", [sid], [sc["id"]]))
                    slot_of[person] = slot
                    pfam = refs.get(person, {}).get("family", person)
                    if slot in scene_slot_owner:
                        prev_fam, prev_person = scene_slot_owner[slot]
                        if prev_fam != pfam:
                            if person in moved:
                                scene_slot_owner[slot] = (pfam, person)
                            else:
                                faults.append(_fault("error", sid, f"{sid}: slot {slot} belongs to {prev_person} in this "
                                                                   f"scene; {person} cannot take {prev_person}'s slot",
                                                     [sid], [sc["id"]]))
                    else:
                        scene_slot_owner[slot] = (pfam, person)
                    if place:
                        pk = (place, slot)
                        if pk in place_slot_owner:
                            prev_fam, prev_person, prev_sid = place_slot_owner[pk]
                            if prev_fam != pfam:
                                faults.append(_fault("warning", sid, f"{sid}: {person} uses slot {slot} of {place}, "
                                                                     f"which belonged to {prev_person} in {prev_sid}; "
                                                                     f"keep each character in their own slot",
                                                     [sid], [sc["id"]]))
                        else:
                            place_slot_owner[pk] = (pfam, person, sid)
                for person in moved:
                    if person not in pos.values():
                        faults.append(_fault("warning", sid, f"{sid}: {person} is listed in 'moved' but has no slot",
                                             [sid], [sc["id"]]))
            if reg is not None and ch_subject_checks:
                who_fams = {refs.get(p, {}).get("family", p) for p in sh.get("who", [])}
                act_text = sh.get("action", "")
                pur_text = sh.get("purpose", "")
                flagged_fams: set[str] = set()
                for fam, nm, act_pat, pur_pat in ch_subject_checks:
                    if fam in who_fams or fam in flagged_fams:
                        continue
                    if act_pat.search(act_text):
                        flagged_fams.add(fam)
                        faults.append(_fault("error", sid, f"{sid}: action puts {nm} ({fam}) as the subject, "
                                                           f"but {fam} is not in 'who'", [sid], [sc["id"]]))
                    elif pur_pat.search(pur_text):
                        flagged_fams.add(fam)
                        faults.append(_fault("error", sid, f"{sid}: purpose asks to show {nm} ({fam}), "
                                                           f"but {fam} is not in 'who'", [sid], [sc["id"]]))
            if reg is not None:
                for key, want in (("who", {"CH", "other"}), ("objects", {"OBJ"})):
                    for ref in sh.get(key, []):
                        r = refs.get(ref)
                        if r is None:
                            faults.append(_fault("error", sid, f"{sid}: {ref} in {key} is not in the registry",
                                                 [sid], [sc["id"]]))
                        elif r["kind"] not in want:
                            faults.append(_fault("error", sid, f"{sid}: {ref} cannot be in {key}", [sid], [sc["id"]]))
            low = [i for i in range(a, b + 1) if by_id[i].get("flagged")]
            if low:
                faults.append(_fault("warning", sid, f"{sid}: timing of sentence(s) {', '.join(map(str, low))} is "
                                                     f"uncertain (low alignment confidence)", [sid], [sc["id"]]))
    if nxt != last + 1:
        faults.append(_fault("error", prev_id or "plan", f"sentences {nxt}-{last} are not covered by any shot",
                             [prev_id] if prev_id else []))
    if sets is not None:
        faults.extend(seating_faults(scenes, sets))
    all_shots = [sh for sc in scenes for sh in sc["shots"]]
    wide = [sh for sh in all_shots if sh.get("framing") == "wide"]
    share = MAX_WIDE_SHARE if max_wide_share is None else float(max_wide_share)
    if len(all_shots) >= 8 and len(wide) > share * len(all_shots):
        faults.append(_fault("warning", wide[0]["id"],
                             f"{len(wide)} of {len(all_shots)} shots are wide; keep wide to about "
                             f"{round(share * 100)}% and use medium or tight where the surroundings "
                             f"do not matter", [x["id"] for x in wide], []))
    return faults


_SEAT_WORDS = re.compile(r"\b(chair|seat|stool|bench|sofa|couch|booth|passenger|driver)\b", re.I)
_SIT_VERBS = re.compile(r"\b(sit|sits|sitting|seated|sat)\b", re.I)


def _seat_slots(st: dict | None) -> tuple[set, bool]:
    """(ids of the slots that are seats, whether the place also has a standing slot)."""
    if not st:
        return set(), False
    seats = {x["id"] for x in st.get("slots", []) if _SEAT_WORDS.search(str(x.get("label") or x["id"]))}
    return seats, any(x["id"] not in seats for x in st.get("slots", []))


def seating_faults(scenes: list[dict], sets: dict | None) -> list[dict]:
    """Too many shots in a row where everybody sits (an error naming the shots
    after the allowed run) and too large a share of seated shots (a warning).
    Places with no standing slot (a car, two chairs) are left out: nobody can stand there."""
    seated_flags: list[tuple[dict, dict, bool]] = []
    for sc in scenes:
        st = (sets or {}).get(sc.get("place")) if sc.get("place") else None
        seats, can_stand = _seat_slots(st)
        exempt = st is not None and not can_stand
        for sh in sc["shots"]:
            pos = sh.get("positions") or {}
            if exempt:
                seated = False
            elif pos:
                seated = sum(slot in seats for slot in pos) * 2 >= len(pos)     # at least half of them sit
            else:
                seated = bool(_SIT_VERBS.search(sh.get("action", "")))
            seated_flags.append((sc, sh, seated))
    faults, run = [], []
    for sc, sh, seated in seated_flags + [(None, None, False)]:
        if seated:
            run.append((sc, sh))
            continue
        if len(run) > MAX_SEATED_RUN:
            tail = run[MAX_SEATED_RUN:]
            ids = [x[1]["id"] for x in tail]
            same_place = len({x[0].get("place") for x in run}) == 1 and bool(run[0][0].get("place"))
            seated_conversation = same_place and any(len(x[1].get("positions") or {}) >= 2 for x in run)
            lvl = "warning" if seated_conversation else "error"
            faults.append(_fault(
                lvl, ids[0],
                f"{ids[0]} to {ids[-1]}: {len(run)} shots in a row where most people are seated (the limit is "
                f"{MAX_SEATED_RUN}). Change the shots {', '.join(ids)}: show the action standing, walking or "
                f"working (use a standing slot of the place and list the person in 'moved'), or in another place "
                f"where the narration allows (outside, the street, a car, work). Keep the same sentences. The shots after these stay as they are, so list a person in 'moved' again if they sit back down.",
                ids, sorted({x[0]["id"] for x in tail})))
        run = []
    total = len(seated_flags)
    n = sum(1 for _, _, f in seated_flags if f)
    if total >= 10 and n / total > MAX_SEATED_SHARE:
        faults.append(_fault("warning", "plan", f"{n} of {total} shots ({n / total:.0%}) show most people seated; "
                             f"vary the actions and the places"))
    return faults


# ---- fix: only the faulty items -------------------------------------------------------

FIX_SCHEMA = """{
  "fixes": [
    {"replaces": ["S03_02", "S03_03"],
     "shots": [ {"from": 14, "to": 16, "framing": "medium", "action": "...", "purpose": "...", "who": [], "positions": {}, "moved": [], "objects": [], "props": {}} ]},
    {"scene": "S03", "place": "BG_... or null", "summary": "...", "status": "actual", "lighting": "...", "background": "..."},
    {"replaces_scene": "S03", "scenes": [ {"place": "BG_...", "summary": "...", "status": "actual", "lighting": "...", "shots": [...]} ]},
    {"sets": {"BG_...": {"layout": "...", "slots": [{"id": "chair_1", "label": "first chair at the table"}],
                         "views": [{"id": "wide", "label": "from the doorway", "left_to_right": ["chair_1"]}],
                         "new_ref": "only for a NEW place"}}},
    {"characters": {"CH_...": {"new_ref": "how a NEW person looks, for the reference picture"}}},
    {"objects": {"OBJ_...": {"new_ref": "how a NEW object looks, for the reference picture"}}}
    (in "positions" the KEY is the slot id and the VALUE is the person id: {"chair_1": "CH_..."})
  ]
}"""


def build_fix_prompt(scenes: list[dict], faults: list[dict], sentences: list[dict], reg: dict, *,
                     min_hold: float = DEFAULT_MIN_HOLD, max_hold: float = DEFAULT_MAX_HOLD,
                     sets: dict | None = None, stages: dict | None = None) -> str:
    """A prompt about ONLY the faulty shots and scenes, plus the neighbours a
    coverage fault needs. The model returns only those items."""
    errs = [f for f in faults if f["level"] == "error"]
    bad_shots = list(dict.fromkeys(s for f in errs for s in f["shots"]))
    bad_scenes = list(dict.fromkeys(s for f in errs for s in f["scenes"] if not f["shots"]))
    by_id = {s["id"]: s for s in sentences}
    flat = [(sc, sh) for sc in scenes for sh in sc["shots"]]
    out = ["Some items of the plan you made have faults. Correct ONLY the items below. "
           "Do not return any other item.", ""]
    out.append("FAULTS:\n" + "\n".join(f"- {f['msg']}" for f in errs))
    pairs = []
    shot_by_id = {sh["id"]: sh for sc in scenes for sh in sc["shots"]}
    for f in errs:
        if len(f["shots"]) == 2 and all(i in shot_by_id for i in f["shots"]):
            x, y = (shot_by_id[i] for i in f["shots"])
            if all(isinstance(v.get(k), int) for v in (x, y) for k in ("from", "to")):
                pairs.append(f"- {f['shots'][0]} and {f['shots'][1]} must be replaced TOGETHER: your replacement "
                             f"must cover sentences {min(x['from'], y['from'])}-{max(x['to'], y['to'])} exactly.")
    if pairs:
        out.append("HOW TO FIX THE GAPS AND OVERLAPS:\n" + "\n".join(pairs))
    out.append("")
    out.append("THE ITEMS TO CORRECT (current content):")
    for sc, sh in flat:
        if sh["id"] in bad_shots:
            a, b = sh.get("from"), sh.get("to")
            out.append(f"{sh['id']} (scene {sc['id']}, place {sc.get('place')}): " + json.dumps(
                {k: sh.get(k) for k in ("from", "to", "framing", "view", "purpose", "action", "who", "positions", "moved",
                                        "objects", "props") if k in sh}, ensure_ascii=False))
            if isinstance(a, int) and isinstance(b, int) and a in by_id and b in by_id:
                for i in range(a, b + 1):
                    s = by_id[i]
                    out.append(f"    [{i}] ({(s['end_ms'] - s['start_ms']) / 1000:.1f}s) {s['text']}")
    for sc in scenes:
        if sc["id"] in bad_scenes:
            out.append(f"scene {sc['id']}: " + json.dumps({k: sc.get(k) for k in ("place", "summary", "status", "lighting", "background")
                                                           if k in sc},
                                                          ensure_ascii=False))
    places = {sc.get("place") for sc in scenes if sc.get("place")
              and (sc["id"] in bad_scenes or any(sh["id"] in bad_shots for sh in sc["shots"]))}
    if sets is not None:
        known = {p: sets[p] for p in places if p in sets}
        if known:
            out.append("")
            out.append("THE SETS OF THESE PLACES:\n" + describe_sets(known))
        missing = sorted(p for p in places if p not in sets)
        if missing:
            out.append("")
            out.append("THESE PLACES HAVE NO SET YET (define each in 'sets'): " + ", ".join(missing))
    tl = describe_timeline(reg, stages)
    if tl:
        out.append("")
        out.append(tl)
    ids = sorted({r for r in reg["refs"]})
    out.append("")
    out.append(f"HOLD LIMITS: {min_hold:g}s to {max_hold:g}s per shot. Valid ids: " + ", ".join(ids))
    out.append("")
    if any("no place" in f["msg"] or "NEW place" in f["msg"] for f in errs):
        out.append(NEW_PLACES_GUIDE)
        out.append("")
    out.append("RULES: a replacement for one or more consecutive shots must cover exactly the same "
               "sentence numbers as the shots it replaces, with no gap or overlap. A shot may be "
               "split into several or joined with a neighbour listed above. Reply with one JSON "
               "object only:\n" + FIX_SCHEMA)
    return "\n".join(out)


def apply_fix(scenes: list[dict], reply_text: str, sets: dict | None = None,
              notes: list[str] | None = None) -> tuple[list[dict], list[str]]:
    """Merge a fix reply into the plan. Returns (new plan, problems). When there
    are problems the plan (and ``sets``) are returned unchanged. A fix may add or
    replace the set of a place when ``sets`` is given."""
    problems: list[str] = []
    try:
        data = extract_json(reply_text)
    except ValueError as exc:
        return scenes, [str(exc)]
    fixes = data.get("fixes") if isinstance(data, dict) else None
    if not isinstance(fixes, list) or not fixes:
        return scenes, ["the reply has no fixes[]"]
    new = json.loads(json.dumps(scenes))
    new_sets: dict = {}
    scene_split = False
    for fx in fixes:
        if not isinstance(fx, dict):
            problems.append("a fix is not an object")
            continue
        if "sets" in fx or "characters" in fx or "objects" in fx:
            if sets is None:
                problems.append("this plan has no sets to change")
            else:
                try:
                    new_sets.update(parse_sets({"sets": fx.get("sets"), "characters": fx.get("characters"),
                                                "objects": fx.get("objects")}))
                except ValueError as exc:
                    problems.append(str(exc))
            continue
        if "replaces_scene" in fx:
            sid = str(fx.get("replaces_scene") or "").strip()
            si = next((idx for idx, s in enumerate(new) if s.get("id") == sid), None)
            if si is None:
                problems.append(f"unknown scene {sid}")
                continue
            old_shots = new[si].get("shots") or []
            if not old_shots:
                problems.append(f"{sid}: scene has no shots to replace")
                continue
            try:
                repl_scenes = parse_reply(json.dumps({"scenes": fx.get("scenes")}))
            except ValueError as exc:
                problems.append(f"{sid}: {exc}")
                continue
            if not repl_scenes or not all(sc.get("shots") for sc in repl_scenes):
                problems.append(f"{sid}: replacement scenes must each have shots")
                continue
            flat_repl = [sh for sc in repl_scenes for sh in sc["shots"]]
            if (flat_repl[0]["from"], flat_repl[-1]["to"]) != (old_shots[0]["from"], old_shots[-1]["to"]):
                problems.append(f"{sid}: replacement scenes must cover sentences {old_shots[0]['from']}-{old_shots[-1]['to']}")
                continue
            for a, b in zip(flat_repl, flat_repl[1:]):
                if b["from"] != a["to"] + 1:
                    problems.append(f"{sid}: replacement scenes have a sentence gap or overlap between {a['to']} and {b['from']}")
                    break
            else:
                for idx_r, rsc in enumerate(repl_scenes, 1):
                    rsc["id"] = f"_{sid}_part{idx_r}"
                for sh in flat_repl:
                    sh["_fixed"] = True
                new[si:si + 1] = repl_scenes
                scene_split = True
            continue
        if "replaces" in fx:
            ids = fx.get("replaces")
            if not isinstance(ids, list) or not ids:
                problems.append("'replaces' must list shot ids")
                continue
            loc = [(si, hi) for si, sc in enumerate(new) for hi, sh in enumerate(sc["shots"]) if sh.get("id") in ids]
            if len(loc) != len(set(ids)):
                problems.append(f"unknown shot id in {ids}")
                continue
            if len({si for si, _ in loc}) != 1 or [h for _, h in loc] != list(range(loc[0][1], loc[0][1] + len(loc))):
                problems.append(f"{ids} are not consecutive shots of one scene")
                continue
            si, h0 = loc[0]
            old = new[si]["shots"][h0:h0 + len(loc)]
            if "scenes" in fx:
                try:
                    repl_scenes = parse_reply(json.dumps({"scenes": fx.get("scenes")}))
                except ValueError as exc:
                    problems.append(f"{ids}: {exc}")
                    continue
                if not repl_scenes or not all(sc.get("shots") for sc in repl_scenes):
                    problems.append(f"{ids}: replacement scenes must each have shots")
                    continue
                flat_repl = [sh for sc in repl_scenes for sh in sc["shots"]]
                if (flat_repl[0]["from"], flat_repl[-1]["to"]) != (old[0]["from"], old[-1]["to"]):
                    problems.append(f"{ids}: replacement scenes must cover sentences {old[0]['from']}-{old[-1]['to']}")
                    continue
                for a, b in zip(flat_repl, flat_repl[1:]):
                    if b["from"] != a["to"] + 1:
                        problems.append(f"{ids}: replacement scenes have a sentence gap or overlap between {a['to']} and {b['from']}")
                        break
                else:
                    for idx_r, rsc in enumerate(repl_scenes, 1):
                        rsc["id"] = f"_{new[si].get('id', 'sc')}_part{idx_r}"
                    for sh in flat_repl:
                        sh["_fixed"] = True
                    orig_sc = new[si]
                    before = orig_sc["shots"][:h0]
                    after = orig_sc["shots"][h0 + len(loc):]
                    pieces = []
                    if before:
                        pieces.append({**orig_sc, "shots": before})
                    pieces.extend(repl_scenes)
                    if after:
                        pieces.append({**orig_sc, "shots": after})
                    new[si:si + 1] = pieces
                    scene_split = True
                continue
            try:
                repl = parse_reply(json.dumps({"scenes": [{"shots": fx.get("shots")}]}))[0]["shots"]
            except ValueError as exc:
                problems.append(f"{ids}: {exc}")
                continue
            if not repl:
                problems.append(f"{ids}: no replacement shots")
                continue
            if (repl[0]["from"], repl[-1]["to"]) != (old[0]["from"], old[-1]["to"]):
                problems.append(f"{ids}: the replacement must cover sentences {old[0]['from']}-{old[-1]['to']}")
                continue
            new[si]["shots"][h0:h0 + len(loc)] = repl
            for sh in repl:
                sh["_fixed"] = True
        elif "scene" in fx:
            sc = next((s for s in new if s.get("id") == fx["scene"]), None)
            if sc is None:
                problems.append(f"unknown scene {fx['scene']}")
                continue
            if "place" in fx:
                sc["place"] = (str(fx["place"]).strip() or None) if fx["place"] else None
            for k in ("summary", "status", "lighting", "background"):
                if k in fx:
                    sc[k] = str(fx[k]).strip()
        else:
            problems.append("a fix needs 'replaces', 'replaces_scene', 'scene' or 'sets'")
    if problems:
        return scenes, problems
    if sets is not None:
        sets.update(new_sets)
    for sc in new:                        # the shot after a replaced block was not part of the fix:
        shots = sc["shots"]               # a person it moves is moved because of the fix, so note it
        last = {}                          # person -> slot, from the replaced shots
        for sh in shots:
            if sh.get("_fixed"):
                last.update({who: k for k, who in (sh.get("positions") or {}).items()})
            else:
                for k, who in (sh.get("positions") or {}).items():
                    if who in last:
                        if last[who] != k and who not in sh.get("moved", []):
                            sh.setdefault("moved", []).append(who)
                            if notes is not None:
                                notes.append(f"{who} is now listed in 'moved' in a shot after the fix "
                                             f"(it moves from {last[who]} to {k})")
                        last.pop(who)          # only the first shot after the fix needs the note
        for sh in shots:
            sh.pop("_fixed", None)
    if scene_split:
        new = number(new)
    else:
        for sc in new:                        # renumber shot ids inside scenes
            for j, sh in enumerate(sc["shots"], 1):
                sh["id"] = f"{sc['id']}_{j:02d}"
    return new, []


# ---- files ---------------------------------------------------------------------------

def save(pdir, scenes: list[dict], approved: bool = False, sets: dict | None = None) -> Path:
    out = Path(pdir) / PLAN_DIR
    out.mkdir(parents=True, exist_ok=True)
    p = out / BREAKDOWN_FILE
    p.write_text(json.dumps({"approved": approved, "sets": sets or {}, "scenes": scenes}, indent=1,
                            ensure_ascii=False),
                 encoding="utf-8")
    return p


def load(pdir) -> dict | None:
    p = Path(pdir) / PLAN_DIR / BREAKDOWN_FILE
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
