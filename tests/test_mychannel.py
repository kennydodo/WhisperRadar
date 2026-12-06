"""My channel: refresh, summary and route (no network)."""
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

from whisperradar import mychannel, youtube_api  # noqa: E402

NOW = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.timezone.utc)
CID = "UC" + "a" * 22


def iso(days):
    return (NOW - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# newest first: id -> (title, views, days old, seconds)
VIDS = [("n1", "Newest", 201, 0.6, 600), ("n2", "Two", 98, 4, 600), ("n3", "Short one", 50, 5, 30),
        ("o1", "Old a", 100, 20, 600), ("o2", "Old b", 140, 30, 600), ("o3", "Old c", 60, 40, 600),
        ("o4", "Old d", 300, 60, 600)]


class Fake:
    def __init__(self, subs=74, handle_ok=True):
        self.calls, self.subs, self.handle_ok = [], subs, handle_ok

    def __call__(self, url):
        p = urllib.parse.urlparse(url)
        res = p.path.rsplit("/", 1)[-1]
        q = {k: v[0] for k, v in urllib.parse.parse_qs(p.query).items()}
        self.calls.append((res, q))
        if res == "channels":
            if not self.handle_ok:
                return {"items": []}
            return {"items": [{"id": CID, "snippet": {"title": "Cash Instinct Pov"},
                               "statistics": {"subscriberCount": str(self.subs), "viewCount": "24599",
                                              "videoCount": "42"}}]}
        if res == "playlistItems":
            assert q["playlistId"] == "UU" + "a" * 22
            return {"items": [{"contentDetails": {"videoId": v[0]}} for v in VIDS]}
        if res == "videos":
            return {"items": [{"id": v[0], "snippet": {"title": v[1], "channelId": CID, "publishedAt": iso(v[3])},
                               "contentDetails": {"duration": f"PT{v[4] // 60}M{v[4] % 60}S"},
                               "statistics": {"viewCount": str(v[2])}} for v in VIDS if v[0] in q["id"].split(",")]}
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


class RefreshTests(Base):
    def test_refresh_saves_totals_uploads_and_one_point_a_day(self):
        rec = mychannel.refresh(self.cfg, self.client, "1", "@cashinstinct", now=NOW)
        self.assertEqual((rec["title"], rec["channel_id"]), ("Cash Instinct Pov", CID))
        self.assertEqual(len(rec["videos"]), 7)
        self.assertEqual(self.http.calls[0][1]["forHandle"], "@cashinstinct")
        self.assertEqual([c[0] for c in self.http.calls], ["channels", "playlistItems", "videos"])
        mychannel.refresh(self.cfg, self.client, "1", "cashinstinct", now=NOW + dt.timedelta(hours=3))
        later = mychannel.refresh(self.cfg, self.client, "1", "https://www.youtube.com/@x",
                                  now=NOW + dt.timedelta(days=1))
        self.assertEqual(len(later["history"]), 2)               # same day replaced, new day added
        self.assertEqual(len(mychannel.load(self.cfg)["channels"]["1"]["history"]), 2)

    def test_channel_id_and_link_forms_and_unknown_handle(self):
        mychannel.resolve(self.client, CID)
        self.assertEqual(self.http.calls[-1][1]["id"], CID)
        mychannel.resolve(self.client, "https://www.youtube.com/channel/" + CID)
        self.assertEqual(self.http.calls[-1][1]["id"], CID)
        with self.assertRaises(youtube_api.ApiError):
            mychannel.resolve(youtube_api.Client(self.cfg, http=Fake(handle_ok=False)), "@nobody")
        with self.assertRaises(youtube_api.ApiError):
            mychannel.resolve(self.client, "  ")


class SummaryTests(Base):
    def setUp(self):
        super().setUp()
        self.rec = mychannel.refresh(self.cfg, self.client, "1", "@x", now=NOW)

    def test_usual_is_the_median_of_settled_long_videos(self):
        sm = mychannel.summarize(self.rec, now=NOW)
        self.assertEqual(sm["usual"], 120)                        # o1 100, o2 140, o3 60, o4 300 -> median 120
        by = {r["video_id"]: r for r in sm["rows"]}
        self.assertAlmostEqual(by["o1"]["vs_usual"], 100 / 120)
        self.assertIsNone(by["n3"]["vs_usual"])                   # Shorts are not rated
        self.assertEqual(sm["latest"]["video_id"], "n1")
        self.assertAlmostEqual(sm["perf"], 201 / 120 - 1)
        self.assertEqual(sm["rank"], (2, 6))                      # only o4 (300) beat 201

    def test_not_enough_settled_videos_means_no_rating(self):
        thin = dict(self.rec, videos=self.rec["videos"][:4])
        sm = mychannel.summarize(thin, now=NOW)
        self.assertIsNone(sm["usual"])
        self.assertIsNone(sm["perf"])

    def test_milestones_and_line(self):
        self.assertEqual(mychannel.next_milestone(74), (50, 75))
        self.assertEqual(mychannel.next_milestone(0), (0, 10))
        self.assertIsNone(mychannel.next_milestone(None))
        sm = mychannel.summarize(self.rec, now=NOW)
        self.assertEqual(sm["sub_goal"], (50, 75))
        self.assertEqual(sm["sub_bar"], 96)                       # (74-50)/25
        self.assertEqual(sm["sub_line"], "")                      # one point is no line
        self.assertEqual(len(mychannel.points([1, 2, 3]).split()), 3)


class RouteTests(Base):
    def setUp(self):
        super().setUp()
        from whisperradar import db
        from whisperradar.config import load_config
        from whisperradar.webapp import create_app
        self.cfg = load_config(ROOT / "config.yaml")
        self.cfg.db_path = Path(self.tmp.name) / "wr.db"
        self.cfg.studio_dir = Path(self.tmp.name) / "studio"
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        self.own = db.create_own_channel(conn, "Cash Instinct Pov")
        conn.close()
        self.web = create_app(self.cfg).test_client()
        from whisperradar import mychannel_routes
        mychannel_routes._tried.clear()

    def test_selecting_a_channel_loads_its_numbers_by_itself_once(self):
        from whisperradar import db
        conn = db.connect(self.cfg.db_path)
        conn.execute("UPDATE own_channels SET youtube_handle = '@cashinstinct' WHERE id = ?", (self.own,))
        conn.commit()
        conn.close()
        with mock.patch.object(youtube_api, "_default_http", self.http):
            html = self.web.get(f"/research?tab=mychannel&scope={self.own}").get_data(as_text=True)
        self.assertIn("loaded from YouTube just now", html)
        self.assertIn("next goal 75", html)
        n = len(self.http.calls)
        self.assertGreater(n, 0)
        with mock.patch.object(youtube_api, "_default_http", self.http):
            home = self.web.get(f"/research?tab=foryou&scope={self.own}").get_data(as_text=True)
        self.assertIn("Cash Instinct", home)                      # For You shows the channel strip
        self.assertIn("74", home)
        self.assertEqual(len(self.http.calls), n)                 # fresh numbers: nothing reloaded

    def test_a_channel_without_a_handle_is_not_loaded_and_says_what_to_do(self):
        with mock.patch.object(youtube_api, "_default_http", self.http):
            html = self.web.get(f"/research?tab=mychannel&scope={self.own}").get_data(as_text=True)
        self.assertEqual(self.http.calls, [])
        self.assertIn("Enter this channel", html)

    def test_refresh_remembers_the_handle_and_the_page_shows_saved_numbers(self):
        with mock.patch.object(youtube_api, "_default_http", self.http):
            r = self.web.post("/research/mychannel/refresh", data={"own": str(self.own), "handle": "@cashinstinct"})
        self.assertIn("tab=mychannel", r.headers["Location"])
        self.assertIn("API%20units%20used", r.headers["Location"])
        n = len(self.http.calls)
        html = self.web.get(f"/research?tab=mychannel&scope={self.own}").get_data(as_text=True)
        self.assertIn('value="@cashinstinct"', html)              # handle saved on the channel
        self.assertIn("Subscribers", html)
        self.assertIn("next goal 75", html)
        self.assertIn("Recent uploads", html)
        self.assertEqual(len(self.http.calls), n)                 # opening the page calls nothing

    def test_errors_do_not_call_out(self):
        r = self.web.post("/research/mychannel/refresh", data={"own": "999", "handle": "@x"})
        self.assertIn("error=", r.headers["Location"])
        r = self.web.post("/research/mychannel/refresh", data={"own": str(self.own), "handle": ""})
        self.assertIn("error=", r.headers["Location"])
        with mock.patch.object(youtube_api, "quota_left", return_value=2):
            r = self.web.post("/research/mychannel/refresh", data={"own": str(self.own), "handle": "@x"})
        self.assertIn("error=", r.headers["Location"])
        self.assertEqual(self.http.calls, [])
        empty = self.web.get(f"/research?tab=mychannel&scope={self.own}").get_data(as_text=True)
        self.assertIn("Nothing saved for this channel yet", empty)


if __name__ == "__main__":
    unittest.main()
