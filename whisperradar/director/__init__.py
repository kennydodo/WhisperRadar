"""Unified Stage 5 Flow Director engine.

Replaces the fragmented Stage 5 planners with one deterministic pre-production
and prompt-compilation pipeline built specifically for Google Flow:

  Pass 0  policy.py        ChannelPolicy + lean Master Style lock (<=1,150 chars)
  Pass 1  bible_pass.py    Production bible: distinct CH_ silhouettes, era splits,
                           wardrobe-vs-script lock, 180-deg BG_ set geography
  Pass 2  breakdown.py     Chunked, real-SRT-timestamped directing breakdown
                           with channel-adaptive camera setups & shot types
  Pass 3  compiler.py      Deterministic ZI/ZO motion balancer, BG_*_CU/_MED
                           ref router, and 2,420-char-guaranteed prompt compiler
  Pass 4  gates.py         18 pre-flight quality gates + targeted micro-repair
  Stage 5.5 refs_pipeline  Kind-specific ref prompts, derived-set edit anchors,
                           local ffmpeg BG_*_CU/_MED crops, SHA-256/dHash dedup
  Stage 6  visual_audit    Post-generation visual audit checklist & re-queue
  Runner   runner.py       Transport-agnostic runner (webchat / API / copy-paste)
"""
from .policy import (
    FLOW_MAX_CHARS,
    STYLE_TARGET_MAX,
    STYLE_HARD_MAX,
    FIGURE_MODES,
    ChannelPolicy,
    compile_style_lock,
)
from .bible_pass import (
    BIBLE_FILE,
    load_bible,
    save_bible,
    bible_prompt,
    parse_bible,
    validate_bible,
)
from .breakdown import (
    BREAKDOWN_FILE,
    CAMERA_SETUPS,
    chunk_cues,
    breakdown_prompt,
    parse_breakdown,
    merge_chunks,
)
from .compiler import (
    balance_motions,
    compile_shotlist,
    compile_prompt,
)
from .gates import (
    check_shotlist,
    scorecard,
    repair_prompt,
)
from .refs_pipeline import (
    kind_ref_prompt,
    find_duplicate_refs,
    generate_location_crops,
    dhash_file,
    hamming_distance,
)
from .runner import (
    DirectorResult,
    run_director,
)

__all__ = [
    "FLOW_MAX_CHARS",
    "STYLE_TARGET_MAX",
    "STYLE_HARD_MAX",
    "FIGURE_MODES",
    "ChannelPolicy",
    "compile_style_lock",
    "BIBLE_FILE",
    "load_bible",
    "save_bible",
    "bible_prompt",
    "parse_bible",
    "validate_bible",
    "BREAKDOWN_FILE",
    "CAMERA_SETUPS",
    "chunk_cues",
    "breakdown_prompt",
    "parse_breakdown",
    "merge_chunks",
    "balance_motions",
    "compile_shotlist",
    "compile_prompt",
    "check_shotlist",
    "scorecard",
    "repair_prompt",
    "kind_ref_prompt",
    "find_duplicate_refs",
    "generate_location_crops",
    "dhash_file",
    "hamming_distance",
    "DirectorResult",
    "run_director",
]
