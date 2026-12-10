"""Per-channel shotlist-planning profiles (motion policy + presentation).

The manifest-authoring brief (``brief_template.md``) is a template. Everything
in it that depends on HOW a channel's videos are paced and staged is a named
slot - the motion table, the ST / motion-share / hold rules, the canvas sizes
and the checklist lines - and a channel picks a *motion profile* that fills
those slots. A free-text *presentation* block (who is on screen and when:
a host who opens and closes the video, example characters in the middle, a
narrator throughout, no narrator at all...) fills the ``{{PRESENTATION}}``
slot, which renders to nothing when it is empty.

The same profile drives the review gates (``studio.shotlist_pacing``), so the
prompt and the checks can never disagree about what a channel allows.

The "standard" profile is the wording and limits the brief has always had: a
channel with nothing set plans exactly as before.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

TEMPLATE_PATH = Path(__file__).with_name("brief_template.md")

# ---- the standard limits (what the review gates have always enforced) ------
# ST is only for ~1-2-cue shots (~2-4s) and ~10% of shots; no motion code above
# ~40% (PL/PR tighter, at ~10% - they default too easily); a static hold of
# 15s+ is never acceptable.
ST_MAX_HOLD_SECONDS = 5.0
ST_MAX_SHARE = 0.10
MOTION_MAX_SHARE = 0.40
MOTION_MAX_SHARE_OVERRIDES = {"PL": 0.10, "PR": 0.10}
STATIC_LONG_HOLD_SECONDS = 15.0
# ---- explicit motion caps and hold tolerances -------------------------------
# A share cap (ST, one code, a code group) is met when the share is at most the
# cap plus this many percentage points: 10.05% against a ~10% cap is not a fault.
SHARE_TOLERANCE = 0.02
DEFAULT_MIX_TOLERANCE = 0.05
DEFAULT_PACING_TOLERANCE = 0.05
# A hold limit (seconds) is met when the hold is at most the limit plus this
# share of it: with an ST maximum of 5 s, a 6 s ST shot passes. The writer is
# still told the nominal limit; only the app's own check is lenient, so a
# near-miss does not cost a whole re-plan round. Shares of shots have their own
# tolerance above (SHARE_TOLERANCE).
ST_HOLD_TOLERANCE = 0.20       # ST maximum hold
MAX_HOLD_TOLERANCE = 0.20      # the channel's maximum hold per shot, for a SINGLE cue only
# A shot or row made of two or more cues CAN be split at a cue boundary, so it only gets
# this much leniency (a share of the cap): 12 s -> 12.6 s. A single long cue cannot be
# split and keeps MAX_HOLD_TOLERANCE. The channel's custom motion box overrides it.
SPLIT_HOLD_TOLERANCE = 0.05
STATIC_LONG_TOLERANCE = 0.20   # the "long static hold is never acceptable" floor


def hold_limit(seconds: float, tolerance: float) -> float:
    """`seconds` plus the tolerated overshoot, in seconds."""
    return float(seconds) * (1.0 + tolerance)


def split_hold_tol(profile=None, tol=None) -> float:
    """The tolerance for a shot/row of two or more cues (it can be split at a cue
    boundary): the channel's own value, else the small default, never above the
    single-cue tolerance (a channel that set that to 0 is strict everywhere)."""
    single = tol if tol is not None else getattr(profile, "max_hold_tol", MAX_HOLD_TOLERANCE)
    own = getattr(profile, "max_hold_split_tol", None)
    return min(single, SPLIT_HOLD_TOLERANCE if own is None else own)


def row_hold_limit(cap: float, n_cues: int, profile=None, tol=None) -> float:
    """The longest hold accepted for a shot or row of `n_cues` cues: a single cue cannot
    be split, so it keeps the wider tolerance; two or more cues get the narrow one."""
    single = tol if tol is not None else getattr(profile, "max_hold_tol", MAX_HOLD_TOLERANCE)
    return hold_limit(cap, single if n_cues <= 1 else split_hold_tol(profile, single))



# ---- slot texts: the STANDARD preset, extracted verbatim from the brief ----
# (tests/test_brief_profiles.py proves the default render equals the
# original brief, so these cannot drift from it unnoticed)
# PU/PD shots say where their subject sits so the tilt can end on it, not on the
# picture's edge (shot field `land`, read by the video planner).
LAND_RULE = (
    "- `land` (optional, only on PU, PD, PL and PR shots; a sibling of `motion`, e.g. "
    "`\"motion\": \"PD\", \"land\": 80`): where in the picture the shot's main subject sits - the thing "
    "the viewer should be looking at when the move stops. For PU/PD it is how far DOWN the picture "
    "(0 = top edge, 100 = bottom edge); for PL/PR it is how far ACROSS (0 = left edge, 100 = right edge). "
    "The move ends with that point in the middle of the frame instead of on the picture's edge, so it "
    "never lands on empty wall, floor, sky or background. PU travels up, so its `land` is in the upper "
    "half (0-45); PD travels down (55-100); PL travels left (0-45); PR travels right (55-100). Compose the "
    "image so the subject really sits there, and give `land` on every pan or tilt shot."
)

STANDARD_SLOTS: dict[str, str] = {
    "HOLD_RULE": (
        "A hold that runs long must carry motion — a long hold on a static frame is never acceptable (ST is only for short holds, Section 7) — and no hold may exceed the channel's maximum (PACING MATH block)."),
    "MOTION_SECTION": """\
### Motion is assigned with composition, not after it

ST (static) is the exception, not the default. Every other shot carries motion chosen while designing the image — the motion code determines the canvas and the subject placement, so it can never be stamped on afterward. A shot composed as a left/right comparison has no horizontal room to pan; applying PR to it crops a panel off. Motion and composition must agree.

| Visual | Motion | Why |
|---|---|---|
| INF diagram | ZI | push into the mechanism |
| INF wide comparison | ZO | pull back to reveal the full span |
| CMP left/right split | PR / PL | the pan performs the comparison — reveal A, then B |
| CMP top/bottom split | PU / PD | same logic, vertical |
| SCN character beat | ZI | pulls the viewer inward |
| SCN environment | PL / PR | establishes space |
| CU detail | ZO | short hold, pulls out to context |
| HYB scene + graphics | ZI | scene first, graphics revealed by the push |
| PROC stages | PR | pan through the sequence |
| OVR wide concept | PV | panoramic reveal across the whole idea |

Motion must vary. A video where every shot is ZI has the same problem as one where every shot is ST — motion stops reading as expressive and becomes wallpaper. No single motion code above ~40% of shots. PL and PR specifically are capped tighter, at 10% each: they are the easiest motions to reach for by default, and a plan that leans on them flattens into a side-scroll instead of varying with the composition table above.""",
    "MOTION_FIELD_RULE": (
        "- `motion`: ST | ZI | ZO | PL | PR | PU | PD | PV — **must match the motion code in the asset's own filename** (the image was composed for that motion and overscan). Deviate only with a deliberate reason. **ST is rare and special:** use it only on very short holds — roughly 1–2 cues (~2–4 seconds) — and cap it at ~10% of shots, reserving it for compositions that cannot tolerate overscan (tight symmetric close-ups, exact diagrams). Every shot that holds longer must carry motion. Assign motion with composition per the table in Section 5 and vary the codes — no single motion code above ~40% of shots, and PL/PR each capped at 10% of shots (they default too easily; lean on ZI/ZO/PU/PD/PV for the rest of the variety)."),
    "CANVAS_SPEC": (
        "ST/ZI/ZO: 2304x1296 · PL/PR: 2880x1296 (subject left third for PR, right third for PL) · PU/PD: 2304x2160 · PV: 3840x1296"),
    "CHECK_HOLD": (
        "long holds are acceptable only where the idea keeps developing and the shot carries motion — never on ST."),
    "CHECK_MOTION": (
        "ST appears only on ~1–2-cue shots, capped at ~10% of shots, and only where the composition cannot tolerate overscan. Every other shot carries motion that matches its composition and canvas (a PR shot has the subject in the left third on a wide canvas; a ZI shot is centered with overscan; etc.). No single motion code exceeds ~40% of shots. Every motion code in `shots[].motion` matches the motion code in that shot's own filename. Transitions: CROSSFADE, DIP or DIP_WHITE, or SLIDE_LEFT/SLIDE_RIGHT/SLIDE_UP/SLIDE_DOWN at main-beat changes only - sparingly, never on the last shot."),
    "EX_A": "PR",
    "EX_B": "ST",
    "EX_C": "ZI",
}


def _num(value: float) -> str:
    return f"{value:g}"


@dataclass(frozen=True)
class MotionProfile:
    """How a channel's shots are paced and what motion they may use.

    The slot texts and the gate limits live together so they cannot drift:
    ``slots`` overrides STANDARD_SLOTS for the prompt, the other fields are
    what ``studio.shotlist_pacing`` enforces. ``None`` means "no such limit"."""
    key: str
    label: str
    description: str
    # motion codes the plan may use; None = any
    allowed: tuple[str, ...] | None = None
    st_max_share: float | None = ST_MAX_SHARE
    st_max_hold: float | None = ST_MAX_HOLD_SECONDS
    static_long_hold: float | None = STATIC_LONG_HOLD_SECONDS
    code_max_share: float | None = MOTION_MAX_SHARE
    code_share_overrides: dict = field(
        default_factory=lambda: dict(MOTION_MAX_SHARE_OVERRIDES))
    # ((codes...), share): those codes TOGETHER may take at most this share
    group_caps: tuple = ()
    share_targets: tuple = ()
    share_tolerance: float = SHARE_TOLERANCE
    # Pacing allowances: strict minimum when set, optional single-cue cap.
    short_hold_share: float = 0.0
    single_cue_share: float | None = None
    short_hold_tolerance: float = DEFAULT_PACING_TOLERANCE
    single_cue_tolerance: float = DEFAULT_PACING_TOLERANCE
    # None = inherit (the channel / global shotlist_max_hold_seconds)
    min_hold: float | None = None
    max_hold: float | None = None
    slots: dict = field(default_factory=dict)
    # one shot and one new image for EVERY narration cue (brief_every_cue.py)
    per_cue: bool = False
    # shot-type caps + host-in-frame shares (see normalize_types); None = none
    types: dict | None = None
    # the channel lets the plan use reveal shots (see reveal_block)
    reveal: bool = False
    # level 2: reveals are REQUIRED wherever the narration lists 2-4 items
    reveal_strict: bool = False
    # the sound the plan uses for reveal items ("" = the built-in "pop")
    sfx: str = ""
    # how far over each hold limit the checks still pass (a share of the
    # limit); the channel's custom motion box sets them, 0 = strict
    max_hold_tol: float = MAX_HOLD_TOLERANCE
    max_hold_split_tol: float | None = None      # None: SPLIT_HOLD_TOLERANCE, never above max_hold_tol
    st_hold_tol: float = ST_HOLD_TOLERANCE
    static_hold_tol: float = STATIC_LONG_TOLERANCE
    # the renderer draws text itself (shotlist "overlays"): no text in the images
    text_overlays: bool = False
    # phone / laptop / tablet screens face away from the viewer and what they
    # show floats beside them as a small neutral overlay (see device_overlay_block)
    device_overlay: bool = False

    def slot_values(self) -> dict[str, str]:
        values = dict(STANDARD_SLOTS)
        values.update(self.slots)
        mn = _num(self.min_hold) if self.min_hold else ""
        mx = _num(self.max_hold) if self.max_hold else ""
        out = {k: v.replace("[[MIN]]", mn).replace("[[MAX]]", mx)
               for k, v in values.items()}
        if "MOTION_FIELD_RULE" in out and any(_allows(self, c) for c in ("PU", "PD", "PL", "PR")):
            out["MOTION_FIELD_RULE"] = out["MOTION_FIELD_RULE"].rstrip() + "\n" + LAND_RULE
        mix = mix_text(self)
        if mix and "MOTION_SECTION" in out:
            out["MOTION_SECTION"] = out["MOTION_SECTION"].rstrip() + "\n\n" + mix
            out["CHECK_MOTION"] = out["CHECK_MOTION"].rstrip() + " " + mix
        policy = []
        if self.min_hold:
            policy.append(f"Minimum hold {self.min_hold:g}s; at most {pacing_share_cap(self, 'short_hold') * 100:g}% "
                          f"of shots may be shorter (final shot exempt; allowance {self.short_hold_share * 100:g}% "
                          f"plus {self.short_hold_tolerance * 100:g} percentage points tolerance).")
        if self.single_cue_share is not None and not self.per_cue:
            policy.append(f"At most {pacing_share_cap(self, 'single_cue') * 100:g}% of shots may span one subtitle cue "
                          f"(cap {self.single_cue_share * 100:g}% plus "
                          f"{self.single_cue_tolerance * 100:g} percentage points tolerance).")
        if policy:
            for key in ("MOTION_SECTION", "CHECK_MOTION"):
                out[key] = out.get(key, "").rstrip() + "\n" + " ".join(policy)
        kinds = types_text(self.types)
        if kinds and "MOTION_SECTION" in out:
            out["MOTION_SECTION"] = (
                adapt_motion_table(out["MOTION_SECTION"], self.types,
                                   self.allowed).rstrip() + "\n\n" + kinds)
            out["CHECK_MOTION"] = out["CHECK_MOTION"].rstrip() + " " + kinds
        return out


def _allows(profile, code: str) -> bool:
    return profile.allowed is None or code in profile.allowed


def mix_targets(profile: "MotionProfile") -> list:
    """Explicit capped families used by the optional skeleton allocator.

    The optional skeleton uses these as allocation hints. Runtime validation
    distinguishes approximate targets from one-sided caps via share_targets.
    """
    out: list = []
    if _allows(profile, "ST") and profile.st_max_share:
        out.append((("ST",), profile.st_max_share))
    for codes, cap in getattr(profile, "group_caps", ()):
        usable = tuple(c for c in codes if _allows(profile, c))
        if usable and cap:
            out.append((usable, cap))
    return out


def pacing_share_cap(profile: "MotionProfile", kind: str) -> float | None:
    cap = getattr(profile, kind + "_share")
    return None if cap is None else min(1.0, cap + getattr(profile, kind + "_tolerance"))


def motion_share_bounds(target: float, tolerance: float) -> tuple[float, float]:
    return max(0.0, target - tolerance), min(1.0, target + tolerance)


def motion_share_range(target: float, tolerance: float) -> str:
    lo, hi = motion_share_bounds(target, tolerance)
    return f"{lo * 100:g}%-{hi * 100:g}%"


def mix_text(profile: "MotionProfile") -> str:
    """Explicit family targets with the exact ranges enforced by the app."""
    if not profile.share_targets:
        return ""
    return ("MOTION MIX TARGETS: " + "; ".join(
        f"{'/'.join(codes)} about {target * 100:g}% "
        f"(accepted {motion_share_range(target, profile.share_tolerance)})"
        for codes, target in profile.share_targets)
        + f". Tolerance is +/-{profile.share_tolerance * 100:g} percentage points of ALL shots. "
        "Anything inside these inclusive ranges passes; exact percentages are not required. "
        "ZI/ZO is their combined share, with no required split between them. "
        "Choose motion with the image composition; never swap codes without adjusting the image.")


STANDARD = MotionProfile(
    key="standard",
    label="Standard - all motions, short holds",
    description="The brief's own policy: every motion code, ST only on short "
                "holds (~10% of shots), no code above ~40% (PL/PR ~10%).")

STATIC = MotionProfile(
    key="static",
    label="Static only - no camera motion",
    description="Every shot is ST. No push, pull or pan; transitions only if "
                "the plan uses them sparingly.",
    allowed=("ST",), st_max_share=None, st_max_hold=None,
    static_long_hold=None, code_max_share=None, code_share_overrides={},
    slots={
        "HOLD_RULE": (
            "Every shot on this channel is a still frame (no camera motion), "
            "so a long hold has nothing but the image itself to carry it: "
            "hold an image only as long as the narration keeps developing "
            "the same idea, and never past the maximum hold given in the "
            "pacing math below."),
        "MOTION_SECTION": """\
### Motion — none: every shot is static (ST)

This channel uses NO camera motion. Every shot's `motion` is `ST` and every filename ends in `_ST.png`. Never use ZI, ZO, PL, PR, PU, PD or PV — a plan that uses any of them fails review. The rules elsewhere that cap ST (its share of shots, "ST only on short holds") and that ask for varied motion codes do NOT apply on this channel.

Because nothing moves, each image must work as a complete, finished frame on the standard 2304x1296 canvas: no overscan, no space reserved for a push or pan, no subject parked in a side third. The picture does all the work, so vary the camera angle, distance, subject placement, focal object, scale and composition from image to image instead of relying on movement.""",
        "MOTION_FIELD_RULE": (
            "- `motion`: always `ST`, and it must match the `_ST` code in the "
            "asset's own filename. This channel has no camera motion — never "
            "write any other motion code."),
        "CANVAS_SPEC": "ST: 2304x1296",
        "CHECK_HOLD": (
            "long holds are acceptable only where the idea keeps developing "
            "and never past the maximum hold — every shot is a static ST "
            "frame on this channel."),
        "CHECK_MOTION": (
            "Every shot is ST: `motion` is `ST` on every shot and every "
            "filename ends in `_ST.png` — no ZI/ZO/PL/PR/PU/PD/PV anywhere, "
            "and no ST share or ST hold limits apply on this channel. "
            "Transitions: CROSSFADE, DIP or DIP_WHITE, or SLIDE_LEFT/"
            "SLIDE_RIGHT/SLIDE_UP/SLIDE_DOWN at main-beat changes only - "
            "sparingly, never on the last shot."),
        "EX_A": "ST", "EX_B": "ST", "EX_C": "ST",
    })

LONG_HOLDS = MotionProfile(
    key="long_holds",
    label="Long holds 10-30s - with motion",
    description="Slow pacing: a shot normally holds 10-30s and carries "
                "motion for the whole hold. The 12s ceiling of the global "
                "setting does not apply.",
    min_hold=10.0, max_hold=30.0,
    slots={
        "HOLD_RULE": (
            "This channel is slow-paced: a shot normally holds between "
            "[[MIN]] and [[MAX]] seconds (hard maximum [[MAX]]s), so one "
            "image carries a whole developing idea. Group every cue that "
            "develops the same idea into ONE shot; a new concrete detail "
            "inside the same idea stays on the same image, and you split "
            "only where the idea itself changes (a pivot, a new subject, a "
            "new example). This replaces the 'each new concrete detail "
            "deserves its own visual' guidance above for this channel. "
            "Every hold of [[MIN]]s or more must carry motion — a long hold "
            "on a static frame is never acceptable (Section 7)."),
        "CHECK_HOLD": (
            "long holds ([[MIN]]-[[MAX]]s is normal on this channel) are "
            "acceptable only where the idea keeps developing and the shot "
            "carries motion — never on ST; no shot exceeds [[MAX]]s."),
    })

# ---- more presets -----------------------------------------------------------
# Rows of the standard composition table, minus the codes a preset does not use.
_FLOW_SAFE_TABLE = """\
| Visual | Motion | Why |
|---|---|---|
| INF diagram | ZI | push into the mechanism |
| INF wide comparison | ZO | pull back to reveal the full span |
| CMP left/right split | ZI | no horizontal pan on this channel: compose the pair as one centered frame and push in |
| CMP top/bottom split | PU / PD | the tilt performs the comparison - reveal A, then B |
| SCN character beat | ZI | pulls the viewer inward |
| SCN environment | ZO | pulls back to establish the space |
| CU detail | ZO | short hold, pulls out to context |
| HYB scene + graphics | ZI | scene first, graphics revealed by the push |
| PROC stages | PD | stack the stages top to bottom and tilt down through them |
| OVR wide concept | ZO | pull back to reveal the whole idea |"""

FLOW_SAFE = MotionProfile(
    key="flow_safe",
    label="Flow-safe - zooms and vertical tilts only",
    description="ST, ZI, ZO, PU, PD. No horizontal pans or panoramas: a calm, "
                "front-on style that keeps every shot to the standard 16:9 "
                "canvas (Flow does render 21:9 now, but this profile does not "
                "use it).",
    allowed=("ST", "ZI", "ZO", "PU", "PD"),
    code_share_overrides={},
    slots={
        "MOTION_SECTION": f"""\
### Motion is assigned with composition, not after it

This channel uses only these motion codes: ST, ZI, ZO, PU and PD. Never use PL, PR or PV - this channel stays front-on with no horizontal pans or panoramas, and a plan that uses them fails review. Ignore every rule elsewhere in this brief that asks for PL, PR or PV.

ST (static) is the exception, not the default. Every other shot carries motion chosen while designing the image - the motion code determines the canvas and the subject placement, so it can never be stamped on afterward. Motion and composition must agree.

{_FLOW_SAFE_TABLE}

Motion must vary. A video where every shot is ZI has the same problem as one where every shot is ST - motion stops reading as expressive and becomes wallpaper. No single motion code above ~40% of shots.""",
        "MOTION_FIELD_RULE": (
            "- `motion`: ST | ZI | ZO | PU | PD — **must match the motion code in the asset's own filename**. Never write PL, PR or PV on this channel. **ST is rare and special:** use it only on very short holds — roughly 1–2 cues (~2–4 seconds) — and cap it at ~10% of shots, reserving it for compositions that cannot tolerate overscan. Every shot that holds longer must carry motion. Vary the codes — no single motion code above ~40% of shots."),
        "CANVAS_SPEC": "ST/ZI/ZO: 2304x1296 · PU/PD: 2304x2160",
        "CHECK_MOTION": (
            "Only ST, ZI, ZO, PU and PD are used - no PL, PR or PV anywhere. ST appears only on ~1–2-cue shots, capped at ~10% of shots. Every other shot carries motion that matches its composition and canvas. No single motion code exceeds ~40% of shots. Every motion code in `shots[].motion` matches the motion code in that shot's own filename. Transitions: CROSSFADE, DIP or DIP_WHITE, or SLIDE_LEFT/SLIDE_RIGHT/SLIDE_UP/SLIDE_DOWN at main-beat changes only - sparingly, never on the last shot."),
        "EX_A": "PD", "EX_B": "ST", "EX_C": "ZI",
    })

ZOOMS_ONLY = MotionProfile(
    key="zooms_only",
    label="Zooms only - push in and pull out (ZI/ZO)",
    description="ZI and ZO only. No static shots, no pans or tilts at all: "
                "every shot is a slow push in or pull out.",
    allowed=("ZI", "ZO"),
    st_max_share=None, st_max_hold=None, static_long_hold=None,
    code_max_share=0.65, code_share_overrides={},
    slots={
        "HOLD_RULE": (
            "A hold that runs up to the channel's maximum is "
            "acceptable only when the idea keeps developing - every shot "
            "carries motion on this channel (Section 7). Never hold longer "
            "than the maximum."),
        "MOTION_SECTION": """\
### Motion — zooms only

This channel uses only two motion codes: ZI (slow push in) and ZO (slow pull out). Never use ST, PL, PR, PU, PD or PV - there is no static shot, no pan and no tilt here, and a plan that uses any of them fails review. Ignore every rule elsewhere in this brief that asks for them, including any rule about static shots or an ST share.

Every shot carries a zoom chosen while designing the image: push IN (ZI) to move toward a detail, a character or a mechanism; pull OUT (ZO) to reveal context, scale or a whole comparison. Because every canvas is the standard 2304x1296 with centered overscan, keep the main subject near the center and leave breathing room around it - nothing parked in a side third.

Alternate the two zooms so the video breathes in and out: neither ZI nor ZO above ~65% of shots, and avoid more than three of the same zoom in a row.""",
        "MOTION_FIELD_RULE": (
            "- `motion`: ZI | ZO — **must match the motion code in the asset's own filename**. This channel has no static shots, pans or tilts: never write ST, PL, PR, PU, PD or PV. Every shot is ZI or ZO; neither above ~65% of shots."),
        "CANVAS_SPEC": "ZI/ZO: 2304x1296",
        "CHECK_HOLD": (
            "long holds are acceptable only where the idea keeps developing "
            "- every shot carries motion on this channel."),
        "CHECK_MOTION": (
            "Only ZI and ZO are used - never ST, PL, PR, PU, PD or PV anywhere. Neither ZI nor ZO exceeds ~65% of shots. Every motion code in `shots[].motion` matches the motion code in that shot's own filename. Transitions: CROSSFADE, DIP or DIP_WHITE, or SLIDE_LEFT/SLIDE_RIGHT/SLIDE_UP/SLIDE_DOWN at main-beat changes only - sparingly, never on the last shot."),
        "EX_A": "ZO", "EX_B": "ZI", "EX_C": "ZO",
    })

FAST_PACED = MotionProfile(
    key="fast_paced",
    label="Fast-paced - short holds, all motions",
    description="A shot holds up to 6s (usually 2-5s), ST on up to ~25% of "
                "shots. For high-energy, news or list-style channels.",
    st_max_share=0.25, st_max_hold=4.0, max_hold=6.0,
    slots={
        "HOLD_RULE": (
            "This channel is fast-paced: a shot normally holds 2 to [[MAX]] "
            "seconds (hard maximum [[MAX]]s), so the picture changes "
            "whenever the narration reaches a new concrete detail, example "
            "or beat. Split generously - each new detail deserves its own "
            "visual - but never cut one idea into one-cue fragments just to "
            "change the image. A hold of 4 seconds or more should carry "
            "motion."),
        "MOTION_FIELD_RULE": STANDARD_SLOTS["MOTION_FIELD_RULE"].replace(
            "cap it at ~10% of shots", "cap it at ~25% of shots"),
        "CHECK_HOLD": (
            "no shot exceeds [[MAX]]s; the picture changes with the "
            "narration's beats, and holds of 4s or more carry motion."),
        "CHECK_MOTION": STANDARD_SLOTS["CHECK_MOTION"].replace(
            "capped at ~10% of shots", "capped at ~25% of shots"),
    })

DOCUMENTARY = MotionProfile(
    key="documentary",
    label="Documentary - slow zooms, holds 8-20s",
    description="Mostly slow ZI/ZO, each held 8-20s; pans and tilts "
                "are rare accents (~10% each), ST almost never.",
    st_max_share=0.05, code_max_share=0.55,
    code_share_overrides={c: 0.10 for c in ("PL", "PR", "PU", "PD", "PV")},
    min_hold=8.0, max_hold=20.0,
    slots={
        "HOLD_RULE": LONG_HOLDS.slots["HOLD_RULE"],
        "CHECK_HOLD": LONG_HOLDS.slots["CHECK_HOLD"],
        "MOTION_FIELD_RULE": (
            "- `motion`: ST | ZI | ZO | PL | PR | PU | PD | PV — **must match the motion code in the asset's own filename** (the image was composed for that motion and overscan). **This channel is slow and observational:** ZI and ZO carry most shots (each up to ~55%); every pan or tilt (PL, PR, PU, PD, PV) is a rare accent, ~10% of shots at most per code; ST is almost never used (~5% of shots, only on a ~1–2-cue hold). Every long hold carries a slow motion."),
        "CHECK_MOTION": (
            "ZI and ZO carry most shots (neither above ~55%); each of PL/PR/PU/PD/PV stays at ~10% of shots or less; ST is ~5% of shots at most, only on ~1–2-cue holds. Every other shot carries motion that matches its composition and canvas. Every motion code in `shots[].motion` matches the motion code in that shot's own filename. Transitions: CROSSFADE, DIP or DIP_WHITE, or SLIDE_LEFT/SLIDE_RIGHT/SLIDE_UP/SLIDE_DOWN at main-beat changes only - sparingly, never on the last shot."),
    })

EVERY_CUE = replace(
    STANDARD, key="every_cue",
    label="Every cue - one new image per narration cue",
    description="Every narration cue gets its own shot and its own new image, "
                "no grouping and no reuse. A video has as many images as it "
                "has cues (several times more than a normal plan).",
    per_cue=True,
    slots={
        "HOLD_RULE": ("This channel changes the image at EVERY cue: each cue "
                      "is its own shot, however short or long it is."),
        "CHECK_HOLD": ("every shot covers exactly one cue."),
    })

SHORTS = MotionProfile(
    key="shorts",
    label="Shorts - quick cuts on a vertical frame",
    description="9:16. A shot holds 1.5-4s, push in / pull back / still only "
                "(no sideways pans on a tall picture), ST on up to ~20% of "
                "shots. The default for vertical productions.",
    allowed=("ST", "ZI", "ZO"),
    st_max_share=0.20, st_max_hold=2.5, min_hold=1.5, max_hold=4.0,
    short_hold_share=0.15,
    slots={
        "HOLD_RULE": (
            "This is a vertical Short: a shot holds [[MIN]] to [[MAX]] "
            "seconds (hard maximum [[MAX]]s), so the picture changes with "
            "every new beat of the narration. The first shot is the hook: a "
            "single striking image that shows the opening line. Never cut "
            "one idea into one-cue fragments just to change the image, and "
            "any hold of 2.5 seconds or more should carry motion."),
        "CHECK_HOLD": (
            "no shot exceeds [[MAX]]s; the first shot is a clear hook; the "
            "picture changes with the narration's beats."),
    })

MOTION_PRESETS: dict[str, MotionProfile] = {
    p.key: p for p in (STANDARD, STATIC, LONG_HOLDS, FLOW_SAFE, ZOOMS_ONLY,
                       FAST_PACED, DOCUMENTARY, EVERY_CUE, SHORTS)}


def get_profile(key) -> MotionProfile:
    """The channel's motion profile; unknown / empty = standard."""
    return MOTION_PRESETS.get(str(key or "").strip().lower(), STANDARD)


# ---- the Custom profile: a channel types its own motion policy ---------------
CUSTOM_KEY = "custom"
CUSTOM_LABEL = "Custom - your own motion codes and limits"
CUSTOM_DESCRIPTION = ("Tick the motion codes the planner may use, set the "
                      "limits, and add your own motion rules in words.")

MOTION_CODES = ("ST", "ZI", "ZO", "PL", "PR", "PU", "PD", "PV")
# (what the camera does, canvas the image is composed on)
# custom share caps are set per family of codes, for the family TOGETHER (the
# custom spec key and the codes it covers). ZI/ZO have no cap of their own:
# they take whatever the others leave.
CODE_GROUPS: dict[str, tuple[str, ...]] = {
    "pan_max_share": ("PL", "PR"),
    "tilt_max_share": ("PU", "PD", "PV"),
}
ZOOM_CODES = ("ZI", "ZO")
MOTION_CODE_INFO: dict[str, tuple[str, str]] = {
    "ST": ("static - no camera move", "2304x1296"),
    "ZI": ("slow push in", "2304x1296"),
    "ZO": ("slow pull out", "2304x1296"),
    "PL": ("pan left (subject in the right third)", "2880x1296"),
    "PR": ("pan right (subject in the left third)", "2880x1296"),
    "PU": ("tilt up", "2304x2160"),
    "PD": ("tilt down", "2304x2160"),
    "PV": ("panoramic reveal across the whole idea", "3840x1296"),
}


def _frac(value, lo=0.01, hi=1.0):
    """A 0-1 share from a number (or numeric text); None if empty / bad."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v > 1:           # typed as a percentage
        v = v / 100.0
    return round(min(hi, max(lo, v)), 4) if v > 0 else None


def _secs(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return round(min(300.0, max(1.0, v)), 2) if v > 0 else None


def _tol(value):
    """A hold tolerance as a 0-1 share from a PERCENT (0 = strict, empty =
    None = the standard tolerance).

    Idempotent like _frac: a value over 1 is a percent (30 -> 0.3), a value
    of 1 or less is already a share (0.3 stays 0.3) - the spec is normalized
    once before it is saved and again when the profile is resolved, so the
    second pass must not shrink it again."""
    if value is None or str(value).strip() == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v > 1:                       # typed as a percentage
        v = v / 100.0
    return round(min(2.0, max(0.0, v)), 4)


def normalize_custom(spec) -> dict | None:
    """A clean custom spec from stored JSON / a dict, or None if unusable.

    Keys: allowed (motion codes, in canonical order), st_max_share (0-1),
    st_max_hold (s), code_max_share (0-1), rules (free text). Empty numbers
    mean "no cap"."""
    if isinstance(spec, str):
        import json
        try:
            spec = json.loads(spec)
        except ValueError:
            return None
    if not isinstance(spec, dict):
        return None
    raw = spec.get("allowed")
    raw = [raw] if isinstance(raw, str) else (raw or [])
    allowed = [c for c in MOTION_CODES
               if c in {str(x).strip().upper() for x in raw}]
    if not allowed:
        return None
    return {
        "allowed": allowed,
        "st_max_share": _frac(spec.get("st_max_share")),
        "st_max_hold": _secs(spec.get("st_max_hold")),
        "code_max_share": _frac(spec.get("code_max_share")),
        **{key: _frac(spec.get(key)) for key in CODE_GROUPS},
        "rules": str(spec.get("rules") or "").strip(),
        "tol_max": _tol(spec.get("tol_max")),
        "tol_split": _tol(spec.get("tol_split")),
        "tol_st": _tol(spec.get("tol_st")),
        "tol_static": _tol(spec.get("tol_static")),
        "short_hold_share": _tol(spec.get("short_hold_share")),
        "single_cue_share": _tol(spec.get("single_cue_share")),
        "short_hold_tolerance": _tol(spec.get("short_hold_tolerance")),
        "single_cue_tolerance": _tol(spec.get("single_cue_tolerance")),
        "mix_mode": "caps" if spec.get("mix_mode") == "caps" else "targets",
        "share_tolerance": min(1.0, _tol(spec.get("share_tolerance"))) if _tol(spec.get("share_tolerance")) is not None else None,
    }


def _caps(spec: dict):
    """(st_share, default per-code cap, per-code overrides, group caps).

    A pan / tilt family cap limits its codes together. Blank caps impose
    no restriction; code_max_share applies to every selected code."""
    allowed = spec["allowed"]
    moving = [c for c in allowed if c != "ST"]
    st_share = spec["st_max_share"] if "ST" in allowed else 0.0
    cap, overrides, groups = spec["code_max_share"], {}, []
    for key, codes in CODE_GROUPS.items():
        inside = tuple(c for c in codes if c in moving)
        if spec.get(key) and inside:
            groups.append((inside, spec[key]))
    if (overrides or groups) and cap is None:
        cap = 1.0                              # only the family caps apply
    return st_share, cap, overrides, tuple(groups)


def _room(spec: dict) -> float:
    """The most share the caps let the ticked codes cover (>= 1 is fine)."""
    st_share, cap, overrides, groups = _caps(spec)
    moving = [c for c in spec["allowed"] if c != "ST"]
    grouped = {c for codes, _v in groups for c in codes}
    room = (1.0 if st_share is None else st_share) + sum(v for _c, v in groups)
    room += sum(overrides.get(c, cap if cap is not None else 1.0)
                for c in moving if c not in grouped)
    return room


def share_text(cap, overrides, groups) -> str:
    """The share limits as one sentence for the prompt ('' = none)."""
    parts = []
    if cap is not None and cap < 1.0:
        parts.append(
            f"No single motion code above ~{cap:.0%} of shots"
            + ("" if not overrides else " (" + ", ".join(
                f"{c} ~{v:.0%}" for c, v in sorted(overrides.items()))
               + " are capped tighter)") + ".")
    elif overrides:
        parts.append("Share caps, per code: " + ", ".join(
            f"{c} ~{v:.0%}" for c, v in sorted(overrides.items())) + ".")
    if groups:
        parts.append("Share caps, codes of a group together: " + ", ".join(
            f"{'/'.join(codes)} at most ~{v:.0%} of shots"
            for codes, v in groups) + ".")
    return " ".join(parts)


def custom_error(spec) -> str | None:
    """Why this custom spec cannot work (None = fine)."""
    spec = normalize_custom(spec)
    if spec is None:
        return "tick at least one motion code"
    if spec["mix_mode"] == "targets":
        total = sum(v for codes, v in _caps(spec)[3])
        if "ST" in spec["allowed"]:
            total += spec["st_max_share"] or 0
        if total > 1 + 1e-9:
            return "motion family targets exceed 100% - reduce a target"
    moving = [c for c in spec["allowed"] if c != "ST"]
    if "ST" not in spec["allowed"] and not moving:
        return "tick at least one motion code"
    if moving:
        st_share, cap, overrides, groups = _caps(spec)
        if cap is not None:
            tolerance = spec["share_tolerance"] if spec["share_tolerance"] is not None else DEFAULT_MIX_TOLERANCE
            adjusted = dict(spec)
            for key in ("st_max_share", "code_max_share", *CODE_GROUPS):
                if adjusted[key] is not None:
                    adjusted[key] = min(1.0, adjusted[key] + tolerance)
            room = _room(adjusted)
            if room + 1e-9 < 1.0:
                return (f"the share caps allow at most {room:.0%} of shots "
                        f"across the {len(moving)} moving code(s) - raise a "
                        "cap or tick more codes")
    return None


def _canvas_spec(allowed) -> str:
    groups: dict[str, list[str]] = {}
    for c in allowed:
        groups.setdefault(MOTION_CODE_INFO[c][1], []).append(c)
    return " · ".join(f"{'/'.join(codes)}: {size}"
                      for size, codes in groups.items())


def custom_profile(spec) -> MotionProfile:
    """A MotionProfile built from a channel's own custom spec; an unusable
    spec gives the standard profile."""
    spec = normalize_custom(spec)
    if spec is None or custom_error(spec):
        return STANDARD
    allowed = tuple(spec["allowed"])
    moving = [c for c in allowed if c != "ST"]
    has_st = "ST" in allowed
    tols = {name: spec[key] for name, key in (
        ("max_hold_tol", "tol_max"), ("max_hold_split_tol", "tol_split"),
        ("st_hold_tol", "tol_st"),
        ("static_hold_tol", "tol_static")) if spec.get(key) is not None}
    st_share, cap, overrides, groups = _caps(spec)
    tolerance = spec["share_tolerance"] if spec["share_tolerance"] is not None else DEFAULT_MIX_TOLERANCE
    targets = []
    if spec["mix_mode"] == "targets":
        if has_st and st_share is not None:
            targets.append((("ST",), st_share))
        targets.extend(groups)
        covered = {c for codes, _ in targets for c in codes}
        # Only derive the remainder if every allowed non-zoom family is specified.
        zoom = tuple(c for c in ZOOM_CODES if c in allowed)
        if zoom and all(c in covered for c in allowed if c not in ZOOM_CODES) and targets:
            targets.append((zoom, max(0.0, 1.0 - sum(v for _, v in targets))))
    st_hold = spec["st_max_hold"] if has_st else None
    not_allowed = [c for c in MOTION_CODES if c not in allowed]

    rows = "\n".join(f"| {c} | {MOTION_CODE_INFO[c][0]} | "
                     f"{MOTION_CODE_INFO[c][1]} |" for c in allowed)
    limits = []
    static_rules = []
    if st_hold is not None:
        static_rules.append(f"ST holds at most {_num(st_hold)}s")
    if st_share is not None and has_st and spec["mix_mode"] == "caps":
        static_rules.append(f"ST is at most {st_share:.0%} of shots")
    static_text = "; ".join(static_rules) + ("." if static_rules else "")
    if static_text:
        limits.append(static_text)
    if not has_st:
        limits.append("There is no static code on this channel: every shot carries motion.")
    shares = share_text(cap, overrides, groups if spec["mix_mode"] == "caps" else ())
    if shares:
        limits.append(shares + f" Maximum shares allow {tolerance * 100:g} percentage points "
                      "above their cap; lower shares pass.")
    if len(moving) > 1:
        limits.append("Vary the codes - one code on every shot reads as "
                      "wallpaper.")
    section = (
        "### Motion — this channel's own rules\n\n"
        "These explicit settings override generic motion guidance elsewhere in this brief. "
        "Blank custom limits impose no cap. Follow the mix ranges when targets are configured.\n\n"
        f"Allowed motion codes on this channel: {', '.join(allowed)}."
        + (f" Never use {', '.join(not_allowed)} - a plan that uses a code "
           "outside this list fails review, and every rule elsewhere in this "
           "brief that asks for one does NOT apply here." if not_allowed
           else "")
        + "\n\nThe motion code determines the canvas and the subject "
        "placement, so choose it while designing the image, never stamp it on "
        "afterward. Motion and composition must agree.\n\n"
        "| Code | Camera move | Canvas |\n|---|---|---|\n" + rows + "\n\n"
        + " ".join(limits))
    if spec["rules"]:
        section += ("\n\nCreator's own motion rules for this channel (follow "
                    "them; they decide which allowed code suits which "
                    "image):\n" + spec["rules"])

    field_rule = (
        f"- `motion`: {' | '.join(allowed)} — **must match the motion code in "
        "the asset's own filename** (the image was composed for that motion "
        "and overscan)."
        + (f" Never write {', '.join(not_allowed)}." if not_allowed else "")
        + (" " + static_text if has_st else " Every shot carries motion.")
        + (" " + shares if shares else ""))
    check_motion = (
        f"Only {', '.join(allowed)} are used"
        + (f" - never {', '.join(not_allowed)}" if not_allowed else "") + ". "
        + (static_text + " " if has_st else "Every shot carries motion. ")
        + (shares + " " if shares else "")
        + "Every motion code in `shots[].motion` matches the motion code in "
        "that shot's own filename. Transitions: CROSSFADE, DIP or DIP_WHITE, "
        "or SLIDE_LEFT/SLIDE_RIGHT/SLIDE_UP/SLIDE_DOWN at main-beat changes "
        "only - sparingly, never on the last shot.")
    seq = moving or ["ST"]
    slots = {
        "MOTION_SECTION": section,
        "MOTION_FIELD_RULE": field_rule,
        "CANVAS_SPEC": _canvas_spec(allowed),
        "CHECK_MOTION": check_motion,
        "EX_A": seq[0],
        "EX_B": "ST" if has_st else seq[1 % len(seq)],
        "EX_C": seq[2 % len(seq)] if len(seq) > 2 else seq[-1],
    }
    if has_st:
        slots["CHECK_HOLD"] = "No shot exceeds the configured maximum hold."
        slots["HOLD_RULE"] = "Group narration by developing ideas; follow the configured hold limits."
    if not has_st:
        slots["CHECK_HOLD"] = (
            "long holds are acceptable only where the idea keeps developing "
            "- every shot carries motion on this channel.")
        slots["HOLD_RULE"] = (
            "A hold that runs up to the channel's maximum is "
            "acceptable only when the idea keeps developing - every shot "
            "carries motion on this channel (Section 7). Never hold longer "
            "than the maximum.")
    return MotionProfile(
        key=CUSTOM_KEY, label=CUSTOM_LABEL, description=CUSTOM_DESCRIPTION,
        allowed=None if len(allowed) == len(MOTION_CODES) else allowed,
        st_max_share=st_share if has_st else None,
        st_max_hold=st_hold,
        static_long_hold=None,
        code_max_share=cap, code_share_overrides=overrides,
        group_caps=groups, share_targets=tuple(targets), share_tolerance=tolerance, slots=slots, **tols)


_RANGE_HOLD_RULE = (
    "This channel is slow-paced: a shot normally holds between [[MIN]] and "
    "[[MAX]] seconds (hard maximum [[MAX]]s), so one image carries a whole "
    "developing idea. Group every cue that develops the same idea into ONE "
    "shot; a new concrete detail inside the same idea stays on the same "
    "image, and you split only where the idea itself changes (a pivot, a new "
    "subject, a new example). This replaces the 'each new concrete detail "
    "deserves its own visual' guidance above for this channel.")


# ---- shot types: per-type caps and host-in-frame shares -----------------------
# The brief's TYPE codes (the third part of an asset name, S01_04_INF_ZI.png).
TYPE_CODES: dict[str, str] = {
    "SCN": "scene / character / environment",
    "CU": "close-up / detail",
    "INF": "infographic / diagram",
    "CMP": "comparison (A vs B, before/after)",
    "PROC": "process / stages",
    "HYB": "scene + explanatory graphics",
    "OVR": "conceptual overview",
}
# The types that are diagrams / infographics rather than a plain scene: one
# combined cap ("graphics_max") limits how much of the video they take together.
GRAPHIC_CODES = ("INF", "CMP", "PROC", "HYB", "OVR")
# a type's host share counts as met within this many percentage points (plans
# with fewer than TYPE_MIN_SHOTS shots of that type only enforce 0% and 100%)
HOST_TOLERANCE = 15
TYPE_MIN_SHOTS = 4
# plans shorter than this only enforce a 0% cap (rounding makes small plans noisy)
TYPE_CAP_MIN_PLAN = 10


def _pct(value) -> int | None:
    try:
        text = str(value).strip().rstrip("%")
        if text == "":
            return None
        return max(0, min(100, int(round(float(text)))))
    except (TypeError, ValueError):
        return None


def normalize_types(raw) -> dict | None:
    """Clean a shot-type spec: {"max": {CODE: 0-100}, "host_ref": "CH_X",
    "host": {CODE: 0-100}} or None when nothing is set. `max` is the largest
    share of ALL shots a type may take (0 = the type is never used, absent =
    no limit); `host` is the share of THAT type's shots that show the host
    (0 = never, 100 = always, absent = no rule) and only applies when the
    channel names its host's ref in `host_ref`."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    caps = {}
    for code, v in (raw.get("max") or {}).items():
        code = str(code).upper()
        pct = _pct(v)
        if code in TYPE_CODES and pct is not None:
            caps[code] = pct
    if caps:
        out["max"] = caps
    gmax = _pct(raw.get("graphics_max"))
    if gmax is not None:
        out["graphics_max"] = gmax
    ref = str(raw.get("host_ref") or "").strip()
    host = {}
    if ref:
        for code, v in (raw.get("host") or {}).items():
            code = str(code).upper()
            pct = _pct(v)
            if code in TYPE_CODES and pct is not None:
                host[code] = pct
        out["host_ref"] = ref
    if host:
        out["host"] = host
    elif "host_ref" in out and not caps and "graphics_max" not in out:
        return None   # a host name alone sets no rule
    return out or None


def effective_types(global_max: dict | None, channel_raw,
                    global_graphics: int | None = None) -> dict | None:
    """The caps a production runs with: the global per-type caps, overridden
    per code by the channel's own; host rules come from the channel only."""
    chan = normalize_types(channel_raw) or {}
    caps = dict(global_max or {})
    caps.update(chan.get("max") or {})
    caps = {c: p for c, p in caps.items() if p < 100}   # 100% = no limit
    spec = {}
    if caps:
        spec["max"] = caps
    g = chan.get("graphics_max", global_graphics)
    if g is not None and g < 100:
        spec["graphics_max"] = g
    if chan.get("host_ref") and chan.get("host"):
        spec["host_ref"] = chan["host_ref"]
        spec["host"] = chan["host"]
    return spec or None


def scene_closeup_only(spec) -> dict:
    """Shot types are reduced to SCN and CU: every other type is capped at 0,
    diagrams/infographics together at 0, and no host-in-frame rules apply.
    The channel's saved limits are untouched (hidden, not deleted); this only
    overrides what a production runs with."""
    spec = dict(spec or {})
    caps = {c: 0 for c in TYPE_CODES if c not in ("SCN", "CU")}
    for c in ("SCN", "CU"):
        v = (spec.get("max") or {}).get(c)
        if v is not None:
            caps[c] = v
    out = {"max": caps, "graphics_max": 0}
    return out


# Motion codes whose only table rows belong to a diagram/comparison type: when
# that type is banned the code needs another visual to be reachable at all.
_FALLBACK_ROWS = {
    "PU": ("SCN tall subject (a person head to toe, a tower, a staircase)",
           "PU / PD", "the tilt reveals the height"),
    "PD": ("SCN tall subject (a person head to toe, a tower, a staircase)",
           "PU / PD", "the tilt reveals the height"),
    "PV": ("SCN panoramic landscape or crowd", "PV",
           "panoramic reveal across the whole scene"),
    "PL": ("SCN environment", "PL / PR", "establishes space"),
    "PR": ("SCN environment", "PL / PR", "establishes space"),
}
_ROW_RE = re.compile(r"^\| (SCN|CU|INF|CMP|PROC|HYB|OVR)\b[^|]*\|([^|]*)\|")


def adapt_motion_table(text: str, spec, allowed=None) -> str:
    """Make the brief's visual -> motion table agree with the type spec: rows
    of a banned type (cap 0, or any diagram type when graphics_max is 0) are
    removed, a motion code that thereby loses every row gets a plain-scene row
    instead (so PU/PD, PV, PL/PR stay reachable), and rows of types that may
    share the frame with the host / never do say so."""
    spec = normalize_types(spec)
    if not spec or "|---|" not in text:
        return text
    banned = {c for c, p in (spec.get("max") or {}).items() if p == 0}
    if spec.get("graphics_max") == 0:
        banned |= set(GRAPHIC_CODES)
    host = spec.get("host") or {}
    lines = text.split("\n")
    kept, lost = [], set()
    for line in lines:
        m = _ROW_RE.match(line)
        if m and m.group(1) in banned:
            lost.update(c.strip() for c in m.group(2).split("/"))
            continue
        if m and m.group(1) in host and spec.get("host_ref"):
            note = ("the host may share the frame" if host[m.group(1)]
                    else "never with the host")
            line = line.rstrip().rstrip("|").rstrip() + f" ({note}) |"
        kept.append(line)
    left = set()
    for line in kept:
        m = _ROW_RE.match(line)
        if m:
            left.update(c.strip() for c in m.group(2).split("/"))
    extra = []
    for code in sorted(lost - left):
        row = _FALLBACK_ROWS.get(code)
        if row and (allowed is None or code in allowed):
            text_row = f"| {row[0]} | {row[1]} | {row[2]} |"
            if text_row not in extra:
                extra.append(text_row)
    if extra:
        last = max(i for i, ln in enumerate(kept) if _ROW_RE.match(ln))
        kept[last + 1:last + 1] = extra
    return "\n".join(kept)


def types_text(spec) -> str:
    """The prompt/check text for a type spec ('' when there is none)."""
    spec = normalize_types(spec)
    if not spec:
        return ""
    parts = []
    for code, pct in (spec.get("max") or {}).items():
        if pct == 0:
            parts.append(f"{code} ({TYPE_CODES[code]}) is NEVER used on this "
                         f"channel - not one shot.")
        else:
            parts.append(f"{code} ({TYPE_CODES[code]}) takes at most {pct}% "
                         f"of all shots.")
    if "graphics_max" in spec:
        g = spec["graphics_max"]
        names = "/".join(GRAPHIC_CODES)
        parts.append(f"Diagrams and infographics ({names}) together are "
                     + (f"NEVER used - every shot is a scene or close-up."
                        if g == 0 else f"at most {g}% of all shots."))
    host = spec.get("host") or {}
    ref = spec.get("host_ref")
    for code, pct in host.items():
        if pct == 0:
            parts.append(f"The host ({ref}) NEVER appears in {code} shots.")
        elif pct == 100:
            parts.append(f"The host ({ref}) appears in EVERY {code} shot.")
        else:
            lo, hi = max(0, pct - HOST_TOLERANCE), min(100, pct + HOST_TOLERANCE)
            parts.append(f"The host ({ref}) appears in about {pct}% of the "
                         f"{code} shots ({lo}-{hi}%).")
    if not parts:
        return ""
    tail = (f" A shot shows the host only when its image entry lists "
            f"\"{ref}\" in `refs`, and lists it whenever the host is in the "
            f"frame." if ref and host else "")
    return ("SHOT TYPE TARGETS (checked as hard faults): "
            + " ".join(parts) + tail)


def _resolve_motion(key, min_hold=None, max_hold=None,
                    default_max: float | None = None,
                    custom=None) -> MotionProfile:
    """The channel's effective profile: its motion preset, with the channel's
    own hold range (seconds) laid over it. The range feeds the prompt AND the
    review gates (briefs.pacing_note, studio.shotlist_pacing) so they cannot
    disagree. A minimum needs a maximum: the preset's, else `default_max`
    (the global shotlist_max_hold_seconds). A min >= max is ignored.
    `custom` is the channel's own spec, used when the key is "custom"."""
    base = (custom_profile(custom)
            if str(key or "").strip().lower() == CUSTOM_KEY
            else get_profile(key))
    mn = float(min_hold) if min_hold else base.min_hold
    mx = float(max_hold) if max_hold else base.max_hold
    if mn and not mx and default_max:
        mx = float(default_max)
    if mn and mx and mn >= mx:
        mn = None
    if (mn, mx) == (base.min_hold, base.max_hold):
        return base
    slots = dict(base.slots)
    if mn and "[[MIN]]" not in slots.get("HOLD_RULE", ""):
        motion = base.allowed != ("ST",)
        slots["HOLD_RULE"] = _RANGE_HOLD_RULE + (
            " Every hold of [[MIN]]s or more must carry motion — a long hold "
            "on a static frame is never acceptable (Section 7)."
            if motion else "")
        slots["CHECK_HOLD"] = (
            "long holds ([[MIN]]-[[MAX]]s is normal on this channel) are "
            "acceptable only where the idea keeps developing"
            + (" and the shot carries motion — never on ST" if motion
               else "") + "; no shot exceeds [[MAX]]s.")
    return replace(base, min_hold=mn, max_hold=mx, slots=slots)


def resolve_profile(key, min_hold=None, max_hold=None,
                    default_max: float | None = None,
                    custom=None, types=None, reveal=None,
                    sfx=None, text_overlays=None, device_overlay=None,
                    vertical=False) -> MotionProfile:
    """The channel's effective profile: its motion preset, the channel's own
    hold range (seconds), its shot-type spec (`types`, see
    normalize_types / effective_types) and whether reveal shots are allowed.
    Nothing set = today's profile."""
    if vertical and not str(key or "").strip():
        key = SHORTS.key        # a vertical production with no preset set
    prof = _resolve_motion(key, min_hold, max_hold, default_max, custom)
    policy = custom
    if isinstance(policy, str):
        try:
            policy = json.loads(policy)
        except ValueError:
            policy = {}
    if isinstance(policy, dict):
        short = _tol(policy.get("short_hold_share"))
        single = _tol(policy.get("single_cue_share"))
        allowances = {"short_hold_share": short if short is not None else 0.0,
                      "single_cue_share": single}
        for key in ("short_hold_tolerance", "single_cue_tolerance"):
            value = _tol(policy.get(key))
            allowances[key] = min(1.0, value) if value is not None else DEFAULT_PACING_TOLERANCE
        prof = replace(prof, **allowances)
    spec = normalize_types(types)
    if spec:
        prof = replace(prof, types=spec)
    if reveal:
        # 1 / True = allowed, 2 = required wherever the narration lists items
        prof = replace(prof, reveal=True, reveal_strict=str(reveal) == "2")
    if sfx and str(sfx).strip() and str(sfx).strip() != "pop":
        prof = replace(prof, sfx=str(sfx).strip())
    if text_overlays:
        prof = replace(prof, text_overlays=True)
    if device_overlay:
        prof = replace(prof, device_overlay=True)
    if vertical:
        # a 9:16 picture: no sideways pans or tilts, only push in / pull back
        # / still (frames.VERTICAL_MOTIONS)
        from .frames import VERTICAL_MOTIONS
        keep = tuple(c for c in (prof.allowed or MOTION_CODES)
                     if c in VERTICAL_MOTIONS) or ("ST",)
        prof = replace(prof, allowed=keep)
    if prof.reveal and prof.allowed and "ST" not in prof.allowed:
        # a reveal shot is cut into slices of one still image, so it is always
        # ST: a channel without a static code cannot have reveal shots
        prof = replace(prof, reveal=False, reveal_strict=False)
    return prof


# ---- presentation (who is on screen, and when) -----------------------------
PRESENTATION_STARTERS: dict[str, tuple[str, str]] = {
    "host_story": (
        "Host opens and closes, example cast in the middle",
        "The channel's host (the supplied bible character) is on screen in the "
        "opening scenes, introducing the topic to the viewer. When the "
        "narration moves into its examples or case studies (for instance two "
        "families, or Person A and Person B), cast each example as its own "
        "recurring character - invent them on the fly, and keep each one's "
        "look identical every time they appear - and let the examples carry "
        "the middle of the video. Bring the host back on screen when the "
        "narration turns to advice, recommendations or the conclusion. Do not "
        "show the host inside the example scenes."),
    "narrator_throughout": (
        "Narrator on screen throughout",
        "The narrator (the supplied bible character) is on screen in every "
        "scene, speaking to the viewer, and the setting around them changes "
        "with the topic. Show what the narration describes behind, beside or "
        "in the narrator's hands rather than cutting away from them."),
    "faceless": (
        "No narrator on screen",
        "No narrator or host is ever shown. Open directly on the subject the "
        "narration is about and show only the subject matter - its setting, "
        "the mechanism, the people or things the narration describes - for "
        "the whole video."),
    "two_hosts": (
        "Two hosts in conversation",
        "Two recurring hosts (the supplied bible characters) carry the video "
        "as a conversation: show both of them on screen together while they "
        "talk, and vary who is in the foreground, their expressions and the "
        "setting from image to image. When the narration describes an "
        "example, cut to what it describes and return to the hosts after it. "
        "Keep each host's look identical every time they appear."),
    "first_person": (
        "First-person view - only hands on screen",
        "Show the video from the viewer's own point of view: no face and no "
        "full-body narrator, only hands, forearms and what they are doing - "
        "holding, pointing, writing, opening, using the objects the narration "
        "mentions - against changing settings. When the narration is about "
        "an idea rather than an action, show the subject matter itself."),
    "mascot": (
        "A recurring mascot that reacts",
        "A single recurring mascot (the supplied bible character) appears in "
        "most scenes as a silent companion who reacts to what the narration "
        "says - curious, surprised, worried, relieved - while the setting "
        "changes with the topic. The mascot never speaks and never blocks the "
        "subject; where a diagram or a close-up needs the full frame, show "
        "it without the mascot."),
    "host_bookends": (
        "Host only in the opening and closing scenes",
        "The channel's host (the supplied bible character) appears only in "
        "the opening scenes, introducing the topic, and in the closing "
        "scenes, wrapping up and handing off to the call to action. Every "
        "scene in between shows only the subject matter - settings, "
        "mechanisms, examples - with no host on screen."),
    "subject_only": (
        "Subject only - no people at all",
        "No person is ever shown, not even as a silhouette or a pair of "
        "hands. Show only the subject matter: places, animals, objects, "
        "mechanisms, diagrams and symbolic images. When the narration "
        "describes something a person does, show its tools, its setting or "
        "its result instead of the person."),
}


def presentation_block(text) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    return (
        "## SECTION 6B — CHANNEL PRESENTATION (who is on screen, and when)\n\n"
        f"{text}\n\n"
        "This section only decides WHO appears in the images and WHEN: how the "
        "narrator and any example characters are staged across the video. It "
        "does not change any hard rule elsewhere in this brief (cue coverage, "
        "the refs registry, filenames, the output shape). Where it names a "
        "character the bible supplies, use that bible entry; characters the "
        "narration introduces for this one video (examples, case studies) are "
        "invented on the fly per Section 6.")


# ---- reveal shots (items shown one at a time) --------------------------------
REVEAL_MIN_ITEMS = 2
REVEAL_MAX_ITEMS = 4


REVEAL_REQUIRED_RULE = (
    "\n\nTHIS CHANNEL REQUIRES REVEAL SHOTS. Reveals are not optional here: "
    "every passage of the narration that names 2-4 parallel items one after "
    "another (\"first, second, third\", numbered steps, a list of fees, "
    "habits, animals, symptoms or numbers) MUST be planned as a reveal shot - "
    "never as an ordinary shot and never as one multi-panel image. A longer "
    "list is split across consecutive reveal shots of 2-4 items. Give every "
    "reveal a fitting sound effect on each item. Before you return the "
    "shotlist, read the narration once more for such passages and confirm "
    "each one became a reveal shot; a plan that leaves a listed passage as an "
    "ordinary shot is wrong.")


def reveal_block(strict: bool = False, sfx: str = "") -> str:
    """The planning-brief section that teaches reveal shots. Only added for a
    channel that turned them on (MotionProfile.reveal)."""
    snd = (sfx or "").strip() or "pop"
    text = (
        "## SECTION 7B — REVEAL SHOTS AND SOUND EFFECTS (items shown one at a time)\n\n"
        "A reveal shot shows 2–4 parallel items as the narrator names them: "
        "the first item is on screen alone, the second appears when the "
        "narration reaches it, then the third. It is ONE image holding the "
        "items in a left-to-right row, each in its own equal-width slice (2 "
        "items = halves, 3 = thirds, 4 = quarters). The assembler cuts the "
        "image along those slice lines and reveals the slices in order, so "
        "the layout has to be exact.\n\n"
        "Use it only when ONE passage of the narration walks through "
        f"{REVEAL_MIN_ITEMS}–{REVEAL_MAX_ITEMS} parallel things one after "
        "another (three causes, two options, four steps) and each deserves "
        "its own beat on screen. It is a rare tool — at most about 10% of "
        "the shots; everything else stays a normal shot. When in doubt, do "
        "not use it.\n\n"
        "Add `\"reveal\": [c1, c2, c3]` to the shot: the SRT cue at which "
        "each item is first named — one cue per item, strictly increasing, "
        "all inside the shot's own `cues`, the first equal to the shot's "
        "first cue. Item 1 is the leftmost slice, item 2 the next, and so on, "
        "in narration order.\n\n"
        "Rules for a reveal shot:\n"
        "- It never moves: `\"motion\": \"ST\"` and the asset file name ends "
        "with the ST code. The ST share and ST hold limits above do not "
        "apply to it; the channel's normal maximum hold does.\n"
        "- Its image prompt must state the item count, name each item in "
        "left-to-right order and put every item in its own slice, e.g. "
        "\"three separate items in a row, left to right: A, B, C, each "
        "centered in its own equal third of the frame\".\n"
        "- Keep clear empty space between neighbouring slices. Nothing may "
        "cross a vertical slice line — no object, shadow, floor line, glow, "
        "arrow, prop or text — and no item may lean into a neighbour's slice.\n"
        "- One plain, identical background and the same lighting, scale and "
        "ground line across all slices, so the slices that are still hidden "
        "leave no visible gap or mismatch.\n"
        "- No character, hand or object may appear in more than one slice, "
        "and an item must not need another item to make sense.\n"
        "- A reveal image cannot be fixed afterwards: the slices are cut by "
        "pixels. If the items cannot be laid out cleanly in equal slices, "
        "plan normal shots instead.\n\n"
        "Variant A — a 2×2 grid, for exactly 4 items in a square: "
        "`\"reveal\": {\"cues\": [c1, c2, c3, c4], \"layout\": \"grid\"}`. "
        "It is still ONE image, now with four equal quadrants revealed in "
        "reading order: top-left, top-right, bottom-left, bottom-right. The "
        "rules above apply to the quadrants: the prompt says \"four separate "
        "items in a 2x2 grid\", names them in that order, centers each in its "
        "own quadrant, leaves clear empty space around the vertical and "
        "horizontal centre lines and lets nothing cross either centre line.\n\n"
        "Variant B — separate images one after another, for when each item "
        "deserves its own picture (so the same-image limits above do not "
        "apply): `\"reveal\": {\"cues\": [c1, c2, c3], \"assets\": "
        "[\"S05_01_INF_ST.png\", \"S05_02_INF_ST.png\", "
        "\"S05_03_INF_ST.png\"], \"layout\": \"row\"}` (layout \"row\" for "
        "2–3 images, \"grid\" for exactly 4; \"row\" is the default). Each "
        "asset is its own normal entry in `images`, with a normal prompt for "
        "what the narrator says at its cue; the shot's `asset` is the first "
        "of `assets`, and every name ends with _ST. The earlier images stay "
        "on screen side by side as the next one appears (build-up). Each "
        "image is centre-cropped to fill its slot — in a row a tall strip one "
        "Nth of the frame wide, in a grid a quarter of the frame — so keep "
        "each image to ONE subject centered with generous empty space on both "
        "sides. If each picture should instead REPLACE the previous one, do "
        "not use `reveal`: plan ordinary consecutive shots.\n\n"
        "Sound effects (optional, any shot): add `\"sfx\": \"" + snd + "\"` to play a "
        "short sound (about a second) when the shot starts. Use ONE sound for the "
        "whole video: always `" + snd + "`, on every shot that has an sfx, never "
        "a different one and never a mix. On a reveal shot a single name "
        "plays at every item (`\"sfx\": \"" + snd + "\"`); do not give a list. "
        "Use it sparingly — on reveal items or a deliberate emphasis — never "
        "on most shots, and never as a substitute for the narration. A normal "
        "shot takes ONE name, not a list.\n\n"
        "Final check for every reveal shot, before you output: the `reveal` "
        "list has one cue per item, increasing, starting at the shot's first "
        "cue and inside its `cues`; `motion` is ST and the file name ends "
        "with _ST; the prompt states the item count, names the items left to "
        "right in narration order, keeps each in its own equal slice and "
        "forbids anything crossing a slice line; a grid has exactly 4 cues; "
        "separate images have one `assets` entry per cue, the first equal to "
        "`asset`, each its own entry in `images`; any `sfx` is the single channel sound `" + snd + "`; and reveal shots are no more than about 10% of all shots.\n")
    return text + (REVEAL_REQUIRED_RULE if strict else "")


def text_overlay_block() -> str:
    """For a channel whose renderer draws the text: the images carry NO readable
    text and the shotlist says what to write, where and when (shot `overlays`)."""
    return (
        "## SECTION 7C — TEXT DRAWN BY THE RENDERER (overrides SECTION 8)\n\n"
        "This channel's renderer writes the on-screen text itself, in the channel's own font. "
        "So EVERY image prompt must produce an image with NO readable text at all - no words, "
        "numbers, labels, percentages, titles, captions, letters, logos or signage, anywhere in "
        "the picture (this replaces any text policy in the channel style). Show the idea with "
        "plain icons, arrows, shapes and the literal objects the narration names - never a metaphor.\n\n"
        "Words the viewer must read go in the shot instead, as `\"overlays\"`: a list of "
        "`{\"text\": \"...\", \"style\": \"...\", \"position\": \"...\", \"start\": 0.5, "
        "\"end\": 3.0, \"anim\": \"fade\", \"cue\": 14}`.\n"
        "- `text`: the exact words (at most 200 characters, ideally under 40; use \\n for a line "
        "break). Numbers, prices, percentages, names and short claims exactly as the narration "
        "says them. Never invent figures.\n"
        "- `style`: `stat` (a big number or short claim), `title` (a title line), `caption` "
        "(a short sentence at the bottom), `label` (a small tag beside something in the image), "
        "`lower-third` (a name or source strip).\n"
        "- `position`: top-left, top-center, top-right, middle-left, center, middle-right, "
        "bottom-left, bottom-center, bottom-right.\n"
        "- `cue`: the cue number (or range like \"14-15\") the text belongs to - it appears when that "
        "cue starts and disappears when it ends. ALWAYS prefer `cue` over `start` / `end`; it "
        "must lie inside the shot's own cues. Use `start` / `end` (seconds from the START OF THE "
        "SHOT) only for text that must cover part of a cue; leave all three out for the whole shot.\n"
        "- `anim`: `fade` (default), `slide-up`, `slide-down` or `none`.\n"
        "The renderer ALSO shows every plain number, year, percentage and amount the narration says, "
        "by itself and timed to its cue - do NOT write overlays for those. Yours are for what it cannot "
        "find: names, key terms, titles, labels, a closing call to action.\n"
        "Rules: use overlays only where the words add something the picture cannot - a name, a key "
        "term, a title; most shots have none. At most 2 per shot, and never two in "
        "the same position at the same time. The image prompt of a shot with an overlay MUST "
        "leave that position empty - say so in the prompt (for example \"keep the top third of "
        "the frame empty, plain background\") and do not put the subject there. Do not repeat the "
        "overlay words in the image prompt.\n")


def device_overlay_block(text_drawn: bool = False) -> str:
    """How a phone, laptop or tablet carries information on this channel.

    A screen the viewer can SEE may show the figure or short message the narration
    gives; a screen that is hidden shows nothing, and its figure floats beside the
    device as a small neutral overlay. `text_drawn`: the renderer also draws the
    text (Section 7C) - the pictures then carry no readable text at all, and the
    narrated numbers come from the renderer, not from the writer."""
    head = ("## SECTION 7D \u2014 PHONE, LAPTOP AND TABLET SCREENS "
            "(overrides any other way of showing a screen)\n\n")
    if text_drawn:
        return head + (
            "Section 7C applies to every screen: a device is drawn with NO readable text or numbers on it.\n"
            "- The device shows a blank or softly glowing screen, or has its screen turned away from the "
            "viewer (the plain back of a phone or tablet, a laptop seen from behind or from the side).\n"
            "- A figure, amount or date the narration gives while a device is in the picture is drawn by "
            "the renderer, as Section 7C says; write no `overlays` entry for it and put no figure in the picture. "
            "Keep the frame position it needs empty, as 7C requires.\n"
            "- Figures appear nowhere else in the picture: never on paper, receipts, statements, "
            "notebooks, whiteboards or wall signs, which are drawn with no readable text.\n")
    return head + (
        "Whenever the narration puts a figure, amount, date or short message on a phone, laptop or tablet:\n"
        "- The screen is VISIBLE to the viewer (the usual choice when the screen is the point of the shot): "
        "it shows exactly what the narration says at that moment, with the same figures and currency signs, "
        "and nothing it has not said yet. Keep it short: numerals, signs and simple icons, not sentences or "
        "long text. Calm, neutral screen colors (white or light numerals on a soft dark slate screen).\n"
        "- The screen is HIDDEN (the viewer sees only the plain back of the phone or tablet, or the laptop "
        "from behind or from the side; use this when the person or the scene is the point of the shot): "
        "describe nothing on the screen. The figure floats beside the device as a small-to-medium clean "
        "overlay graphic, separate from the device and the person, for example: `the phone's screen faces "
        "away from the viewer, who sees only its plain back; beside it a small, clean floating overlay "
        "graphic (white numerals on a soft dark slate translucent panel) shows: $400`. Never large; it "
        "stays clear of faces and the scene stays the main subject. Same figures, same currency signs, "
        "nothing the narration has not said yet.\n"
        "- A figure is shown ONLY in one of those two ways. Never on paper, receipts, statements, invoices, "
        "notebooks, whiteboards, wall signs or any other prop: those are drawn with no readable text or "
        "numbers, and handwriting is small and illegible. If no device fits the moment, leave the figure "
        "out of the picture.\n"
        "- A phone held to the ear on a call shows nothing and carries no overlay.\n")


def sfx_block(sfx: str) -> str:
    """For a channel that has its own sound but no reveal shots: the plan may
    still name it on a shot (\"sfx\") and must use it instead of pop."""
    return (
        "## SOUND EFFECT\n\n"
        f"This channel's sound effect is `{sfx}`. Whenever a shot should "
        f"play a short sound when it starts, give it `\"sfx\": \"{sfx}\"` "
        "(a name, never a file path) - not `pop`. Use it sparingly, on a "
        "deliberate emphasis only, never on most shots.\n")


# ---- the storyboard's and the prompt writer's shares of the brief -----------------
# Two steps use the same rendered brief, each with only the sections it needs. Sections
# are cut AFTER rendering, so the ones render_brief() inserts (6B presentation, 7B
# reveals, 7C renderer text, 7D phone/laptop screens) are included whenever the channel
# has them. A rule shared by both steps lives in ONE section of the template.
#
# Planner: WHAT to show - narration is the truth (1), when to split or hold (2),
# explanatory visuals (5), who is on screen (6B), cast and continuity (6C), renderer text
# and device screens (7C, 7D), text in images (8), content policy and showing the action
# (11A-11D). Nothing about shotlist.json, references, filenames, timing or the checklist.
STORYBOARD_SECTIONS = ("1", "2", "5", "6B", "6C", "7C", "7D", "8", "11A", "11B", "11C", "11D", "11E")
# Prompt writer: HOW to write the picture of an approved row - visuals that explain (5),
# the reference naming and reference-prompt rules (6, filtered), presentation (6B), renderer
# text and device screens (7C, 7D), text in images (8), content policy and showing the action
# (11A-11D). Dropped: planning (1, 2, 3, 4, 6C), the shotlist format (7), filenames and
# timing (9, 10), shotlist output safety (11), the checklist (12). Section 7B (reveal
# shots and sound effects) is in NEITHER list: a storyboard row has no reveal or sound
# field, so the storyboard workflow cannot produce one (reveal channels use the beats flow).
PROMPT_SECTIONS = ("5", "6", "6B", "7C", "7D", "8", "11A", "11B", "11C", "11D", "11E")
_SECTION_RE = re.compile(r"^## SECTION (\d+[A-Z]?)\b", re.M)

# Section 6 also tells a planner which references to invent and attach. For the prompt
# writer the approved maps already decide that, so those paragraphs are left out.
_SECTION6_DROP = (
    "The registry is the library", "**CONTINUITY", "**Continuity", "**RECURRING-SUBJECT",
    "**Recurring-subject", "When the bible supplies", "A supplied recurring character",
    "If no reference bible", "Per image, `\"refs\"`")

NARRATION_FIDELITY = (
    "NARRATION AND STORYBOARD: the assigned narration supplies the facts; the approved "
    "storyboard supplies the depiction. Preserve both. If they contradict each other, "
    "write the row as approved and add a short \"flag\" to that prompt's JSON object "
    "saying what conflicts, rather than inventing details or replanning the shot.")

PROMPT_REFERENCE_RULES = (
    "REFERENCES IN PROMPTS: each row's `refs` are already decided by the approved maps. Name "
    "every one in the prompt right after the words that describe it, as `Name (REF_NAME)`, "
    "spelled exactly. A reference stands for exactly one person, place or object: never "
    "attach or name it for anyone or anything else, and never swap two characters' "
    "references. A person who is in the shot is always named; one who is only mentioned, "
    "or only on the phone, is not in the frame. Follow the approved row's cast and status: "
    "a `remembered` row shows the people the row lists taking part in that earlier event. "
    "An image carries at most 10 references; "
    "INF and PROC diagrams carry none.")

# Planning sections (1-4, 6C) are not sent to the prompt writer, so the two rules from 6C that
# decide whether a picture is RIGHT, not just complete, are stated here in code. Channel
# neutral: nothing in them depends on a channel's settings.
PROMPT_ROLE_RULES = (
    "WHO DOES WHAT: the approved row's action says who acts, who receives and who holds or "
    "owns each object. Give every action, line and object to the person the row gives it to, "
    "and never reverse two people's roles or hand one person's action to someone else in the "
    "frame (if the row has Ana hand Ben the keys, Ana holds them out and Ben receives them). "
    "An object belongs to one owner: a reference made for one person's phone, bag or car is "
    "theirs alone and is never attached to another person's object of the same kind. Show an "
    "object where the narration puts it (in a pocket, on the table, in a hand). Rows in the "
    "same scene keep the same clothing, seating sides, positions, props and room for as long as "
    "the scene lasts; state each person's side of the frame in words.")

PROMPT_CHECKLIST = (
    "BEFORE YOU OUTPUT, check each prompt against its row and narration:\n"
    "1. It shows the row's people, place, objects, status and action as ONE moment, and "
    "nothing the row does not have; each action and object is with the right person.\n"
    "2. Content only: no style language (the style is added separately), within the "
    "length limit, every attached reference named as `Name (REF_NAME)`.\n"
    "3. Content policy (Section 11A): nothing the image generator refuses; anything dark "
    "is shown by implication.\n"
    "4. Numbers and text (Section 8 and any renderer-text or screen section above): every "
    "essential figure the channel permits is present with its unit; none is invented.\n"
    "5. Action and relevance (Section 11D): believable everyday action, no metaphor made "
    "literal, no filler gesture, framing that matches the row's type.")


def _sections(text: str) -> list[tuple[str, str]]:
    marks = list(_SECTION_RE.finditer(text))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(1), text[m.start():end].strip()))
    return out


def storyboard_brief(text: str) -> str:
    """The rendered brief reduced to the sections in STORYBOARD_SECTIONS. A custom brief
    with none of those numbered sections (no "## SECTION n" headings) is passed whole:
    cutting it would leave the planner with no channel rules at all."""
    kept = [body for sid, body in _sections(text) if sid in STORYBOARD_SECTIONS]
    return "\n\n".join(kept) if kept else (text or "").strip()


def _section6_for_prompts(body: str) -> str:
    paras = re.split(r"\n\s*\n", body)
    return "\n\n".join(p.strip() for p in paras
                        if not p.lstrip().startswith(_SECTION6_DROP)).strip()


def prompt_brief(text: str) -> str:
    """The rendered brief as the PROMPT WRITER needs it: the sections in PROMPT_SECTIONS
    (Section 6 without the planning paragraphs), then the code-owned reference, narration
    and checklist rules. A custom brief with none of those numbered sections is passed
    whole, followed by the same rules."""
    kept = []
    for sid, body in _sections(text):
        if sid in PROMPT_SECTIONS:
            kept.append(_section6_for_prompts(body) if sid == "6" else body)
    head = "\n\n".join(kept) if kept else (text or "").strip()
    return "\n\n".join([head, PROMPT_REFERENCE_RULES, PROMPT_ROLE_RULES, NARRATION_FIDELITY,
                         PROMPT_CHECKLIST])


# ---- rendering ---------------------------------------------------------------
_MARKER_RE = re.compile(r"\{\{([A-Z_]+)\}\}")


def read_template(path: Path | None = None) -> str:
    return Path(path or TEMPLATE_PATH).read_text(encoding="utf-8")


def render_brief(template: str, profile: MotionProfile | None = None,
                 presentation: str = "") -> str:
    """Fill the template's slots from a motion profile + presentation text.

    A custom template (``studio.manifest_brief``) may have no slots at all - it
    then renders as written, which is only legitimate for the standard profile
    (a non-standard motion policy that could not be applied would silently
    plan with the wrong rules, so that is an error)."""
    profile = profile or STANDARD
    values = profile.slot_values()
    present = set(_MARKER_RE.findall(template))
    if profile.key != STANDARD.key and "MOTION_SECTION" not in present:
        raise RuntimeError(
            f"the planning brief template has no {{{{MOTION_SECTION}}}} slot, "
            f"so the '{profile.key}' motion profile cannot be applied - use "
            "the built-in template or add the slots (see brief_template.md)")
    block = presentation_block(presentation)
    text = template
    if profile.per_cue:
        from . import brief_every_cue
        text = brief_every_cue.apply(text)
    if "PRESENTATION" in present:
        if block:
            text = text.replace("{{PRESENTATION}}", block)
        else:  # drop the marker line and the blank line after it
            text = re.sub(r"^\{\{PRESENTATION\}\}\n\n", "", text, flags=re.M)
            text = text.replace("{{PRESENTATION}}", "")
    elif block:
        text = text.rstrip() + "\n\n" + block
    if profile.text_overlays:
        marker = "## SECTION 8 "
        at = text.find(marker)
        if at >= 0:
            text = text[:at] + text_overlay_block() + "\n" + text[at:]
        else:
            text = text.rstrip() + "\n\n" + text_overlay_block()
    if profile.device_overlay:
        marker = "## SECTION 8 "
        at = text.find(marker)
        block = device_overlay_block(profile.text_overlays)
        if at >= 0:
            text = text[:at] + block + "\n" + text[at:]
        else:
            text = text.rstrip() + "\n\n" + block
    if profile.sfx and not profile.reveal:
        text = text.rstrip() + "\n\n" + sfx_block(profile.sfx)
    if profile.reveal:
        # right after the output-document section; a custom template without
        # that heading gets it at the end
        marker = "## SECTION 8 "
        at = text.find(marker)
        if at >= 0:
            text = text[:at] + reveal_block(profile.reveal_strict, profile.sfx) + "\n" + text[at:]
        else:
            text = text.rstrip() + "\n\n" + reveal_block(profile.reveal_strict, profile.sfx)
    for name, value in values.items():
        text = text.replace("{{%s}}" % name, value)
    left = sorted(set(_MARKER_RE.findall(text)))
    if left:
        raise RuntimeError("the planning brief template has unknown slot(s): "
                           + ", ".join("{{%s}}" % n for n in left))
    return text.strip()


# ---- the planner's pacing note ----------------------------------------------
def pacing_note(profile: MotionProfile | None, total_s: float, n_cues: int,
                max_hold: float, min_align: float) -> str:
    """The "PACING MATH FOR THIS CHANNEL" text handed to the planner: the
    narration's length and the max hold give a hard minimum shot count -
    without it a planner that cannot see durations under-plans (e.g. 34 shots
    for ~960s) and the review fails after a very expensive generation."""
    profile = profile or STANDARD
    if profile.per_cue and n_cues > 0:
        return (f"the narration runs ~{total_s:.0f}s across {n_cues} cues (the "
                f"(Ns) suffix on each line is that cue's length in seconds). "
                f"This channel changes the image at every cue: the plan is "
                f"judged on exactly {n_cues} shots, one per cue (every `cues` "
                f"a single number, 1 to {n_cues} in order), each with its own "
                f"new image and unique filename, and detailed prompts on at "
                f"least {min_align:.0%} of shots.")
    if not (max_hold > 0 and total_s > 0):
        return ""
    min_shots = int(total_s / max_hold) + (1 if total_s % max_hold else 0)
    head = (f"the narration runs ~{total_s:.0f}s across {n_cues} cues "
            f"(the (Ns) suffix on each line is that cue's length in "
            f"seconds). How this plan will be judged on this channel: "
            f"every cue covered exactly once, in order (the rule that "
            f"outranks everything); no shot holding longer than "
            f"{max_hold:.0f}s; ")
    if profile.min_hold:
        lo = max(1, int(total_s / max_hold))
        hi = max(lo, int(math.ceil(total_s / profile.min_hold)))
        return (
            head + f"shots are meant to hold {profile.min_hold:.0f}-"
            f"{max_hold:.0f}s, so group the cues of one developing idea into "
            f"ONE shot and split only where the idea itself changes; "
            f"detailed prompts on at least {min_align:.0%} of shots. This is "
            f"a slow-paced channel: about {lo} shots (every shot at the "
            f"{max_hold:.0f}s maximum) up to about {hi} (every shot at the "
            f"{profile.min_hold:.0f}s minimum) is the expected range - far "
            f"fewer shots than a fast-cut channel, so do NOT split at every "
            f"new concrete detail (the brief's guidance on that is replaced "
            f"by this channel's pacing)."
            + ("" if profile.allowed == ("ST",) else
               f" Every hold of {profile.min_hold:.0f}s or more carries "
               f"motion.")
            + " A plan that chops the narration into many short shots, or "
              "that leaves prompts terse, fails the review.")
    return (
        head + f"detailed prompts on at least "
        f"{min_align:.0%} of shots. Plan strictly from meaning per "
        f"Section 2 - each new concrete detail deserves its own "
        f"visual. {min_shots} is only the ABSOLUTE FLOOR (it assumes "
        f"every shot runs the full {max_hold:.0f}s, but most cues are "
        f"far shorter), so a meaning-driven plan lands WELL ABOVE "
        f"{min_shots} - do not treat it as a target to stop at. A "
        f"plan that merges many cues into long holds, or that leaves "
        f"prompts terse, fails the review.")
