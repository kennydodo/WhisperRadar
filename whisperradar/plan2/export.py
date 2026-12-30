"""plan2 step 5: breakdown.json -> shotlist.json (the file the rest of the pipeline reads).

Everything here is derived by code from the approved breakdown: cue ranges
from the SRT timing, asset names, motion and type codes, the reference list
of each shot (capped), and an image prompt assembled from the shot's action,
its placement and its place's layout. Nothing knows a name, age or place.
"""
from __future__ import annotations

import re

from . import breakdown as B

FRAMING_PHRASE = {
    "wide": "Wide shot",
    "medium": "Waist-up medium shot",
    "tight": "Tight chest-up close-up filling the frame",
}
TIGHT_INSERT_PHRASE = "Tight close-up insert filling the frame"
FLOW_LIMIT = 2420      # Flow takes style + one prompt together (studio.FLOWBATCH_MAX_PROMPT_CHARS)
DEVICE_WORDS = ("laptop", "phone", "screen", "tablet", "monitor", "computer", "calculator")
DEFAULT_MAX_REFS = 6
DEFAULT_MOTIONS = ("ZI", "ZO")
MAX_MOTION_RUN = 3


def _title(reg: dict, ident: str) -> str:
    info = reg["refs"].get(ident) or {}
    return str(info.get("description") or ident).title()


# ---- cues ---------------------------------------------------------------------------

def cue_ranges(shots: list[dict], sentences: list[dict], cues: list[dict]) -> tuple[list[str], list[str]]:
    """'a-b' cue ranges that tile 1..len(cues) exactly, one per shot. A cue
    shared by two sentences goes to the shot that speaks more of it."""
    by_id = {s["id"]: s for s in sentences}
    last_cue = len(cues)
    cuts: list[int] = []
    faults: list[str] = []
    for i, sh in enumerate(shots):
        a = by_id[sh["to"]]
        if i == len(shots) - 1:
            cuts.append(last_cue)
            continue
        b = by_id[sh["to"] + 1]
        cut = a["cue_last"]
        if a["cue_last"] == b["cue_first"]:
            c = cues[a["cue_last"] - 1]
            mid = (c["start_ms"] + c["end_ms"]) / 2
            cut = a["cue_last"] if b["start_ms"] > mid else a["cue_last"] - 1
        cuts.append(cut)
    out, prev = [], 0
    for i, cut in enumerate(cuts):
        if cut <= prev:                       # a shot inside one shared cue
            cut = prev + 1
            cuts[i] = cut
            faults.append(f"{shots[i]['id']}: all its words sit in one shared cue; given cue {cut}")
        out.append(f"{prev + 1}-{cut}")
        prev = cut
    if prev > last_cue:
        faults.append("cue ranges run past the last cue")
    return out, faults


# ---- motion and type ----------------------------------------------------------------

def motions(shots: list[dict], codes=DEFAULT_MOTIONS, max_run: int = MAX_MOTION_RUN) -> list[str]:
    """tight pushes in, wide pulls out, medium alternates; never more than
    ``max_run`` of the same code in a row."""
    codes = tuple(codes) or DEFAULT_MOTIONS
    if len(codes) == 1:
        return [codes[0]] * len(shots)
    zi, zo = codes[0], codes[1]
    out: list[str] = []
    for sh in shots:
        f = sh.get("framing")
        m = zi if f == "tight" else zo if f == "wide" else (zo if out and out[-1] == zi else zi)
        if len(out) >= max_run and all(x == m for x in out[-max_run:]):
            m = zo if m == zi else zi
        out.append(m)
    return out


# ---- prompt ---------------------------------------------------------------------------

_TAG = re.compile(r"\s*\[((?:CH|BG|OBJ)_[A-Z0-9_]+)\]")


def _prompt_text(text: str, reg: dict, chosen: dict[str, str]) -> str:
    """Names in ``text`` get the id of the version used in this shot, in
    parentheses; names of things that are not in the shot lose their tag."""
    tagged = B.tag_names(text, reg)
    tagged = re.sub(r"(\[[A-Z]{2,4}_[A-Z0-9_]+\])(?:\s*\1)+", r"\1", tagged)     # the planner may have tagged a name already

    def sub(m):
        fam = reg["refs"].get(m.group(1), {}).get("family", m.group(1))
        ident = chosen.get(fam)
        return f" ({ident})" if ident else ""
    return _TAG.sub(sub, tagged)


def _retag(text: str, reg: dict, chosen: dict[str, str]) -> str:
    """A planner's [ID] tags inside scene text become (ID) for what is in this shot and vanish for the rest."""
    return _TAG.sub(lambda m: (lambda i: f" ({i})" if i else "")(
        chosen.get(reg["refs"].get(m.group(1), {}).get("family", m.group(1)))), text)


def shot_refs(sh: dict, place: str | None, max_refs: int) -> tuple[list[str], list[str]]:
    """People first, then the place, then objects; the list is cut at max_refs.
    Tight (close-up) shots drop the wide BG place reference whenever people or objects
    are present, so Nano Banana does not lock onto the wide establishing angle."""
    who = list(sh.get("who", []))
    objs = list(sh.get("objects", []))
    include_place = bool(place) and not (sh.get("framing") == "tight" and (who or objs))
    seen: list[str] = []
    for i in who + ([place] if include_place else []) + objs:
        if i and i not in seen:
            seen.append(i)
    dropped = seen[max_refs:]
    return seen[:max_refs], dropped


def scene_lighting(scene: dict, st: dict | None) -> str:
    """The light of a scene: its own, else the default of its place. Every shot of the scene inherits it."""
    return str(scene.get("lighting") or (st or {}).get("lighting") or "").strip()


def continuity(flat: list[tuple[dict, dict]], max_refs: int | None = None) -> dict[str, str]:
    """shot id -> id of the master shot it continues. In a scene, a master is a shot that is not
    tight and shows people; the shots after it that show only people the master shows, with
    nobody changing seat, continue it (the master image is one more reference, so a shot that
    already needs all ``max_refs`` references is not a follower and renders on its own (they are generated from its approved image). A shot that
    shows someone new starts a new master, so a chain is never longer than one step."""
    out: dict[str, str] = {}
    master = None
    scene = None
    for sc, sh in flat:
        if sc["id"] != scene:
            scene, master = sc["id"], None
        who = set(sh.get("who", []))
        if not sc.get("place") or not who:
            continue
        view = sh.get("view")
        room = max_refs is None or len(shot_refs(sh, sc.get("place"), 10 ** 6)[0]) <= max_refs - 1
        solo_tight_from_group = sh.get("framing") == "tight" and len(who) == 1 and master is not None and len(master[1]) > 1
        if master and who <= master[1] and not sh.get("moved") and view == master[2] and room and not solo_tight_from_group:
            out[sh["id"]] = master[0]
            continue
        master = (sh["id"], who, view) if sh.get("framing") != "tight" else None
    used = set(out.values())
    return out if used else {}


_NOT_A_SEAT = re.compile(r"\b(standing|stands?|door|doorway|window|counter|wall|entrance|gate|curb|porch|"
                         r"steps?|hallway|walking)\b", re.I)
ROLES = {"people": "faces, clothing from character refs",
         "place": "room from room ref",
         "objects": "objects from own refs"}
PLACE_ROLE_MEDIUM = ("room ref for walls, windows, lighting and furniture placement "
                     "(reframe closer at the room's own furniture; never duplicate a table or desk behind the subjects)")
SCENE_PIECES = ("layout", "lighting", "background", "camera")      # checked by their facts, not word for word
COVERAGE = 0.7
NUMBERS = {"one", "two", "three", "four", "five", "six", "seven", "eight", "single", "pair", "both", "double"}
SPATIAL = {"left", "right", "behind", "front", "center", "centre", "back", "far", "corner", "beside", "between",
           "above", "below", "opposite", "against", "across", "inside", "outside", "foreground", "background",
           "rear", "side", "top", "bottom"}
FILLER = {"with", "from", "that", "this", "which", "toward", "towards", "leading", "parked", "near", "into",
          "onto", "over", "along", "between", "through", "while", "where", "wherever", "their", "there",
          "frame", "falls", "also", "just", "very"}


def compact(sentence: str) -> str:
    """A shorter wording of a scene sentence: filler and articles go, every fact stays."""
    label, sep, body = sentence.partition(":")
    body = re.sub(r"\b(the|a|an|with|leading|parked)\b\s*", "", body, flags=re.I)
    body = re.sub(r"\btoward(s)?\b", "to", body, flags=re.I)
    body = re.sub(r"\b(open|from)\s+", "", body, flags=re.I) if len(body) > 60 else body
    body = re.sub(r"\b(light|lighting)\b(.*?)\b\1\b", r"\1\2", body, flags=re.I)             # "light ... light" says it once
    body = re.sub(r"\s+,", ",", re.sub(r",\s*,", ",", body))
    body = re.sub(r"\s+", " ", body).strip(" ,")
    out = f"{label}{sep} {body}" if sep else body
    return out.rstrip(".") + "."
REQUIRED_PIECES = ("positions", "anchor", "roles", "keep", "layout", "background", "lighting")


DIGITS = {str(i): w for i, w in enumerate(("zero", "one", "two", "three", "four", "five", "six", "seven",
                                             "eight", "nine", "ten"))}
_CLAUSE = re.compile(r"[,;]|\band\b|\bwith\b|\bwhile\b|\bwhere\b")


def _tokens(text: str) -> list[str]:
    return [DIGITS.get(t, t) for t in re.findall(r"[a-z0-9]+", text.lower())]


def relation_faults(approved: str, written: str) -> list[str]:
    """What the written text changes about HOW MANY and WHERE: every count stays bound to its object
    ("2 tables" is not "1 table", "two" == 2) and every position word stays in the clause of the thing
    it was given to (the table stays on the left even if the chairs are on the right)."""
    lost: list[str] = []
    a, w = _tokens(approved), _tokens(written)
    for i, t in enumerate(a):
        if t in NUMBERS:
            stems = {x[:4] for x in a[i + 1:i + 4] if len(x) > 3 and x not in SPATIAL and x not in FILLER}
            if not stems:
                if t not in w:
                    lost.append(t)
                continue
            if not any(w[j] == t and any(x[:4] in stems for x in w[j + 1:j + 4]) for j in range(len(w))):
                lost.append(f"{t} {a[i + 1]}" if i + 1 < len(a) else t)
    w_clauses = [set(_tokens(c)) for c in _CLAUSE.split(written.lower())]
    for clause in _CLAUSE.split(approved.lower()):
        toks = _tokens(clause)
        spatial = {x for x in toks if x in SPATIAL}
        if not spatial:
            continue
        head = []
        for x in toks:
            if x in SPATIAL or x in FILLER:
                break
            if len(x) >= 4 and x not in NUMBERS:
                head.append(x)
        if not head:
            lost += sorted(x for x in spatial if x not in w)
            continue
        subject = head[-1]
        homes = [c for c in w_clauses if any(x.startswith(subject[:5]) for x in c)]
        if homes and not any(spatial <= c for c in homes):
            lost.append(f"{subject}: {' '.join(sorted(spatial))}")
        elif not homes:
            lost += sorted(x for x in spatial if x not in w)
    return lost


def safeguard_faults(text: str, required: list[tuple[str, str]]) -> list[str]:
    """The required sentences (name, exact text) that a prompt does not carry. Whitespace and case are
    ignored; the sentences are the ones the draft opened and closed with."""
    norm = lambda s: re.sub(r"\s+", " ", s).strip().lower().rstrip(".")
    low = norm(text)
    have = set(re.findall(r"[a-z']+", low))
    out = []
    for n, s in required:
        if n in SCENE_PIECES:
            # the facts must all be there, but the writer may compact the wording to fit the budget
            words = sorted({w for w in re.findall(r"[a-z]{4,}", s.lower().split(":", 1)[-1])} - FILLER)
            miss = [w for w in words if w not in have and not any(h.startswith(w[:5]) for h in have)]
            lost = relation_faults(s.lower().split(":", 1)[-1], low)
            if lost:
                out.append(f"it changes the {n}: keep {', '.join(sorted(set(lost))[:8])} exactly as given: {s}")
            elif words and (len(words) - len(miss)) / len(words) < COVERAGE:
                out.append(f"it drops too much of the {n} facts (missing: {', '.join(miss[:8])}); "
                           f"shorter wording is fine, the facts must stay: {s}")
        elif norm(s) not in low:
            out.append(f"it must keep this sentence word for word ({n}): {s}")
    return out


_LEAD = re.compile(r"^(?:seated|sitting|standing)?\s*(?:in|on|at)?\s*(?:the|a|an)?\s*", re.I)


def seat_label(label: str) -> str:
    """The label as a plain seat name ("seated in the driver seat" -> "driver seat")."""
    return _LEAD.sub("", label.strip()).strip() or label


ANCHOR = ("The attached approved scene image is the master for room, seating, lighting and people; faces "
          "and clothing come from the character refs. Only framing and action change.")
ANCHOR_TIGHT = ("The attached approved scene image is the master for lighting and mood; faces and clothing "
                "come from the character refs. Reframe tightly into a close-up filling the frame, cropping the background.")
KEEP = "Keep named people, seats, furniture and anyone established in frame; add nothing new."
KEEP_MEDIUM = "Keep named people, their relative sides, and foreground props; add nothing new."
KEEP_TIGHT = "Keep only the in-frame subject (using character ref clothing unless narration names a garment) and held prop; crop the background tightly and add nothing new."


def build_prompt(sh: dict, scene: dict, st: dict | None, reg: dict, refs: list[str], *,
                 budget: int = 10_000, first_in_scene: bool = False, anchor: bool = False,
                 dropped: list | None = None, required: list | None = None,
                 lighting: str = "", background: str = "") -> str:
    """The draft prompt of a shot. Framing, place and action always. Then, in this order of
    importance and while they fit ``budget``: the positions (as words, else the left-to-right
    order), the master image sentence (anchored shots) or the reference roles, the keep clause, the
    camera and the room layout (wide shots only). Nothing is dropped silently: what did not fit is
    appended to ``dropped`` (when given) as piece names."""
    required = required if required is not None else []
    chosen = {reg["refs"][i].get("family", i): i for i in refs if i in reg["refs"]}
    framing = sh.get("framing")
    is_tight = framing == "tight"
    is_medium = framing == "medium"
    place = scene.get("place")
    if is_tight and not sh.get("who"):
        head = TIGHT_INSERT_PHRASE
    else:
        head = FRAMING_PHRASE.get(framing, "Shot")
    if not is_tight and place and place in reg["refs"] and place in refs:
        head += f", {_title(reg, place)} ({place})"
    action = _prompt_text(sh["action"].strip().rstrip("."), reg, chosen)
    absent = [i for i in refs if (reg["refs"].get(i, {}).get("kind") or "other") in ("CH", "OBJ", "other")
              and f"({i})" not in action]
    also = ("; also in the shot: " + ", ".join(f"{_title(reg, reg['refs'].get(i, {}).get('family', i))} ({i})"
                                               for i in absent)) if absent else ""
    core = head + ". " + action + also + "."
    view = None
    if st and st.get("views"):
        view = next((v for v in st["views"] if v["id"] == sh.get("view")), st["views"][0])
    pos = sh.get("positions") or {}
    kinds = {k: [i for i in refs if (reg["refs"].get(i, {}).get("kind") or "other") in want]
             for k, want in (("people", ("CH", "other")), ("place", ("BG",)), ("objects", ("OBJ",)))}
    place_role = PLACE_ROLE_MEDIUM if is_medium else ROLES["place"]
    roles = []
    if kinds["people"]:
        roles.append(ROLES["people"])
    if kinds["place"]:
        roles.append(place_role)
    if kinds["objects"]:
        roles.append(ROLES["objects"])
    pieces: list[tuple[str, str, str | None, bool]] = []
    if st and pos:
        named = {k: f"{_title(reg, reg['refs'].get(v, {}).get('family', v))} ({v})" for k, v in pos.items()}       # "Joe (CH_JOE)", so a seat is tied to a name
        labels = {x["id"]: str(x.get("label") or x["id"]) for x in st.get("slots", [])}
        seats = [f"{named[k]} in the {seat_label(labels.get(k, k))}" for k in pos
                 if B._SEAT_WORDS.search(labels.get(k, k)) and not _NOT_A_SEAT.search(labels.get(k, k))]
        shorts = []
        ltr = [named[x] for x in (view or {}).get("left_to_right", []) if x in named]
        if ltr and not seats:
            shorts.append("Left to right: " + ", ".join(ltr) + ".")
        if seats:
            shorts.append("Seats: " + "; ".join(seats) + ".")
        pieces.append(("positions", "Positions: " + B.describe_placement(st, sh.get("view"), named) + ".",
                       shorts, True))
    if anchor:
        pieces.append(("anchor", ANCHOR_TIGHT if is_tight else ANCHOR, None, True))
    elif roles:
        pieces.append(("roles", "Refs: " + "; ".join(roles) + ".", None, True))
    if not anchor and (pos or st):
        keep_text = KEEP_TIGHT if is_tight else (KEEP_MEDIUM if is_medium else KEEP)
        pieces.append(("keep", keep_text, None, True))
    if view and view.get("label"):
        default_ltr = (st.get("views") or [{}])[0].get("left_to_right") if st else None
        view_flips_order = bool(default_ltr and view.get("left_to_right") and view["left_to_right"] != default_ltr)
        if not is_tight or (view_flips_order and len(pos) >= 2):
            cam_full = "Camera " + view["label"].rstrip(".") + "."
            pieces.append(("camera", cam_full, compact(cam_full) if view_flips_order else None, view_flips_order))
    if not anchor and not is_tight and background:
        full = "Background, wherever it falls in frame: " + _retag(background.rstrip("."), reg, chosen) + "."
        pieces.append(("background", full, compact(full), True))
    if not anchor and lighting:
        full = "Lighting: " + _retag(lighting.rstrip("."), reg, chosen) + "."
        pieces.append(("lighting", full, compact(full), True))
    if not anchor and framing == "wide" and st and st.get("layout") and st.get("slots"):
        full = "Layout: " + _retag(st["layout"].rstrip("."), reg, chosen) + "."
        pieces.append(("layout", full, compact(full), True))
    required[:] = [(n, f) for n, f, _s, r in pieces if r and n != "positions"]
    order = ("anchor", "roles", "keep", "layout", "background", "lighting", "camera", "positions")
    def fit(core_text: str):
        """Every piece first in its shortest wording, in priority order, then the pieces are upgraded to
        fuller wording while room is left, so a long layout never pushes the lighting out."""
        ranked = sorted(pieces, key=lambda p: order.index(p[0]))
        cands = {n: [c for c in (full, *([short] if isinstance(short, str) else (short or []))) if c]
                 for n, full, short, _r in ranked}
        got: dict[str, str] = {}
        gone: list[str] = []
        left = len(core_text)
        for n, *_ in ranked:
            small = min(cands[n], key=len) if cands[n] else None
            if small and left + 1 + len(small) <= budget:
                got[n] = small
                left += 1 + len(small)
            else:
                gone.append(n)
        for n, *_ in ranked:
            if n in got:
                for c in cands[n]:                       # fullest wording first
                    extra = len(c) - len(got[n])
                    if extra <= 0 or left + extra <= budget:
                        left += max(extra, 0) if c is not got[n] and extra > 0 else 0
                        got[n] = c if extra > 0 or c is got[n] else got[n]
                        break
        return got, gone
    keep, gone = fit(core)
    if any(n in gone for n in ("layout", "lighting", "background", "positions", "keep", "roles", "anchor")):
        tight = head + ". " + re.sub(r"\s+", " ", re.sub(r"\b(the|a|an|his|her|their)\s+", "", action, flags=re.I)) + also + "."
        k2, g2 = fit(tight)
        if len(g2) < len(gone):
            core, keep, gone = tight, k2, g2
    if dropped is not None:
        dropped.extend(gone)
    lead = " ".join(keep[n] for n in ("anchor", "roles") if n in keep)
    tail = " ".join(keep[n] for n in ("positions", "camera", "layout", "background", "lighting", "keep")
                    if n in keep)
    return " ".join(x for x in (lead, core, tail) if x)


# ---- the export -----------------------------------------------------------------------

def export(breakdown: dict, sentences: list[dict], cues: list[dict], reg: dict, *,
           style: str = "", max_refs: int = DEFAULT_MAX_REFS,
           motion_codes=DEFAULT_MOTIONS, flow_limit: int = FLOW_LIMIT,
           written: dict | None = None, branch: bool = True) -> tuple[dict, list[str]]:
    """Returns (shotlist, notes). ``notes`` are things worth a look; none blocks.
    ``written``: shot id -> prompt from the prompt-writer step; used instead of the draft."""
    written = written or {}
    notes: list[str] = []
    sets = breakdown.get("sets", {})
    reg = B.add_new_places(reg, sets)
    flat = [(sc, sh) for sc in breakdown["scenes"] for sh in sc["shots"]]
    shots_only = [sh for _, sh in flat]
    ranges, faults = cue_ranges(shots_only, sentences, cues)
    notes += faults
    mot = motions(shots_only, motion_codes)
    out_shots, out_images = [], []
    used: set[str] = set()
    style = style.strip()
    budget = flow_limit - (len(style) + 1 if style else 0) - 5
    scene_seen: set[str] = set()
    cont = continuity(flat, max_refs) if branch else {}
    blocked: list[str] = []
    asset_of: dict[str, str] = {}
    for (sc, sh), cr, m in zip(flat, ranges, mot):
        place = sc.get("place")
        st = sets.get(place) if place else None
        refs, dropped = shot_refs(sh, place, max_refs)
        if dropped:
            notes.append(f"{sh['id']}: over {max_refs} refs, left out {', '.join(dropped)}")
        used.update(refs)
        sh = {**sh, "objects": [o for o in sh.get("objects", []) if o in refs]}   # objects follow the refs
        kind = "CU" if sh["framing"] == "tight" else "SCN"
        asset = f"{sh['id']}_{kind}_{m}.png"
        names = [_title(reg, i) for i in sh.get("who", [])]
        text = sh["action"]
        if sh["id"] not in written and re.search(r"[$%]", text) and not any(
                w in (text + " " + " ".join(_title(reg, o) for o in sh.get("objects", []))).lower()
                for w in DEVICE_WORDS):
            notes.append(f"{sh['id']}: the action shows an amount but no screen or device carries it: {text[:90]}")
        rec = {
            "cues": cr, "asset": asset, "scene": sc["id"], "motion": m, "framing": sh["framing"],
            "action": text, "note": f"{', '.join(names) or 'no people'}, {sc.get('status', '')}".strip(", "),
            "who": names, "where": _title(reg, place) if place else "",
            "objects": [_title(reg, o) for o in sh.get("objects", [])],
        }
        for key, val in (("purpose", sh.get("purpose")), ("lighting", scene_lighting(sc, st)),
                         ("background", sc.get("background")), ("props", sh.get("props"))):
            if val:
                rec[key] = val
        if sh.get("positions"):
            rec["positions"] = {k: _title(reg, v) for k, v in sh["positions"].items()}
        if st and st.get("layout") and st.get("slots"):
            rec["layout"] = st["layout"]
        out_shots.append(rec)
        lost: list[str] = []
        req: list[tuple[str, str]] = []
        light = scene_lighting(sc, st)
        draft = build_prompt(sh, sc, st, reg, refs, budget=budget, first_in_scene=sc["id"] not in scene_seen,
                             anchor=sh["id"] in cont, dropped=lost, required=req, lighting=light,
                             background=sc.get("background", ""))
        req_names = {n for n, _ in req} | set(REQUIRED_PIECES)
        lost = [x for x in lost if x in req_names]
        if sh["id"] in written:
            blocked += [f"{sh['id']}: {f}" for f in safeguard_faults(written[sh["id"]], req)]
        elif lost:
            blocked.append(f"{sh['id']}: the draft prompt had no room for: {', '.join(lost)} "
                           f"(shorten the action or the style, or run the prompt writer)")
        if written and sh["id"] not in written:
            notes.append(f"{sh['id']}: no written prompt, the draft is used")
        scene_seen.add(sc["id"])
        asset_of[sh["id"]] = asset
        out_images.append({"file": asset, "prompt": written.get(sh["id"]) or draft,
                           "refs": refs, "continues": asset_of.get(cont.get(sh["id"]))})
    notes.append("These are rule checks only: they do not confirm that the right person does the right action, "
                 "or that an image matches its prompt. Look at the generated images.")
    if blocked:
        raise ValueError(f"{len(blocked)} prompts lack required instructions:\n" + "\n".join(blocked[:40]))
    if cont:
        notes.append(f"{len(cont)} shots continue an approved master image of their scene "
                     f"({len(set(cont.values()))} masters); the images stage renders the masters first")
    for sc in breakdown["scenes"]:
        if sc.get("place"):
            used.add(sc["place"])
        else:
            notes.append(f"{sc['id']} (shots {sc['shots'][0]['id']}-{sc['shots'][-1]['id']}) has no place ref, "
                         f"so no background ref and no position lock: {sc.get('summary', '')[:80]}")
    waiting = sorted(i for i in used if reg["refs"].get(i, {}).get("pending"))
    if waiting:
        notes.append("no picture yet, so the shots that use them wait in the images stage: " + ", ".join(waiting))
    chars = {_title(reg, i): [i] for i in sorted(used) if reg["refs"].get(i, {}).get("kind") == "CH"}
    locs = {_title(reg, i): i for i in sorted(used) if reg["refs"].get(i, {}).get("kind") == "BG"}
    objs = {_title(reg, i): i for i in sorted(used) if reg["refs"].get(i, {}).get("kind") == "OBJ"}
    ref_prompts = {}
    for i in sorted(used):
        text = str(reg["refs"].get(i, {}).get("new_ref") or "").strip()
        if text:
            if reg["refs"].get(i, {}).get("kind") == "CH":
                if "full-body" not in text.lower():
                    text = text.rstrip(".") + (". Full-body character reference, standing, relaxed neutral pose, "
                                               "three-quarter view, on a plain flat background. No props, no "
                                               "readable text.")
            elif reg["refs"].get(i, {}).get("kind") == "OBJ":
                if "isolated object" not in text.lower():
                    text = text.rstrip(".") + ". Isolated object reference on a plain flat background. No people, no hands, no readable text."
            elif "no people" not in text.lower():
                text = text.rstrip(".") + ". No people, no readable text."
            ref_prompts[i] = text
    if ref_prompts:
        notes.append("new references (places, people and objects) whose picture has to be generated: " + ", ".join(ref_prompts))
    shotlist = {"style": style.strip(), "shots": out_shots, "images": out_images,
                "refs": {i: reg["refs"].get(i, {}).get("file") for i in sorted(used)}, "refPrompts": ref_prompts,
                "characters": chars, "locations": locs, "objects": objs}
    return shotlist, notes
