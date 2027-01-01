"""Bring a finished CueFrame video into the catalogue.

CueFrame makes videos; WhisperRadar keeps track of them. This reads a CueFrame
project folder (never writes to it) and copies four files into a new
production: final.mp4, script.md, subtitles.srt and audio.mp3 (the voice only,
no music). The production is filed as ready to publish, or already published.

The subtitle rules mirror CueFrame's src/lib/export/subtitles.ts, and the
intro/narration placement mirrors its src/remotion/VideoComposition.tsx.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import db, studio

SETTING = "cueframe_projects_dir"
RATE = 44100            # narration: 16-bit mono PCM before the mp3 encode
PAUSE_TAG = re.compile(r"<#\d+(?:\.\d+)?#>")
FILES = ("final.mp4", "script.md", "subtitles.srt", "audio.mp3")
_LOCK = threading.Lock()      # a double click must not import twice


class ImportProblem(Exception):
    pass


@dataclass
class Export:
    path: Path
    made_at: float
    seconds: float


@dataclass
class Project:
    id: str
    folder: Path
    data: dict
    title: str
    exports: list[Export] = field(default_factory=list)   # newest first
    unreadable: list[str] = field(default_factory=list)


# ---- reading CueFrame -------------------------------------------------------

def projects_dir(conn) -> str:
    """Only what was saved on the import screen: no folder is assumed."""
    return db.get_setting(conn, SETTING) or ""


def probe_seconds(path: Path) -> float | None:
    """The video's length, or None when it cannot be read (an export that is
    still rendering has no index yet)."""
    try:
        run = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=60)
        seconds = float(run.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return seconds if run.returncode == 0 and seconds > 0 else None


def export_time(path: Path) -> float:
    """When the export started: CueFrame ends the file name with the time in
    base 36 milliseconds. The file time stands in for any other name."""
    tail = path.stem.rsplit("_", 1)[-1]
    try:
        stamp = int(tail, 36) / 1000
    except ValueError:
        stamp = 0
    if 1_600_000_000 < stamp < time.time() + 86400:
        return stamp
    return path.stat().st_mtime


def load_project(folder: Path) -> Project | None:
    try:
        data = json.loads((folder / "project.json").read_text(encoding="utf-8"))
        project = Project(str(data["id"]), folder, data,
                          str(data.get("title") or folder.name).strip())
    except (OSError, ValueError, KeyError, TypeError):
        return None
    exports = folder / "exports"
    if exports.is_dir():
        for mp4 in exports.glob("*.mp4"):
            seconds = probe_seconds(mp4)
            if seconds is None:
                project.unreadable.append(mp4.name)
            else:
                project.exports.append(Export(mp4, export_time(mp4), seconds))
    project.exports.sort(key=lambda e: e.made_at, reverse=True)
    return project


def scan(root: str) -> list[Project]:
    base = Path(root)
    if not root or not base.is_dir():
        return []
    found = [load_project(d) for d in base.iterdir()
             if d.is_dir() and (d / "project.json").is_file()]
    return sorted((p for p in found if p),
                  key=lambda p: p.exports[0].made_at if p.exports else 0,
                  reverse=True)


def find_project(root: str, project_id: str) -> Project:
    for project in scan(root):
        if project.id == project_id:
            return project
    raise ImportProblem("That CueFrame project is not in the folder any more")


def edited_since(project: Project, export: Export) -> bool:
    try:
        stamp = datetime.fromisoformat(
            str(project.data.get("updatedAt")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return stamp > export.made_at + 60


# ---- script, subtitles, narration -------------------------------------------

def script_text(data: dict) -> str:
    text = str(data.get("sourceScript") or "").strip()
    if not text:
        text = "\n\n".join(str(s.get("text") or "").strip()
                           for s in data.get("narrationSegments") or [])
    text = PAUSE_TAG.sub(" ", text)
    text = re.sub(r"[^\S\r\n]+", " ", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def intro_seconds(data: dict) -> float:
    slot = (data.get("style") or {}).get("intro")
    if not slot:
        return 0.0
    fps = data.get("fps") or 30
    try:
        seconds = float(slot.get("durationSec"))
    except (TypeError, ValueError):
        seconds = 3.0
    if not math.isfinite(seconds):
        seconds = 3.0
    seconds = min(15.0, max(0.5, math.floor(seconds * 10 + 0.5) / 10))
    return max(1, math.floor(seconds * fps + 0.5)) / fps


def _caption_words(data: dict) -> list[tuple[str, float, float]]:
    master = data.get("masterAudio") or {}
    if data.get("audioMode") == "master_track" and master.get("words"):
        raw = master["words"]
    else:
        raw = [w for s in data.get("narrationSegments") or []
               for w in s.get("words") or []]
    words = []
    for entry in raw:
        try:
            text = " ".join(PAUSE_TAG.sub(" ", entry["word"]).split())
            start, end = float(entry["startSec"]), float(entry["endSec"])
        except (KeyError, TypeError, ValueError):
            continue
        if text and math.isfinite(start) and math.isfinite(end):
            words.append((text, max(0.0, start), max(0.0, end, start)))
    return sorted(words, key=lambda w: w[1])


def _wrap(text: str) -> str:
    if len(text) <= 42:
        return text
    spaces = [i for i, c in enumerate(text) if c == " "]
    if not spaces:
        return text
    at = min(spaces, key=lambda i: abs(i - len(text) / 2))
    return f"{text[:at]}\n{text[at + 1:]}"


def _stamp(seconds: float) -> str:
    ms = max(0, math.floor(seconds * 1000 + 0.5))
    total, ms = divmod(ms, 1000)
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def subtitles(data: dict) -> str:
    """The SRT CueFrame would download, moved past the intro. "" without words."""
    size = 4 if data.get("activeFormat") == "9:16" else 7
    groups: list[list] = []
    current: list = []
    for word in _caption_words(data):
        if current and (len(current) >= size or word[1] - current[-1][2] > 1
                        or word[2] - current[0][1] > 7):
            groups.append(current)
            current = []
        current.append(word)
    if current:
        groups.append(current)
    offset = intro_seconds(data)
    cues = []
    for i, group in enumerate(groups):
        start = group[0][1]
        following = groups[i + 1][0][1] if i + 1 < len(groups) else math.inf
        end = min(group[-1][2] + 0.15, following)
        if end - start < 0.5:
            end = min(start + 0.5, following)
        if end <= start:
            end = start + 0.04
        cues.append(f"{i + 1}\n{_stamp(start + offset)} --> {_stamp(end + offset)}\n"
                    f"{_wrap(' '.join(w[0] for w in group))}\n")
    return "\n".join(cues)


def _asset(project: Project, url) -> Path | None:
    """The file behind a CueFrame asset address, only inside the project."""
    prefix = f"/api/projects/{project.id}/assets/"
    if not isinstance(url, str) or not url.startswith(prefix):
        return None
    base = (project.folder / "assets").resolve()
    path = (base / url[len(prefix):].split("?")[0]).resolve()
    return path if base in path.parents and path.is_file() else None


def narration_parts(project: Project) -> tuple[list[tuple], str]:
    """([(file, start, length or None)], "") or ([], why there is no file)."""
    data = project.data
    if data.get("audioMode") == "master_track":
        path = _asset(project, (data.get("masterAudio") or {}).get("assetPath"))
        return ([(path, 0.0, None)], "") if path else (
            [], "the full voice recording is missing")
    parts, missing = [], []
    for i, seg in enumerate(data.get("narrationSegments") or [], 1):
        path = _asset(project, seg.get("audioAssetPath"))
        if path:
            start = float(seg.get("startSec") or 0)
            parts.append((path, start, max(0.0, float(seg.get("endSec") or 0) - start)))
        elif PAUSE_TAG.sub("", str(seg.get("text") or "")).strip():
            missing.append(str(seg.get("label") or f"section {i}"))
    if missing:
        shown = ", ".join(missing[:5]) + (" and more" if len(missing) > 5 else "")
        return [], f"there is no voice recording for {shown}"
    return (parts, "") if parts else ([], "the project has no voice recording")


def build_narration(parts: list[tuple], offset: float, total: float, dst: Path) -> None:
    """One mp3 as long as the video, each recording where the video plays it."""
    track = bytearray(int(round(total * RATE)) * 2)
    for path, start, length in parts:
        cmd = ["ffmpeg", "-v", "error", "-i", str(path)]
        if length is not None:
            cmd += ["-t", f"{length:.3f}"]
        cmd += ["-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"]
        run = subprocess.run(cmd, capture_output=True, timeout=600)
        if run.returncode:
            raise ImportProblem(f"the recording {path.name} cannot be read")
        at = int(round((offset + start) * RATE)) * 2
        if at < len(track):
            chunk = run.stdout[:len(track) - at]
            track[at:at + len(chunk)] = chunk
    run = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ac", "1", "-ar", str(RATE),
         "-i", "-", "-b:a", "192k", str(dst)],
        input=bytes(track), capture_output=True, timeout=600)
    if run.returncode:
        raise ImportProblem("the narration file could not be written")


def _stage_files(project: Project, export: Export, into: Path) -> list[str]:
    """Write the four files into `into`. Returns notes about anything left out."""
    notes = []
    shutil.copyfile(export.path, into / "final.mp4")
    script = script_text(project.data)
    if script:
        (into / "script.md").write_text(script + "\n", encoding="utf-8")
    else:
        notes.append("No script was saved: the project has no text")
    srt = subtitles(project.data)
    if srt:
        (into / "subtitles.srt").write_text(srt, encoding="utf-8")
    else:
        notes.append("No subtitles were saved: the project has no caption timings")
    parts, why = narration_parts(project)
    if parts:
        try:
            build_narration(parts, intro_seconds(project.data), export.seconds,
                            into / "audio.mp3")
        except (ImportProblem, OSError, subprocess.SubprocessError) as exc:
            (into / "audio.mp3").unlink(missing_ok=True)
            why = str(exc)
    if why:
        notes.append(f"No narration file was saved: {why}")
    if edited_since(project, export):
        notes.append("The project was changed after this export, so the script, "
                     "subtitles and narration may not match the video")
    return notes


def _pick_export(project: Project, name: str) -> Export:
    for export in project.exports:
        if export.path.name == name:
            return export
    raise ImportProblem("That export is not there any more, or is still rendering")


# ---- the catalogue side -----------------------------------------------------

def _record_files(conn, pid: int, pdir: Path) -> None:
    """Tell the stage list which copied files are there, so the production page
    does not call them missing."""
    done = db.latest_steps(conn, pid)
    for stage, name in (("script", "script.md"), ("audio", "audio.mp3"),
                        ("srt", "subtitles.srt")):
        if stage not in done and (pdir / name).exists():
            db.add_step(conn, pid, stage, "manual", detail="imported from CueFrame")

def imported(conn) -> dict:
    """{CueFrame project id: production row}."""
    return {row["cueframe_id"]: row for row in conn.execute(
        "SELECT * FROM productions WHERE cueframe_id IS NOT NULL")}


def import_video(cfg, conn, project_id: str, export_name: str, title: str,
                 own_channel_id: int, source_video_id: str | None = None,
                 published_at: str | None = None) -> tuple[int, list[str]]:
    """Create a production from an export. Returns (id, notes). Leaves nothing
    behind when it fails."""
    with _LOCK:
        if project_id in imported(conn):
            raise ImportProblem("This video is already in the catalogue")
        project = find_project(projects_dir(conn), project_id)
        export = _pick_export(project, export_name)
        title = (title or project.title).strip()[:300]
        channel = db.get_own_channel(conn, own_channel_id)
        if channel is None:
            raise ImportProblem("Choose one of your channels")
        if source_video_id:
            taken = db.source_in_channel(conn, source_video_id, channel["id"])
            if taken:
                raise ImportProblem(
                    "That inspiration video already has a production in this "
                    f"channel: {taken['title'][:60]}")
        try:
            work_dir = studio.auto_work_dir(cfg, conn, title, channel["name"])
        except (RuntimeError, OSError) as exc:
            raise ImportProblem(str(exc)) from exc
        staging = Path(tempfile.mkdtemp(prefix=".cueframe-import-",
                                        dir=Path(work_dir).parent))
        pid = None
        try:
            notes = _stage_files(project, export, staging)
            pid = db.create_production(conn, title, channel["genre"] or "general",
                                       source_video_id, work_dir)
            pdir = studio.prod_dir(cfg, pid)
            for name in FILES:
                if (staging / name).exists():
                    os.replace(staging / name, pdir / name)
            db.update_production(
                conn, pid, own_channel_id=channel["id"], stage="review",
                status="ready", notes=f"Imported from CueFrame ({project.title})")
            conn.execute("UPDATE productions SET cueframe_id = ?, cueframe_export = ?"
                         " WHERE id = ?", (project.id, export.path.name, pid))
            conn.commit()
            _record_files(conn, pid, pdir)
            for stage in ("merge", "review"):
                db.add_step(conn, pid, stage, "manual", detail="imported from CueFrame")
            if published_at:
                db.mark_production_published(conn, pid, published=True)
                db.update_production(conn, pid, published_at=published_at)
            if source_video_id:
                db.set_video(conn, source_video_id, produced=1)
        except BaseException as exc:
            if pid is not None:
                db.delete_production(conn, pid)
                shutil.rmtree(work_dir, ignore_errors=True)
            if isinstance(exc, OSError):
                raise ImportProblem(f"Copying failed: {exc}") from exc
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return pid, notes


def update_video(cfg, conn, project_id: str, export_name: str) -> tuple[int, list[str]]:
    """Replace an imported production's four files with those of `export_name`.
    Channel, title, status, link and results stay. All or nothing."""
    with _LOCK:
        row = imported(conn).get(project_id)
        if row is None:
            raise ImportProblem("This video has not been imported yet")
        project = find_project(projects_dir(conn), project_id)
        export = _pick_export(project, export_name)
        pdir = studio.prod_dir(cfg, row["id"])
        staging = Path(tempfile.mkdtemp(prefix=".cueframe-import-", dir=pdir))
        try:
            notes = _stage_files(project, export, staging)
            moved: list[str] = []
            try:
                for name in FILES:
                    if (pdir / name).exists():
                        os.replace(pdir / name, staging / f"{name}.old")
                    moved.append(name)
                    if (staging / name).exists():
                        os.replace(staging / name, pdir / name)
            except OSError as exc:
                for name in moved:
                    (pdir / name).unlink(missing_ok=True)
                    if (staging / f"{name}.old").exists():
                        os.replace(staging / f"{name}.old", pdir / name)
                raise ImportProblem(
                    "Nothing was replaced: a file is in use (is the video "
                    f"playing?) - {exc}") from exc
            conn.execute("UPDATE productions SET cueframe_export = ?, updated_at ="
                         " datetime('now', 'localtime') WHERE id = ?",
                         (export.path.name, row["id"]))
            conn.commit()
            _record_files(conn, row["id"], pdir)
        except OSError as exc:
            raise ImportProblem(f"Copying failed: {exc}") from exc
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        if (pdir / "out" / "final" / "final.mp4").exists():
            notes.append("This production also has its own render, which is "
                         "still the one shown")
        return row["id"], notes
