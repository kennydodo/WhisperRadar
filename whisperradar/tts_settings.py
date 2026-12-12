"""Provider-specific TTS settings for OpenSpeaker (ai33.pro) voices.

Each voice_id carries a provider prefix (e.g. 'elevenlabs_xxx', 'minimax_xxx',
'clone_xxx', 'fishaudio_xxx', 'edge_xxx', 'kokoro_xxx', 'vbee_xxx').
Global settings and per-channel overrides store a JSON object keyed by
provider name::

    {"elevenlabs": {"model_id": "eleven_multilingual_v2", "stability": 0.5}}

An omitted or None value means "inherit global / use provider default".
"""
from __future__ import annotations

import json

# Field types:
#   choice: {"key", "label", "type": "choice", "choices": [(val, label), ...], "help"}
#   float:  {"key", "label", "type": "float", "min", "max", "step", "placeholder", "help"}
#   int:    {"key", "label", "type": "int", "min", "max", "step", "placeholder", "help"}
#   bool:   {"key", "label", "type": "bool", "help"}

_ELEVENLABS_MODELS = [
    ("eleven_multilingual_v2", "Eleven Multilingual v2"),
    ("eleven_v3", "Eleven v3"),
    ("eleven_v3_conversational", "Eleven v3 Conversational"),
    ("eleven_v4", "Eleven v4"),
    ("eleven_v4_turbo", "Eleven v4 Turbo"),
    ("eleven_flash_v2_5", "Eleven Flash v2.5"),
    ("eleven_turbo_v2_5", "Eleven Turbo v2.5"),
    ("eleven_turbo_v2", "Eleven Turbo v2"),
    ("eleven_flash_v2", "Eleven Flash v2"),
]

_MINIMAX_MODELS = [
    ("speech-02-hd", "speech-02-hd"),
    ("speech-02-turbo", "speech-02-turbo"),
    ("speech-2.5-hd-preview", "speech-2.5-hd-preview"),
    ("speech-2.5-turbo-preview", "speech-2.5-turbo-preview"),
    ("speech-2.6-hd", "speech-2.6-hd"),
    ("speech-2.6-turbo", "speech-2.6-turbo"),
    ("speech-01-hd", "speech-01-hd"),
    ("speech-01-turbo", "speech-01-turbo"),
]

_MINIMAX_EMOTIONS = [
    ("neutral", "neutral"),
    ("calm", "calm"),
    ("happy", "happy"),
    ("sad", "sad"),
    ("angry", "angry"),
    ("fearful", "fearful"),
    ("disgusted", "disgusted"),
    ("surprised", "surprised"),
]

_LOUDNORM_FIELD = {
    "key": "with_loudnorm",
    "label": "loudness norm",
    "type": "bool",
    "help": "Apply OpenSpeaker loudness normalization (with_loudnorm).",
}

_MINIMAX_FIELDS = [
    {
        "key": "model",
        "label": "model",
        "type": "choice",
        "choices": _MINIMAX_MODELS,
        "help": "MiniMax speech model (default: speech-02-hd).",
    },
    {
        "key": "speed",
        "label": "API speed (0.5-2)",
        "type": "float",
        "min": 0.5,
        "max": 2.0,
        "step": 0.05,
        "placeholder": "1.0",
        "help": "Native MiniMax speed (0.5-2.0).",
    },
    {
        "key": "vol",
        "label": "volume (0.1-10)",
        "type": "float",
        "min": 0.1,
        "max": 10.0,
        "step": 0.1,
        "placeholder": "1.0",
        "help": "Output volume multiplier (0.1-10.0).",
    },
    {
        "key": "pitch",
        "label": "pitch (-12 to 12)",
        "type": "int",
        "min": -12,
        "max": 12,
        "step": 1,
        "placeholder": "0",
        "help": "Pitch shift in semitones (-12 to +12).",
    },
    {
        "key": "emotion",
        "label": "emotion",
        "type": "choice",
        "choices": _MINIMAX_EMOTIONS,
        "help": "Optional MiniMax emotion preset.",
    },
    _LOUDNORM_FIELD,
]

PROVIDER_SPECS: dict[str, list[dict]] = {
    "elevenlabs": [
        {
            "key": "model_id",
            "label": "model",
            "type": "choice",
            "choices": _ELEVENLABS_MODELS,
            "help": "ElevenLabs model (v3 supports inline [calmly]/[pause] tags).",
        },
        {
            "key": "stability",
            "label": "stability (0-1)",
            "type": "float",
            "min": 0.0,
            "max": 1.0,
            "step": 0.05,
            "placeholder": "0.50",
            "help": "Lower = more expressive; higher = steadier. 0.45-0.58 for calm narration.",
        },
        {
            "key": "similarity_boost",
            "label": "similarity (0-1)",
            "type": "float",
            "min": 0.0,
            "max": 1.0,
            "step": 0.05,
            "placeholder": "0.75",
            "help": "How closely to match the voice profile (0.70-0.85 recommended).",
        },
        {
            "key": "style",
            "label": "style (0-1)",
            "type": "float",
            "min": 0.0,
            "max": 1.0,
            "step": 0.05,
            "placeholder": "0.00",
            "help": "Style exaggeration. Keep 0.0-0.15 for grounded storytelling.",
        },
        {
            "key": "speed",
            "label": "API speed (0.7-1.2)",
            "type": "float",
            "min": 0.7,
            "max": 1.2,
            "step": 0.01,
            "placeholder": "1.0",
            "help": "Native ElevenLabs speed (0.7-1.2), distinct from post-TTS ffmpeg speed.",
        },
        {
            "key": "use_speaker_boost",
            "label": "speaker boost",
            "type": "bool",
            "help": "Boost similarity to the original speaker.",
        },
        _LOUDNORM_FIELD,
    ],
    "minimax": _MINIMAX_FIELDS,
    "clone": _MINIMAX_FIELDS,
    "fishaudio": [
        {
            "key": "speed",
            "label": "API speed (0.5-2)",
            "type": "float",
            "min": 0.5,
            "max": 2.0,
            "step": 0.05,
            "placeholder": "1.0",
            "help": "Native Fish Audio speed (0.5-2.0).",
        },
        {
            "key": "volume",
            "label": "volume dB (-20 to 20)",
            "type": "float",
            "min": -20.0,
            "max": 20.0,
            "step": 1.0,
            "placeholder": "0",
            "help": "Output volume adjustment in dB (-20 to 20).",
        },
        {
            "key": "temperature",
            "label": "temperature (0-1)",
            "type": "float",
            "min": 0.0,
            "max": 1.0,
            "step": 0.05,
            "placeholder": "0.7",
            "help": "Sampling randomness (lower = more consistent).",
        },
        {
            "key": "top_p",
            "label": "top_p (0-1)",
            "type": "float",
            "min": 0.0,
            "max": 1.0,
            "step": 0.05,
            "placeholder": "0.7",
            "help": "Nucleus sampling threshold (0.0-1.0).",
        },
        _LOUDNORM_FIELD,
    ],
    "edge": [
        {
            "key": "speed",
            "label": "API speed (0.5-2)",
            "type": "float",
            "min": 0.5,
            "max": 2.0,
            "step": 0.05,
            "placeholder": "1.0",
            "help": "Native Edge TTS speed (0.5-2.0).",
        },
        _LOUDNORM_FIELD,
    ],
    "kokoro": [
        {
            "key": "speed",
            "label": "API speed (0.5-2)",
            "type": "float",
            "min": 0.5,
            "max": 2.0,
            "step": 0.05,
            "placeholder": "1.0",
            "help": "Native Kokoro speed (0.5-2.0).",
        },
        _LOUDNORM_FIELD,
    ],
    "vbee": [
        {
            "key": "speed",
            "label": "API speed (0.5-2)",
            "type": "float",
            "min": 0.5,
            "max": 2.0,
            "step": 0.05,
            "placeholder": "1.0",
            "help": "Native Vbee speed (0.5-2.0).",
        },
        _LOUDNORM_FIELD,
    ],
}

PROVIDER_LABELS: dict[str, str] = {
    "elevenlabs": "ElevenLabs",
    "minimax": "MiniMax",
    "clone": "Cloned voice (MiniMax)",
    "fishaudio": "Fish Audio",
    "edge": "Edge TTS",
    "kokoro": "Kokoro",
    "vbee": "Vbee",
}


def provider_for_voice(voice_id: str | None) -> str:
    """Extract the OpenSpeaker provider name from a prefixed voice_id."""
    if not voice_id:
        return ""
    provider, _, bare = str(voice_id).strip().partition("_")
    provider = provider.lower()
    return provider if bare and provider in PROVIDER_SPECS else ""


def _coerce_field(spec: dict, raw):
    """Validate and coerce one provider setting value; returns None if unset/invalid."""
    if raw is None or raw == "":
        return None
    kind = spec["type"]
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in ("1", "true", "on", "yes"):
            return True
        if text in ("0", "false", "off", "no"):
            return False
        return None
    if kind == "int":
        try:
            val = int(float(str(raw).strip()))
        except (TypeError, ValueError):
            return None
        return max(spec["min"], min(spec["max"], val))
    if kind == "float":
        try:
            val = float(str(raw).strip())
        except (TypeError, ValueError):
            return None
        return round(max(spec["min"], min(spec["max"], val)), 3)
    if kind == "choice":
        text = str(raw).strip()
        allowed = {c[0] for c in spec["choices"]}
        return text if text in allowed else None
    return None


def parse_json(raw) -> dict[str, dict]:
    """Parse a raw JSON string or dict into a cleaned {provider: {k: v}} map."""
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
    elif isinstance(raw, dict):
        data = raw
    else:
        return {}
    if not isinstance(data, dict):
        return {}
    return clean_provider_map(data)


def clean_provider_map(data: dict) -> dict[str, dict]:
    """Validate and normalize a {provider: {setting: value}} dictionary."""
    out: dict[str, dict] = {}
    for prov, fields in data.items():
        prov_key = str(prov).strip().lower()
        specs = PROVIDER_SPECS.get(prov_key)
        if not specs or not isinstance(fields, dict):
            continue
        spec_by_key = {s["key"]: s for s in specs}
        cleaned: dict = {}
        for k, v in fields.items():
            spec = spec_by_key.get(k)
            if not spec:
                continue
            coerced = _coerce_field(spec, v)
            if coerced is not None:
                cleaned[k] = coerced
        if cleaned:
            out[prov_key] = cleaned
    return out


def dumps(data: dict) -> str:
    """Serialize cleaned provider map to compact JSON, or '' when empty."""
    cleaned = clean_provider_map(data) if isinstance(data, dict) else {}
    return json.dumps(cleaned, separators=(",", ":")) if cleaned else ""


def merge(global_raw, channel_raw) -> dict[str, dict]:
    """Merge global and channel-level provider settings (channel wins per field)."""
    glob = parse_json(global_raw)
    chan = parse_json(channel_raw)
    merged: dict[str, dict] = {}
    for prov in set(glob) | set(chan):
        combined = {**glob.get(prov, {}), **chan.get(prov, {})}
        if combined:
            merged[prov] = combined
    return merged


def for_voice(settings_map, voice_id: str | None) -> dict:
    """Return the flat provider settings dict applicable to `voice_id`."""
    prov = provider_for_voice(voice_id)
    if not prov:
        return {}
    parsed = parse_json(settings_map) if not isinstance(settings_map, dict) else clean_provider_map(settings_map)
    return dict(parsed.get(prov) or {})


def build_ai33_fields(voice_id: str | None, opts: dict | None) -> dict:
    """Translate flat provider settings into POST /v3/text-to-speech form fields."""
    if not opts or not isinstance(opts, dict):
        return {}
    prov = provider_for_voice(voice_id)
    if not prov:
        return {}
    specs = {s["key"]: s for s in PROVIDER_SPECS[prov]}
    cleaned = {}
    for k, v in opts.items():
        if k in specs:
            c = _coerce_field(specs[k], v)
            if c is not None:
                cleaned[k] = c
    if not cleaned:
        return {}

    fields: dict = {}
    if "with_loudnorm" in cleaned:
        fields["with_loudnorm"] = "true" if cleaned["with_loudnorm"] else "false"

    if prov == "elevenlabs":
        if "model_id" in cleaned:
            fields["model_id"] = cleaned["model_id"]
        vs = {}
        for k in ("stability", "similarity_boost", "style", "use_speaker_boost", "speed"):
            if k in cleaned:
                vs[k] = cleaned[k]
                fields[k] = ("true" if cleaned[k] else "false") if isinstance(cleaned[k], bool) else cleaned[k]
        if vs:
            fields["voice_settings"] = json.dumps(vs)
    elif prov in ("minimax", "clone"):
        if "model" in cleaned:
            fields["model"] = cleaned["model"]
        vs = {}
        for k in ("speed", "vol", "pitch", "emotion"):
            if k in cleaned:
                vs[k] = cleaned[k]
                fields[k] = cleaned[k]
        if vs:
            fields["voice_setting"] = json.dumps(vs)
    else:
        for k, v in cleaned.items():
            if k == "with_loudnorm":
                continue
            fields[k] = ("true" if v else "false") if isinstance(v, bool) else v

    return fields
