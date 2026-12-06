"""Research > Insights routes: Google sign-in per channel and the live
YouTube Analytics refresh (see google_auth.py and analytics.py)."""
from __future__ import annotations

import datetime as _dt
import time
from urllib.parse import quote

from flask import redirect, request

from . import analytics, db, google_auth, outliers, research_scope


AUTO_HOURS = 6                  # saved insights older than this reload on open
RETRY_MINUTES = 10
_tried: dict[str, float] = {}


def register(app, cfg) -> None:
    def _own():
        conn = db.connect(cfg.db_path)
        try:
            db.init_db(conn)
            return [dict(o) for o in db.list_own_channels(conn)
                    if o["active"]]
        finally:
            conn.close()

    def _redirect_uri() -> str:
        return request.host_url.rstrip("/") + "/oauth/google/callback"

    def view() -> dict:
        own = _own()
        cur = next((o for o in own
                    if o["id"] == research_scope.current_id()), None)
        conn = google_auth.connection(cfg, cur["id"]) if cur else None
        rec = (analytics.load(cfg).get(str(cur["id"])) if cur and conn
               else None)
        auto = {"done": False, "error": ""}
        if conn and not request.args.get("error"):
            try:
                age = ((_dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
                        - _dt.datetime.strptime(rec["at"], "%Y-%m-%dT%H:%M:%SZ")
                        ).total_seconds() / 3600) if rec else None
            except (KeyError, ValueError):
                age = None
            tkey = str(cur["id"])
            if ((rec is None or age is None or age >= AUTO_HOURS)
                    and time.time() - _tried.get(tkey, 0) > RETRY_MINUTES * 60):
                _tried[tkey] = time.time()
                try:
                    rec = analytics.refresh(cfg, cur["id"])
                    auto["done"] = True
                except google_auth.AuthError as exc:
                    auto["error"] = str(exc)
        return {"own": own, "cur": cur, "conn": conn, "rec": rec, "auto": auto,
                "sum": analytics.summarize(rec) if rec else None,
                "ready": google_auth.client_ready(cfg),
                "client_id": google_auth.client(cfg)["client_id"],
                "redirect": _redirect_uri(), "fmt": outliers.fmt_views}

    app.jinja_env.globals["insights_view"] = view

    def accounts_view() -> dict:
        return {"ready": google_auth.client_ready(cfg),
                "client_id": google_auth.client(cfg)["client_id"],
                "redirect": _redirect_uri(),
                "channels": [{"id": o["id"], "name": o["name"],
                              "conn": google_auth.connection(cfg, o["id"])}
                             for o in _own()]}

    app.jinja_env.globals["google_accounts_view"] = accounts_view

    def _back(own_id="", **kw):
        if (kw.pop("_to", "") or request.form.get("back")) == "settings":
            return redirect("/settings?tab=Google%20accounts&" + "&".join(
                f"{k}={quote(str(v))}" for k, v in kw.items() if v != ""))
        parts = ["tab=insights"]
        if own_id != "":
            parts.append("scope=" + quote(str(own_id)))
        parts += [f"{k}={quote(str(v))}" for k, v in kw.items()]
        return redirect("/research?" + "&".join(parts))

    @app.post("/oauth/google/client")
    def google_client():
        try:
            google_auth.save_client(cfg, request.form.get("client_id", ""),
                                    request.form.get("client_secret", ""))
        except google_auth.AuthError as exc:
            return _back(request.form.get("own", ""), error=str(exc))
        return _back(request.form.get("own", ""),
                     msg="Saved the Google OAuth client.")

    @app.post("/oauth/google/start")
    def google_start():
        own_id = (request.form.get("own") or "").strip()
        if not any(str(o["id"]) == own_id for o in _own()):
            return _back(error="Pick one of your channels first")
        try:
            url = google_auth.begin(cfg, own_id, _redirect_uri(),
                                    request.form.get("back", ""))
        except google_auth.AuthError as exc:
            return _back(own_id, error=str(exc))
        return redirect(url)

    @app.get("/oauth/google/callback")
    def google_callback():
        if request.args.get("error"):
            google_auth._pending.pop(request.args.get("state", ""), None)
            return _back(_to="settings",
                         error="Google sign-in was cancelled "
                               f"({request.args.get('error')[:60]}).")
        try:
            own_id, info = google_auth.finish(
                cfg, request.args.get("state", ""),
                request.args.get("code", ""))
        except google_auth.AuthError as exc:
            return _back(_to="settings", error=str(exc))
        return _back(own_id, _to="settings",
                     msg=f"Connected {info.get('title') or 'the channel'}"
                         ". Open Research \u2192 Insights to see its numbers.")

    @app.post("/oauth/google/disconnect")
    def google_disconnect():
        own_id = (request.form.get("own") or "").strip()
        google_auth.disconnect(cfg, own_id)
        store = analytics.load(cfg)
        if store.pop(own_id, None) is not None:
            analytics.save(cfg, store)
        return _back(own_id, msg="Disconnected. The saved Google token was "
                                 "deleted here and revoked at Google.")

    @app.post("/research/insights/refresh")
    def insights_refresh():
        own_id = (request.form.get("own") or "").strip()
        if not google_auth.connection(cfg, own_id):
            return _back(own_id, error="Connect this channel to Google first")
        try:
            rec = analytics.refresh(cfg, own_id)
        except google_auth.AuthError as exc:
            return _back(own_id, error=str(exc))
        n = len(rec["errors"])
        return _back(own_id, msg="Refreshed from YouTube Analytics"
                     + (f" ({n} part{'s' if n != 1 else ''} not available)"
                        if n else "."))
