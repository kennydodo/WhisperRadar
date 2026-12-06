"""Competitor check: rows, verdict, cost, saving and the two routes.
No network: a fake HTTP layer answers the YouTube Data API calls."""
import datetime as dt
import os
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from whisperradar import competitors, youtube_api  # noqa: E402

NOW = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.timezone.utc)


def iso(days_ago, now=NOW):
    return (now - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Cfg:
    def __init__(self, tmp):
        self.db_path = str(Path(tmp) / "wr.db")


# channel -> (name, subscribers or None for hidden)
CHANNELS = {"UCbig": ("Big Money", 2_000_000), "UCs1": ("Small One", 4000),
            "UCs2": ("Small Two", 8000), "UChid": ("Hidden Subs", None),
            "UCs3": ("Small Three", 1200)}
# video -> (channel, views, days_ago, seconds)
VIDEOS = {"v1": ("UCbig", 500_000, 900, 600), "v2": ("UCs1", 20_000, 40, 600),
          "v3": ("UCs2", 3000, 200, 30), "v4": ("UChid", 7000, 10, 600),
          "v6": ("UCs3", 9000, 12, 600)}
RANKING = ["v1", "v2", "v3", "v4", "vgone"]          # vgone has no details
RECENT = ["v6", "v2"]


class FakeYouTube:
    def __init__(self):
        self.calls = []

    def __call__(self, url):
        parsed = urllib.parse.urlparse(url)
        res = parsed.path.rsplit("/", 1)[-1]
        q = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        self.calls.append((res, q))
        if res == "search":
            ids = RECENT if q.get("order") == "viewCount" else RANKING
            if q.get("order") == "viewCount":
                assert "publishedAfter" in q
            return {"items": [{"id": {"videoId": v}, "snippet": {
                "channelId": VIDEOS.get(v, ("UCbig",))[0],
                "title": "search title " + v,
                "channelTitle": CHANNELS[VIDEOS.get(v, ("UCbig",))[0]][0]}}
                for v in ids]}
        if res == "videos":
            items = []
            for v in q["id"].split(","):
                if v in VIDEOS:
                    cid, views, days, secs = VIDEOS[v]
                    items.append({"id": v, "snippet": {
                        "title": "title " + v, "channelId": cid,
                        "publishedAt": iso(days)},
                        "contentDetails": {"duration": f"PT{secs // 60}M{secs % 60}S"},
                        "statistics": {"viewCount": str(views)}})
            return {"items": items}
        if res == "channels":
            items = []
            for cid in q["id"].split(","):
                if cid in CHANNELS:
                    subs = CHANNELS[cid][1]
                    st = {"viewCount": "1", "videoCount": "5"}
                    if subs is None:
                        st["hiddenSubscriberCount"] = True
                    else:
                        st["subscriberCount"] = str(subs)
                    items.append({"id": cid, "statistics": st})
            return {"items": items}
        raise AssertionError("unexpected call " + url)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Cfg(self.tmp.name)
        self._env = os.environ.get(youtube_api.ENV_KEY)
        os.environ[youtube_api.ENV_KEY] = "K" * 30
        self.addCleanup(self._restore)
        self.http = FakeYouTube()
        self.client = youtube_api.Client(self.cfg, http=self.http)

    def _restore(self):
        if self._env is None:
            os.environ.pop(youtube_api.ENV_KEY, None)
        else:
            os.environ[youtube_api.ENV_KEY] = self._env
        self.tmp.cleanup()


class CheckTests(Base):
    def test_rows_flags_and_ranks(self):
        res = competitors.check(self.cfg, self.client, "  pov  boss ", now=NOW)
        self.assertEqual(res["phrase"], "pov boss")
        rows = {r["video_id"]: r for r in res["ranking"]}
        self.assertEqual([r["rank"] for r in res["ranking"]], [1, 2, 3, 4])   # vgone dropped
        self.assertNotIn("vgone", rows)
        self.assertFalse(rows["v1"]["small"])
        self.assertTrue(rows["v2"]["small"] and rows["v2"]["breakout"])
        self.assertEqual(rows["v2"]["per_sub"], 5.0)
        self.assertEqual(rows["v2"]["age_days"], 40.0)
        self.assertTrue(rows["v3"]["small"] and not rows["v3"]["breakout"])   # 0.4 views per sub
        self.assertTrue(rows["v3"]["short"])
        self.assertIsNone(rows["v4"]["subscribers"])                          # hidden, not 0
        self.assertFalse(rows["v4"]["small"])
        self.assertIsNone(rows["v4"]["per_sub"])
        self.assertTrue(rows["v2"]["thumb"].endswith("/v2/mqdefault.jpg"))

    def test_cost_with_and_without_recent_breakouts(self):
        one = competitors.check(self.cfg, self.client, "a phrase", now=NOW)
        self.assertEqual(one["units"], 102)                  # search + videos + channels
        self.assertEqual(one["recent"], [])
        self.assertEqual(sum(1 for c in self.http.calls if c[0] == "search"), 1)
        two = competitors.check(self.cfg, self.client, "other phrase", recent=True, now=NOW)
        self.assertEqual(two["units"], 202)
        self.assertEqual([r["video_id"] for r in two["recent"]], ["v6", "v2"])
        self.assertEqual(two["recent_summary"], {"videos": 2, "small": 2, "breakouts": 2})
        self.assertLessEqual(202, competitors.estimate_units(True))
        self.assertEqual((competitors.estimate_units(False), competitors.estimate_units(True)), (104, 204))

    def test_result_is_saved_and_reused_for_a_day(self):
        competitors.check(self.cfg, self.client, "Pov Boss", recent=True, now=NOW)
        data = competitors.load(self.cfg)
        self.assertEqual(competitors.recent_phrases(data), ["Pov Boss"])
        self.assertIsNotNone(competitors.saved(data, "pov boss"))             # case-insensitive
        self.assertIsNotNone(competitors.fresh(data, "pov boss", True, NOW + dt.timedelta(hours=23)))
        self.assertIsNone(competitors.fresh(data, "pov boss", True, NOW + dt.timedelta(hours=25)))
        competitors.check(self.cfg, self.client, "plain", recent=False, now=NOW)
        plain = competitors.load(self.cfg)
        self.assertIsNotNone(competitors.fresh(plain, "plain", False, NOW))
        self.assertIsNone(competitors.fresh(plain, "plain", True, NOW))       # lacks the recent list

    def test_blank_phrase_and_no_results(self):
        with self.assertRaises(youtube_api.ApiError):
            competitors.check(self.cfg, self.client, "   ", now=NOW)
        with mock.patch.object(competitors, "_search", return_value=[]):
            res = competitors.check(self.cfg, self.client, "nothing", now=NOW)
        self.assertEqual(res["summary"]["label"], "no data")
        self.assertEqual(res["ranking"], [])


class VerdictTests(unittest.TestCase):
    def rows(self, flags):
        return [{"small": s, "breakout": b, "views": 1000, "subscribers": 5, "age_days": 30}
                for s, b in flags]

    def test_open_contested_locked(self):
        self.assertEqual(competitors.summarize(self.rows([(True, False)] * 3 + [(False, False)] * 7))["label"], "open")
        self.assertEqual(competitors.summarize(self.rows([(True, False)] + [(False, False)] * 9))["label"], "contested")
        self.assertEqual(competitors.summarize(self.rows([(False, False)] * 10))["label"], "locked")
        self.assertEqual(competitors.summarize([])["label"], "no data")

    def test_breakouts_below_the_top_ten_still_count(self):
        rows = self.rows([(False, False)] * 10 + [(True, True)] * 3)
        self.assertEqual(competitors.summarize(rows)["label"], "open")

    def test_age_text(self):
        self.assertEqual(competitors.fmt_age(None), "-")
        self.assertEqual(competitors.fmt_age(12.4), "12d")
        self.assertEqual(competitors.fmt_age(90), "3mo")
        self.assertEqual(competitors.fmt_age(900), "2.5y")


class RouteTests(Base):
    def setUp(self):
        super().setUp()
        from flask import Flask
        from whisperradar import competitor_routes
        self.app = Flask(__name__, template_folder=str(ROOT / "whisperradar" / "templates"))
        competitor_routes.register(self.app, self.cfg)
        self.client_web = self.app.test_client()

    def post(self, **form):
        return self.client_web.post("/research/competitors/run", data=form)

    def test_run_saves_then_shows_the_saved_check_without_the_api(self):
        with mock.patch.object(youtube_api, "_default_http", self.http):
            r = self.post(phrase="pov boss", recent="1")
            calls = len(self.http.calls)
            again = self.post(phrase="POV Boss", recent="1")
        self.assertIn("comp=pov%20boss", r.headers["Location"])
        self.assertIn("API%20units%20used", r.headers["Location"])
        self.assertIn("no%20API%20units%20used", again.headers["Location"])
        self.assertEqual(len(self.http.calls), calls)                        # nothing new was fetched

    def test_inspector_button_posts_demand_and_keeps_it_in_the_redirect(self):
        with mock.patch.object(youtube_api, "_default_http", self.http):
            r = self.post(demand="pov boss", recent="1")
        self.assertIn("comp=pov%20boss", r.headers["Location"])
        self.assertIn("demand=pov%20boss", r.headers["Location"])

    def test_refresh_calls_the_api_again(self):
        with mock.patch.object(youtube_api, "_default_http", self.http):
            self.post(phrase="pov boss")
            before = len(self.http.calls)
            self.post(phrase="pov boss", refresh="1")
        self.assertGreater(len(self.http.calls), before)

    def test_guards(self):
        self.assertIn("error=", self.post(phrase="  ").headers["Location"])
        with mock.patch.object(youtube_api, "quota_left", return_value=50):
            r = self.post(phrase="pov boss")
        self.assertIn("only%2050%20are%20left", r.headers["Location"].replace("+", "%20"))
        os.environ.pop(youtube_api.ENV_KEY, None)
        r = self.post(phrase="pov boss")
        self.assertIn("error=", r.headers["Location"])
        self.assertEqual(self.http.calls, [])

    def test_partial_shows_the_saved_result_and_never_calls_the_api(self):
        from flask import render_template
        with mock.patch.object(youtube_api, "_default_http", self.http):
            self.post(phrase="pov boss", recent="1")
        n = len(self.http.calls)
        with self.app.test_request_context("/research?tab=keywords&comp=pov+boss"):
            html = render_template("_competitors.html")
        self.assertIn("Competitor check", html)
        self.assertIn("contested", html)                    # 2 small channels in the top 4, 1 breakout
        self.assertIn("title v2", html)
        self.assertIn("breakout", html)
        self.assertIn("Recent breakouts", html)
        self.assertIn("hidden", html)                       # the channel that hides its subscribers
        with self.app.test_request_context("/research?tab=keywords&comp=never+checked"):
            empty = render_template("_competitors.html")
        self.assertIn("Nothing saved", empty)
        self.assertEqual(len(self.http.calls), n)


if __name__ == "__main__":
    unittest.main()
