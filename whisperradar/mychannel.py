"""My channel: your own channel's numbers, like a home screen.

One refresh asks the YouTube Data API (your key) for the channel's totals and
its newest uploads: about 3 units (handle lookup, uploads list, video
details). Every refresh also adds one point a day to a history kept on this
computer (data/my_channels.json), which draws the growth lines. Nothing is
fetched when the page is opened.

"Your usual" is the median views of your earlier long videos that are at least
two weeks old (younger ones are still gathering views). A video's rating is
its views against that usual. Honest limit: public numbers only, so no
click-through rate or watch time - those need YouTube Analytics.
"""
from __future__ import annotations

import datetime as _dt
import json
import statistics
from pathlib import Path

from . import youtube_api

FILE = "my_channels.json"
UPLOADS = 30
HISTORY = 120                  # daily points kept
SETTLED_DAYS = 14              # younger videos are left out of "usual"
RANK_OF = 7                    # "ranking 4/7": against the last 7 long videos
SHORT_SECONDS = 61
MILESTONES = [10, 25, 50, 75, 100, 250, 500, 1000, 2500, 5000, 10000,
              25000, 50000, 100000, 250000, 500000, 1000000]


def path(cfg) -> Path:
    return Path(cfg.db_path).parent / FILE


def load(cfg) -> dict:
    try:
        data = json.loads(path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    ch = data.get("channels") if isinstance(data, dict) else None
    return {"channels": ch if isinstance(ch, dict) else {}}


def save(cfg, data: dict) -> None:
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(p)


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _stamp(now) -> str:
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text):
    try:
        when = _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.timezone.utc)


# ---- fetching ---------------------------------------------------------------

def resolve(client, handle: str) -> dict:
    """{channel_id, title, subscribers, views, video_count} from a @handle or a
    UC channel id. 1 unit."""
    h = (handle or "").strip()
    for prefix in ("https://www.youtube.com/", "https://youtube.com/",
                   "http://www.youtube.com/", "www.youtube.com/"):
        if h.startswith(prefix):
            h = h[len(prefix):]
    h = h.strip("/")
    if h.startswith("channel/"):
        h = h[len("channel/"):]
    if not h:
        raise youtube_api.ApiError("Enter the channel's @handle or link.")
    if h.startswith("UC") and len(h) == 24:
        data = client.call("channels", part="snippet,statistics", id=h)
    else:
        data = client.call("channels", part="snippet,statistics",
                           forHandle=h if h.startswith("@") else "@" + h)
    items = data.get("items") or []
    if not items:
        raise youtube_api.ApiError(f"No YouTube channel found for {handle!r}.")
    it = items[0]
    st = it.get("statistics") or {}

    def _int(k):
        v = st.get(k)
        return int(v) if v is not None else None
    return {"channel_id": it.get("id"),
            "title": (it.get("snippet") or {}).get("title", ""),
            "subscribers": (None if st.get("hiddenSubscriberCount")
                            else _int("subscriberCount")),
            "views": _int("viewCount"), "video_count": _int("videoCount")}


def refresh(cfg, client, key: str, handle: str, now=None) -> dict:
    """Read the channel, add today's history point, save and return it."""
    now = now or _now()
    info = resolve(client, handle)
    vids = youtube_api.channel_uploads(client, info["channel_id"], UPLOADS)
    store = load(cfg)
    old = store["channels"].get(key) or {}
    hist = [p for p in old.get("history", [])
            if p.get("at", "")[:10] != _stamp(now)[:10]]   # one point a day
    hist.append({"at": _stamp(now), "subs": info["subscribers"],
                 "views": info["views"], "videos": info["video_count"]})
    rec = {"key": key, "handle": handle, "channel_id": info["channel_id"],
           "title": info["title"], "at": _stamp(now), "units": 3,
           "history": hist[-HISTORY:],
           "videos": [{"video_id": v["video_id"], "title": v["title"],
                       "published_at": v["published_at"],
                       "duration": v["duration"], "views": v["view_count"]}
                      for v in vids]}
    store["channels"][key] = rec
    save(cfg, store)
    return rec


# ---- summary ----------------------------------------------------------------

def next_milestone(n) -> tuple[int, int] | None:
    """(previous, next) milestone around n, or None when n is unknown."""
    if n is None:
        return None
    prev = 0
    for m in MILESTONES:
        if n < m:
            return prev, m
        prev = m
    return prev, prev


def points(values: list, width: int = 220, height: int = 46) -> str:
    """SVG polyline points for a small growth line ('' under two points)."""
    vals = [v for v in values if v is not None]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    step = width / (len(vals) - 1)
    return " ".join(f"{i * step:.1f},{height - 3 - (v - lo) / span * (height - 6):.1f}"
                    for i, v in enumerate(vals))


def summarize(rec: dict, now=None) -> dict:
    now = now or _now()
    longs = []
    for v in rec.get("videos", []):
        when = _parse(v.get("published_at"))
        age = (now - when).total_seconds() / 86400 if when else None
        short = v.get("duration") is not None and v["duration"] <= SHORT_SECONDS
        longs.append({**v, "age_days": age, "short": short})
    long_only = [v for v in longs if not v["short"] and v["views"] is not None]
    settled = [v["views"] for v in long_only
               if v["age_days"] is not None and v["age_days"] >= SETTLED_DAYS]
    usual = statistics.median(settled) if len(settled) >= 3 else None
    rows = []
    for v in longs:
        rows.append({**v, "vs_usual": (v["views"] / usual
                     if usual and v["views"] is not None and not v["short"]
                     else None)})
    latest = next((r for r in rows if not r["short"]), None)
    perf = rank = None
    if latest and latest["views"] is not None and usual:
        perf = latest["views"] / usual - 1
        last = [r["views"] for r in rows if not r["short"]
                and r["views"] is not None][:RANK_OF]
        rank = (1 + sum(1 for x in last if x > latest["views"]), len(last))
    hist = rec.get("history", [])
    last_pt = hist[-1] if hist else {}
    subs, views = last_pt.get("subs"), last_pt.get("views")
    ms = next_milestone(subs)
    vms = next_milestone(views)

    def bar(n, pair):
        if not pair or n is None or pair[1] == pair[0]:
            return None
        return max(0, min(100, round((n - pair[0]) / (pair[1] - pair[0]) * 100)))
    return {"title": rec.get("title"), "subs": subs, "views": views,
            "videos": last_pt.get("videos"), "usual": usual,
            "sub_goal": ms, "sub_bar": bar(subs, ms),
            "view_goal": vms, "view_bar": bar(views, vms),
            "latest": latest, "perf": perf, "rank": rank, "rows": rows,
            "sub_line": points([p.get("subs") for p in hist]),
            "view_line": points([p.get("views") for p in hist]),
            "days": len(hist)}
