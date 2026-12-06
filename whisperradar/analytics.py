"""Live YouTube Analytics for one signed-in channel (see google_auth.py).

One refresh runs a handful of read-only queries against the YouTube Analytics
API and saves the result in data/analytics.json; opening the page never calls
Google. The numbers are YouTube's own for your channel: views, watch time,
average view duration, subscribers, thumbnail impressions and click-through
rate, the top videos, where viewers came from and which other videos sent
them to you.

Honest limits: each query is run on its own and a failed one (a metric YouTube
does not offer for that channel, or a missing permission) is reported and the
rest still show. YouTube's data lags by a day or two.
"""
from __future__ import annotations

import datetime as _dt
import json
import urllib.parse
from pathlib import Path

from . import google_auth, youtube_api

FILE = "analytics.json"
REPORTS = "https://youtubeanalytics.googleapis.com/v2/reports"
DAYS = 28
TOP = 10
LAG_DAYS = 2                  # the newest days are still being counted


def path(cfg) -> Path:
    return Path(cfg.db_path).parent / FILE


def load(cfg) -> dict:
    try:
        data = json.loads(path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def save(cfg, data: dict) -> None:
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(p)


def _day(d) -> str:
    return d.strftime("%Y-%m-%d")


def query(cfg, own_id, **params) -> dict:
    """One Analytics query for the connected channel."""
    token = google_auth.access_token(cfg, own_id)
    q = {"ids": "channel==MINE", **params}
    return google_auth.http("GET", REPORTS + "?" + urllib.parse.urlencode(q),
                            None, {"Authorization": "Bearer " + token})


def _rows(data: dict) -> list[dict]:
    names = [h.get("name") for h in data.get("columnHeaders") or []]
    return [dict(zip(names, r)) for r in data.get("rows") or []]


def refresh(cfg, own_id, now=None, client=None) -> dict:
    """Run the queries, save and return the record for this channel."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    end = now.date() - _dt.timedelta(days=LAG_DAYS)
    start = end - _dt.timedelta(days=2 * DAYS - 1)           # two windows
    errors: dict[str, str] = {}

    def run(name, **params):
        try:
            return _rows(query(cfg, own_id, **params))
        except google_auth.AuthError as exc:
            errors[name] = str(exc)
            return []

    rng = {"startDate": _day(start), "endDate": _day(end)}
    daily = run("daily", dimensions="day", sort="day", **rng,
                metrics="views,estimatedMinutesWatched,averageViewDuration,"
                        "subscribersGained,subscribersLost")
    reach = run("reach", dimensions="day", sort="day", **rng,
                metrics="videoThumbnailImpressions,"
                        "videoThumbnailImpressionsClickRate")
    win = {"startDate": _day(end - _dt.timedelta(days=DAYS - 1)),
           "endDate": _day(end)}
    top = run("top", dimensions="video", sort="-views", maxResults=TOP, **win,
              metrics="views,estimatedMinutesWatched,averageViewDuration,"
                      "averageViewPercentage")
    top_reach = run("top_reach", dimensions="video", maxResults=200, **win,
                    sort="-videoThumbnailImpressions",
                    metrics="videoThumbnailImpressions,"
                            "videoThumbnailImpressionsClickRate")
    traffic = run("traffic", dimensions="insightTrafficSourceType",
                  sort="-views", **win, metrics="views,estimatedMinutesWatched")
    related = run("related", dimensions="insightTrafficSourceDetail",
                  filters="insightTrafficSourceType==RELATED_VIDEO",
                  sort="-views", maxResults=TOP, **win, metrics="views")

    ids = list(dict.fromkeys([r["video"] for r in top if r.get("video")]
                             + [r["insightTrafficSourceDetail"]
                                for r in related
                                if r.get("insightTrafficSourceDetail")]))
    titles: dict[str, str] = {}
    if ids and youtube_api.key_source(cfg):
        try:
            for vid, d in youtube_api.video_details(
                    client or youtube_api.Client(cfg), ids).items():
                titles[vid] = d.get("title", "")
        except youtube_api.ApiError as exc:
            errors["titles"] = str(exc)

    conn = google_auth.connection(cfg, own_id) or {}
    rec = {"own": str(own_id), "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "channel": conn.get("title", ""), "window": win,
           "daily": daily, "reach": reach, "top": top,
           "top_reach": top_reach, "traffic": traffic, "related": related,
           "titles": titles, "errors": errors}
    store = load(cfg)
    store[str(own_id)] = rec
    save(cfg, store)
    return rec


# ---- summary ----------------------------------------------------------------

def _sum(rows, key):
    vals = [r.get(key) for r in rows if r.get(key) is not None]
    return sum(vals) if vals else None


def _pct(now, before):
    return None if not before or now is None else (now - before) / before


def summarize(rec: dict) -> dict:
    """Tiles for the latest 28 days against the 28 before, plus the lists."""
    daily = rec.get("daily") or []
    cur, prev = daily[-DAYS:], daily[-2 * DAYS:-DAYS]

    def tile(rows, reach_rows):
        views = _sum(rows, "views")
        minutes = _sum(rows, "estimatedMinutesWatched")
        net = None
        if rows:
            net = (_sum(rows, "subscribersGained") or 0) - (
                _sum(rows, "subscribersLost") or 0)
        avg = None
        if views and minutes is not None:
            avg = minutes * 60 / views             # seconds per view
        imp = _sum(reach_rows, "videoThumbnailImpressions")
        ctr = None
        if imp:
            clicks = sum((r.get("videoThumbnailImpressions") or 0)
                         * (r.get("videoThumbnailImpressionsClickRate") or 0)
                         for r in reach_rows)
            ctr = clicks / imp
        return {"views": views, "hours": (minutes / 60 if minutes is not None
                                          else None),
                "avg_seconds": avg, "subs": net, "impressions": imp,
                "ctr": ctr}
    reach = rec.get("reach") or []
    now, before = tile(cur, reach[-DAYS:]), tile(prev, reach[-2 * DAYS:-DAYS])
    change = {k: _pct(now[k], before[k]) for k in now}
    reach_by = {r.get("video"): r for r in rec.get("top_reach") or []}
    titles = rec.get("titles") or {}
    top = []
    for r in rec.get("top") or []:
        rr = reach_by.get(r.get("video"), {})
        top.append({**r, "title": titles.get(r.get("video"), r.get("video")),
                    "impressions": rr.get("videoThumbnailImpressions"),
                    "ctr": rr.get("videoThumbnailImpressionsClickRate")})
    total = sum(r.get("views") or 0 for r in rec.get("traffic") or []) or None
    traffic = [{"source": r.get("insightTrafficSourceType", ""),
                "views": r.get("views") or 0,
                "share": ((r.get("views") or 0) / total) if total else None}
               for r in rec.get("traffic") or []]
    related = [{"video_id": r.get("insightTrafficSourceDetail"),
                "title": titles.get(r.get("insightTrafficSourceDetail"),
                                    r.get("insightTrafficSourceDetail")),
                "views": r.get("views") or 0}
               for r in rec.get("related") or []]
    return {"now": now, "before": before, "change": change, "top": top,
            "traffic": traffic, "related": related,
            "days": len(daily), "errors": rec.get("errors") or {}}
