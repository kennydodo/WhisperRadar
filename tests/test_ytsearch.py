"""All-YouTube video search (fake API, no network)."""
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

from whisperradar import db, youtube_api, ytsearch  # noqa: E402

NOW = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.timezone.utc)


def iso(days):
    return (NOW - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# id -> (title, channel id, channel title, views, days old, seconds, subs)
VIDS = {"a1": ("Small win", "UC" + "a" * 22, "Small Ch", 5000, 5, 600, 500),
        "b2": ("Big channel", "UC" + "b" * 22, "Big Ch", 90000, 10, 900, 2_000_000),
        "c3": ("Quick one", "UC" + "c" * 22, "Short Ch", 300, 2, 40, 1000)}


# the small channel has six older videos of ~500 views: its 5000-view video is a 10x outlier
HISTORY = {"UC" + "a" * 22: [f"h{i}" for i in range(6)]}
COUNTRY = {"UC" + "a" * 22: "US", "UC" + "b" * 22: "GB"}


class Fake:
    def __init__(self):
        self.calls = []

    def __call__(self, url):
        p = urllib.parse.urlparse(url)
        res = p.path.rsplit("/", 1)[-1]
        q = {k: v[0] for k, v in urllib.parse.parse_qs(p.query).items()}
        self.calls.append((res, q))
        if res == "search":
            return {"items": [{"id": {"videoId": i}, "snippet": {"channelTitle": v[2]}}
                              for i, v in VIDS.items()]}
        if res == "videos":
            hist = [i for i in q["id"].split(",") if i.startswith("h")]
            extra = [{"id": i, "snippet": {"title": "old", "channelId": "UC" + "a" * 22,
                                           "publishedAt": iso(60 + 10 * int(i[1:]))},
                      "contentDetails": {"duration": "PT5M"},
                      "statistics": {"viewCount": "500"}} for i in hist]
            return {"items": extra + [{"id": i, "snippet": {"title": v[0], "channelId": v[1],
                                                    "publishedAt": iso(v[4])},
                               "contentDetails": {"duration": f"PT{v[5] // 60}M{v[5] % 60}S"},
                               "statistics": {"viewCount": str(v[3])},
                               "status": ({"containsSyntheticMedia": True}
                                          if i == "c3" else {})}
                              for i, v in VIDS.items() if i in q["id"].split(",")]}
        if res == "playlistItems":
            cid = "UC" + q["playlistId"][2:]
            return {"items": [{"contentDetails": {"videoId": u}}
                              for u in HISTORY.get(cid, [])]}
        if res == "channels":
            subs = {v[1]: v[6] for v in VIDS.values()}
            return {"items": [{"id": c, "statistics": {"subscriberCount": str(subs[c])},
                               "snippet": {"country": COUNTRY.get(c)}}
                              for c in q["id"].split(",") if c in subs]}
        raise AssertionError(res)


class Cfg:
    def __init__(self, tmp):
        self.db_path = str(Path(tmp) / "wr.db")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Cfg(self.tmp.name)
        self._env = os.environ.get(youtube_api.ENV_KEY)
        os.environ[youtube_api.ENV_KEY] = "K" * 30
        self.http = Fake()
        self.client = youtube_api.Client(self.cfg, http=self.http)

    def tearDown(self):
        if self._env is None:
            os.environ.pop(youtube_api.ENV_KEY, None)
        else:
            os.environ[youtube_api.ENV_KEY] = self._env
        self.tmp.cleanup()


class SearchTests(Base):
    def test_search_adds_channel_size_and_is_saved_per_channel(self):
        rec = ytsearch.run(self.cfg, self.client, 3, "pov retired", 30, now=NOW)
        by = {r["video_id"]: r for r in rec["results"]}
        self.assertEqual(by["a1"]["subscribers"], 500)
        self.assertAlmostEqual(by["a1"]["per_sub"], 10.0)
        self.assertAlmostEqual(by["a1"]["vph"], 5000 / (5 * 24), places=1)
        calls = [c[0] for c in self.http.calls]
        self.assertEqual(calls[:3], ["search", "videos", "channels"])
        self.assertIn("playlistItems", calls)                      # outlier history, 2 units per channel
        self.assertEqual(self.http.calls[0][1]["order"], "viewCount")
        self.assertIn("publishedAfter", self.http.calls[0][1])
        self.assertEqual(len(ytsearch.searches(self.cfg, 3)), 1)
        self.assertEqual(ytsearch.searches(self.cfg, 4), [])      # another channel sees none

    def test_same_search_within_a_day_is_free_but_a_new_day_searches_again(self):
        ytsearch.run(self.cfg, self.client, 3, "pov retired", 30, now=NOW)
        n = len(self.http.calls)
        again = ytsearch.run(self.cfg, self.client, 3, "  POV   retired ", 30,
                             now=NOW + dt.timedelta(hours=3))
        self.assertTrue(again["reused"])
        self.assertEqual(len(self.http.calls), n)
        ytsearch.run(self.cfg, self.client, 3, "pov retired", 30, now=NOW + dt.timedelta(days=2))
        self.assertGreater(len(self.http.calls), n)
        self.assertEqual(len(ytsearch.searches(self.cfg, 3)), 1)  # replaced, not duplicated

    def test_empty_phrase_is_refused_without_calling(self):
        with self.assertRaises(youtube_api.ApiError):
            ytsearch.run(self.cfg, self.client, 0, "   ")
        self.assertEqual(self.http.calls, [])

    def test_filters_and_sorting(self):
        rec = ytsearch.run(self.cfg, self.client, 0, "x", 30, now=NOW)
        res = rec["results"]
        ids = lambda **kw: [r["video_id"] for r in ytsearch.filter_sort(res, **kw)]
        self.assertEqual(ids(), ["b2", "a1", "c3"])                       # by views
        self.assertEqual(ids(subs="u100000"), ["a1", "c3"])              # small channels only
        self.assertEqual(ids(sort="per_sub"), ["a1", "c3", "b2"])
        self.assertEqual(ids(length="short"), ["c3"])
        self.assertEqual(ids(min_per_sub=5), ["a1"])
        self.assertEqual(ids(min_views=10000), ["b2"])
        self.assertEqual(ids(q="big"), ["b2"])


class KeywordTests(unittest.TestCase):
    def test_words_that_repeat_in_the_winners_come_out_with_a_lift(self):
        win = [{"title": f"pov you retired early story {i}", "per_sub": 8.0, "duration": 600} for i in range(3)]
        rest = [{"title": f"market news update {i}", "per_sub": 0.2, "duration": 600} for i in range(6)]
        rows = ytsearch.keywords(win + rest)
        terms = [r["term"] for r in rows]
        self.assertIn("retired", terms)
        self.assertTrue(all(r["lift"] >= 1.3 for r in rows))
        self.assertEqual(ytsearch.keywords(rest), [])             # no winners, no pattern

    def test_find_phrase_ignores_case_and_spacing(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Cfg(tmp)
            os.environ[youtube_api.ENV_KEY] = "K" * 30
            ytsearch.run(cfg, youtube_api.Client(cfg, http=Fake()), 0, "Pov  Retired", 30, now=NOW)
            self.assertIsNotNone(ytsearch.find_phrase(cfg, 0, "pov retired"))
            self.assertIsNone(ytsearch.find_phrase(cfg, 0, "other"))


class RouteTests(Base):
    def setUp(self):
        super().setUp()
        from whisperradar.config import load_config
        from whisperradar.webapp import create_app
        self.cfg = load_config(ROOT / "config.yaml")
        self.cfg.db_path = Path(self.tmp.name) / "wr.db"
        self.cfg.studio_dir = Path(self.tmp.name) / "studio"
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        self.own = db.create_own_channel(conn, "Cash Instinct")
        conn.execute("UPDATE own_channels SET genre = 'Finance' WHERE id = ?", (self.own,))
        conn.commit()
        conn.close()
        self.web = create_app(self.cfg).test_client()
        p = mock.patch.object(youtube_api, "_default_http", self.http)
        p.start()
        self.addCleanup(p.stop)
        from whisperradar import ytsearch_routes
        ytsearch_routes._tried.clear()

    def test_feed_loads_itself_from_the_channel_niche_and_is_reused(self):
        html = self.web.get(f"/research?tab=videos&src=youtube&scope={self.own}").get_data(as_text=True)
        self.assertEqual(self.http.calls[0][0], "search")
        self.assertEqual(self.http.calls[0][1]["q"], "Finance")
        self.assertIn("Small win", html)                       # no search typed, videos shown
        self.assertIn("Feed for this channel", html)
        n = len(self.http.calls)
        html = self.web.get(f"/research?tab=videos&src=youtube&scope={self.own}").get_data(as_text=True)
        self.assertEqual(len(self.http.calls), n)              # a day's reuse: no new calls
        self.assertIn("Small win", html)

    def test_feed_topics_can_be_edited_and_reset(self):
        r = self.web.post("/research/search/feed", data={"topic1": "retire early", "topic2": "index funds", "scope": str(self.own)})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(ytsearch.load(self.cfg)["feeds"][str(self.own)]["topics"], ["retire early", "index funds"])
        self.web.get(f"/research?tab=videos&src=youtube&scope={self.own}")
        qs = [c[1]["q"] for c in self.http.calls if c[0] == "search"]
        self.assertEqual(sorted(qs), ["index funds", "retire early"])
        self.web.post("/research/search/feed", data={"topic1": "", "topic2": "", "scope": str(self.own)})
        self.assertNotIn(str(self.own), ytsearch.load(self.cfg)["feeds"])

    def test_feed_does_not_crowd_out_your_searches(self):
        self.web.get(f"/research?tab=videos&src=youtube&scope={self.own}")
        self.assertEqual(ytsearch.searches(self.cfg, self.own), [])
        self.assertEqual(len(ytsearch.searches(self.cfg, self.own, True)), 1)

    def test_default_topics_use_own_titles_then_genre(self):
        titles = ["8 money habits that make you rich", "7 money habits of calm people",
                  "money habits I kept", "market news"]
        got = ytsearch.default_topics({"genre": "Finance"}, titles)
        self.assertEqual(got[0], "money habits")                # the phrase repeating in own titles
        self.assertLessEqual(len(got), 2)
        self.assertEqual(ytsearch.default_topics({"genre": "Finance"}, []), ["Finance"])
        self.assertEqual(ytsearch.default_topics({"genre": "general"}, []), [])

    def test_feed_aims_at_language_and_region_and_drops_other_languages(self):
        self.web.get(f"/research?tab=videos&src=youtube&scope={self.own}")
        q = [c[1] for c in self.http.calls if c[0] == "search"][0]
        self.assertEqual((q["relevanceLanguage"], q["regionCode"]), ("en", "US"))
        res = ytsearch.feed_record(self.cfg, self.own, ["Finance"])["results"]
        self.assertTrue(res)
        self.assertFalse(ytsearch.language_ok({"title": "हर Housewife को पैसों से जुड़ी ये 7 बातें"}, "en"))
        self.assertFalse(ytsearch.language_ok({"title": "x", "lang": "hi"}, "en"))
        self.assertTrue(ytsearch.language_ok({"title": "7 money rules", "lang": "en-US"}, "en"))
        self.assertTrue(ytsearch.language_ok({"title": "anything"}, ""))

    def test_default_is_english_and_us_until_you_choose_another(self):
        pr = ytsearch.prefs(self.cfg, self.own)
        self.assertEqual((pr["lang"], pr["region"]), ("en", "US"))
        ytsearch.set_feed(self.cfg, self.own, [], "de", "DE")
        pr = ytsearch.prefs(self.cfg, self.own)
        self.assertEqual((pr["lang"], pr["region"]), ("de", "DE"))
        self.assertEqual(ytsearch.prefs(self.cfg, 0)["region"], "US")   # other channels unaffected

    def test_changing_language_or_region_refreshes_the_feed(self):
        self.web.get(f"/research?tab=videos&src=youtube&scope={self.own}")
        n = len([c for c in self.http.calls if c[0] == "search"])
        self.web.post("/research/search/feed", data={"topic1": "", "topic2": "", "lang": "en", "region": "GB", "scope": str(self.own)})
        self.web.get(f"/research?tab=videos&src=youtube&scope={self.own}")
        later = [c[1] for c in self.http.calls if c[0] == "search"]
        self.assertEqual(len(later), n + 1)
        self.assertEqual(later[-1]["regionCode"], "GB")

    def test_search_page_filters_and_track_without_extra_calls(self):
        html = self.web.get(f"/research?tab=videos&src=youtube&scope={self.own}").get_data(as_text=True)
        self.assertIn("Search all of YouTube", html)
        with mock.patch.object(youtube_api, "_default_http", self.http):
            r = self.web.post("/research/search/run", data={"query": "pov retired", "days": "30"})
        self.assertIn("src=youtube", r.headers["Location"])
        self.assertIn("sq=", r.headers["Location"])
        n = len(self.http.calls)
        html = self.web.get(f"/research?tab=videos&src=youtube&subs=u100000").get_data(as_text=True)
        self.assertIn("Small win", html)
        self.assertNotIn("Big channel", html)                     # filtered by channel size
        self.assertIn("Watch this channel", html)
        self.assertEqual(len(self.http.calls), n)                 # filtering calls nothing
        r = self.web.post("/research/search/track", data={"channel_id": "UC" + "a" * 22, "name": "Small Ch"})
        self.assertIn("msg=", r.headers["Location"])
        conn = db.connect(self.cfg.db_path)
        row = conn.execute("SELECT genre FROM channels WHERE channel_id = ?", ("UC" + "a" * 22,)).fetchone()
        conn.close()
        self.assertEqual(row[0], "Finance")                       # joins the picked channel's genre
        html = self.web.get("/research?tab=videos&src=youtube").get_data(as_text=True)
        self.assertIn("watched", html)

    def test_searches_are_kept_separately_per_own_channel(self):
        with mock.patch.object(youtube_api, "_default_http", self.http):
            self.web.post("/research/search/run", data={"query": "pov retired", "days": "30", "scope": str(self.own)})
        mine = self.web.get(f"/research?tab=videos&src=youtube&scope={self.own}").get_data(as_text=True)
        other = self.web.get("/research?tab=videos&src=youtube&scope=all").get_data(as_text=True)
        self.assertIn("pov retired", mine)
        self.assertNotIn("Small win", other)

    def test_keywords_tab_searches_all_of_youtube_and_reuses_the_saved_search(self):
        html = self.web.get(f"/research?tab=keywords&demand=pov+retired&scope={self.own}").get_data(as_text=True)
        self.assertIn("Across all of YouTube", html)
        self.assertIn("Search YouTube for", html)
        with mock.patch.object(youtube_api, "_default_http", self.http):
            r = self.web.post("/research/search/run", data={"query": "pov retired", "days": "90", "back": "keywords"})
        self.assertIn("tab=keywords", r.headers["Location"])
        self.assertIn("demand=pov%20retired", r.headers["Location"])
        n = len(self.http.calls)
        html = self.web.get("/research?tab=keywords&demand=pov+retired").get_data(as_text=True)
        self.assertIn("3 videos found", html)
        self.assertEqual(len(self.http.calls), n)

    def test_bad_requests_do_not_call_out(self):
        r = self.web.post("/research/search/run", data={"query": " "})
        self.assertIn("error=", r.headers["Location"])
        with mock.patch.object(youtube_api, "quota_left", return_value=10):
            r = self.web.post("/research/search/run", data={"query": "x"})
        self.assertIn("error=", r.headers["Location"])
        r = self.web.post("/research/search/track", data={"channel_id": "bad"})
        self.assertIn("error=", r.headers["Location"])
        self.assertEqual(self.http.calls, [])
        self.assertIn("Watched channels", self.web.get("/research?tab=videos").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()

class NewFilterTests(Base):
    def _res(self):
        return ytsearch.run(self.cfg, self.client, 3, "pov retired", 30, now=NOW)["results"]

    def test_outlier_uses_channel_history(self):
        by = {r["video_id"]: r for r in self._res()}
        self.assertEqual(by["a1"]["outlier"], 10.0)      # 5000 / median 500
        self.assertIsNone(by["b2"]["outlier"])           # no upload history readable
        self.assertEqual(by["a1"]["country"], "US")

    def test_ai_label_and_country(self):
        res = self._res()
        ids = lambda **kw: [r["video_id"] for r in ytsearch.filter_sort(res, **kw)]
        self.assertEqual(ids(ai="yes"), ["c3"])
        self.assertNotIn("c3", ids(ai="no"))
        self.assertEqual(ids(country="GB"), ["b2"])

    def test_gems_subs_published_exact_outlier(self):
        res = self._res()
        ids = lambda **kw: [r["video_id"] for r in ytsearch.filter_sort(res, **kw)]
        self.assertEqual(ids(gems=True), ["a1"])         # small channel, 10x its usual
        self.assertEqual(ids(subs="u10000"), ["a1", "c3"])
        self.assertEqual(ids(subs="o1000000"), ["b2"])
        self.assertEqual(ids(pub_days=3), ["c3"])
        self.assertEqual(ids(min_outlier=5), ["a1"])
        self.assertEqual(ids(exact_phrase="big channel"), ["b2"])
        self.assertEqual(ids(sort="outlier")[0], "a1")

