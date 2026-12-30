"""Pass 0: ChannelPolicy + lean Flow Master Style lock compiler.

Every global, channel, and production setting that affects Stage 5 (motion
profile, hold range, tolerances, shot types, host shares, presentation, visual
density, reveals, sfx, text/figure overlays, device overlays, frame 16:9/9:16,
Nano Banana 2.1/3, animated opening Veo 3.1, references) is resolved once into
an immutable ``ChannelPolicy`` shared by the prompts, compiler, and gates.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import briefs, motion, studio

# Google Flow takes style + one prompt in a single box. Exceeding 2,420 chars
# causes FlowBatch to silently drop the style from every image.
FLOW_MAX_CHARS = studio.FLOWBATCH_MAX_PROMPT_CHARS  # 2420
STYLE_TARGET_MAX = 1150
STYLE_HARD_MAX = 1300
MIN_PROMPT_ROOM = 900

# Figure display modes:
#   transparent_overlay: key money figures shown ONCE as large white numerals,
#       thin dark outline, fully transparent background (no box/panel),
#       lower-center, clear of faces/hands; papers/screens stay blank.
#   renderer_overlay: no text/digits in Flow images at all; renderer draws
#       overlays from shotlist `overlays` + auto_values.
#   device_overlay: visible screen shows exact figure / hidden screen floats a
#       small panel beside it; papers stay blank.
#   none: no figures or readable text anywhere in images (narration only).
FIGURE_MODES = ("transparent_overlay", "renderer_overlay", "device_overlay", "none")

# Visual density limits (foreground subjects / extra props per frame)
DENSITY_CAPS = {
    "minimal": {"max_chars": 2, "max_props": 2, "extras": False},
    "moderate": {"max_chars": 3, "max_props": 4, "extras": False},
    "rich": {"max_chars": 6, "max_props": 8, "extras": True},
}


def compile_style_lock(raw_style: str, *, max_chars: int = STYLE_TARGET_MAX) -> str:
    """Compress a channel visual style to fit comfortably inside ``max_chars``.

    Removes duplicate lines, verbose example clauses, and boilerplate that
    individual shot prompts already carry (shot sizes, camera angles, cue rules)
    so the master style stays lean (~900-1,150 chars) and ALWAYS attaches in Flow.
    """
    text = (raw_style or "").strip()
    if not text:
        return ""
    # Normalise line breaks and collapse redundant whitespace
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in re.split(r"[\r\n]+", text)]
    seen: set[str] = set()
    kept: list[str] = []
    for ln in lines:
        if not ln:
            continue
        key = re.sub(r"[^a-z0-9]+", " ", ln.lower()).strip()
        if key in seen:
            continue
        seen.add(key)
        kept.append(ln)
    joined = " ".join(kept)
    if len(joined) <= max_chars:
        return joined

    # Drop sentence-level duplicates and parenthetical examples first
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", joined) if s.strip()]
    out_sents: list[str] = []
    seen_s: set[str] = set()
    for s in sentences:
        s_clean = re.sub(r"\s*\(e\.g\.[^)]{0,120}\)", "", s, flags=re.I)
        s_clean = re.sub(r"\s*\(for example[^)]{0,120}\)", "", s_clean, flags=re.I)
        s_clean = re.sub(r"\s+", " ", s_clean).strip()
        key = re.sub(r"[^a-z0-9]+", " ", s_clean.lower()).strip()
        if not key or key in seen_s:
            continue
        seen_s.add(key)
        out_sents.append(s_clean)

    # Greedily keep sentences up to max_chars, cutting at a clean boundary
    result: list[str] = []
    total = 0
    for s in out_sents:
        need = len(s) + (1 if result else 0)
        if total + need <= max_chars:
            result.append(s)
            total += need
    if result:
        return " ".join(result)
    # Single giant sentence: trim cleanly at a word boundary
    cut = joined[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut + ".") if cut and not cut.endswith(".") else cut


def resolve_figure_mode(eff: dict, *, override: str = "") -> str:
    """Resolve the channel's figure/text display policy."""
    ov = str(override or "").strip().lower()
    if ov in FIGURE_MODES:
        return ov
    explicit = str(eff.get("figure_display_mode") or "").strip().lower()
    if explicit in FIGURE_MODES:
        return explicit
    if eff.get("brief_text_overlays"):
        return "renderer_overlay"
    if eff.get("brief_device_overlay"):
        return "device_overlay"
    return "transparent_overlay"


@dataclass(frozen=True)
class ChannelPolicy:
    """Immutable Stage 5 contract compiled from all global/channel/prod settings."""
    frame: str = "16:9"                       # "16:9" | "9:16"
    vertical: bool = False
    banana3: bool = False
    flow_model: str = "Nano Banana 2.1"
    raw_style: str = ""
    master_style: str = ""
    prompt_budget: int = FLOW_MAX_CHARS - 1   # max chars per shot prompt
    visual_density: str = "rich"              # minimal | moderate | rich
    figure_mode: str = "transparent_overlay"  # FIGURE_MODES
    presentation: str = ""
    generate_references: bool = True
    allow_refs: bool = True
    # Motion & pacing (from briefs.MotionProfile)
    profile: briefs.MotionProfile = field(default_factory=lambda: briefs.STANDARD)
    allowed_motions: tuple[str, ...] = briefs.MOTION_CODES
    min_hold: float | None = None
    max_hold: float = 12.0
    max_hold_tol: float = briefs.MAX_HOLD_TOLERANCE
    max_hold_split_tol: float = briefs.SPLIT_HOLD_TOLERANCE
    st_max_share: float | None = briefs.ST_MAX_SHARE
    st_max_hold: float | None = briefs.ST_MAX_HOLD_SECONDS
    code_max_share: float | None = briefs.MOTION_MAX_SHARE
    code_share_overrides: dict = field(default_factory=lambda: dict(briefs.MOTION_MAX_SHARE_OVERRIDES))
    group_caps: tuple = ()
    share_targets: tuple = ()
    share_tolerance: float = briefs.SHARE_TOLERANCE
    # Shot types & host rules
    allowed_types: tuple[str, ...] = ("SCN", "CU")
    types_spec: dict = field(default_factory=dict)
    host_ref: str = ""
    host_rules: dict = field(default_factory=dict)
    # Reveals & SFX
    reveal: bool = False
    reveal_strict: bool = False
    sfx: str = ""
    # Animated opening (Veo 3.1)
    animate_enabled: bool = False
    animate_seconds: int = motion.DEFAULT_SECONDS
    animate_model: str = motion.DEFAULT_MODEL
    # Retention density in first 60 seconds
    opening_min_shots: int = 9
    # Active supplied refs from refcatalog
    supplied_refs: tuple[str, ...] = ()
    ref_notes: dict = field(default_factory=dict)

    @property
    def is_static_only(self) -> bool:
        return self.allowed_motions == ("ST",)

    @property
    def has_graphics(self) -> bool:
        return any(t in briefs.GRAPHIC_CODES for t in self.allowed_types)

    @property
    def density_limits(self) -> dict:
        return DENSITY_CAPS.get(self.visual_density, DENSITY_CAPS["rich"])

    def opening_target(self, total_s: float) -> int:
        """Expected minimum shots in the first 60s, scaled for slow/short channels."""
        window = min(60.0, max(0.0, float(total_s)))
        if window <= 10.0:
            return 1
        if self.min_hold and self.min_hold >= 8.0:
            # Slow-paced documentary / long-holds channel
            return max(2, int(window / max(self.min_hold, 1.0)) - 1)
        if self.max_hold <= 6.0:
            return max(10, int(window / 5.0))
        return max(1, int(round(self.opening_min_shots * (window / 60.0))))

    def summary_dict(self) -> dict:
        """Lightweight dict for UI policy banner."""
        return {
            "frame": self.frame,
            "flow_model": self.flow_model,
            "style_chars": len(self.master_style),
            "prompt_budget": self.prompt_budget,
            "flow_limit": FLOW_MAX_CHARS,
            "motion_label": self.profile.label,
            "allowed_motions": list(self.allowed_motions),
            "min_hold": self.min_hold,
            "max_hold": self.max_hold,
            "opening_min_shots": self.opening_min_shots,
            "allowed_types": list(self.allowed_types),
            "figure_mode": self.figure_mode,
            "visual_density": self.visual_density,
            "reveal": 2 if self.reveal_strict else (1 if self.reveal else 0),
            "sfx": self.sfx,
            "animate_enabled": self.animate_enabled,
            "animate_seconds": self.animate_seconds if self.animate_enabled else 0,
            "animate_model": self.animate_model if self.animate_enabled else "",
            "generate_references": self.generate_references,
            "supplied_ref_count": len(self.supplied_refs),
        }

    def prompt_rules_block(self) -> str:
        """Concise, unambiguous rules text fed to Pass 1 & Pass 2 LLMs."""
        lines = [
            f"- Frame: {self.frame} ({'vertical Shorts' if self.vertical else 'landscape'}). "
            f"Flow model: {self.flow_model}.",
            f"- Hold range: "
            + (f"{self.min_hold:g}s-{self.max_hold:g}s" if self.min_hold else f"up to {self.max_hold:g}s")
            + f" (measured from REAL SRT timestamps, never word counts).",
            f"- Allowed motion codes: {', '.join(self.allowed_motions)}. "
            "Balance ZI and ZO roughly evenly (never skew heavily to one zoom).",
            f"- Allowed shot types: {', '.join(self.allowed_types)}.",
            f"- Visual density: {self.visual_density} "
            f"(max {self.density_limits['max_chars']} foreground characters, "
            f"max {self.density_limits['max_props']} key props per frame).",
        ]
        if self.figure_mode == "transparent_overlay":
            lines.append(
                "- Figure mode (TRANSPARENT OVERLAY): put key spoken money/stat figures in "
                "`figure_overlay` (e.g. \"$18,700\"). The compiler renders each figure ONCE as large "
                "white numerals with a thin dark outline on a fully transparent background lower-center. "
                "All papers, envelopes, receipts, signs, and phone screens MUST stay completely blank."
            )
        elif self.figure_mode == "renderer_overlay":
            lines.append(
                "- Figure mode (RENDERER OVERLAYS): ZERO readable text or digits in images. "
                "Put non-numeric labels/titles in `overlays`; leave that frame position empty."
            )
        elif self.figure_mode == "device_overlay":
            lines.append(
                "- Figure mode (DEVICE OVERLAY): put key spoken money/stat figures in "
                "`figure_overlay` (e.g. \"$18,700\", \"$850\"). Show the exact figure ONLY on a "
                "visible phone/laptop screen or as a small clean overlay beside a turned-away screen. "
                "Papers, receipts, signs, and envelopes stay blank."
            )
        else:
            lines.append("- Figure mode (NONE): ZERO readable text, labels, or digits anywhere in images.")
        if self.presentation:
            lines.append(f"- Presentation (who is on screen & when): {self.presentation}")
        if self.reveal:
            lines.append(
                f"- Reveal shots: {'REQUIRED for 2-4 item lists' if self.reveal_strict else 'ALLOWED for 2-4 item lists'} "
                f"(motion ST, equal slices, single channel sfx: '{self.sfx or 'pop'}')."
            )
        elif self.sfx:
            lines.append(f"- Sound effect: '{self.sfx}' (sparingly, on emphasis shots only).")
        if self.animate_enabled:
            lines.append(
                f"- Animated opening: first {self.animate_seconds}s ({self.animate_model}) — "
                "ZI/ZO ONLY, holds <= 8.0s, 3-plane depth, zero text/figure overlays/charts, "
                "and include a 1-sentence `ai_motion` field."
            )
        if self.host_ref and self.host_rules:
            parts = [f"{k}: {v}%" for k, v in sorted(self.host_rules.items())]
            lines.append(f"- Host ref `{self.host_ref}` frame shares: {', '.join(parts)}.")
        return "\n".join(lines)


def from_eff(eff: dict, *, raw_style: str = "", density: str = "rich",
             supplied_refs: list[str] | None = None,
             ref_notes: dict | None = None,
             banana3: bool = False,
             flow_model: str = "Nano Banana 2.1",
             figure_mode_override: str = "",
             unlock_all_types: bool = False) -> ChannelPolicy:
    """Build a ``ChannelPolicy`` from WhisperRadar's resolved ``eff`` dict."""
    frame = str(eff.get("frame") or "16:9")
    vertical = frame == "9:16"
    max_hold_default = float(eff.get("shotlist_max_hold_seconds") or 12.0)

    # Resolve types: unlock all configured brief_types when requested, else respect eff
    raw_types = eff.get("brief_types") or {}
    if isinstance(raw_types, str):
        raw_types = briefs.normalize_types(raw_types) or {}
    if unlock_all_types and eff.get("own_channel") is not None:
        from .. import settings as _settings
        ch_raw = _settings.row_get(eff["own_channel"], "brief_types")
        if ch_raw:
            raw_types = briefs.normalize_types(ch_raw) or {}

    prof = briefs.resolve_profile(
        eff.get("brief_motion"),
        min_hold=eff.get("brief_min_hold"),
        max_hold=eff.get("brief_max_hold"),
        default_max=max_hold_default,
        custom=eff.get("brief_custom"),
        types=raw_types or None,
        reveal=eff.get("brief_reveal"),
        sfx=eff.get("brief_sfx"),
        text_overlays=eff.get("brief_text_overlays"),
        device_overlay=eff.get("brief_device_overlay"),
        vertical=vertical,
    )
    allowed_motions = tuple(prof.allowed or briefs.MOTION_CODES)
    max_hold = float(prof.max_hold or max_hold_default)
    min_hold = float(prof.min_hold) if prof.min_hold else None

    # Allowed shot type codes from profile.types
    norm_types = briefs.normalize_types(prof.types) or {}
    caps = norm_types.get("max") or {}
    gmax = norm_types.get("graphics_max")
    allowed_types = []
    for code in briefs.TYPE_CODES:
        if caps.get(code) == 0:
            continue
        if gmax == 0 and code in briefs.GRAPHIC_CODES:
            continue
        allowed_types.append(code)
    if not allowed_types:
        allowed_types = ["SCN", "CU"]

    # Style compression: guarantee >= MIN_PROMPT_ROOM for shot prompts
    master_style = compile_style_lock(raw_style, max_chars=STYLE_TARGET_MAX)
    prompt_budget = FLOW_MAX_CHARS - (len(master_style) + 1 if master_style else 0)

    gen_refs = bool(eff.get("generate_references", True))
    supplied = tuple(sorted(str(x) for x in (supplied_refs or []) if str(x).strip()))
    allow_refs = gen_refs or bool(supplied)

    d = str(density or "rich").strip().lower()
    if d not in DENSITY_CAPS:
        d = "rich"

    return ChannelPolicy(
        frame=frame,
        vertical=vertical,
        banana3=bool(banana3),
        flow_model=flow_model or "Nano Banana 2.1",
        raw_style=raw_style or "",
        master_style=master_style,
        prompt_budget=max(200, prompt_budget),
        visual_density=d,
        figure_mode=resolve_figure_mode(eff, override=figure_mode_override),
        presentation=str(eff.get("brief_presentation") or "").strip(),
        generate_references=gen_refs,
        allow_refs=allow_refs,
        profile=prof,
        allowed_motions=allowed_motions,
        min_hold=min_hold,
        max_hold=max_hold,
        max_hold_tol=float(getattr(prof, "max_hold_tol", briefs.MAX_HOLD_TOLERANCE)),
        max_hold_split_tol=float(briefs.split_hold_tol(prof)),
        st_max_share=prof.st_max_share,
        st_max_hold=prof.st_max_hold,
        code_max_share=prof.code_max_share,
        code_share_overrides=dict(prof.code_share_overrides or {}),
        group_caps=tuple(getattr(prof, "group_caps", ()) or ()),
        share_targets=tuple(getattr(prof, "share_targets", ()) or ()),
        share_tolerance=float(getattr(prof, "share_tolerance", briefs.SHARE_TOLERANCE)),
        allowed_types=tuple(allowed_types),
        types_spec=norm_types,
        host_ref=str(norm_types.get("host_ref") or "").strip(),
        host_rules=dict(norm_types.get("host") or {}),
        reveal=bool(prof.reveal),
        reveal_strict=bool(prof.reveal_strict),
        sfx=str(prof.sfx or "").strip(),
        animate_enabled=bool(eff.get("animate_enabled")),
        animate_seconds=int(eff.get("animate_seconds") or motion.DEFAULT_SECONDS),
        animate_model=str(eff.get("animate_model") or motion.DEFAULT_MODEL),
        supplied_refs=supplied,
        ref_notes=dict(ref_notes or {}),
    )


def from_production(cfg, conn, prod, pdir=None) -> ChannelPolicy:
    """Resolve ``ChannelPolicy`` directly from the database + production files."""
    from pathlib import Path
    from .. import autorun, flow_models, refcatalog, settings

    eff = settings.for_production(conn, prod)
    pid = int(prod["id"])
    pdir = Path(pdir) if pdir else studio.prod_dir(cfg, pid)
    style_guide, _s, _bible, _b = autorun.style_bible(cfg, conn, prod, pdir)
    density = studio.visual_density(conn=conn, pid=pid)
    own = eff.get("own_channel")
    use_v3 = flow_models.use_v3(prod=prod, channel=own)
    model_name = flow_models.image_model(cfg, use_newer=use_v3)
    supplied = studio.find_supplied_refs(pdir)
    ref_notes = refcatalog.descriptions(pdir) if refcatalog.has_catalog(pdir) else {}
    return from_eff(
        eff,
        raw_style=style_guide or "",
        density=density,
        supplied_refs=supplied,
        ref_notes=ref_notes,
        banana3=use_v3,
        flow_model=model_name,
        unlock_all_types=True,
    )
