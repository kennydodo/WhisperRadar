"""Research > Videos > All YouTube routes (see ytsearch.py)."""
from __future__ import annotations

import datetime as _dt
from urllib.parse import quote

from flask import redirect, request

from . import db, mychannel, outliers, research_scope, youtube_api, ytsearch

RETRY_MINUTES = 10
_tried: dict = {}


def register(app, cfg) -> None:
    def _scope_row():
        sid = research_scope.current_id()
        if not sid:
            return None
        conn = db.connect(cfg.db_path)
        try:
            db.init_db(conn)
            row = db.get_own_channel(conn, sid)
            return dict(row) if row else None
        finally:
            conn.close()

    def _num(name, default, cast=int):
        try:
            return cast(request.args.get(name) or default)
        except (TypeError, ValueError):
            return default

    def view() -> dict:
        src = "youtube" if request.args.get("src") == "youtube" else "watched"
        own = _scope_row()
        scope = own["id"] if own else 0
        saved = ytsearch.searches(cfg, scope)
        feed = {"topics": [], "edited": False, "auto": None, "error": ""}
        cur = None
        if request.args.get("sq"):
            cur = ytsearch.find(cfg, scope, request.args.get("sq", ""))
        elif src == "youtube":
            rec = (mychannel.load(cfg)["channels"].get(str(scope))
                   if scope else None) or {}
            titles = [v.get("title", "") for v in rec.get("videos", [])]
            topics, edited = ytsearch.feed_topics(cfg, scope, own, titles)
            feed.update(topics=topics, edited=edited)
            due = ytsearch.feed_due(cfg, scope, topics) if topics else []
            if due and youtube_api.key_source(cfg):
                now = _dt.datetime.now(_dt.timezone.utc)
                last = _tried.get(scope)
                if last and (now - last).total_seconds() < RETRY_MINUTES * 60:
                    pass
                elif youtube_api.quota_left(cfg) < ytsearch.FEED_UNITS * len(due):
                    feed["error"] = ("Not enough API units left today to load "
                                     "the feed; it will load tomorrow.")
                else:
                    _tried[scope] = now
                    try:
                        client = youtube_api.Client(cfg)
                        for t in due:
                            ytsearch.run(
                                cfg, client, scope, t, ytsearch.FEED_DAYS,
                                "viewCount", feed=True,
                                outlier_channels=ytsearch.FEED_OUTLIER_CHANNELS,
                                **ytsearch._pk(cfg, scope))
                        feed["auto"] = len(due)
                    except youtube_api.ApiError as exc:
                        feed["error"] = str(exc)
            cur = ytsearch.feed_record(cfg, scope, topics)
        f = {"minviews": _num("minviews", 0), "minvph": _num("minvph", 0, float),
             "subs": request.args.get("subs", ""),
             "len": request.args.get("len", ""),
             "outlier": _num("outlier", 0, float),
             "perSub": _num("persub", 0, float),
             "gems": request.args.get("gems") == "1",
             "pub": _num("pub", 0), "ai": request.args.get("ai", ""),
             "country": (request.args.get("country") or "").upper()[:2],
             "exact": request.args.get("exact") == "1",
             "sort": request.args.get("sort", "views"),
             "q": (request.args.get("q") or "").strip()}
        shown = (ytsearch.filter_sort(
            cur["results"], min_views=f["minviews"], min_vph=f["minvph"],
            subs=f["subs"], length=f["len"], min_outlier=f["outlier"],
            min_per_sub=f["perSub"], sort=f["sort"], q=f["q"],
            gems=f["gems"], pub_days=f["pub"], ai=f["ai"],
            country=f["country"],
            exact_phrase=(cur["query"] if f["exact"] and not cur.get("feed") else ""))
            if cur else [])
        countries = sorted({r["country"] for r in (cur or {}).get("results", [])
                            if r.get("country")})
        has_ai = any(r.get("ai") is not None
                     for r in (cur or {}).get("results", []))
        has_outlier = any(r.get("outlier") is not None
                          for r in (cur or {}).get("results", []))
        watched = set()
        conn = db.connect(cfg.db_path)
        try:
            db.init_db(conn)
            watched = {c["channel_id"] for c in db.list_channels(conn)}
        finally:
            conn.close()
        return {"src": src, "own": own, "feed": feed, "prefs": ytsearch.prefs(cfg, scope),
                "langs": ytsearch.LANGS, "regions": ytsearch.REGIONS, "feed_units": ytsearch.FEED_UNITS,
                "is_feed": bool(cur and cur.get("feed")), "saved": saved, "cur": cur,
                "shown": shown[:60], "matched": len(shown), "f": f,
                "orders": ytsearch.ORDERS, "sorts": ytsearch.SORTS,
                "subs_opts": [(k, v[0]) for k, v in ytsearch.SUBS.items()],
                "countries": [(c, c) for c in countries], "has_ai": has_ai,
                "has_outlier": has_outlier,
                "gem_subs": ytsearch.GEM_SUBS, "gem_out": ytsearch.GEM_OUTLIER,
                "watched": watched, "units": ytsearch.UNITS,
                "left": youtube_api.quota_left(cfg),
                "key": bool(youtube_api.key_source(cfg)),
                "fmt": outliers.fmt_views, "fmt_age": outliers.fmt_age}

    app.jinja_env.globals["videosearch_view"] = view

    def kw_view(phrase: str) -> dict:
        """The Keywords tab's "across YouTube" panel for one phrase."""
        own = _scope_row()
        scope = own["id"] if own else 0
        cur = (ytsearch.find_phrase(cfg, scope, phrase) if phrase else None)
        return {"own": own, "cur": cur,
                "kws": ytsearch.keywords(cur["results"]) if cur else [],
                "key": bool(youtube_api.key_source(cfg)),
                "left": youtube_api.quota_left(cfg), "units": ytsearch.UNITS}

    app.jinja_env.globals["keywordsearch_view"] = kw_view

    def _back(**kw):
        if request.form.get("back") == "keywords":
            phrase = ytsearch.clean_phrase(request.form.get("query"))
            parts = ["tab=keywords"]
            if phrase:
                parts.append("demand=" + quote(phrase))
            parts += [f"{k}={quote(str(v))}" for k, v in kw.items()
                      if k in ("msg", "error") and v != ""]
            return redirect("/research?" + "&".join(parts))
        parts = ["tab=videos", "src=youtube"]
        parts += [f"{k}={quote(str(v))}" for k, v in kw.items() if v != ""]
        return redirect("/research?" + "&".join(parts))

    @app.post("/research/search/run")
    def ytsearch_run():
        own = _scope_row()
        scope = own["id"] if own else 0
        try:
            days = int(request.form.get("days") or 30)
        except ValueError:
            days = 30
        phrase = ytsearch.clean_phrase(request.form.get("query"))
        order = request.form.get("order", "viewCount")
        if not phrase:
            return _back(error="Type a topic or phrase to search for")
        left = youtube_api.quota_left(cfg)
        pk = ytsearch._pk(cfg, scope)
        key = ytsearch.key_for(phrase, max(1, min(days, 365)),
                               order if order in ytsearch.ORDERS
                               else "viewCount", **pk)
        if not ytsearch.find(cfg, scope, key) and left < ytsearch.UNITS:
            return _back(error=f"A search needs about {ytsearch.UNITS} API "
                               f"units but only {left} are left today.")
        try:
            rec = ytsearch.run(cfg, youtube_api.Client(cfg), scope, phrase,
                               days, order, **pk)
        except youtube_api.ApiError as exc:
            return _back(error=str(exc))
        note = ("Already searched today, showing the saved results"
                if rec.get("reused") else
                f"Found {len(rec['results'])} videos ({rec['units']} API units)")
        return _back(sq=rec["key"], msg=note)

    @app.post("/research/search/feed")
    def ytsearch_feed():
        """Choose the topics the automatic feed searches (blank = defaults)."""
        own = _scope_row()
        scope = own["id"] if own else 0
        topics = [request.form.get("topic1", ""), request.form.get("topic2", "")]
        ytsearch.set_feed(cfg, scope, topics, request.form.get("lang"),
                          request.form.get("region"))
        _tried.pop(scope, None)
        return redirect("/research?tab=videos&src=youtube&msg=" + quote(
            "Feed topics saved. The feed refreshes now." if any(
                t.strip() for t in topics) else "Feed topics reset to the defaults."))

    @app.post("/research/search/track")
    def ytsearch_track():
        """Watch a found channel: it then feeds For You, Videos and Keywords
        for the picked own channel's genre."""
        cid = (request.form.get("channel_id") or "").strip()
        name = (request.form.get("name") or "").strip()[:120] or cid
        if not cid.startswith("UC"):
            return _back(error="That channel could not be tracked")
        own = _scope_row()
        genre = ((own or {}).get("genre") or "").strip() or "general"
        conn = db.connect(cfg.db_path)
        try:
            db.init_db(conn)
            db.add_channel(conn, name, cid, genre=genre)
        finally:
            conn.close()
        return _back(sq=request.form.get("sq", ""),
                     msg=f"Now watching {name} (genre: {genre}). Refresh it "
                         "on the Watched Channels page to load its videos.")
