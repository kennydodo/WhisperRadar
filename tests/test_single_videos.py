"""Single Videos page: paste a video link, file it under a watched channel or
the built-in Unsorted bucket, and make its transcript - without watching the
whole channel. No network: the yt-dlp lookup and the transcript are stubbed."""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from whisperradar import db, pipeline, watch, webapp  # noqa: E402

VID = "dQw4w9WgXcQ"
VID2 = "aaaaaaaaaaa"


def _info(video_id=VID, channel_id="UCother", **extra):
    return {"video_id": video_id, "title": f"Title {video_id}",
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "published_at": "2026-01-01T00:00:00+00:00", "view_count": 7,
            "duration": 600, "channel_id": channel_id,
            "channel_name": "Someone", **extra}


class _Base(unittest.TestCase):
    def setUp(self):
        from tests import wr_tmp
        from whisperradar.config import load_config
        self.wr_tmp = wr_tmp
        root = Path(__file__).resolve().parents[1]
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.cfg = load_config(root / "config.yaml")
        self.cfg.db_path = base / "wr.db"
        self.cfg.studio_dir = base / "studio"
        self.cfg.audio_dir = base / "audio"
        self.cfg.transcripts_dir = base / "transcripts"
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        db.add_channel(conn, "Watched", "UCwatched", genre="finance")
        conn.close()

    def tearDown(self):
        time.sleep(0.2)
        self.wr_tmp.cleanup(self.tmp)

    def _row(self, video_id=VID):
        conn = db.connect(self.cfg.db_path)
        try:
            return db.get_video(conn, video_id)
        finally:
            conn.close()


class ParseVideoIdTests(unittest.TestCase):
    def test_link_shapes(self):
        for text in (f"https://www.youtube.com/watch?v={VID}&t=30",
                     f"https://m.youtube.com/watch?feature=share&v={VID}",
                     f"https://youtu.be/{VID}?si=abc",
                     f"https://youtube.com/shorts/{VID}",
                     f"https://www.youtube.com/live/{VID}",
                     VID):
            self.assertEqual(watch.parse_video_id(text), VID, text)

    def test_not_a_video(self):
        for text in ("https://www.youtube.com/@channel", "hello", "",
                     "https://example.com/watch?v=" + VID + "x"):
            self.assertIsNone(watch.parse_video_id(text), text)


class UnsortedBucketTests(_Base):
    def test_inactive_and_hidden_from_the_watched_list(self):
        conn = db.connect(self.cfg.db_path)
        try:
            db.ensure_unsorted_channel(conn)
            db.ensure_unsorted_channel(conn)          # idempotent
            row = db.get_channel(conn, db.UNSORTED_ID)
            self.assertEqual(row["active"], 0)
            ids = [c["channel_id"] for c in db.list_channels(conn)]
            self.assertEqual(ids, ["UCwatched"])
            self.assertIn(db.UNSORTED_ID, [
                c["channel_id"]
                for c in db.list_channels(conn, include_unsorted=True)])
        finally:
            conn.close()

    def test_feed_refresh_never_reads_it(self):
        conn = db.connect(self.cfg.db_path)
        try:
            db.ensure_unsorted_channel(conn)
            seen = []
            with mock.patch.object(pipeline.watch, "fetch_channel_videos",
                                   side_effect=lambda cid: seen.append(cid) or []), \
                    mock.patch.object(pipeline, "import_history"):
                pipeline.refresh_feeds(self.cfg, conn)
            self.assertEqual(seen, ["UCwatched"])
        finally:
            conn.close()

    def test_watched_page_and_export_leave_it_out(self):
        client = webapp.create_app(self.cfg).test_client()
        client.get("/single")                         # creates the bucket
        html = client.get("/watched").get_data(as_text=True)
        self.assertNotIn(">Unsorted<", html)
        html = client.get("/watched?state=paused").get_data(as_text=True)
        self.assertNotIn(">Unsorted<", html)
        rows = json.loads(client.get("/watched/export").get_data())
        self.assertEqual([r["channel_id"] for r in rows], ["UCwatched"])


class AddSingleVideosTests(_Base):
    """The worker: look up, file, mark single, make the transcript."""

    def setUp(self):
        super().setUp()
        self.made = []
        p = mock.patch.object(webapp, "_make_transcript",
                              lambda cfg, vid: self.made.append(vid))
        p.start()
        self.addCleanup(p.stop)

    def _run(self, links, target="auto", infos=None):
        infos = infos or {}

        def fetch(link, cookies=None):
            vid = watch.parse_video_id(link)
            if isinstance(infos.get(vid), Exception):
                raise infos[vid]
            return infos.get(vid) or _info(vid)
        with mock.patch.object(webapp.watch, "fetch_video_info", fetch):
            webapp._add_single_videos(self.cfg, links, target)

    def test_auto_unknown_uploader_goes_to_unsorted(self):
        self._run([f"https://youtu.be/{VID}"])
        row = self._row()
        self.assertEqual(row["channel_id"], db.UNSORTED_ID)
        self.assertEqual(row["single"], 1)
        self.assertEqual(row["duration"], 600)
        self.assertEqual(row["title"], f"Title {VID}")
        self.assertEqual(self.made, [VID])

    def test_auto_watched_uploader_goes_to_its_channel(self):
        self._run([VID], infos={VID: _info(channel_id="UCwatched")})
        self.assertEqual(self._row()["channel_id"], "UCwatched")

    def test_explicit_channel_wins(self):
        self._run([VID], target="UCwatched")
        self.assertEqual(self._row()["channel_id"], "UCwatched")
        self._run([VID2], target=db.UNSORTED_ID,
                  infos={VID2: _info(VID2, channel_id="UCwatched")})
        self.assertEqual(self._row(VID2)["channel_id"], db.UNSORTED_ID)

    def test_known_video_keeps_its_channel_and_skips_the_lookup(self):
        conn = db.connect(self.cfg.db_path)
        db.upsert_video(conn, "UCwatched", _info(), auto=0)
        conn.close()
        with mock.patch.object(webapp.watch, "fetch_video_info",
                               side_effect=AssertionError("no lookup")):
            webapp._add_single_videos(self.cfg, [VID], db.UNSORTED_ID)
        row = self._row()
        self.assertEqual(row["channel_id"], "UCwatched")
        self.assertEqual(row["single"], 1)
        self.assertEqual(self.made, [VID])

    def test_one_failure_does_not_stop_the_rest(self):
        with self.assertRaises(RuntimeError) as cm:
            self._run([VID, VID2], infos={VID: ValueError("private video")})
        self.assertIn("1 of 2 failed", str(cm.exception))
        self.assertIn("private video", str(cm.exception))
        self.assertIsNone(self._row(VID))
        self.assertEqual(self.made, [VID2])


class SingleRoutesTests(_Base):
    def setUp(self):
        super().setUp()
        self.gate = threading.Event()
        self.calls = []

        def fake(cfg, links, target):
            self.calls.append((links, target))
            self.gate.wait(5)
        p = mock.patch.object(webapp, "_add_single_videos", fake)
        p.start()
        self.addCleanup(p.stop)
        self.client = webapp.create_app(self.cfg).test_client()

    def tearDown(self):
        self.gate.set()
        super().tearDown()

    def test_page_renders_and_is_in_the_nav(self):
        html = self.client.get("/single").get_data(as_text=True)
        self.assertIn('action="/single/add"', html)
        self.assertIn("No single videos yet", html)
        self.assertIn('<option value="UCwatched">', html)
        self.assertIn('href="/single"', self.client.get("/").get_data(as_text=True))
        self.assertIn('href="/single"',
                      self.client.get("/watched").get_data(as_text=True))

    def test_rejects_non_video_links_and_unknown_channels(self):
        r = self.client.post("/single/add", data={
            "links": "https://www.youtube.com/@someone"})
        self.assertIn("Not%20a%20YouTube%20video%20link", r.headers["Location"])
        r = self.client.post("/single/add", data={"links": "  "})
        self.assertIn("Paste%20a%20video%20link", r.headers["Location"])
        r = self.client.post("/single/add", data={"links": VID,
                                                  "channel": "UCnope"})
        self.assertIn("Unknown%20channel", r.headers["Location"])
        self.assertEqual(self.calls, [])

    def test_starts_one_job_in_the_make_slot(self):
        r = self.client.post("/single/add", data={
            "links": f"https://youtu.be/{VID}\nhttps://youtu.be/{VID}, {VID2}",
            "channel": "UCwatched"})
        self.assertIn("Getting%202%20videos", r.headers["Location"])
        time.sleep(0.2)
        st = self.client.get("/status").get_json()
        self.assertTrue(st["make_running"])
        self.assertFalse(st["running"])
        html = self.client.get("/single").get_data(as_text=True)
        self.assertIn("Working:", html)
        self.assertIn('http-equiv="refresh"', html)
        r2 = self.client.post("/single/add", data={"links": VID})
        self.assertIn("already%20being%20made", r2.headers["Location"])
        self.gate.set()
        time.sleep(0.4)
        self.assertEqual(self.calls, [([f"https://youtu.be/{VID}", VID2],
                                       "UCwatched")])

    def _add_single(self, channel=None):
        conn = db.connect(self.cfg.db_path)
        db.ensure_unsorted_channel(conn)
        db.upsert_video(conn, channel or db.UNSORTED_ID, _info(), auto=0)
        audio = self.cfg.audio_dir / "general" / f"{VID}.mp3"
        txt = self.cfg.transcripts_dir / "general" / f"{VID}.txt"
        for p in (audio, txt):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x", encoding="utf-8")
        db.set_video(conn, VID, single=1, status="transcribed",
                     audio_path=str(audio), transcript_path=str(txt))
        conn.close()
        return audio, txt

    def test_list_and_move_to_a_watched_channel(self):
        audio, txt = self._add_single()
        html = self.client.get("/single").get_data(as_text=True)
        self.assertIn(f"/transcript/{VID}", html)
        r = self.client.post("/single/move", data={"video_id": VID,
                                                   "channel": "UCwatched"})
        self.assertIn("Moved%20to%20Watched", r.headers["Location"])
        row = self._row()
        self.assertEqual(row["channel_id"], "UCwatched")
        self.assertFalse(audio.exists())
        self.assertTrue(Path(row["audio_path"]).exists())
        self.assertIn("finance", row["transcript_path"])
        # and back to Unsorted
        self.client.post("/single/move", data={"video_id": VID,
                                               "channel": db.UNSORTED_ID})
        self.assertEqual(self._row()["channel_id"], db.UNSORTED_ID)
        r = self.client.post("/single/move", data={"video_id": VID,
                                                   "channel": "UCnope"})
        self.assertIn("Unknown%20channel", r.headers["Location"])

    def test_delete_and_make_return_to_the_page(self):
        self._add_single()
        r = self.client.post("/videos/make", data={"video_id": VID,
                                                   "back": "single"})
        self.assertTrue(r.headers["Location"].startswith("/single?"))
        r = self.client.post("/videos/delete", data={"video_id": VID,
                                                     "back": "single"})
        self.assertTrue(r.headers["Location"].startswith("/single?"))
        self.assertIsNone(self._row())
        # without `back`, the dashboard behaviour is unchanged
        r = self.client.post("/videos/delete", data={"video_id": "nope"})
        self.assertTrue(r.headers["Location"].startswith("/?"))


if __name__ == "__main__":
    unittest.main()
