"""Research > Comments tab routes (see comments.py). New file so webapp.py
needs two lines."""
from __future__ import annotations

from urllib.parse import quote

from flask import redirect, request

from . import comment_summary, comments, outliers, results as results_mod
from . import youtube_api


def register(app, cfg) -> None:
    def _llm_label() -> str:
        try:
            from . import studio
            return studio.llm_label(cfg)
        except Exception:        # the page must open even if the LLM is unset
            return "LLM not configured"

    def view() -> dict:
        """Everything the _comments.html partial shows. It only reads what is
        saved on this computer: the page never calls the API by itself."""
        vid = results_mod.parse_video_id(request.args.get("v")) or ""
        data = comments.load(cfg)
        return {"key": bool(youtube_api.key_source(cfg)), "video_id": vid,
                "result": comments.saved(data, vid) if vid else None,
                "recent": comments.recent(data),
                "est": comments.estimate_units(comments.DEFAULT_PAGES),
                "est_max": comments.estimate_units(comments.MAX_PAGES),
                "left": youtube_api.quota_left(cfg),
                "show": comments.SHOW, "fmt": outliers.fmt_views,
                "summary": (comment_summary.status(cfg, vid) if vid
                            else None),
                "llm": _llm_label(),
                "default_pages": comments.DEFAULT_PAGES,
                "max_pages": comments.MAX_PAGES}

    app.jinja_env.globals["comments_view"] = view

    def _back(vid: str = "", **kw):
        parts = ["tab=comments"]
        if vid:
            parts.append("v=" + quote(vid))
        parts += [f"{k}={quote(str(v))}" for k, v in kw.items()]
        return redirect("/research?" + "&".join(parts))

    @app.post("/research/comments/run")
    def comments_run():
        raw = (request.form.get("video") or "").strip()
        vid = results_mod.parse_video_id(raw)
        if not vid:
            return _back(error="Paste a YouTube link or the 11-character "
                               "video id")
        try:
            pages = int(request.form.get("pages") or comments.DEFAULT_PAGES)
        except ValueError:
            pages = comments.DEFAULT_PAGES
        pages = min(max(1, pages), comments.MAX_PAGES)
        refresh = request.form.get("refresh") == "1"
        now = comments._now()
        data = comments.load(cfg)
        if not refresh and comments.fresh(data, vid, now):
            return _back(vid, msg="Showing the comments saved in the last 24 "
                                  "hours - no API units used")
        need = comments.estimate_units(pages)
        left = youtube_api.quota_left(cfg)
        if need > left:
            return _back(vid, error=f"This could use up to {need} API units "
                                    f"but only {left} are left today.")
        try:
            rec = comments.fetch(cfg, youtube_api.Client(cfg), vid,
                                 pages=pages, now=now)
        except youtube_api.ApiError as exc:   # no key, quota, comments off...
            return _back(vid, error=str(exc))
        return _back(vid, msg=f"Read {rec['analysis']['count']} comments: "
                              f"{rec['units']} API units used")

    @app.post("/research/comments/summarize")
    def comments_summarize():
        vid = results_mod.parse_video_id(request.form.get("video")) or ""
        if not vid:
            return _back(error="Pick a video first")
        try:
            comment_summary.start(cfg, vid)
        except ValueError as exc:
            return _back(vid, error=str(exc))
        return _back(vid, msg="Summary started - this page refreshes by "
                              "itself while it runs")
