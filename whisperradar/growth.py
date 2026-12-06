"""Channel growth from our own daily channel snapshots: subscribers per day
over the window we have. Rising channels get noticed before their videos
look like outliers; not enough snapshots (or a hidden count) is no verdict,
never a guess."""
from __future__ import annotations

MIN_SPAN_DAYS = 0.5          # two snapshots the same hour say nothing


def velocity(snaps: list[dict]) -> dict | None:
    """[{taken_at, subscribers, ...}] oldest first -> {per_day, delta,
    span_days, latest} over subscriber counts, or None."""
    dated = []
    for s in snaps or []:
        when, subs = s.get("taken_at"), s.get("subscribers")
        if not when or subs is None:
            continue
        try:
            import datetime as _dt
            dated.append((_dt.datetime.fromisoformat(when), int(subs)))
        except (ValueError, TypeError):
            continue
    if len(dated) < 2:
        return None
    (t0, s0), (t1, s1) = dated[0], dated[-1]
    span = (t1 - t0).total_seconds() / 86400.0
    if span < MIN_SPAN_DAYS:
        return None
    return {"per_day": (s1 - s0) / span, "delta": s1 - s0,
            "span_days": span, "latest": s1}


def _when(text):
    import datetime as _dt
    try:
        w = _dt.datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return w if w.tzinfo else w.replace(tzinfo=_dt.timezone.utc)


def windows(snaps: list[dict], days=(7, 30)) -> dict | None:
    """Subscriber change over the last 7 and 30 days from daily snapshots:
    {"d7": +12, "d30": None, ...}. A window is None until the snapshots reach
    back that far (a day of slack, since snapshots are taken about 22 hours
    apart at the earliest). None when there are fewer than two snapshots."""
    import datetime as _dt
    pts = sorted(((_when(s.get("taken_at")), s.get("subscribers"))
                  for s in snaps or []
                  if s.get("subscribers") is not None
                  and _when(s.get("taken_at"))), key=lambda p: p[0])
    if len(pts) < 2:
        return None
    t1, s1 = pts[-1]
    out = {}
    for d in days:
        target = t1 - _dt.timedelta(days=d) + _dt.timedelta(days=1)
        older = [p for p in pts[:-1] if p[0] <= target]
        out[f"d{d}"] = (s1 - older[-1][1]) if older else None
    return out
