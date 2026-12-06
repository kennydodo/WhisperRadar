"""Routes for the Keywords tab's competitor check (see competitors.py).
New file so webapp.py needs two lines."""
from __future__ import annotations

from urllib.parse import quote

from flask import redirect, request

from . import competitors, outliers, youtube_api


def register(app, cfg) -> None:
    def view() -> dict:
        """Everything the _competitors.html partial shows. It only reads what
        is saved on this computer: the page never calls the API by itself."""
        phrase = competitors.clean_phrase(request.args.get("comp"))
        data = competitors.load(cfg)
        return {"key": bool(youtube_api.key_source(cfg)), "phrase": phrase,
                "result": competitors.saved(data, phrase) if phrase else None,
                "recent": competitors.recent_phrases(data),
                "est_one": competitors.estimate_units(False),
                "est_two": competitors.estimate_units(True),
                "left": youtube_api.quota_left(cfg),
                "fmt": outliers.fmt_views, "fmt_age": competitors.fmt_age,
                "show": competitors.SHOW,
                "breakout_views": competitors.BREAKOUT_VIEWS,
                "breakout_per_sub": competitors.BREAKOUT_PER_SUB}

    app.jinja_env.globals["competitor_view"] = view

    def _back(phrase: str = "", **kw):
        parts = ["tab=keywords"]
        if phrase:
            parts.append("comp=" + quote(phrase))
            parts.append("demand=" + quote(phrase))   # keeps the inspector open
        parts += [f"{k}={quote(str(v))}" for k, v in kw.items()]
        return redirect("/research?" + "&".join(parts))

    @app.post("/research/competitors/run")
    def competitors_run():
        phrase = competitors.clean_phrase(request.form.get("phrase")
                                          or request.form.get("demand"))
        recent = request.form.get("recent") == "1"
        refresh = request.form.get("refresh") == "1"
        if not phrase:
            return _back(error="Enter a phrase to check")
        now = competitors._now()
        data = competitors.load(cfg)
        if not refresh and competitors.fresh(data, phrase, recent, now):
            return _back(phrase, msg="Showing the check saved in the last "
                                     "24 hours - no API units used")
        need = competitors.estimate_units(recent)
        left = youtube_api.quota_left(cfg)
        if need > left:
            return _back(phrase, error=f"This check could use up to {need} "
                                       f"API units but only {left} are left "
                                       "today.")
        try:
            client = youtube_api.Client(cfg)
            res = competitors.check(cfg, client, phrase, recent=recent,
                                    now=now)
        except youtube_api.ApiError as exc:       # no key, quota, HTTP errors
            return _back(phrase, error=str(exc))
        return _back(phrase, msg=f"Checked '{phrase}': {res['units']} API "
                                 "units used")
