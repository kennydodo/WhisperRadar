"""Saved versions of a production image.

images\\<name> is the picture in use. An edit is saved as a new version in
image_versions\\<stem>\\ and changes nothing until it is picked. Beside a version,
<file>.json keeps the Flow asset it came from, so the next edit opens that one.
Where a pre-upscale original exists it sits in images_original\\ under the
version's file name.
"""
import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path

VERSIONS_DIR = "image_versions"
ORIGINALS_DIR = "images_original"
CURRENT = "current.json"
_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


def folder(pdir: Path, name: str) -> Path:
    return Path(pdir) / VERSIONS_DIR / Path(name).stem


def new_name(name: str, kind: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return f"{Path(name).stem}__{kind}_{stamp}{Path(name).suffix}"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def note_asset(version: Path, asset: dict) -> None:
    keep = {k: asset.get(k) for k in ("url", "title") if asset.get(k)}
    if keep:
        Path(f"{version}.json").write_text(json.dumps(keep), encoding="utf-8")


def current_asset(pdir: Path, name: str) -> dict:
    """The Flow asset of the picked picture, while images\\<name> is still it."""
    image = Path(pdir) / "images" / name
    record = _read(folder(pdir, name) / CURRENT)
    if image.is_file() and record.get("sha") == _digest(image):
        return record
    return {}


def versions(pdir: Path, name: str) -> list[dict]:
    """[{file, current}] oldest first."""
    vdir = folder(pdir, name)
    if not vdir.is_dir():
        return []
    image = Path(pdir) / "images" / name
    now = _digest(image) if image.is_file() else None
    found = [p for p in vdir.iterdir() if p.is_file() and p.suffix.lower() in _EXTS
             and ".download" not in p.name]
    found.sort(key=lambda p: p.stem.split("__", 1)[-1].split("_", 1)[-1])
    return [{"file": p.name, "current": _digest(p) == now} for p in found]


def keep_current(pdir: Path, name: str, asset: dict) -> None:
    """Save the picture in use as a version, unless it already is one."""
    image = Path(pdir) / "images" / name
    if not image.is_file() or any(v["current"] for v in versions(pdir, name)):
        return
    vdir = folder(pdir, name)
    vdir.mkdir(parents=True, exist_ok=True)
    saved = vdir / new_name(name, "was")
    shutil.copyfile(image, saved)
    original = Path(pdir) / ORIGINALS_DIR / name
    if original.is_file():
        shutil.copyfile(original, original.with_name(saved.name))
    note_asset(saved, asset)


def pick(pdir: Path, name: str, version: str, asset_now: dict) -> None:
    """Make `version` the picture in use. The one it replaces stays a version."""
    if version not in [v["file"] for v in versions(pdir, name)]:
        raise RuntimeError("No such version")
    keep_current(pdir, name, asset_now)
    source = folder(pdir, name) / version
    image = Path(pdir) / "images" / name
    shutil.copyfile(source, image)
    original = Path(pdir) / ORIGINALS_DIR / name
    kept = original.with_name(version)
    if kept.is_file():
        shutil.copyfile(kept, original)
    elif original.is_file():
        original.unlink()          # it belonged to the picture just replaced
    record = {"sha": _digest(image), **_read(Path(f"{source}.json"))}
    (folder(pdir, name) / CURRENT).write_text(json.dumps(record), encoding="utf-8")
