"""The Import from CueFrame screen (see cueframe_import)."""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote

from flask import redirect, render_template, request

from . import cueframe_import as cf
from . import db, results as results_mod

_SOURCE = re.compile(r"\[([^\[\]]+)\]\s*$")


def _back(project: str = "", **message) -> object:
    query = "&".join(f"{k}={quote(str(v))}"
                     for k, v in {"project": project, **message}.items() if v)
    return redirect("/cueframe" + (f"?{query}" if query else ""))


def _length(seconds: float) -> str:
    minutes, secs = divmod(int(round(seconds)), 60)
    return f"{minutes}:{secs:02d}"


def _when(stamp: float) -> str:
    return datetime.fromtimestamp(stamp).strftime("%d %b %Y, %H:%M")


def register(app, cfg) -> None:
    def open_db():
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        return conn

    @app.get("/cueframe")
    def cueframe_page():
        conn = open_db()
        try:
            root = cf.projects_dir(conn)
            done = cf.imported(conn)
            channels = db.list_own_channels(conn, active_only=True)
            videos = db.get_videos(conn, limit=2000)
        finally:
            conn.close()
        rows, no_export, selected = [], 0, None
        for project in cf.scan(root):
            if not project.exports:
                no_export += 1
                continue
            row = done.get(project.id)
            status = "New"
            if row is not None:
                old = next((e.made_at for e in project.exports
                            if e.path.name == row["cueframe_export"]), 0)
                newest = project.exports[0]
                status = ("Newer export available"
                          if newest.path.name != row["cueframe_export"]
                          and newest.made_at > old else "Imported")
            item = {"id": project.id, "title": project.title, "status": status,
                    "when": _when(project.exports[0].made_at),
                    "length": _length(project.exports[0].seconds),
                    "production": row}
            rows.append(item)
            if project.id == request.args.get("project"):
                selected = {**item, "exports": [
                    {"name": e.path.name, "label": f"{_when(e.made_at)} "
                     f"({_length(e.seconds)})",
                     "edited": cf.edited_since(project, e)} for e in project.exports]}
        return render_template(
            "cueframe.html", root=root, root_ok=bool(root) and Path(root).is_dir(),
            rows=rows, no_export=no_export, selected=selected, channels=channels,
            videos=videos, today=date.today().isoformat(),
            msg=request.args.get("msg"), error=request.args.get("error"))

    @app.post("/cueframe/folder")
    def cueframe_folder():
        folder = (request.form.get("folder") or "").strip().strip('"')
        if not folder or not Path(folder).is_dir():
            return _back(error="That folder does not exist")
        conn = open_db()
        try:
            db.set_setting(conn, cf.SETTING, str(Path(folder).resolve()))
        finally:
            conn.close()
        return _back(msg="CueFrame folder saved")

    @app.post("/cueframe/import")
    def cueframe_do_import():
        form = request.form
        project = form.get("project") or ""
        source = (form.get("inspired") or "").strip()
        published = None
        if form.get("status") == "published":
            try:
                day = date.fromisoformat(form.get("published_on") or "")
            except ValueError:
                return _back(project, error="Enter the date it was published")
            if day > date.today():
                return _back(project, error="The publish date is in the future")
            published = f"{day.isoformat()} 12:00:00"
        conn = open_db()
        try:
            source_id = None
            if source:
                match = _SOURCE.search(source)
                if not match or db.get_video(conn, match.group(1)) is None:
                    return _back(project, error="Pick the inspiration video from "
                                 "the list, or leave the box empty")
                source_id = match.group(1)
            channel = form.get("own_channel_id") or ""
            if not channel.isdigit():
                return _back(project, error="Choose one of your channels")
            pid, notes = cf.import_video(
                cfg, conn, project, form.get("export") or "",
                form.get("title") or "", int(channel), source_id, published)
            link = (form.get("youtube_url") or "").strip()
            if published and link and not results_mod.set_link(cfg, conn, pid, link):
                notes.append("That link has no YouTube video id, so results "
                             "are not tracked")
        except (cf.ImportProblem, sqlite3.Error) as exc:
            return _back(project, error=str(exc))
        finally:
            conn.close()
        return _back(msg=". ".join(["Imported - it is on the Finished page", *notes]))

    @app.post("/cueframe/update")
    def cueframe_do_update():
        project = request.form.get("project") or ""
        if request.form.get("confirm") != "1":
            return _back(project, error="Tick the box to confirm the replacement")
        conn = open_db()
        try:
            _, notes = cf.update_video(cfg, conn, project,
                                       request.form.get("export") or "")
        except (cf.ImportProblem, sqlite3.Error) as exc:
            return _back(project, error=str(exc))
        finally:
            conn.close()
        return _back(msg=". ".join(["Updated from CueFrame", *notes]))
