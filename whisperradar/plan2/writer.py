"""Step 4: the prompt-writer pass. The planner decided WHAT is in each shot; this
pass writes the image prompt for it under the channel's policy, with any model.

Same loop as the breakdown: a prompt for a group of shots, one JSON reply,
code validates, and a fix prompt carries only the faulty shots. The policy is
text in the prompt AND checked by code, so a model that ignores it is caught.
"""
from __future__ import annotations

import json
import re

from . import breakdown as B, export as X

GROUP_SHOTS = 30

POLICY = """CHANNEL POLICY (applies to every prompt):
1. READABLE TEXT: the picture has no readable words at all: no signs, labels, captions, logos, book or
   screen text, no speech bubbles. A sign, banner, label, document or notebook is drawn blank
   or turned away. Never write quoted words or "reading ..." / "labeled ..." / "says ..." in a prompt.
2. FIGURES: let the narration carry routine amounts, percentages, rates, and dates—do not invent a
   phone screen or blank paper just to show a number. Show a figure only when the narration
   explicitly places a phone, laptop, tablet, or calculator screen in the scene, with the figure
   exactly as the narration says it. Never on paper, a check, a receipt, a document, a sign or any
   other prop (those are drawn blank). If no device fits the moment, leave the figure out of the
   prompt and show the action without it. Never invent a figure the narration does not say.
3. CONTENT: nothing an image generator refuses. Dark or painful moments are shown by implication
   (faces, posture, a closed door), never graphic.
4. ACTION: one believable everyday moment, no metaphor made literal, no filler gesture. Every person
   and object does what the row says, and the people keep their positions. When the narration
   specifies a garment (e.g. a denim jacket, flannel, or work uniform), include it while keeping
   the person's face and build from the character ref."""

SCHEMA = """{"prompts": [{"id": "S01_01", "prompt": "..."}]}"""

_ID = re.compile(r"\b((?:CH|BG|OBJ)_[A-Z0-9]+(?:_[A-Z0-9]+)*)\b")
_TAGGED = re.compile(r"\(((?:CH|BG|OBJ)_[A-Z0-9]+(?:_[A-Z0-9]+)*)\)")
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
# amounts, percentages, comma or decimal numbers, dates; bare numbers (house numbers, ages) are not figures
_FIGURE = re.compile(rf"[$\u20ac\u00a3]\d[\d,]*(?:\.\d+)?|\d[\d,.]*\s?%|\d{{1,3}}(?:,\d{{3}})+|\d+\.\d+|"
                     rf"{_MONTH} \d+|\d+(?:st|nd|rd|th)\b|\d+(?= (?:dollars?|percent|per cent)\b)")
_TEXTY = re.compile(r"\"|“|\b(?:reads|reading|says|saying|labell?ed|captioned|inscribed|written)\b", re.I)


def _norm(tok: str) -> str:
    return re.sub(r"[^\d.]", "", tok).rstrip(".")


_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen".split())}
_UNITS.update({"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
               "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14,
               "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18, "nineteenth": 19,
               "twentieth": 20, "thirtieth": 30})
_TENS = {w: 10 * (i + 2) for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_WORD = re.compile(r"[a-z]+(?:-[a-z]+)?")


def _spoken_numbers(text: str) -> set[str]:
    """Numbers said in words ("four thousand", "three seventy-five", "point three") as digit strings."""
    toks = re.findall(r"[a-z]+|\d[\d,.]*|[.,;:!?]", text.lower().replace("-", " "))
    out, cur, total, seen, i = set(), 0, 0, False, 0
    def flush():
        nonlocal cur, total, seen
        if seen:
            out.add(str(total + cur))
        cur = total = 0
        seen = False
    while i < len(toks):
        t = toks[i]
        if t in _UNITS:
            if i and toks[i - 1] in _UNITS:
                flush()
            cur += _UNITS[t]; seen = True
        elif t in _TENS:
            cur += _TENS[t]; seen = True
        elif t == "hundred" and seen:
            cur = (cur or 1) * 100
        elif t in ("thousand", "million") and seen:
            total += (cur or 1) * (1000 if t == "thousand" else 1_000_000); cur = 0
        elif t == "point" and seen:
            flush_val = total + cur
            j, frac = i + 1, ""
            while j < len(toks) and toks[j] in _UNITS and _UNITS[toks[j]] < 10:
                frac += str(_UNITS[toks[j]]); j += 1
            if frac:
                out.add(f"{flush_val}.{frac}"); cur = total = 0; seen = False; i = j; continue
            flush()
        elif t == "and" and seen:
            pass
        else:
            flush()
        i += 1
    flush()
    return out


def _figures(text: str) -> set[str]:
    out = set()
    for m in _FIGURE.finditer(text):
        tok = m.group(0)
        if re.match(_MONTH, tok):                      # "October 4": the day is the figure
            tok = tok.split()[-1]
        n = _norm(tok)
        if n:
            out.add(n)
    return out


def _said(text: str) -> set[str]:
    """Figures the narration says, as digits or in words."""
    return _figures(text) | _spoken_numbers(text)


def group_shots(flat: list, size: int = GROUP_SHOTS) -> list[list]:
    """Groups of whole scenes, about ``size`` shots each."""
    out, cur, n = [], [], 0
    last = None
    for item in flat:
        sc = item["scene"]["id"]
        if n >= size and sc != last:
            out.append(cur)
            cur, n = [], 0
        cur.append(item)
        n += 1
        last = sc
    if cur:
        out.append(cur)
    return out


def items(breakdown: dict, sentences: list[dict], reg: dict, *, style: str = "",
          max_refs: int = X.DEFAULT_MAX_REFS, flow_limit: int = X.FLOW_LIMIT,
          branch: bool = True) -> tuple[list[dict], int]:
    """One entry per shot: its facts, its refs and a draft prompt. Also the prompt budget."""
    sets = breakdown.get("sets", {})
    reg = B.add_new_places(reg, sets)
    budget = flow_limit - (len(style.strip()) + 1 if style.strip() else 0) - 5
    by_id = {s["id"]: s for s in sentences}
    names: dict[str, set] = {}                      # word of a person's title -> ids whose title has it
    for rid, r in reg["refs"].items():
        if r.get("kind") in ("CH", "other"):
            for w in re.findall(r"[a-z']+", X._title(reg, rid).lower()):
                names.setdefault(w, set()).add(rid)
    out, seen = [], set()
    cont = X.continuity([(sc, sh) for sc in breakdown["scenes"] for sh in sc["shots"]], max_refs) if branch else {}
    for sc in breakdown["scenes"]:
        place = sc.get("place")
        st = sets.get(place) if place else None
        for sh in sc["shots"]:
            refs, _ = X.shot_refs(sh, place, max_refs)
            sh2 = {**sh, "objects": [o for o in sh.get("objects", []) if o in refs]}
            req: list = []
            light = X.scene_lighting(sc, st)
            draft = X.build_prompt(sh2, sc, st, reg, refs, budget=budget, first_in_scene=sc["id"] not in seen,
                                   anchor=sh["id"] in cont, required=req, lighting=light,
                                   background=sc.get("background", ""))
            seen.add(sc["id"])
            narr = " ".join(by_id[i]["text"] for i in range(sh["from"], sh["to"] + 1) if i in by_id)
            labels = {x["id"]: str(x.get("label") or x["id"]) for x in (st or {}).get("slots", [])}
            out.append({"id": sh["id"], "scene": sc, "shot": sh2, "refs": refs, "draft": draft, "narration": narr,
                        "place_title": X._title(reg, place) if place else "", "names": names,
                        "master": cont.get(sh["id"]), "required": req,
                        "facts": _facts(sh2, sc, st, reg, light),
                        "seats": [(seat_label(labels.get(k, k)), v) for k, v in (sh.get("positions") or {}).items()
                                  if st and B._SEAT_WORDS.search(labels.get(k, k))
                                  and not _NOT_A_SEAT.search(labels.get(k, k))],
                        "placement": [labels.get(k, k) for k in (sh.get("positions") or {})] if st else []})
    return out, budget


def _facts(sh: dict, sc: dict, st: dict | None, reg: dict, light: str) -> dict:
    """The approved facts of a shot, as the writer and any reviewer must see them. A fact the plan does not
    have stays None: it is reported as not given, never filled in."""
    people = []
    for i in sh.get("who", []):
        info = reg["refs"].get(i, {})
        people.append((i, X._title(reg, i), str(info.get("description") or "").strip()[:300]))
    return {
        "purpose": sh.get("purpose") or None, "action": sh.get("action", ""),
        "framing": sh.get("framing"), "people": people,
        "positions": B.describe_placement(st, sh.get("view"), sh["positions"]) if st and sh.get("positions") else None,
        "layout": (st or {}).get("layout") if sh.get("framing") == "wide" else None, "lighting": light or None,
        "background": sc.get("background") or None,
        "props": sh.get("props") or None,
        "objects": [(o, X._title(reg, o)) for o in sh.get("objects", [])],
    }


def context_block(it: dict) -> str:
    """The same grounding for the first prompt, the fix prompt and a review."""
    f = it["facts"]
    nope = lambda what: f"not given (do not invent {what})"
    lines = [
        f"  approved facts for {it['id']} (do not change, add to or contradict them):",
        f"    purpose: {f['purpose'] or nope('one; it only guides the composition and is never drawn')}",
        f"    action: {f['action']}",
        "    people: " + ("; ".join(f"{n} ({i}): {d or 'no description given'}" for i, n, d in f["people"])
                          or "nobody"),
        f"    positions: {f['positions'] or 'none'}",
        f"    layout: {f['layout'] or nope('furniture')}",
        f"    lighting: {f['lighting'] or nope('a light; follow the channel style')}",
        f"    established background people: {f['background'] or 'none stated (add nobody)'}",
        "    props: " + ("; ".join(f"{k}: {v}" for k, v in f["props"].items()) if f["props"]
                         else nope("who holds what")),
        "    objects: " + ("; ".join(f"{n} ({i})" for i, n in f["objects"]) or "none"),
    ]
    return "\n".join(lines)


def build_prompt(group: list[dict], budget: int, *, previous: str = "") -> str:
    rows = []
    for it in group:
        figs = sorted(_said(it["narration"]))
        rows.append(f"{it['id']} [{it['shot'].get('framing')}] refs: {', '.join(it['refs'])}"
                    + (f" + the approved image of {it['master']} attached as the master" if it.get("master") else "")
                    + f"\n  narration: {it['narration']}\n"
                    f"  figures in the narration: {', '.join(figs) if figs else 'none'}\n"
                    f"{context_block(it)}\n"
                    f"  draft: {it['draft']}")
    return (
        "You write the final image prompt for each shot of a storyboard. The storyboard already decided who "
        "is in each shot, where, who stands where and what happens. Keep all of that. Your job is to say it "
        "clearly as one picture and to obey the channel policy.\n\n" + POLICY + "\n\n"
        f"RULES\n- Each prompt is at most {budget} characters (hard limit) and describes content only: no style words, "
        "the channel style is added separately.\n"
        "- Start from the draft: keep its framing, place, positions and camera. Name every ref right after the words "
        "that describe it as `Name (REF_ID)`, spelled exactly, for exactly the refs listed for the shot and no other "
        "ids. Do not attach an id to anyone or anything not in the shot.\n"
        "- Copy these sentences of the draft word for word (they are checked): the opening sentence about the "
        "references or the attached approved master image and the closing keep clause. The `Layout:`, "
        "`Lighting:` and `Background` sentences may be written shorter, but every fact in them must stay.\n"
        f"- LENGTH: aim for {max(budget - 40, 100)} characters or fewer. The references carry faces and default "
        "clothing, so never describe faces or default outfits (only mention a garment when the narration explicitly "
        "names one, such as a jacket, flannel, or uniform); spend the words on action, positions and the facts above. "
        "The prompt is rejected if it is over the limit.\n"
        "- The approved facts under each shot are the truth: say each person in their own seat or spot (one "
        "phrase per person: `Name (ID) in the driver seat`), keep who does what to whom exactly as the action "
        "says, keep the lighting and the established background people, and never add a person, prop or "
        "light that the facts do not give.\n"
        "- Keep each person on the side of the frame the draft gives, and keep the draft's position words (the "
        "seat or spot names) so every prompt, close-ups too, says where each person is.\n"
        "- FRAMING DISCIPLINE (Nano Banana): on tight (close-up) shots, crop tightly around the subject's "
        "face/hands/object filling the frame, keep character ref clothing unless the narration specifies a garment, and NEVER add "
        "full-room layout or wide establishing angles. On medium shots, frame from the waist up so characters "
        "fill most of the frame height, seat or place them at the room's own single table/furniture matching "
        "its orientation in the room ref (never duplicate a table or desk behind them), and vary the camera "
        "angle (front, side two-shot, over-the-shoulder) instead of repeating a wide establishing view.\n"
        "- Reply with ONE json code block and nothing else: " + SCHEMA + "\n\n"
        "SHOTS\n" + "\n\n".join(rows))


def parse_reply(text: str) -> dict[str, str]:
    data = B.extract_json(text)
    rows = data.get("prompts") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("the reply has no prompts[]")
    out = {}
    for r in rows:
        if not isinstance(r, dict) or not r.get("id") or not isinstance(r.get("prompt"), str):
            raise ValueError("every entry needs an id and a prompt string")
        out[str(r["id"])] = r["prompt"].strip()
    return out


_PLACE_STOP = {"the", "and", "at", "of", "on", "in", "to", "from", "near", "side", "first", "second", "third",
               "seat", "seated", "sitting", "chair", "along", "one", "table", "standing"}


_SEAT_GENERIC = {"seat", "seats", "chair", "chairs", "the", "an", "in", "on", "of", "at", "side", "seated",
                 "sitting", "standing", "sits", "stands"}
_NOT_A_SEAT = X._NOT_A_SEAT
seat_label = X.seat_label
_SEAT_TAIL = re.compile(r"(?:\s+(?:seat|seats|chair|chairs|bench|benches|stool|stools|booth|sofa|couch))+", re.I)
_SURFACE_NOUNS = {"desk", "table", "counter", "bar", "window", "door", "wall", "bookshelf", "shelf"}
_DIRECTION_MODS = {"left", "right", "front", "back", "rear", "near", "far", "center", "middle", "other", "opposite"}
_SEAT_NOUNS = {"seat", "seats", "chair", "chairs", "bench", "benches", "stool", "stools", "booth", "sofa", "couch"}
_PERSON_NAME = re.compile(r"[A-Za-z']+ \((?:CH_[A-Z0-9_]+)\)")
_PERSON_TAG = re.compile(r"\((CH_[A-Z0-9_]+|[A-Z]{2,4}_[A-Z0-9_]+)\)")


def _seat_words(label: str) -> set[str]:
    """The words that tell this seat from the others; a label made only of generic words ("chair") keeps them."""
    toks = [w for w in re.findall(r"[a-z]+", label.lower()) if len(w) > 2]
    return {w for w in toks if w not in _SEAT_GENERIC} or set(toks)


def _mentions(sentence: str, words: dict[str, set[str]]) -> list[tuple[int, int, str]]:
    """(start, end, seat label) of every place a seat is named. An occurrence of a seat word names the
    seat whose words score best in the surrounding text; a tie names no seat."""
    out: list[tuple[int, int, str]] = []
    low = sentence.lower()
    for m in re.finditer(r"[a-z]+", low):
        tok = m.group(0)
        near = set(re.findall(r"[a-z]+", low[max(0, m.start() - 30): m.end() + 30]))
        tail_m = _SEAT_TAIL.match(low, m.end())
        end = tail_m.end() if tail_m else m.end()
        score = {}
        for lab, w in words.items():
            if tok not in w:
                continue
            # A surface noun ("desk", "table", "counter") only names a seat like "desk chair"
            # when followed by a seat noun ("desk chair", not "beside the desk" / "toward the desk").
            lab_toks = set(re.findall(r"[a-z]+", lab.lower()))
            if tok in _SURFACE_NOUNS and (lab_toks & _SEAT_NOUNS) and end == m.end():
                continue
            # A directional modifier ("left", "right", "front") only names a seat like "left chair" or
            # "left side of the park bench" when a seat noun follows nearby (not "left column", "left hand", "left of frame").
            if tok in _DIRECTION_MODS and (lab_toks & _SEAT_NOUNS):
                ahead_toks = re.findall(r"[a-z]+", low[m.end(): m.end() + 30])
                if not (set(ahead_toks) & _SEAT_NOUNS):
                    continue
            score[lab] = len(w & near) / len(w)
        if not score:
            continue
        top = max(score.values())
        best = [lab for lab, s in score.items() if s == top]
        if len(best) != 1:
            continue
        if out and out[-1][2] == best[0] and m.start() - out[-1][1] <= 30:
            out[-1] = (out[-1][0], max(end, out[-1][1]), best[0])
        else:
            out.append((m.start(), end, best[0]))
    return out


# A seat phrase followed by "to / from / toward / with ... <Name>" points AT that person ("explaining his hesitation
# across the desk to Nadine"); it does not put them in the seat. Only a phrase that runs straight into the name
# ("..., and in the driver seat Joe (CH_J)") introduces the next person.
_LINKS_TO_NEXT = re.compile(r"\b(?:to|from|toward|towards|at|with|for|by|beside|near|about|of|than|as)\b", re.I)


def _owner_of(sentence: str, start: int, end: int, people: list[tuple[int, int, str]]) -> str | None:
    """The person a seat mention belongs to: the person named just before it, unless the seat phrase
    introduces the next person ("..., and in the driver seat Joe (CH_J)")."""
    before = [p for p in people if p[1] <= start]
    after = [p for p in people if p[0] >= end]
    prev = before[-1] if before else None
    nxt = after[0] if after else None
    if prev and nxt:
        gap_before = sentence[prev[1]:start]
        gap_after = sentence[end:nxt[0]]
        if (re.search(r",|\band\b|\bwhile\b", gap_before) and not re.search(r"[,;:]", gap_after)
                and len(gap_after) <= 20 and not _LINKS_TO_NEXT.search(gap_after)):
            return nxt[2]
        return prev[2]
    return (prev or nxt or (0, 0, None))[2]


def seat_faults(text: str, seats: list[tuple[str, str]], others: list[str] | None = None) -> list[str]:
    """Each seated person must be tied to their OWN seat: the seat words are attached to the person named
    next to them in the same sentence, and that person must be the seat's owner. Finding both words
    somewhere is not enough, and a seat given to the wrong person or to two people fails. This is a wording
    check; it cannot tell what the sentence means beyond who is named at which seat."""
    if not seats:
        return []
    words = {}
    for label, _ in seats:
        w = _seat_words(label)
        shared = set().union(*[_seat_words(o) for o in (others or []) if seat_label(o) != label]) if others else set()
        words[label] = (w - shared) or w            # a word another position also uses (the desk) tells nothing
    owner_of = dict(seats)
    tied: dict[str, set] = {label: set() for label in words}
    for sentence in re.split(r"[.;!?\n]", text):
        if sentence.lstrip().lower().startswith("left to right:"):
            continue
        people = [(m.start(), m.end(), m.group(1)) for m in _PERSON_TAG.finditer(sentence)
                  if not m.group(1).startswith(("BG_", "OBJ_"))]
        masked = _PERSON_NAME.sub(lambda m: " " * len(m.group(0)), sentence)       # a person's own name is not a seat word
        for start, end, label in _mentions(masked, words):
            who = _owner_of(sentence, start, end, people)
            if who:
                tied[label].add(who)
    bad: list[str] = []
    tagged = set(_TAGGED.findall(text))
    for label, owner in seats:
        others = sorted(tied[label] - {owner})
        if others:
            bad.append(f"it puts {' and '.join(others)} in the {label}; that seat belongs to {owner}")
        elif owner not in tied[label] and owner in tagged:
            bad.append(f'it does not tie {owner} to the {label}; write "Name ({owner}) in the {label}"')
    return bad


def check_prompt(it: dict, text: str, budget: int) -> list[str]:
    """What is wrong with one written prompt (empty list = fine)."""
    bad = []
    if not text:
        return ["the prompt is empty"]
    if len(text) > budget:
        bad.append(f"{len(text)} characters, the limit is {budget}")
    tags = set(_TAGGED.findall(text))
    for i in it["refs"]:
        if i not in tags:
            bad.append(f"ref {i} is attached to the shot but not named as (ID) in the prompt")
    for i in set(_ID.findall(text)) - set(it["refs"]):
        bad.append(f"{i} is not a ref of this shot; remove it")
    for m in re.finditer(r"([A-Za-z']+) \((CH_[A-Z0-9_]+)\)", text):
        owners = it.get("names", {}).get(m.group(1).lower())
        if owners and m.group(2) not in owners:
            bad.append(f"the prompt says {m.group(1)} but tags it {m.group(2)}; tag every name with its own id")
    low = text.lower()
    bad += X.safeguard_faults(text, it.get("required", []))
    bad += seat_faults(text, it.get("seats", []), it.get("placement", []))
    plain = _TAGGED.sub("", text)
    if it["place_title"]:
        plain = plain.replace(it["place_title"], "")
    if _TEXTY.search(plain):
        bad.append("it asks for readable text (quotes, reading, says, labeled, written); draw signs, labels and documents blank")
    figs = _figures(plain)
    allowed = _said(it["narration"])
    for f in sorted(figs - allowed):
        bad.append(f"the figure {f} is not in the narration; never invent figures")
    if figs and not any(w in plain.lower() for w in X.DEVICE_WORDS):
        bad.append("it shows a figure without a phone, laptop, tablet or calculator screen carrying it; "
                   "put it on a visible device screen or leave the figure out")
    if plain.count("$") or plain.count("%"):
        if not any(w in plain.lower() for w in X.DEVICE_WORDS):
            bad.append("an amount or percentage is written in the prompt with no device screen carrying it")
    return bad


def trim_to_budget(it: dict, text: str, budget: int) -> str | None:
    """A prompt that is over the limit and has no other fault: take the articles out of the sentences that
    are not required wording (the reference-roles, master-image and keep sentences stay exactly as they are).
    Returns the shorter text, or None when that is not enough or it would break another check."""
    if len(text) <= budget or any("characters, the limit" not in f for f in check_prompt(it, text, budget)):
        return None
    protected = {re.sub(r"\s+", " ", s).strip().lower().rstrip(".") for n, s in it.get("required", [])
                 if n not in X.SCENE_PIECES}
    parts = re.split(r"(?<=\.)\s+", text.strip())
    out = []
    for part in parts:
        if re.sub(r"\s+", " ", part).strip().lower().rstrip(".") in protected:
            out.append(part)
        else:
            out.append(re.sub(r"  +", " ", re.sub(r"\b(?:the|a|an)\s+", "", part, flags=re.I)))
    new = " ".join(out)
    if len(new) > budget:                         # still over: possessives too ("at his side" -> "at side")
        out = [p if re.sub(r"\s+", " ", p).strip().lower().rstrip(".") in protected
               else re.sub(r"  +", " ", re.sub(r"\b(?:his|her|their|its)\s+", "", p, flags=re.I)) for p in out]
        new = " ".join(out)
    if len(new) > budget:                         # still over: safe filler adverbs and framing modifiers
        def _trim_extra(p: str) -> str:
            p = re.sub(r"\b(?:quietly|slowly|softly|gently|carefully|knowingly|steadily|slightly|lightly|calmly|briefly|simply)\s+", "", p, flags=re.I)
            p = re.sub(r"\bWaist-up medium shot\b", "Medium shot", p)
            p = re.sub(r"\bwaist-up medium shot\b", "medium shot", p)
            p = re.sub(r"\bChest-up tight\b", "Tight", p)
            p = re.sub(r"\bchest-up tight\b", "tight", p)
            return re.sub(r"  +", " ", p).strip()
        out = [p if re.sub(r"\s+", " ", p).strip().lower().rstrip(".") in protected else _trim_extra(p) for p in out]
        new = " ".join(out)
    return new if len(new) <= budget and not check_prompt(it, new, budget) else None


def validate(group: list[dict], written: dict[str, str], budget: int) -> dict[str, list[str]]:
    """shot id -> faults, only for shots with faults."""
    faults: dict[str, list[str]] = {}
    ids = {it["id"] for it in group}
    for it in group:
        if it["id"] not in written:
            faults[it["id"]] = ["no prompt for this shot"]
        else:
            f = check_prompt(it, written[it["id"]], budget)
            if f:
                faults[it["id"]] = f
    for extra in sorted(set(written) - ids):
        faults[extra] = ["this id is not in this group; remove it"]
    return faults


def build_fix_prompt(group: list[dict], written: dict[str, str], faults: dict[str, list[str]], budget: int) -> str:
    by = {it["id"]: it for it in group}
    rows = []
    for sid, f in faults.items():
        it = by.get(sid)
        if not it:
            continue
        rows.append(f"{sid} [{it['shot'].get('framing')}] refs: {', '.join(it['refs'])}\n"
                    f"  narration: {it['narration']}\n"
                    f"{context_block(it)}\n"
                    f"  draft: {it['draft']}\n"
                    f"  your prompt: {written.get(sid, '(none)')}\n"
                    f"  faults: " + "; ".join(f))
    return ("Some of the prompts you wrote break the rules. Rewrite ONLY these, nothing else.\n\n" + POLICY +
            f"\n\nEach prompt is at most {budget} characters, names every listed ref as `Name (REF_ID)` and no other id.\n"
            "The approved facts under each shot are the truth: keep who does what to whom, each person in their own "
            "seat (one phrase per person), the lighting and the established background people; never add what they do "
            "not give. Copy the draft's reference-role (or master image) sentence and keep clause word for word; the layout, "
            "lighting and background sentences may be shorter but keep every fact. If the prompt is too long, "
            f"cut to {max(budget - 40, 100)} characters or fewer: no faces or default clothing (only keep a garment if "
            "the narration explicitly names it), shorter action wording.\n"
            "Reply with ONE json code block and nothing else: " + SCHEMA + "\n\nSHOTS TO FIX\n" + "\n\n".join(rows))


REVIEW_SCHEMA = """{"review": [{"id": "S01_01", "roles_ok": true, "seats_ok": true, "action_ok": true, "narration_ok": true, "note": "one line, only if something is wrong"}]}"""


def build_review_prompt(group: list[dict], written: dict[str, str]) -> str:
    """A SEPARATE semantic review of written prompts against BOTH the narration and the approved facts:
    who does what to whom, who sits where, whether the place/job/prop ownership/physical presence fits
    the narration. It is a model's reading, not a manual review; it never approves an image."""
    rows = []
    for it in group:
        rows.append(f"{it['id']}\n  narration: {it['narration']}\n{context_block(it)}\n"
                    f"  prompt to review: {written.get(it['id'], '(none)')}")
    return ("Review the image prompts below against BOTH the narration and the approved facts of each shot. "
            "For every shot answer:\n"
            "- roles_ok: the person who acts in the action is the one who acts in the prompt, and the one who "
            "receives is the one who receives (nobody reversed).\n"
            "- seats_ok: every person sits or stands where the facts put them.\n"
            "- action_ok: nothing was added, dropped or changed (people, props, lighting, background people). "
            "Channel policy REQUIRES drawing signs, pads, documents, clipboards, envelopes, and checks blank or turned away "
            "(and omitting readable words like 'For Sale'/'Sold' or figures on paper), so adding 'blank'/'turned away' or "
            "omitting printed text/figures on paper is NEVER a fault.\n"
            "- narration_ok: the place, job, prop ownership, clothing, and physical presence actually fit the "
            "narration (no wrong workplace, no remote phone caller standing in the same room, no remembered "
            "person physically in the car, no spoken-of person invented into the room, no wrong prop owner).\n"
            "Answer false only when you can point at the words; put them in note. Reply with ONE json code block: "
            + REVIEW_SCHEMA + "\n\nSHOTS\n" + "\n\n".join(rows))


def parse_review(text: str, expected: list[str] | None = None) -> dict[str, list[str]]:
    """shot id -> what the reviewer objected to (only shots with an objection).
    A review that cannot be trusted raises ValueError instead of looking clear: it must be JSON with one row
    for every expected shot (and no other), each verdict a real true or false, and a note with every false."""
    data = B.extract_json(text)
    rows = data.get("review") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("the reply has no review[] rows")
    problems: list[str] = []
    seen: dict[str, dict] = {}
    for r in rows:
        if not isinstance(r, dict) or not str(r.get("id") or "").strip():
            problems.append("a row has no id")
            continue
        sid = str(r["id"]).strip()
        if sid in seen:
            problems.append(f"{sid} appears twice")
        seen[sid] = r
        checks = ("roles_ok", "seats_ok", "action_ok", "narration_ok")
        for k in checks:
            if not isinstance(r.get(k), bool):
                problems.append(f"{sid}: {k} must be true or false (got {r.get(k)!r})")
        if any(r.get(k) is False for k in checks) and not str(r.get("note") or "").strip():
            problems.append(f"{sid}: a false verdict needs a note that points at the words")
    if expected is not None:
        missing = [i for i in expected if i not in seen]
        extra = [i for i in seen if i not in expected]
        if missing:
            problems.append("no row for " + ", ".join(missing[:10]) + (" ..." if len(missing) > 10 else ""))
        if extra:
            problems.append("rows for shots that are not in this group: " + ", ".join(extra[:10]))
    if problems:
        raise ValueError("invalid review, not used: " + "; ".join(problems[:12]))
    out: dict[str, list[str]] = {}
    for sid, r in seen.items():
        checks = ("roles_ok", "seats_ok", "action_ok", "narration_ok")
        bad = [k for k in checks if r.get(k) is False]
        if bad:
            out[sid] = [f"{k[:-3]} not ok: {r['note']}" for k in bad]
    return out
