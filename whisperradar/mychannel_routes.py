"""Research > My channel routes (see mychannel.py). New file so webapp.py needs
two lines."""
from __future__ import annotations

import datetime as _dt
import time
from urllib.parse import quote

from flask import redirect, request

from . import db, mychannel, outliers, research_scope, youtube_api


AUTO_HOURS = 12                 # saved numbers older than this reload on open
RETRY_MINUTES = 10              # after a failed auto-load, wait before retrying
_tried: dict[str, float] = {}


def _age_hours(rec, now):
    try:
        at = _dt.datetime.strptime(rec["at"], "%Y-%m-%dT%H:%M:%SZ")
    except (KeyError, TypeError, ValueError):
        return None
    return (now.replace(tzinfo=None) - at).total_seconds() / 3600


def register(app, cfg) -> None:
    def _own():
        conn = db.connect(cfg.db_path)
        try:
            db.init_db(conn)
            return [dict(o) for o in db.list_own_channels(conn)
                    if o["active"]]
        finally:
            conn.close()

    def view() -> dict:
        """Everything the _mychannel.html partial shows (saved data only)."""
        own = _own()
        cur = next((o for o in own
                    if o["id"] == research_scope.current_id()), None)
        rec = (mychannel.load(cfg)["channels"].get(str(cur["id"]))
               if cur else None)
        auto = {"done": False, "error": ""}
        if (cur and cur.get("youtube_handle") and youtube_api.key_source(cfg)
                and not request.args.get("error")):
            now = _dt.datetime.now(_dt.timezone.utc)
            age = _age_hours(rec, now) if rec else None
            tkey = str(cur["id"])
            if ((rec is None or age is None or age >= AUTO_HOURS)
                    and time.time() - _tried.get(tkey, 0) > RETRY_MINUTES * 60
                    and youtube_api.quota_left(cfg) >= 5):
                _tried[tkey] = time.time()
                try:
                    rec = mychannel.refresh(cfg, youtube_api.Client(cfg),
                                            tkey, cur["youtube_handle"])
                    auto["done"] = True
                except youtube_api.ApiError as exc:
                    auto["error"] = str(exc)
        return {"key": bool(youtube_api.key_source(cfg)), "own": own,
                "cur": cur, "rec": rec, "auto": auto,
                "sum": mychannel.summarize(rec) if rec else None,
                "left": youtube_api.quota_left(cfg), "fmt": outliers.fmt_views,
                "fmt_age": outliers.fmt_age}

    app.jinja_env.globals["mychannel_view"] = view

    def _back(own_id="", **kw):
        parts = ["tab=mychannel"]
        if own_id:
            parts.append("scope=" + quote(str(own_id)))
        parts += [f"{k}={quote(str(v))}" for k, v in kw.items()]
        return redirect("/research?" + "&".join(parts))

    @app.post("/research/mychannel/refresh")
    def mychannel_refresh():
        own_id = (request.form.get("own") or "").strip()
        handle = (request.form.get("handle") or "").strip()
        conn = db.connect(cfg.db_path)
        try:
            db.init_db(conn)
            row = db.get_own_channel(conn, own_id)
            if row is None:
                return _back(error="Pick one of your channels first")
            handle = handle or row["youtube_handle"] or ""
            if not handle:
                return _back(row["id"], error="Enter the channel's @handle "
                                              "or link")
            if handle != (row["youtube_handle"] or ""):
                conn.execute("UPDATE own_channels SET youtube_handle = ? "
                             "WHERE id = ?", (handle, row["id"]))
                conn.commit()
            oid = row["id"]
        finally:
            conn.close()
        left = youtube_api.quota_left(cfg)
        if left < 5:
            return _back(oid, error=f"Only {left} API units are left today.")
        try:
            rec = mychannel.refresh(cfg, youtube_api.Client(cfg), str(oid),
                                    handle)
        except youtube_api.ApiError as exc:
            return _back(oid, error=str(exc))
        return _back(oid, msg=f"Refreshed {rec['title'] or handle}: "
                              f"{rec['units']} API units used")
