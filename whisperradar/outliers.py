"""Outlier research: which videos beat their own channel's norm.

A video's multiplier is its views divided by the channel's typical views (a
MEDIAN, so one viral hit cannot drag the norm up). The baseline is the median
of the channel's previous `window` uploads when the video and enough earlier
uploads have a publish date; otherwise the median of all the channel's OTHER
videos (a channel's yt-dlp history listing has no dates - the YouTube API
fills them in later).

Pure functions over rows, so they are tested without a database or a network.
"""
from __future__ import annotations

import datetime as _dt
import statistics
from typing import Iterable

WINDOW = 30                # previous uploads that define a channel's norm
MIN_BASELINE = 5           # fewer comparison videos than this = no verdict
SHORT_SECONDS = 61         # <= this is a Short (when the duration is known)

SORTS = ("multiplier", "views", "vpd", "vph", "breakout", "recent",
         "momentum", "title", "channel")
MOMENTUM_MIN_HOURS = 12        # snapshots closer than this say nothing
MOMENTUM_WINDOW_DAYS = 7
RISING, COOLING = 1.5, 0.5     # momentum vs the video's own lifetime pace


def parse_date(value) -> _dt.datetime | None:
    """published_at as an aware UTC datetime, or None when missing/odd."""
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        when = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=_dt.timezone.utc)
    return when.astimezone(_dt.timezone.utc)


def _median(values: list[int]) -> float:
    return float(statistics.median(values))


def baseline_for(video: dict, siblings: list[dict], window: int = WINDOW,
                 min_baseline: int = MIN_BASELINE) -> tuple[float | None, str]:
    """(typical views, how it was worked out) for one video among the other
    videos of its channel. (None, "") when there is too little to compare."""
    others = [s for s in siblings
              if s["video_id"] != video["video_id"] and s["views"] is not None]
    when = video.get("when")
    if when is not None:
        earlier = sorted((s for s in others
                          if s.get("when") is not None and s["when"] < when),
                         key=lambda s: s["when"], reverse=True)[:window]
        if len(earlier) >= min_baseline:
            return _median([s["views"] for s in earlier]), "previous uploads"
    if len(others) >= min_baseline:
        return _median([s["views"] for s in others]), "all other videos"
    return None, ""


def momentum(snaps, window_days: float = MOMENTUM_WINDOW_DAYS,
             min_hours: float = MOMENTUM_MIN_HOURS) -> float | None:
    """Views gained per day between the latest snapshot and the oldest one
    inside the window that is at least `min_hours` before it. None when the
    snapshots cannot say (fewer than two, or too close together)."""
    snaps = sorted(snaps or [])
    if len(snaps) < 2:
        return None
    last_t, last_v = snaps[-1]
    for t, v in snaps:
        hours = (last_t - t).total_seconds() / 3600.0
        if hours < min_hours:
            break
        if hours <= window_days * 24:
            return max(0.0, (last_v - v) / (hours / 24.0))
    return None


def trend(now_per_day, lifetime_per_day) -> str:
    """"rising", "cooling" or "" - recent pace vs the pace over its life."""
    if now_per_day is None or not lifetime_per_day:
        return ""
    ratio = now_per_day / lifetime_per_day
    return "rising" if ratio >= RISING else (
        "cooling" if ratio <= COOLING else "")


BREAKOUT_MAX_AGE_DAYS = 14
BREAKOUT_MIN_MULTIPLIER = 3.0


def views_per_hour(views, age_days, now_per_day=None) -> float | None:
    """Current pace in views/hour: the snapshot pace when we have one,
    otherwise the lifetime average (views over age, at least 1 hour)."""
    if now_per_day is not None:
        return now_per_day / 24.0
    if views is None or age_days is None:
        return None
    return views / max(age_days * 24.0, 1.0)


def is_breakout(multiplier, age_days, trend_label="") -> bool:
    """A recent video that already beats its channel by a wide margin and is
    not slowing down - "breaking out now"."""
    if age_days is None or age_days > BREAKOUT_MAX_AGE_DAYS:
        return False
    if (multiplier or 0) < BREAKOUT_MIN_MULTIPLIER:
        return False
    return trend_label != "cooling"


def build(rows: Iterable, now: _dt.datetime | None = None, window: int = WINDOW,
          min_baseline: int = MIN_BASELINE, snapshots: dict | None = None
          ) -> list[dict]:
    """Every video that has a view count and enough channel context, with its
    baseline, multiplier and views per day. `rows` need: video_id, channel_id,
    channel_name, genre, title, url, published_at, view_count, duration,
    status."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    items = []
    for r in rows:
        get = (r.get if isinstance(r, dict) else (lambda k, _r=r: _r[k]))
        views = get("view_count")
        items.append({
            "video_id": get("video_id"), "channel_id": get("channel_id"),
            "channel_name": get("channel_name"), "genre": get("genre"),
            "title": get("title"), "url": get("url"),
            "published_at": get("published_at"),
            "when": parse_date(get("published_at")),
            "views": int(views) if views is not None else None,
            "duration": get("duration"), "status": get("status"),
        })
    by_channel: dict[str, list[dict]] = {}
    for it in items:
        by_channel.setdefault(it["channel_id"], []).append(it)
    out = []
    for it in items:
        if it["views"] is None:
            continue
        base, how = baseline_for(it, by_channel[it["channel_id"]], window,
                                 min_baseline)
        if not base:
            continue
        age = ((now - it["when"]).total_seconds() / 86400.0
               if it["when"] else None)
        dur = it["duration"]
        vpd = (it["views"] / max(age, 1.0)) if age is not None else None
        now_pd = momentum((snapshots or {}).get(it["video_id"]))
        out.append({
            **{k: it[k] for k in ("video_id", "channel_id", "channel_name",
                                  "genre", "title", "url", "published_at",
                                  "views", "duration", "status")},
            "baseline": base, "baseline_how": how,
            "multiplier": it["views"] / base,
            "age_days": age,
            "vpd": vpd,
            "momentum": now_pd, "trend": trend(now_pd, vpd),
            "vph": views_per_hour(it["views"], age, now_pd),
            "breakout": is_breakout(it["views"] / base, age,
                                    trend(now_pd, vpd)),
            "is_short": bool(dur is not None and dur <= SHORT_SECONDS),
            "thumb": f"https://i.ytimg.com/vi/{it['video_id']}/mqdefault.jpg",
        })
    return out


def filter_sort(items: list[dict], *, min_multiplier: float = 3.0,
                max_age_days: float | None = None, channel_id="",
                genre: str = "", hide_shorts: bool = True, q: str = "",
                min_views: int = 0, sort: str = "multiplier",
                limit: int = 200, offset: int = 0,
                reverse: bool = False, min_vph: float = 0.0,
                min_len: int | None = None,
                max_len: int | None = None) -> tuple[list[dict], int]:
    """(the rows to show, how many matched before the limit). A window on the
    age drops videos with no publish date - they cannot be placed. min_vph and
    the length bounds (seconds) drop videos without that number too."""
    q = (q or "").strip().lower()
    # one channel id, or several (the Research channel picker): none = all
    if isinstance(channel_id, str):
        wanted = {channel_id} if channel_id else set()
    else:
        wanted = {c for c in (channel_id or []) if c}
    keep = []
    for it in items:
        if it["multiplier"] < min_multiplier or it["views"] < min_views:
            continue
        if wanted and it["channel_id"] not in wanted:
            continue
        if min_vph and (it["vph"] or 0) < min_vph:
            continue
        if min_len is not None or max_len is not None:
            dur = it["duration"]          # seconds; unknown never matches
            if dur is None or (min_len is not None and dur < min_len) \
                    or (max_len is not None and dur > max_len):
                continue
        if genre and (it["genre"] or "") != genre:
            continue
        if hide_shorts and it["is_short"]:
            continue
        if max_age_days is not None and (
                it["age_days"] is None or it["age_days"] > max_age_days):
            continue
        if q and q not in (it["title"] or "").lower():
            continue
        keep.append(it)
    if sort == "views":
        keep.sort(key=lambda i: i["views"], reverse=True)
    elif sort == "vpd":
        keep.sort(key=lambda i: (i["vpd"] is None, -(i["vpd"] or 0)))
    elif sort == "vph":
        keep.sort(key=lambda i: (i["vph"] is None, -(i["vph"] or 0)))
    elif sort == "breakout":
        keep.sort(key=lambda i: (not i["breakout"], -(i["vph"] or 0)))
    elif sort == "momentum":
        keep.sort(key=lambda i: (i["momentum"] is None, -(i["momentum"] or 0)))
    elif sort == "recent":
        keep.sort(key=lambda i: (i["age_days"] is None, i["age_days"] or 0))
    elif sort == "title":
        keep.sort(key=lambda i: (i["title"] or "").lower())
    elif sort == "channel":
        keep.sort(key=lambda i: ((i["channel_name"] or "").lower(),
                                 -i["multiplier"]))
    else:
        keep.sort(key=lambda i: i["multiplier"], reverse=True)
    if reverse:
        # rows without a value (no date, no momentum) stay at the end
        blank = {"vpd": "vpd", "vph": "vph", "momentum": "momentum",
                 "recent": "age_days"}.get(sort)
        if blank:
            have = [i for i in keep if i[blank] is not None]
            rest = [i for i in keep if i[blank] is None]
            keep = have[::-1] + rest
        else:
            keep.reverse()
    offset = max(0, int(offset))
    return keep[offset:offset + limit], len(keep)


def fmt_views(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            val = n / div
            return f"{val:.1f}".rstrip("0").rstrip(".") + suffix
    return str(int(n))


def fmt_age(days) -> str:
    if days is None:
        return "?"
    if days < 1:
        return "today"
    if days < 60:
        return f"{int(days)}d"
    if days < 700:
        return f"{int(days // 30)}mo"
    return f"{days / 365:.1f}y"
