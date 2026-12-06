"""Competitor check: who ranks on YouTube for a phrase, and can a small
channel get in?

The Keywords tab only knows the channels you already watch, so its numbers
change only when those channels are scanned. This asks YouTube itself (Data
API, your key): the videos that rank for the phrase right now and, optionally,
the most-viewed videos of the last 90 days, each with its channel's size, so
you can see whether small channels are winning there.

Cost: one search (100 units) per list plus about 2 units for the video and
channel details. A finished check is saved on this computer
(data/competitor_checks.json) and reused for a day, so asking again is free.

Honest limits: a heuristic over public numbers, not a search volume and not a
prediction. Results are what YouTube ranks for the phrase in English, which is
not exactly what every viewer sees.
"""
from __future__ import annotations

import datetime as _dt
import json
import statistics
from pathlib import Path

from . import youtube_api

FILE = "competitor_checks.json"
KEEP = 30                     # phrases kept on disk, newest first
REUSE_HOURS = 24              # a saved check this young is shown, not re-fetched
RECENT_DAYS = 90              # window of the optional "recent breakouts" list
SMALL_SUBS = 10_000           # "small channel": at most this many subscribers
BREAKOUT_VIEWS = 3_000        # a breakout has at least this many views...
BREAKOUT_PER_SUB = 3.0        # ...and this many views per subscriber
TOP = 10                      # the first results the verdict looks at
SHOW = 20                     # rows shown per list


# ---- storage ----------------------------------------------------------------

def path(cfg) -> Path:
    return Path(cfg.db_path).parent / FILE


def clean_phrase(text) -> str:
    """One trimmed phrase (whitespace collapsed, at most 80 characters)."""
    return " ".join(str(text or "").split())[:80]


def load(cfg) -> dict:
    try:
        data = json.loads(path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    checks = data.get("checks") if isinstance(data, dict) else None
    return {"checks": checks if isinstance(checks, dict) else {}}


def save(cfg, data: dict) -> None:
    checks = data.get("checks") or {}
    newest = sorted(checks.items(), key=lambda kv: kv[1].get("at", ""),
                    reverse=True)[:KEEP]
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"checks": dict(newest)}, ensure_ascii=False),
                   encoding="utf-8")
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


def fresh(data: dict, phrase: str, recent: bool, now,
          hours: int = REUSE_HOURS):
    """The saved check for `phrase` if it is young enough (and has the recent
    list when that is wanted), else None."""
    c = (data.get("checks") or {}).get(clean_phrase(phrase).lower())
    if not c:
        return None
    when = _parse(c.get("at"))
    if when is None or now - when > _dt.timedelta(hours=hours):
        return None
    if recent and not c.get("recent_wanted"):
        return None
    return c


def saved(data: dict, phrase: str):
    """The saved check for `phrase`, whatever its age."""
    return (data.get("checks") or {}).get(clean_phrase(phrase).lower())


def recent_phrases(data: dict, limit: int = 8) -> list[str]:
    items = sorted((data.get("checks") or {}).values(),
                   key=lambda c: c.get("at", ""), reverse=True)
    return [c.get("phrase", "") for c in items[:limit] if c.get("phrase")]


# ---- cost -------------------------------------------------------------------

def estimate_units(recent: bool) -> int:
    """Worst-case API units: the searches plus video and channel details."""
    return (2 if recent else 1) * youtube_api.COSTS["search"] + 4


# ---- the check --------------------------------------------------------------

def _search(client, phrase: str, order: str, published_after=None) -> list[dict]:
    data = client.call("search", part="snippet", q=phrase, type="video",
                       order=order, maxResults=50, relevanceLanguage="en",
                       publishedAfter=published_after)
    out = []
    for it in data.get("items", []):
        vid = (it.get("id") or {}).get("videoId")
        sn = it.get("snippet") or {}
        if vid:
            out.append({"video_id": vid, "channel_id": sn.get("channelId", ""),
                        "channel": sn.get("channelTitle", ""),
                        "title": sn.get("title", "")})
    return out


def _age_days(published_at, now):
    when = _parse(published_at)
    return None if when is None else max(0.0, (now - when).total_seconds() / 86400)


def _rows(hits, details, subs, now, small_subs) -> list[dict]:
    rows = []
    for h in hits:
        d = details.get(h["video_id"])
        if not d:
            continue          # private or removed since the search
        cid = d.get("channel_id") or h["channel_id"]
        n = (subs.get(cid) or {}).get("subscribers")
        views = d.get("view_count")
        per_sub = round(views / n, 1) if n and views is not None else None
        small = n is not None and n <= small_subs
        age = _age_days(d.get("published_at"), now)
        rows.append({
            "rank": len(rows) + 1, "video_id": h["video_id"],
            "title": d.get("title") or h["title"], "channel_id": cid,
            "channel": h["channel"], "subscribers": n, "views": views,
            "per_sub": per_sub, "age_days": None if age is None else round(age, 1),
            "duration": d.get("duration"),
            "short": d.get("duration") is not None and d["duration"] <= 60,
            "small": small,
            "breakout": bool(small and views is not None
                             and views >= BREAKOUT_VIEWS and per_sub is not None
                             and per_sub >= BREAKOUT_PER_SUB),
            "url": "https://www.youtube.com/watch?v=" + h["video_id"],
            "channel_url": "https://www.youtube.com/channel/" + cid,
            "thumb": f"https://i.ytimg.com/vi/{h['video_id']}/mqdefault.jpg"})
    return rows


def _median(values):
    vals = [v for v in values if v is not None]
    return statistics.median(vals) if vals else None


def summarize(rows: list[dict], small_subs: int = SMALL_SUBS) -> dict:
    """The verdict on the first results: open, contested or locked."""
    top = rows[:TOP]
    small_top = sum(1 for r in top if r["small"])
    breakouts = sum(1 for r in rows if r["breakout"])
    out = {"top_n": len(top), "small_in_top": small_top,
           "breakouts": breakouts,
           "median_views": _median(r["views"] for r in top),
           "median_subs": _median(r["subscribers"] for r in top),
           "median_age_days": _median(r["age_days"] for r in top)}
    if not top:
        out.update(label="no data", reason="YouTube returned no videos for "
                   "this phrase.")
    elif small_top >= 3 or breakouts >= 3:
        out.update(label="open", reason=(
            f"{small_top} of the top {len(top)} results and {breakouts} "
            f"breakout video(s) come from channels under {small_subs:,} "
            "subscribers."))
    elif small_top >= 1 or breakouts >= 1:
        out.update(label="contested", reason=(
            f"{small_top} of the top {len(top)} results and {breakouts} "
            f"breakout video(s) come from channels under {small_subs:,} "
            "subscribers; the rest belong to bigger channels."))
    else:
        out.update(label="locked", reason=(
            f"Every one of the top {len(top)} results is from a channel over "
            f"{small_subs:,} subscribers. A new channel needs an angle those "
            "videos do not cover."))
    return out


def check(cfg, client, phrase: str, recent: bool = False, now=None,
          small_subs: int = SMALL_SUBS) -> dict:
    """Search YouTube for `phrase`, read the videos and their channels, save
    and return the result. Raises youtube_api.ApiError / QuotaGuard."""
    now = now or _now()
    phrase = clean_phrase(phrase)
    if not phrase:
        raise youtube_api.ApiError("Enter a phrase to check.")
    before = youtube_api.quota_used(cfg)
    ranking_hits = _search(client, phrase, "relevance")
    recent_hits = []
    if recent:
        since = (now - _dt.timedelta(days=RECENT_DAYS)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        recent_hits = _search(client, phrase, "viewCount", since)
    ids = list(dict.fromkeys(h["video_id"] for h in ranking_hits + recent_hits))
    details = youtube_api.video_details(client, ids) if ids else {}
    cids = list(dict.fromkeys(d["channel_id"] for d in details.values()
                              if d.get("channel_id")))
    subs = youtube_api.channel_stats(client, cids) if cids else {}
    ranking = _rows(ranking_hits, details, subs, now, small_subs)
    recent_rows = _rows(recent_hits, details, subs, now, small_subs)
    result = {
        "phrase": phrase, "at": _stamp(now), "recent_wanted": bool(recent),
        "small_subs": small_subs,
        "units": youtube_api.quota_used(cfg) - before,
        "ranking": ranking, "summary": summarize(ranking, small_subs),
        "recent": recent_rows,
        "recent_summary": {"videos": len(recent_rows),
                           "small": sum(1 for r in recent_rows if r["small"]),
                           "breakouts": sum(1 for r in recent_rows
                                            if r["breakout"])}}
    data = load(cfg)
    data["checks"][phrase.lower()] = result
    save(cfg, data)
    return result


# ---- display ----------------------------------------------------------------

def fmt_age(days) -> str:
    if days is None:
        return "-"
    if days < 60:
        return f"{days:.0f}d"
    if days < 730:
        return f"{days / 30.4:.0f}mo"
    return f"{days / 365.25:.1f}y"
