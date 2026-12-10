"""Configuration loading. Paths in config.yaml are relative to its directory."""

import re  # noqa: F401  (kept for callers that import it from this module)
from pathlib import Path

import yaml

DEFAULT_CONFIG_NAME = "config.yaml"


class Config:
    def __init__(self, base_dir: Path, raw: dict):
        self.base_dir = base_dir
        self.db_path = base_dir / raw.get("db_path", "data/whisperradar.db")
        self.audio_dir = base_dir / raw.get("audio_dir", "data/audio")
        self.transcripts_dir = base_dir / raw.get("transcripts_dir", "data/transcripts")
        self.exports_dir = base_dir / "exports"
        self.cookies_from_browser = raw.get("cookies_from_browser") or None
        self.max_video_seconds = raw.get("max_video_seconds") or None
        # On a channel's first sync, import its full uploads history (the RSS
        # feed only lists the latest 15). New rows land in the backlog.
        self.history_backfill = bool(raw.get("history_backfill", True))
        _backfill_limit = raw.get("history_backfill_limit")
        self.history_backfill_limit = int(_backfill_limit) if _backfill_limit else None

        whisper = raw.get("whisper") or {}
        self.whisper_model = whisper.get("model", "small")
        self.whisper_language = whisper.get("language") or None

        channels = []
        for ch in raw.get("channels") or []:
            channels.append(
                {
                    "name": ch.get("name") or f"channel-{str(ch.get('id'))[:8]}",
                    "id": str(ch.get("id") or "").strip(),
                    "kind": ch.get("kind") or "primary",
                    "genre": ch.get("genre") or "general",
                    "active": bool(ch.get("active", True)),
                }
            )
        self.channels = channels

        studio = raw.get("studio") or {}
        # LLM providers and the default LLM live in the database (Settings >
        # LLM); the settings table is the single source of truth. The legacy
        # single-LLM keys are kept as empty attributes for compatibility and
        # are never read for LLM selection.
        self.studio_llm = "openai"
        self.studio_llm_base_url = None
        self.studio_llm_api_key = None
        self.studio_llm_model = None
        self.studio_llm_providers = []
        self.studio_llm_default = None

        self.studio_tts_command = studio.get("tts_command") or None
        if self.studio_tts_command is None:
            # default to the TTS script bundled in THIS checkout, resolved
            # relative to config.yaml - never a machine-specific absolute
            # path, so a clone on any drive just works
            bundled = base_dir / "scripts" / "ai33_tts.py"
            if bundled.is_file():
                self.studio_tts_command = (
                    f'python "{bundled}" {{script}} {{out}} --voice {{voice}}')
        # OpenSpeaker (ai33.pro) narration: optional config key/voice; the
        # key can also come from the WR_AI33_API_KEY env variable.
        self.studio_ai33_api_key = studio.get("ai33_api_key") or None
        self.studio_ai33_voice = studio.get("ai33_voice") or None
        self.studio_ai33_base_url = studio.get("ai33_base_url") or None
        # Shortlist shown in the audio-stage dropdown; empty = full catalog
        self.studio_ai33_voices = [str(v).strip()
                                   for v in (studio.get("ai33_voices") or [])
                                   if str(v).strip()]
        # Voice picker source: "favorites" lists the voices starred in the
        # OpenSpeaker app plus the account's cloned voices; anything
        # else/absent uses the shortlist above (or the full catalog when
        # the shortlist is empty).
        self.studio_ai33_voice_source = (
            (studio.get("ai33_voice_source") or "").strip().lower() or None)
        self.studio_imagegen_command = studio.get("imagegen_command") or None
        self.studio_merge_command = studio.get("merge_command") or None
        # Which implementation builds the merge preview / export-batch:
        # "csharp" (ImgToVideo.Cli, the reference) or "python" (whisperradar.video,
        # the in-repo port). The NLE exports (Premiere/CapCut) always use the C# CLI.
        self.studio_video_engine = (
            (studio.get("video_engine") or "csharp").strip().lower())
        self.studio_script_words = studio.get("script_words") or None
        # Short proposals after the subtitles (nothing is created by itself).
        # studio.shorts_plan: false switches the proposals off;
        # shorts_minutes_per: about one Short per this many minutes of narration;
        # shorts_max: never propose more than this many per video.
        self.studio_shorts_plan = studio.get("shorts_plan") is not False
        self.studio_shorts_minutes_per = float(studio.get("shorts_minutes_per") or 3.0)
        self.studio_shorts_max = int(studio.get("shorts_max") or 6)
        self.renderly_url = (studio.get("renderly_url") or
                             "http://127.0.0.1:8022").rstrip("/")
        self.renderly_channel = studio.get("renderly_channel") or None
        # 2 = the 2K preset (2560x1440), the smallest tier that meets
        # ImgToVideo's 2304x1296 canvas spec. A configured 0 (off) must
        # survive the lookup, so no truthiness shortcut here.
        self.renderly_upscale = 2 if studio.get("renderly_upscale") is None \
            else studio.get("renderly_upscale")
        # External tool checkouts, consumed in place. An explicit path in
        # this file always wins; otherwise fall back to a SIBLING checkout
        # of this repo (...\Repos\WhisperRadar -> ...\Repos\ImgToVideo), so
        # a standard clone layout works with no machine-specific paths here.
        def _sibling(*parts: str) -> str | None:
            cand = base_dir.parent.joinpath(*parts)
            return str(cand) if cand.is_dir() else None

        self.imgtovideo_repo = studio.get("imgtovideo_repo") \
            or _sibling("ImgToVideo")
        # FlowBatch (the Playwright Flow CLI) and Renderly's web API live
        # INSIDE this repo (engines\flowbatch, engines\renderly-api). An
        # explicit path in config.yaml still wins.
        self.flowbatch_repo = studio.get("flowbatch_repo") \
            or str(base_dir / "engines" / "flowbatch")
        self.renderly_api_dir = studio.get("renderly_api_dir") \
            or str(base_dir / "engines" / "renderly-api")
        # Flow's model menu names: both refs and production images default to Nano Banana 3
        # (flow_models.py); config overrides are optional.
        self.flow_ref_model = (studio.get("flow_ref_model") or "").strip() or None
        self.flow_image_model = (studio.get("flow_image_model") or "").strip() or None
        self.flow_image_model_v3 = (studio.get("flow_image_model_v3") or "").strip() or None
        # images stage: a shot whose reference has no picture waits (an error naming it) instead of
        # rendering without it; studio.hold_missing_refs: false restores the old behaviour
        self.hold_missing_refs = bool(studio.get("hold_missing_refs", True))
        # plan v2: later shots of a scene continue an approved master image of that scene
        self.plan2_branch = bool(studio.get("plan2_branch", True))
        # plan v2: share of wide shots above which a plan gets a warning (a channel profile can set its own)
        try:
            self.plan2_max_wide_share = float(studio["plan2_max_wide_share"]) if studio.get("plan2_max_wide_share") else None
        except (TypeError, ValueError):
            self.plan2_max_wide_share = None
        self.flowbatch_project_url = \
            (studio.get("flowbatch_project_url") or "").strip() or None
        self.studio_manifest_brief = studio.get("manifest_brief") or None
        # shotlist planning: every image lists what its cues show, and the app
        # checks the prompt against it (fidelity.py). Off unless set.
        self.studio_prompt_fidelity = bool(studio.get("prompt_fidelity", False))
        self.studio_dir = base_dir / "data" / "studio"


def load_config(config_path: str | None = None) -> Config:
    path = (
        Path(config_path)
        if config_path
        else Path(__file__).resolve().parent.parent / DEFAULT_CONFIG_NAME
    )
    if not path.exists():
        raise SystemExit(f"Config not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return Config(path.parent.resolve(), raw)
