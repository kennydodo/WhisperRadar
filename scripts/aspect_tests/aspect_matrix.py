"""Single source of truth for the aspect-ratio tests.

The 2026-09 aspect work has the same motion-code -> ratio decision in two
places; this module restates them so the seed/verify scripts and the direct
Renderly test all assert against one table:

  motion code   the last "_" token of "<name>_<MOTION>.png"

  Renderly API  ImgToVideo.Cli export-batch writes out\\image-batch.json with
                an "aspect" per file. Every motion is now rendered on Flow
                (Flow offers 21:9), so the paid API is only a fallback; when
                it is used it still honours the same per-motion aspect table.
  engine split  the renderly engine runs the whole shotlist through FlowBatch
                first (21:9 for PL/PR/PV, 1:1 for PU/PD, 16:9 otherwise); the
                paid API only picks up whatever FlowBatch could not produce.
  FlowBatch     whisperradar/studio.py FLOWBATCH_ASPECT_BY_MOTION: PL/PR/PV =
                21:9, PU/PD = 1:1, every other motion the job default 16:9.

Import this from anything under scripts\\aspect_tests. No dependencies.
"""

MOTIONS = ["ST", "ZI", "ZO", "PL", "PR", "PU", "PD", "PV"]

# --- the tables -------------------------------------------------------
# Flow renders every motion now (21:9 for the wide pans). The paid API is only
# a fallback and is never systematically asked for the wide shots any more.
RENDERLY_API_MOTIONS = ()

RENDERLY_API_ASPECT = {
    "ST": "16:9", "ZI": "16:9", "ZO": "16:9",
    "PL": "21:9", "PR": "21:9",
    "PU": "16:9", "PD": "16:9",
    "PV": "21:9",
}

FLOWBATCH_ASPECT_BY_MOTION = {"PL": "21:9", "PR": "21:9", "PV": "21:9",
                              "PU": "1:1", "PD": "1:1"}

DEFAULT_ASPECT = "16:9"

# What Renderly's backend can be asked for directly (backend/config.py).
ALL_RENDERLY_ASPECTS = ("1:1", "16:9", "9:16", "4:3", "3:4", "21:9")

# Ratio pairs are only trustworthy to a couple of percent: providers round
# canvas sizes, and 21:9 vs 2.96:1 differ by ~2% by design.
RATIO_TOLERANCE = 0.04


def motion_of(file_name: str) -> str:
    """The motion code of a shotlist image name: last '_' token, no extension."""
    stem = str(file_name)
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        if stem.lower().endswith(ext):
            stem = stem[: -len(ext)]
            break
    return stem.rsplit("_", 1)[-1]


def renderly_api_aspect(motion: str) -> str:
    return RENDERLY_API_ASPECT.get(motion, DEFAULT_ASPECT)


def flowbatch_aspect(motion: str) -> str:
    return FLOWBATCH_ASPECT_BY_MOTION.get(motion, DEFAULT_ASPECT)


def renderly_engine_aspect(motion: str) -> str:
    """Expected shape for a shot on engine=renderly/mode=api, where one batch is
    split across the engine's two halves: PL/PR via the paid API, the rest via
    FlowBatch."""
    if motion in RENDERLY_API_MOTIONS:
        return renderly_api_aspect(motion)
    return flowbatch_aspect(motion)


def ratio_value(aspect: str) -> float:
    width, height = aspect.split(":")
    return int(width) / int(height)


def nearest_aspect(width: int, height: int) -> tuple[str, float]:
    """The supported ratio closest to the actual pixel shape, and its error."""
    actual = width / height
    best = min(ALL_RENDERLY_ASPECTS,
               key=lambda a: abs(ratio_value(a) - actual))
    return best, abs(ratio_value(best) - actual)


def ratios_match(aspect: str, width: int, height: int,
                 tolerance: float = RATIO_TOLERANCE) -> bool:
    """Relative, not absolute: a flat 0.04 slack is ~1.7% of 16:9 but only
    ~1.7% of 21:9, and providers round the long side (21:9 came back as
    3291x1440)."""
    target = ratio_value(aspect)
    return abs(target - (width / height)) / target <= tolerance
