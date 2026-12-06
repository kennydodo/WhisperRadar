"""Google sign-in and live Analytics (fake Google, no network)."""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from whisperradar import analytics, google_auth, youtube_api  # noqa: E402

NOW = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.timezone.utc)
CLIENT_ID = "123-abc.apps.googleusercontent.com"
SECRET = "GOCSPX-supersecret"


def days(n, f):
    return [[(dt.date(2026, 10, 1) + dt.timedelta(days=i)).isoformat()] + f(i)
            for i in range(n)]


class FakeGoogle:
    def __init__(self, fail=()):
        self.calls, self.fail = [], set(fail)

    def __call__(self, method, url, data=None, headers=None):
        p = urllib.parse.urlparse(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(p.query).items()}
        self.calls.append((method, p.path, q, data, headers))
        if p.netloc == "oauth2.googleapis.com" and p.path == "/token":
            if data["grant_type"] == "authorization_code":
                return {"access_token": "AT1", "refresh_token": "RT1",
                        "expires_in": 3599}
            return {"access_token": "AT2", "expires_in": 3599}
        if p.path == "/revoke":
            return {}
        if p.path.endswith("/youtube/v3/channels"):
            return {"items": [{"id": "UC" + "a" * 22,
                               "snippet": {"title": "Cash Instinct Pov"}}]}
        if p.path.endswith("/youtube/v3/videos"):
            return {"items": [{"id": i, "snippet": {"title": "T " + i,
                                                    "channelId": "x",
                                                    "publishedAt": "2026-01-01T00:00:00Z"},
                               "contentDetails": {"duration": "PT5M"},
                               "statistics": {"viewCount": "1"}}
                              for i in q["id"].split(",")]}
        if p.path.endswith("/v2/reports"):
            m = q["metrics"]
            key = ("reach" if "Impressions" in m and "dimensions" in q
                   and q["dimensions"] == "day" else q.get("dimensions"))
            if m.startswith("videoThumbnail") and q["dimensions"] == "video":
                key = "top_reach"
            if key in self.fail:
                raise google_auth.AuthError("Google said: not allowed")
            names = m.split(",")
            hdr = [{"name": q["dimensions"]}] + [{"name": n} for n in names]
            if q["dimensions"] == "day" and "views" in names:
                rows = days(56, lambda i: [100 if i >= 28 else 50,
                                           600 if i >= 28 else 300, 120,
                                           3, 1])
            elif q["dimensions"] == "day":
                rows = days(56, lambda i: [1000, 0.05 if i >= 28 else 0.04])
            elif q["dimensions"] == "video" and "views" in names:
                rows = [["v1", 900, 4000, 200, 55.5], ["v2", 100, 300, 90, 40]]
            elif q["dimensions"] == "video":
                rows = [["v1", 5000, 0.06], ["v9", 10, 0.01]]
            elif q["dimensions"] == "insightTrafficSourceType":
                rows = [["YT_SEARCH", 600, 100], ["RELATED_VIDEO", 400, 50]]
            else:
                rows = [["r1", 300], ["r2", 100]]
            return {"columnHeaders": hdr, "rows": rows}
        raise AssertionError(url)


class Cfg:
    def __init__(self, tmp):
        self.db_path = str(Path(tmp) / "wr.db")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Cfg(self.tmp.name)
        self.g = FakeGoogle()
        self._old = google_auth.http
        google_auth.http = self.g
        google_auth._pending.clear()
        google_auth._access.clear()
        self._env = os.environ.get(youtube_api.ENV_KEY)
        os.environ[youtube_api.ENV_KEY] = "K" * 30

    def tearDown(self):
        google_auth.http = self._old
        if self._env is None:
            os.environ.pop(youtube_api.ENV_KEY, None)
        else:
            os.environ[youtube_api.ENV_KEY] = self._env
        self.tmp.cleanup()

    def connect(self, own="1"):
        google_auth.save_client(self.cfg, CLIENT_ID, SECRET)
        url = google_auth.begin(self.cfg, own, "http://localhost:5000/oauth/google/callback")
        state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        return google_auth.finish(self.cfg, state, "CODE")


class AuthTests(Base):
    def test_client_is_validated_and_empty_secret_keeps_the_old_one(self):
        with self.assertRaises(google_auth.AuthError):
            google_auth.save_client(self.cfg, "nonsense", "s")
        with self.assertRaises(google_auth.AuthError):
            google_auth.save_client(self.cfg, CLIENT_ID, "")
        google_auth.save_client(self.cfg, CLIENT_ID, SECRET)
        google_auth.save_client(self.cfg, CLIENT_ID, "")
        self.assertEqual(google_auth.client(self.cfg)["client_secret"], SECRET)

    def test_sign_in_url_is_read_only_offline_with_pkce(self):
        google_auth.save_client(self.cfg, CLIENT_ID, SECRET)
        url = google_auth.begin(self.cfg, "1", "http://localhost:5000/cb")
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
        self.assertEqual(q["access_type"], "offline")
        self.assertEqual(q["code_challenge_method"], "S256")
        self.assertIn("yt-analytics.readonly", q["scope"])
        self.assertNotIn("youtube.force-ssl", q["scope"])
        self.assertNotIn(SECRET, url)

    def test_finish_stores_the_refresh_token_for_that_channel(self):
        own, info = self.connect("7")
        self.assertEqual((own, info["title"]), ("7", "Cash Instinct Pov"))
        self.assertEqual(google_auth.connection(self.cfg, 7)["title"], "Cash Instinct Pov")
        self.assertNotIn("refresh_token", google_auth.connection(self.cfg, 7))
        self.assertIsNone(google_auth.connection(self.cfg, 8))
        exch = [c for c in self.g.calls if c[3] and c[3].get("grant_type") == "authorization_code"][0]
        self.assertTrue(exch[3]["code_verifier"])

    def test_unknown_or_reused_state_is_refused(self):
        google_auth.save_client(self.cfg, CLIENT_ID, SECRET)
        with self.assertRaises(google_auth.AuthError):
            google_auth.finish(self.cfg, "bogus", "c")
        url = google_auth.begin(self.cfg, "1", "http://localhost/cb")
        st = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        google_auth.finish(self.cfg, st, "c")
        with self.assertRaises(google_auth.AuthError):
            google_auth.finish(self.cfg, st, "c")

    def test_access_token_is_cached_then_disconnect_revokes_and_deletes(self):
        self.connect()
        self.assertEqual(google_auth.access_token(self.cfg, "1"), "AT2")
        n = len(self.g.calls)
        google_auth.access_token(self.cfg, "1")
        self.assertEqual(len(self.g.calls), n)
        google_auth.disconnect(self.cfg, "1")
        self.assertIsNone(google_auth.connection(self.cfg, "1"))
        self.assertTrue(any(c[1] == "/revoke" and c[3]["token"] == "RT1" for c in self.g.calls))
        with self.assertRaises(google_auth.AuthError):
            google_auth.access_token(self.cfg, "1")


class AnalyticsTests(Base):
    def setUp(self):
        super().setUp()
        self.connect()

    def test_refresh_saves_and_summarizes_28_days_against_the_28_before(self):
        rec = analytics.refresh(self.cfg, "1", now=NOW, client=youtube_api.Client(self.cfg, http=lambda u: self.g("GET", u)))
        self.assertEqual(rec["errors"], {})
        sm = analytics.summarize(rec)
        self.assertEqual(sm["now"]["views"], 2800)
        self.assertEqual(sm["before"]["views"], 1400)
        self.assertAlmostEqual(sm["change"]["views"], 1.0)
        self.assertAlmostEqual(sm["now"]["hours"], 28 * 600 / 60)
        self.assertEqual(sm["now"]["subs"], 28 * 2)
        self.assertAlmostEqual(sm["now"]["ctr"], 0.05)
        self.assertAlmostEqual(sm["before"]["ctr"], 0.04)
        self.assertEqual(sm["top"][0]["title"], "T v1")
        self.assertAlmostEqual(sm["top"][0]["ctr"], 0.06)
        self.assertIsNone(sm["top"][1]["ctr"])
        self.assertAlmostEqual(sm["traffic"][0]["share"], 0.6)
        self.assertEqual([r["views"] for r in sm["related"]], [300, 100])
        self.assertEqual(analytics.load(self.cfg)["1"]["channel"], "Cash Instinct Pov")
        self.assertTrue(all(c[4]["Authorization"] == "Bearer AT2"
                            for c in self.g.calls if c[1].endswith("/v2/reports")))
        self.assertTrue(all(c[2]["ids"] == "channel==MINE"
                            for c in self.g.calls if c[1].endswith("/v2/reports")))

    def test_a_failed_query_is_reported_and_the_rest_still_show(self):
        self.g.fail = {"reach", "insightTrafficSourceDetail"}
        rec = analytics.refresh(self.cfg, "1", now=NOW, client=youtube_api.Client(self.cfg, http=lambda u: self.g("GET", u)))
        self.assertEqual(set(rec["errors"]), {"reach", "related"})
        sm = analytics.summarize(rec)
        self.assertEqual(sm["now"]["views"], 2800)
        self.assertIsNone(sm["now"]["ctr"])
        self.assertEqual(sm["related"], [])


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
        from whisperradar import analytics_routes
        analytics_routes._tried.clear()

    def test_settings_holds_the_setup_and_insights_loads_by_itself(self):
        html = self.web.get("/settings?tab=Google%20accounts").get_data(as_text=True)
        self.assertIn("Google accounts", html)
        self.assertIn("Google setup (once for all channels)", html)
        r = self.web.post("/oauth/google/client", data={"client_id": CLIENT_ID, "client_secret": SECRET, "back": "settings"})
        self.assertTrue(r.headers["Location"].startswith("/settings?tab=Google%20accounts"))
        html = self.web.get("/settings").get_data(as_text=True)
        self.assertNotIn(SECRET, html)
        self.assertIn(">Connect</button>", html)
        r = self.web.post("/oauth/google/start", data={"own": str(self.own), "back": "settings"})
        self.assertTrue(r.headers["Location"].startswith("https://accounts.google.com/"))
        st = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["Location"]).query)["state"][0]
        r = self.web.get(f"/oauth/google/callback?state={st}&code=C")
        self.assertTrue(r.headers["Location"].startswith("/settings?tab=Google%20accounts"))
        self.assertIn("Connected as", self.web.get("/settings").get_data(as_text=True))
        # opening Insights for a connected channel loads its numbers once, then reuses them
        html = self.web.get(f"/research?tab=insights&scope={self.own}").get_data(as_text=True)
        self.assertIn("loaded from YouTube Analytics just now", html)
        self.assertIn("Click-through", html)
        n = len(self.g.calls)
        html = self.web.get(f"/research?tab=insights&scope={self.own}").get_data(as_text=True)
        self.assertNotIn("just now", html)
        self.assertEqual(len(self.g.calls), n)                    # saved numbers are fresh: no calls
        self.assertNotIn("Client id", html)                       # Insights no longer asks for setup
        self.web.post("/oauth/google/disconnect", data={"own": str(self.own), "back": "settings"})
        html = self.web.get(f"/research?tab=insights&scope={self.own}").get_data(as_text=True)
        self.assertNotIn("Click-through", html)
        self.assertIn("not connected to Google yet", html)
        tokens = json.loads((Path(self.tmp.name) / "google_tokens.json").read_text())
        self.assertEqual(tokens, {})

    def test_bad_requests_do_not_call_google(self):
        r = self.web.post("/oauth/google/start", data={"own": "999"})
        self.assertIn("error=", r.headers["Location"])
        r = self.web.post("/research/insights/refresh", data={"own": str(self.own)})
        self.assertIn("error=", r.headers["Location"])
        r = self.web.get("/oauth/google/callback?state=nope&code=c")
        self.assertIn("error=", r.headers["Location"])
        r = self.web.get("/oauth/google/callback?error=access_denied&state=x")
        self.assertIn("error=", r.headers["Location"])
        self.assertEqual(self.g.calls, [])

class OneChannelEverywhereTests(Base):
    """Every channel-aware tab follows the single "Research for" choice."""

    def test_tabs_agree_with_the_picker_and_ignore_stray_own_values(self):
        import re
        from whisperradar import db
        from whisperradar.config import load_config
        from whisperradar.webapp import create_app
        cfg = load_config(ROOT / "config.yaml")
        cfg.db_path = Path(self.tmp.name) / "wr.db"
        cfg.studio_dir = Path(self.tmp.name) / "studio"
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        a = db.create_own_channel(conn, "Alpha Channel")
        b = db.create_own_channel(conn, "Beta Channel")
        conn.close()
        web = create_app(cfg).test_client()

        def seen(tab, qs):
            h = web.get(f"/research?tab={tab}{qs}").get_data(as_text=True)
            pick = re.search(r'id="scope-pick".*?</select>', h, re.S).group(0)
            bar = re.search(r'<option value="(\w+)" selected', pick).group(1)
            named = re.findall(r"Channel: <b>(.*?)</b>", h)
            return bar, named, h
        # every tab link carries the picked channel, so a tab switch cannot lose it
        _, _, page = seen("foryou", f"&scope={b}")
        links = re.findall(r'href="(/research\?tab=[a-z]+[^"]*)"', re.search(r'<div class="tabs">(.*?)</div>', page, re.S).group(1))
        self.assertGreaterEqual(len(links), 12)
        self.assertTrue(all(f"scope={b}" in l for l in links), links)
        for tab in ("insights", "mychannel"):
            bar, named, _ = seen(tab, f"&scope={b}&own={a}")
            self.assertEqual(bar, str(b))
            self.assertEqual(named, ["Beta Channel"], tab)
        # the choice is remembered, so a plain tab link keeps the channel
        bar, named, h = seen("insights", "")
        self.assertEqual(bar, str(b))
        self.assertEqual(named, ["Beta Channel"])
        self.assertNotIn("&own=", h)
        # the address is authoritative: every link and form inside Research carries it
        _, _, page = seen("foryou", f"&scope={b}")
        hrefs = re.findall(r'href="(/research[^"]*)"', page)
        self.assertGreater(len(hrefs), 15)
        self.assertTrue(all(f"scope={b}" in h for h in hrefs), [h for h in hrefs if f"scope={b}" not in h])
        forms = re.findall(r'<form\b[^>]*action="/research[^"]*"[^>]*>.*?</form>', page, re.S)
        self.assertTrue(forms)
        self.assertTrue(all(f'name="scope"' in f for f in forms))
        # a redirect back into Research keeps the channel too
        r = web.post("/research/exploding/dismiss", data={"channel_id": "UCx", "scope": str(a)})
        self.assertIn(f"scope={a}", r.headers["Location"])
        # and switching the picker moves every tab together
        bar, named, _ = seen("insights", f"&scope={a}")
        self.assertEqual((bar, named), (str(a), ["Alpha Channel"]))
        bar, named, _ = seen("insights", "&scope=all")
        self.assertEqual((bar, named), ("all", []))


if __name__ == "__main__":
    unittest.main()
