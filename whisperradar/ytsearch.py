"""Research > Videos > All YouTube: search the whole of YouTube for a topic,
not only the channels you watch.

One search asks YouTube for the most-viewed (or most relevant) videos on a
phrase in a time window, then adds each video's channel size. It costs about
102 API units (100 for the search, 1 each for the video and channel details)
and is saved per own channel under data/video_searches.json, so reopening the
page or filtering it costs nothing.

Each video also gets the vidIQ-style filters: Outlier (views divided by the
channel's usual views, worked out from its recent uploads for the best
channels in the result), Gems (a small channel whose video beat its usual by
5x or more), subscribers, published date, the creator's AI-content label,
channel country and exact match. "Per subscriber" (views divided by the
channel's subscribers) is kept as a cheap second signal.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from pathlib import Path

from . import youtube_api

FILE = "video_searches.json"
KEEP = 12                      # searches kept per own channel
REUSE_HOURS = 24
ORDERS = {"viewCount": "Most viewed", "relevance": "Most relevant",
          "date": "Newest"}
LENGTHS = {"short": (None, 61), "lt5": (62, 300), "5to20": (301, 1200),
           "gt20": (1201, None)}
FEED_DAYS = 30
FEED_KEEP = 4                  # saved feed searches kept besides your own
FEED_TOPICS = 2                # topics searched for the feed
FEED_OUTLIER_CHANNELS = 15
FEED_UNITS = 102 + 2 * FEED_OUTLIER_CHANNELS
OUTLIER_CHANNELS = 30          # channels whose upload list is read (2 units each)
UNITS = 102 + 2 * OUTLIER_CHANNELS
GEM_SUBS = 100_000
GEM_OUTLIER = 5.0


def path(cfg) -> Path:
    return Path(cfg.db_path).parent / FILE


def load(cfg) -> dict:
    try:
        data = json.loads(path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    scopes = data.get("scopes") if isinstance(data, dict) else None
    feeds = data.get("feeds") if isinstance(data, dict) else None
    return {"scopes": scopes if isinstance(scopes, dict) else {},
            "feeds": feeds if isinstance(feeds, dict) else {}}


def save(cfg, data: dict) -> None:
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def clean_phrase(text) -> str:
    return " ".join(str(text or "").split())[:80]


def key_for(query: str, days: int, order: str, lang: str = "",
            region: str = "") -> str:
    q = re.sub(r"[^a-z0-9]+", "-", query.casefold()).strip("-")[:40]
    key = f"{q}.{days}.{order}"
    if lang or region:
        key += f".{lang or '-'}.{region or '-'}"
    return key


LANGS = {"en": "English", "es": "Spanish", "de": "German", "fr": "French",
         "pt": "Portuguese", "it": "Italian", "nl": "Dutch", "sv": "Swedish",
         "pl": "Polish", "tr": "Turkish", "id": "Indonesian", "hi": "Hindi",
         "ar": "Arabic", "ja": "Japanese", "ko": "Korean", "ru": "Russian",
         "": "Any language"}
REGIONS = {"US": "United States", "GB": "United Kingdom", "CA": "Canada",
           "AU": "Australia", "IE": "Ireland", "NZ": "New Zealand",
           "ZA": "South Africa", "IN": "India", "NG": "Nigeria",
           "PH": "Philippines", "DE": "Germany", "FR": "France",
           "ES": "Spain", "MX": "Mexico", "BR": "Brazil", "IT": "Italy",
           "NL": "Netherlands", "SE": "Sweden", "": "Anywhere"}
DEFAULT_PREFS = {"lang": "en", "region": "US"}
_LATIN_LANGS = {"en", "es", "de", "fr", "pt", "it"}


def prefs(cfg, scope) -> dict:
    """The language and region the picked channel's searches are aimed at."""
    saved = _feed_saved(cfg, scope)
    out = dict(DEFAULT_PREFS)
    if saved:
        if saved.get("lang") in LANGS:
            out["lang"] = saved["lang"]
        if saved.get("region") in REGIONS:
            out["region"] = saved["region"]
    return out


def _my_record(cfg, scope) -> dict:
    if not scope:
        return {}
    from . import mychannel
    return mychannel.load(cfg)["channels"].get(str(scope)) or {}


def language_ok(video: dict, lang: str) -> bool:
    """Keep a video for this language. YouTube's own language tag decides when
    the creator set one; otherwise the title's script does (a Hindi or Arabic
    title is not English). Untagged Latin-script titles are kept."""
    if not lang:
        return True
    tag = (video.get("lang") or "").lower()
    if tag:
        return tag.startswith(lang)
    if lang in _LATIN_LANGS:
        letters = [c for c in video.get("title", "") if c.isalpha()]
        if letters:
            foreign = sum(1 for c in letters if ord(c) > 0x024F)
            return foreign / len(letters) < 0.3
    return True


def _when(text):
    if not text:
        return None
    try:
        return _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _details(client, ids: list[str]) -> dict[str, dict]:
    """video_details plus the creator's "altered or synthetic content" label
    (status.containsSyntheticMedia; None when YouTube does not say)."""
    out = {}
    ids = [i for i in dict.fromkeys(ids) if i]
    for n in range(0, len(ids), 50):
        data = client.call("videos", part="snippet,contentDetails,statistics,status",
                           id=",".join(ids[n:n + 50]), maxResults=50)
        for item in data.get("items", []):
            v = youtube_api._video(item)
            if v["video_id"]:
                flag = (item.get("status") or {}).get("containsSyntheticMedia")
                v["ai"] = bool(flag) if flag is not None else None
                sn = item.get("snippet") or {}
                v["lang"] = (sn.get("defaultAudioLanguage")
                             or sn.get("defaultLanguage") or "")
                out[v["video_id"]] = v
    return out


def _channels(client, ids: list[str]) -> dict[str, dict]:
    """{channel_id: {subscribers, country}} - 1 unit per 50 channels."""
    out = {}
    ids = [i for i in dict.fromkeys(ids) if i]
    for n in range(0, len(ids), 50):
        data = client.call("channels", part="statistics,snippet",
                           id=",".join(ids[n:n + 50]))
        for item in data.get("items", []):
            st = item.get("statistics") or {}
            raw = st.get("subscriberCount")
            subs = (None if st.get("hiddenSubscriberCount") or raw is None
                    else int(raw))
            out[item.get("id")] = {
                "subscribers": subs,
                "country": (item.get("snippet") or {}).get("country")}
    return out


def _outliers(client, details: dict, now,
              limit: int = OUTLIER_CHANNELS) -> dict[str, float]:
    """{video_id: views / the channel's usual views} for the videos of the
    channels with the most-viewed results (2 units per channel). A channel
    that cannot be read, or has too few uploads, gets no outlier."""
    from . import outliers
    best: dict[str, int] = {}
    for d in details.values():
        cid = d.get("channel_id")
        if cid:
            best[cid] = max(best.get(cid, 0), d.get("view_count") or 0)
    out = {}
    for cid in sorted(best, key=lambda c: -best[c])[:limit]:
        try:
            ups = youtube_api.channel_uploads(client, cid, 30)
        except youtube_api.ApiError:
            continue
        sib = [{"video_id": u["video_id"], "views": u.get("view_count"),
                "when": _when(u.get("published_at"))} for u in ups]
        for vid, d in details.items():
            if d.get("channel_id") != cid or d.get("view_count") is None:
                continue
            base, _how = outliers.baseline_for(
                {"video_id": vid, "when": _when(d.get("published_at"))}, sib)
            if base:
                out[vid] = round(d["view_count"] / base, 2)
    return out


# ---- the automatic feed ---------------------------------------------------------

def default_topics(own: dict | None, titles: list[str]) -> list[str]:
    """Topics that fit the picked channel: the two phrases that repeat most in
    its own video titles, then its genre if there is room. [] when nothing
    says what it is about."""
    from . import insights
    count: dict[str, int] = {}
    for t in titles:
        for term in insights._terms(t):
            if " " in term:
                count[term] = count.get(term, 0) + 1
    out = []
    for c, term in sorted(((c, t) for t, c in count.items() if c >= 2),
                          reverse=True):
        if not any(term in o or o in term for o in out):
            out.append(term)
        if len(out) >= FEED_TOPICS:
            break
    genre = ((own or {}).get("genre") or "").strip()
    if genre and genre.lower() != "general" and len(out) < FEED_TOPICS:
        out.append(clean_phrase(genre.replace("_", " ")))
    return out[:FEED_TOPICS]


def _feed_saved(cfg, scope) -> dict:
    saved = load(cfg)["feeds"].get(str(scope))
    if isinstance(saved, list):                    # older files: topics only
        saved = {"topics": saved}
    return saved if isinstance(saved, dict) else {}


def feed_topics(cfg, scope, own, titles) -> tuple[list[str], bool]:
    """(topics, edited): the ones you saved for this channel, else defaults."""
    saved = _feed_saved(cfg, scope).get("topics")
    if isinstance(saved, list) and saved:
        return [clean_phrase(t) for t in saved if clean_phrase(t)][:FEED_TOPICS], True
    return default_topics(own, titles), False


def set_feed(cfg, scope, topics: list[str], lang=None, region=None) -> list[str]:
    """Save the feed topics (none = back to the defaults) and, when given,
    the language and region."""
    clean = [clean_phrase(t) for t in topics if clean_phrase(t)][:FEED_TOPICS]
    store = load(cfg)
    cur = dict(_feed_saved(cfg, scope))
    if clean:
        cur["topics"] = clean
    else:
        cur.pop("topics", None)
    if lang is not None and lang in LANGS:
        cur["lang"] = lang
    if region is not None and region in REGIONS:
        cur["region"] = region
    if cur:
        store["feeds"][str(scope)] = cur
    else:
        store["feeds"].pop(str(scope), None)
    save(cfg, store)
    return clean


def set_feed_topics(cfg, scope, topics: list[str]) -> list[str]:
    return set_feed(cfg, scope, topics)


def _pk(cfg, scope) -> dict:
    pr = prefs(cfg, scope)
    return {"lang": pr["lang"], "region": pr["region"]}


def feed_due(cfg, scope, topics, now=None) -> list[str]:
    """Topics whose saved feed search is missing or older than a day."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    due = []
    for t in topics:
        rec = find(cfg, scope, key_for(t, FEED_DAYS, "viewCount", **_pk(cfg, scope)))
        try:
            at = _dt.datetime.strptime(rec["at"], "%Y-%m-%dT%H:%M:%SZ"
                                       ).replace(tzinfo=_dt.timezone.utc)
            fresh = (now - at).total_seconds() < REUSE_HOURS * 3600
        except (TypeError, KeyError, ValueError):
            fresh = False
        if not fresh:
            due.append(t)
    return due


def feed_record(cfg, scope, topics) -> dict | None:
    """The saved feed searches for these topics merged into one record."""
    recs = [r for r in (find(cfg, scope, key_for(t, FEED_DAYS, "viewCount",
                                                 **_pk(cfg, scope)))
                        for t in topics) if r]
    if not recs:
        return None
    seen, merged = set(), []
    for r in recs:
        for v in r["results"]:
            if v["video_id"] not in seen:
                seen.add(v["video_id"])
                merged.append(v)
    return {"key": "feed", "query": " + ".join(r["query"] for r in recs),
            "days": FEED_DAYS, "order": "viewCount",
            "at": max(r["at"] for r in recs), "results": merged, "feed": True}


def searches(cfg, scope, include_feed: bool = False) -> list[dict]:
    """Saved searches for one own channel (0 = all), newest first. The
    automatic feed's searches are left out unless include_feed."""
    items = load(cfg)["scopes"].get(str(scope), [])
    items = [s for s in items if include_feed or not s.get("feed")]
    return sorted(items, key=lambda s: s.get("at", ""), reverse=True)


def find(cfg, scope, key: str):
    return next((s for s in searches(cfg, scope, True) if s["key"] == key), None)


def run(cfg, client, scope, query: str, days: int = 30,
        order: str = "viewCount", now=None, feed: bool = False,
        outlier_channels: int = OUTLIER_CHANNELS, lang: str = "",
        region: str = "") -> dict:
    """Search YouTube, save and return the record. A fresh identical search
    (under a day old) is returned without calling the API."""
    query = clean_phrase(query)
    if not query:
        raise youtube_api.ApiError("Type a topic or phrase to search for.")
    days = max(1, min(int(days), 365))
    order = order if order in ORDERS else "viewCount"
    now = now or _dt.datetime.now(_dt.timezone.utc)
    lang = lang if lang in LANGS else ""
    region = region if region in REGIONS else ""
    key = key_for(query, days, order, lang, region)
    old = find(cfg, scope, key)
    if old:
        try:
            at = _dt.datetime.strptime(old["at"], "%Y-%m-%dT%H:%M:%SZ"
                                       ).replace(tzinfo=_dt.timezone.utc)
            if (now - at).total_seconds() < REUSE_HOURS * 3600:
                return {**old, "reused": True}
        except (KeyError, ValueError):
            pass
    after = (now - _dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {"part": "snippet", "q": query, "type": "video", "order": order,
              "maxResults": 50}
    if lang:
        params["relevanceLanguage"] = lang
    if region:
        params["regionCode"] = region
    if order != "date" or days < 365:
        params["publishedAfter"] = after
    data = client.call("search", **params)
    names = {}
    for item in data.get("items", []):
        vid = (item.get("id") or {}).get("videoId")
        if vid:
            names[vid] = (item.get("snippet") or {}).get("channelTitle", "")
    details = _details(client, list(names))
    kept = {v: d for v, d in details.items() if language_ok(d, lang)}
    dropped = len(details) - len(kept)
    details = kept
    info = _channels(client, [d["channel_id"] for d in details.values()
                              if d.get("channel_id")])
    outl = _outliers(client, details, now, outlier_channels)
    results = []
    for vid, d in details.items():
        views = d.get("view_count")
        when = _when(d.get("published_at"))
        hours = (max((now - when).total_seconds() / 3600.0, 1.0)
                 if when else None)
        age = (now - when).total_seconds() / 86400.0 if when else None
        ch = info.get(d.get("channel_id")) or {}
        n = ch.get("subscribers")
        results.append({
            "video_id": vid, "title": d.get("title", ""),
            "channel_id": d.get("channel_id", ""),
            "channel_name": names.get(vid, ""), "subscribers": n,
            "country": ch.get("country"), "ai": d.get("ai"),
            "views": views, "duration": d.get("duration"),
            "published_at": d.get("published_at"),
            "age_days": round(age, 2) if age is not None else None,
            "vph": (round(views / hours, 1)
                    if views is not None and hours else None),
            "per_sub": (round(views / n, 2)
                        if views is not None and n else None),
            "outlier": outl.get(vid),
            "url": f"https://www.youtube.com/watch?v={vid}",
            "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"})
    rec = {"key": key, "query": query, "days": days, "order": order,
           "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "units": 102 + 2 * outlier_channels, "feed": feed,
           "lang": lang, "region": region, "dropped": dropped,
           "results": results}
    store = load(cfg)
    kept = [s for s in store["scopes"].get(str(scope), []) if s["key"] != key]
    kept.append(rec)
    kept.sort(key=lambda s: s.get("at", ""), reverse=True)
    mine = [s for s in kept if not s.get("feed")][:KEEP]
    auto = [s for s in kept if s.get("feed")][:FEED_KEEP]
    store["scopes"][str(scope)] = sorted(mine + auto, key=lambda s: s.get("at", ""),
                                         reverse=True)
    save(cfg, store)
    return rec


SORTS = {"views": "Views", "outlier": "Outlier", "vph": "Views / hour",
         "per_sub": "Per subscriber", "recent": "Newest"}
SUBS = {"u1000": ("Under 1K", None, 1_000), "u10000": ("Under 10K", None, 10_000),
        "u100000": ("Under 100K", None, 100_000),
        "u1000000": ("Under 1M", None, 1_000_000),
        "o100000": ("Over 100K", 100_000, None),
        "o1000000": ("Over 1M", 1_000_000, None)}


def filter_sort(results, min_views=0, min_vph=0.0, subs="", length="",
                min_outlier=0.0, min_per_sub=0.0, sort="views", q="", gems=False,
                pub_days=0, ai="", country="", exact_phrase=""):
    """Filters for the saved results; no API."""
    lo, hi = LENGTHS.get(length, (None, None))
    s_lo, s_hi = (SUBS[subs][1], SUBS[subs][2]) if subs in SUBS else (None, None)
    q = (q or "").casefold()
    exact = " ".join((exact_phrase or "").casefold().split())
    out = []
    for r in results:
        if (r.get("views") or 0) < min_views:
            continue
        if min_vph and (r.get("vph") or 0) < min_vph:
            continue
        n = r.get("subscribers")
        if (s_lo is not None or s_hi is not None) and n is None:
            continue
        if s_lo is not None and n < s_lo:
            continue
        if s_hi is not None and n >= s_hi:
            continue
        if min_per_sub and (r.get("per_sub") or 0) < min_per_sub:
            continue
        if min_outlier and (r.get("outlier") or 0) < min_outlier:
            continue
        if gems:
            score = r["outlier"] if r.get("outlier") is not None \
                else r.get("per_sub")
            if n is None or n >= GEM_SUBS or (score or 0) < GEM_OUTLIER:
                continue
        if pub_days and (r.get("age_days") is None
                         or r["age_days"] > pub_days):
            continue
        if ai == "yes" and r.get("ai") is not True:
            continue
        if ai == "no" and r.get("ai") is True:
            continue
        if country and r.get("country") != country:
            continue
        if exact and exact not in " ".join(
                (r.get("title", "")).casefold().split()):
            continue
        if length:
            d = r.get("duration")
            if d is None or (lo is not None and d < lo) \
                    or (hi is not None and d > hi):
                continue
        if q and q not in (r.get("title", "") + " "
                           + r.get("channel_name", "")).casefold():
            continue
        out.append(r)
    keys = {"views": lambda r: -(r.get("views") or 0),
            "outlier": lambda r: -(r.get("outlier") or 0),
            "vph": lambda r: -(r.get("vph") or 0),
            "per_sub": lambda r: -(r.get("per_sub") or 0),
            "recent": lambda r: (r.get("age_days")
                                 if r.get("age_days") is not None else 1e9)}
    out.sort(key=keys.get(sort, keys["views"]))
    return out


def find_phrase(cfg, scope, phrase: str):
    """The newest saved search for exactly this phrase, any window."""
    want = clean_phrase(phrase).casefold()
    return next((s for s in searches(cfg, scope)
                 if s["query"].casefold() == want), None)


def keywords(results: list[dict], min_per_sub: float = 3.0) -> list[dict]:
    """Words and pairs that recur in the videos that outran their channel's
    size, compared with all the videos found (see insights.keywords). A search
    holds at most 50 videos, so the thresholds are lower than for a channel
    list and the result is a hint, not a statistic."""
    from . import insights
    items = [{"title": r.get("title", ""),
              "multiplier": (r["outlier"] if r.get("outlier") is not None
                             else (r.get("per_sub") or 0)),
              "is_short": bool(r.get("duration") and r["duration"] <= 61)}
             for r in results]
    return insights.keywords(items, min_multiplier=min_per_sub, top=12,
                             min_out=2, min_all=3)
