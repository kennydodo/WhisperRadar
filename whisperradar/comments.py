"""Comment mining: read the comments under a video and turn them into things
to make next.

Asks the YouTube Data API (your key) for the top-level comments of one video:
1 unit per page of up to 100 comments, plus 1 unit for the title. Nothing here
calls an AI: the sorting is plain word matching, so it finds what people ask,
what they request and which words they repeat, and says so. A finished fetch
is saved on this computer (data/comment_analyses.json) and shown again for a
day, so looking again is free.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from collections import Counter
from pathlib import Path

from . import youtube_api

FILE = "comment_analyses.json"
KEEP = 20                     # videos kept on disk, newest first
REUSE_HOURS = 24
PAGE_SIZE = 100
MAX_PAGES = 5
DEFAULT_PAGES = 2
MAX_TEXT = 500                # characters kept per comment
KEEP_COMMENTS = 500           # comments kept per video on disk
SHOW = 8                      # rows per list on the page

_STOP = set("""a about after all also am an and any are as at be been but by can
could did do does for from get got had has have he her him his how i if in into
is it its just me more my no not of on one or our out she so some than that the
their them then there these they this to too up us was we were what when which
who will with would you your youre im dont thats cant ive id ill it's i'm
don't that's can't video videos channel really very much like""".split())
_WORD = re.compile(r"[a-z][a-z'$]+|\d[\d,.]*")
_QUESTION_START = re.compile(
    r"^(how|why|what|when|where|which|who|can|could|should|would|is|are|do|"
    r"does|did|will)\b", re.I)
_REQUEST = re.compile(
    r"(make|do|create|post|upload|cover|explain|show) (a |an |the |another |more |us )?"
    r"(video|part|episode|series|one)|part (2|two|3|three)|next video|"
    r"please (do|make|cover|explain|talk)|can you (do|make|cover|explain|talk)|"
    r"i('d| would) (love|like) (to see|a|you)|you should (do|make|cover)|"
    r"would love (to see|a)|more (videos )?(like|about|on)", re.I)


# ---- storage ----------------------------------------------------------------

def path(cfg) -> Path:
    return Path(cfg.db_path).parent / FILE


def load(cfg) -> dict:
    try:
        data = json.loads(path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    vids = data.get("videos") if isinstance(data, dict) else None
    return {"videos": vids if isinstance(vids, dict) else {}}


def save(cfg, data: dict) -> None:
    vids = data.get("videos") or {}
    newest = sorted(vids.items(), key=lambda kv: kv[1].get("at", ""),
                    reverse=True)[:KEEP]
    out = {"videos": dict(newest)}
    p = path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    tmp.replace(p)


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _stamp(now) -> str:
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def fresh(data: dict, video_id: str, now, hours: int = REUSE_HOURS):
    rec = (data.get("videos") or {}).get(video_id)
    if not rec:
        return None
    try:
        when = _dt.datetime.fromisoformat(rec["at"].replace("Z", "+00:00"))
    except (KeyError, ValueError, AttributeError):
        return None
    return rec if now - when <= _dt.timedelta(hours=hours) else None


def saved(data: dict, video_id: str):
    return (data.get("videos") or {}).get(video_id)


def recent(data: dict, limit: int = 8) -> list[dict]:
    items = sorted((data.get("videos") or {}).values(),
                   key=lambda r: r.get("at", ""), reverse=True)
    return [{"video_id": r["video_id"], "title": r.get("title") or r["video_id"]}
            for r in items[:limit] if r.get("video_id")]


def estimate_units(pages: int) -> int:
    return max(1, int(pages)) + 1          # comment pages + the title lookup


# ---- fetching ---------------------------------------------------------------

def _comment(item: dict) -> dict | None:
    top = (item.get("snippet") or {}).get("topLevelComment") or {}
    sn = top.get("snippet") or {}
    text = " ".join(str(sn.get("textOriginal") or sn.get("textDisplay")
                        or "").split())
    if not text:
        return None
    return {"id": top.get("id") or item.get("id"),
            "author": sn.get("authorDisplayName") or "",
            "text": text[:MAX_TEXT],
            "likes": int(sn.get("likeCount") or 0),
            "replies": int((item.get("snippet") or {}).get("totalReplyCount")
                           or 0),
            "at": sn.get("publishedAt")}


def fetch(cfg, client, video_id: str, pages: int = DEFAULT_PAGES,
          now=None) -> dict:
    """Read the comments, analyse them, save and return the record. Raises
    youtube_api.ApiError (comments turned off, quota, no key...)."""
    now = now or _now()
    pages = min(max(1, int(pages)), MAX_PAGES)
    units = 0
    title = ""
    info = youtube_api.video_details(client, [video_id]).get(video_id)
    units += 1
    if info:
        title = info.get("title", "")
    comments, token = [], None
    for _ in range(pages):
        data = client.call("commentThreads", part="snippet", videoId=video_id,
                           maxResults=PAGE_SIZE, order="relevance",
                           textFormat="plainText", pageToken=token)
        units += 1
        comments += [c for c in map(_comment, data.get("items") or []) if c]
        token = data.get("nextPageToken")
        if not token:
            break
    comments = comments[:KEEP_COMMENTS]
    rec = {"video_id": video_id, "title": title, "at": _stamp(now),
           "units": units, "comments": comments,
           "analysis": analyze(comments)}
    store = load(cfg)
    store["videos"][video_id] = rec
    save(cfg, store)
    return rec


# ---- analysis ---------------------------------------------------------------

def _clip(text: str, n: int = 160) -> str:
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def is_question(text: str) -> bool:
    t = text.strip()
    return "?" in t or bool(_QUESTION_START.match(t))


def is_request(text: str) -> bool:
    return bool(_REQUEST.search(text))


def _tokens(text: str) -> list[str]:
    return [w.strip(".,'") for w in _WORD.findall(text.lower())]


def phrases(comments: list[dict], top: int = 12) -> list[dict]:
    """Words and two-word phrases that several different comments use."""
    seen: dict[str, set] = {}
    for n, c in enumerate(comments):
        toks = [w for w in _tokens(c["text"]) if w]
        keep = {w for w in toks if w not in _STOP and len(w) > 2
                and not w[0].isdigit()}
        for a, b in zip(toks, toks[1:]):
            if a not in _STOP and b not in _STOP and len(a) > 2 and len(b) > 2:
                keep.add(a + " " + b)
        for term in keep:
            seen.setdefault(term, set()).add(n)
    rows = [(t, len(ids)) for t, ids in seen.items() if len(ids) >= 2]
    # a two-word phrase hides its own words when it is as common as they are
    two = {t: n for t, n in rows if " " in t}
    rows = [(t, n) for t, n in rows
            if " " in t or not any(t in p.split() and pn >= n
                                   for p, pn in two.items())]
    rows.sort(key=lambda r: (-r[1], -len(r[0])))
    return [{"term": t, "comments": n} for t, n in rows[:top]]


def analyze(comments: list[dict]) -> dict:
    by_likes = sorted(comments, key=lambda c: (-c["likes"], -len(c["text"])))
    questions = [c for c in by_likes if is_question(c["text"])]
    requests = [c for c in by_likes if is_request(c["text"])]
    ideas, taken = [], set()
    for kind, group in (("request", requests), ("question", questions)):
        for c in group:
            key = c["text"].lower()[:60]
            if key in taken:
                continue
            taken.add(key)
            ideas.append({"kind": kind, "text": _clip(c["text"]),
                          "likes": c["likes"], "author": c["author"]})
    return {"count": len(comments),
            "questions": len(questions), "requests": len(requests),
            "top": [{"text": _clip(c["text"], 240), "likes": c["likes"],
                     "author": c["author"], "replies": c["replies"]}
                    for c in by_likes[:SHOW] if c["likes"] or c["replies"]],
            "phrases": phrases(comments),
            "ideas": ideas[:SHOW * 2]}
