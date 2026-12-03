"""Free local text-to-speech preview (Piper).

Lets you LISTEN to a production's script on this computer before the audio
step is paid for or run. Nothing here touches the production's audio: the
preview is written to <production>/local_tts/preview.wav, which find_audio()
never looks at, and it does not use the studio job slot, so it can run while
a render or another stage is going.

Install (once, in the repo venv):
    .venv\\Scripts\\python.exe -m pip install piper-tts
    .venv\\Scripts\\python.exe -m piper.download_voices en_US-lessac-medium --download-dir data\\piper_voices
Every *.onnx voice (with its .onnx.json) in that folder shows up in the picker.
"""
from __future__ import annotations

import re
import threading
import time
import wave
from pathlib import Path

from . import textfiles

SPEED_MIN, SPEED_MAX = 0.5, 2.0
PAUSE_SECONDS = 0.45           # silence between paragraphs

_lock = threading.Lock()
_status: dict[int, dict] = {}
_loaded: dict = {"path": None, "voice": None}


def voices_dir(cfg) -> Path:
    return Path(getattr(cfg, "studio_local_tts_dir", None)
                or Path(cfg.base_dir) / "data" / "piper_voices")


def piper_installed() -> bool:
    try:
        import piper  # noqa: F401
        return True
    except Exception:
        return False


def list_voices(cfg) -> list[str]:
    """Voice names (file stems) that have both the model and its json."""
    d = voices_dir(cfg)
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.onnx")
                  if (p.parent / (p.name + ".json")).is_file())


def setup_hint(cfg) -> str:
    if not piper_installed():
        return ("Piper is not installed. In the repo folder run: "
                ".venv\\Scripts\\python.exe -m pip install piper-tts")
    if not list_voices(cfg):
        return ("No Piper voice found. Run: .venv\\Scripts\\python.exe -m "
                "piper.download_voices en_US-lessac-medium --download-dir "
                f"{voices_dir(cfg)}")
    return ""


def clean_text(raw: str) -> str:
    """The script as it is spoken: markdown markers dropped, nothing else
    changed (the audio step reads script.md the same way)."""
    out = []
    for line in textfiles.normalize_newlines(raw).split("\n"):
        line = re.sub(r"^\s*#{1,6}\s*", "", line)
        line = re.sub(r"^\s*[-*]\s+", "", line)
        line = line.replace("**", "").replace("__", "").replace("*", "")
        out.append(line.strip())
    return "\n".join(out)


def paragraphs(text: str) -> list[str]:
    parts = re.split(r"\n\s*\n", text)
    paras = [re.sub(r"\s+", " ", p).strip() for p in parts]
    return [p for p in paras if re.search(r"\w", p)]


def clamp_speed(speed) -> float:
    try:
        s = float(speed)
    except (TypeError, ValueError):
        s = 1.0
    return max(SPEED_MIN, min(SPEED_MAX, s))


def preview_path(pdir: Path) -> Path:
    return Path(pdir) / "local_tts" / "preview.wav"


def get_status(pid: int) -> dict:
    with _lock:
        return dict(_status.get(pid) or {"state": "idle"})


def _set(pid: int, **kw) -> None:
    with _lock:
        cur = _status.setdefault(pid, {"state": "idle"})
        cur.update(kw)


def _load_voice(cfg, name: str):
    from piper import PiperVoice
    model = voices_dir(cfg) / f"{name}.onnx"
    if _loaded["path"] != str(model):
        _loaded["voice"] = PiperVoice.load(model, model.with_name(model.name + ".json"))
        _loaded["path"] = str(model)
    return _loaded["voice"]


def synthesize(voice, paras: list[str], out: Path, speed: float,
               progress=None, cancelled=None) -> float:
    """Write the paragraphs to one wav; returns seconds of audio."""
    from piper import SynthesisConfig
    conf = SynthesisConfig(length_scale=1.0 / clamp_speed(speed))
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part")
    seconds = 0.0
    with wave.open(str(tmp), "wb") as wf:
        for n, para in enumerate(paras, 1):
            if cancelled and cancelled():
                raise RuntimeError("cancelled")
            for chunk in voice.synthesize(para, syn_config=conf):
                if n == 1 and not wf.getnframes():
                    wf.setframerate(chunk.sample_rate)
                    wf.setsampwidth(chunk.sample_width)
                    wf.setnchannels(chunk.sample_channels)
                wf.writeframes(chunk.audio_int16_bytes)
                seconds += (len(chunk.audio_int16_bytes)
                            / (chunk.sample_width * chunk.sample_channels
                               * chunk.sample_rate))
            if n < len(paras) and wf.getframerate():
                gap = int(wf.getframerate() * PAUSE_SECONDS)
                wf.writeframes(b"\x00\x00" * gap * wf.getnchannels())
                seconds += PAUSE_SECONDS
            if progress:
                progress(n, len(paras))
    tmp.replace(out)
    return seconds


def start(cfg, pid: int, pdir: Path, script: Path, voice_name: str,
          speed) -> str | None:
    """Begin a preview in a background thread. Returns an error string, or
    None when started."""
    hint = setup_hint(cfg)
    if hint:
        return hint
    names = list_voices(cfg)
    voice_name = voice_name if voice_name in names else names[0]
    with _lock:
        if (_status.get(pid) or {}).get("state") == "running":
            return "A local preview is already running for this production"
    speed = clamp_speed(speed)
    paras = paragraphs(clean_text(textfiles.read_text(script)))
    if not paras:
        return "The script is empty"
    words = sum(len(p.split()) for p in paras)
    _set(pid, state="running", done=0, total=len(paras), voice=voice_name,
         speed=speed, words=words, started=time.time(), error="", seconds=0)

    def worker():
        try:
            voice = _load_voice(cfg, voice_name)
            secs = synthesize(
                voice, paras, preview_path(pdir), speed,
                progress=lambda n, t: _set(pid, done=n, total=t))
            _set(pid, state="done", seconds=round(secs, 1),
                 finished=time.time(), stamp=int(time.time()))
        except Exception as e:  # shown in the page, never raised into the app
            _set(pid, state="error", error=str(e)[:300])

    threading.Thread(target=worker, daemon=True, name=f"local-tts-{pid}").start()
    return None
