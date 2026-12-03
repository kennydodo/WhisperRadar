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


class QueueTests(_Base):
    """Links queue instantly (no network); the worker reads and transcribes
    them one by one, picking up links added while it runs."""

    def setUp(self):
        super().setUp()
        self.made = []

        def make(cfg, vid):
            self.made.append(vid)
            c = db.connect(cfg.db_path)
            db.set_video(c, vid, status="transcribed")
            c.close()
        p = mock.patch.object(webapp, "_make_transcript", make)
        p.start()
        self.addCleanup(p.stop)

    def _fetch(self, infos=None):
        infos = infos or {}

        def fetch(link, cookies=None):
            vid = watch.parse_video_id(link)
            if isinstance(infos.get(vid), Exception):
                raise infos[vid]
            return infos.get(vid) or _info(vid)
        return mock.patch.object(webapp.watch, "fetch_video_info", fetch)

    def test_queue_is_instant_and_needs_no_network(self):
        with mock.patch.object(webapp.watch, "fetch_video_info",
                               side_effect=AssertionError("no network")):
            n = webapp._queue_single_links(self.cfg, [f"https://youtu.be/{VID}"])
        self.assertEqual(n, 1)
        row = self._row()
        self.assertEqual((row["channel_id"], row["status"], row["single"],
                          row["single_lookup"]),
                         (db.UNSORTED_ID, "new", 1, "1"))

    def test_worker_reads_details_then_transcribes(self):
        webapp._queue_single_links(self.cfg, [VID, VID2])
        with self._fetch():
            webapp._process_single_queue(self.cfg)
        self.assertEqual(self.made, [VID, VID2])
        row = self._row()
        self.assertEqual(row["title"], f"Title {VID}")
        self.assertEqual(row["duration"], 600)
        self.assertIsNone(row["single_lookup"])
        # the uploader is never used to pick a watched channel
        self.assertEqual(row["channel_id"], db.UNSORTED_ID)

    def test_links_added_while_running_are_picked_up(self):
        webapp._queue_single_links(self.cfg, [VID])
        added = []

        def make(cfg, vid):
            self.made.append(vid)
            c = db.connect(cfg.db_path)
            db.set_video(c, vid, status="transcribed")
            c.close()
            if not added:
                added.append(1)
                webapp._queue_single_links(cfg, [VID2])
        with self._fetch(), mock.patch.object(webapp, "_make_transcript", make):
            webapp._process_single_queue(self.cfg)
        self.assertEqual(self.made, [VID, VID2])

    def test_into_a_group(self):
        conn = db.connect(self.cfg.db_path)
        gid = db.add_group(conn, "Scripting")
        conn.close()
        webapp._queue_single_links(self.cfg, [VID], gid)
        self.assertEqual(self._row()["channel_id"], gid)

    def test_known_video_keeps_its_channel(self):
        conn = db.connect(self.cfg.db_path)
        db.upsert_video(conn, "UCwatched", _info(), auto=0)
        conn.close()
        webapp._queue_single_links(self.cfg, [VID], db.UNSORTED_ID)
        row = self._row()
        self.assertEqual((row["channel_id"], row["single"]), ("UCwatched", 1))
        self.assertIsNone(row["single_lookup"])
        with mock.patch.object(webapp.watch, "fetch_video_info",
                               side_effect=AssertionError("no lookup")):
            webapp._process_single_queue(self.cfg)
        self.assertEqual(self.made, [VID])

    def test_one_failure_does_not_stop_the_rest(self):
        webapp._queue_single_links(self.cfg, [VID, VID2])
        with self._fetch({VID: ValueError("private video")}):
            with self.assertRaises(RuntimeError) as cm:
                webapp._process_single_queue(self.cfg)
        self.assertIn("1 video(s) failed", str(cm.exception))
        row = self._row()
        self.assertEqual(row["status"], "error")
        self.assertIn("private video", row["error"])
        self.assertEqual(self.made, [VID2])

    def test_a_failed_transcript_is_not_retried_forever(self):
        webapp._queue_single_links(self.cfg, [VID])

        def boom(cfg, vid):
            self.made.append(vid)
            raise RuntimeError("whisper died")
        with self._fetch(), mock.patch.object(webapp, "_make_transcript", boom):
            with self.assertRaises(RuntimeError):
                webapp._process_single_queue(self.cfg)
        self.assertEqual(self.made, [VID])
        self.assertEqual(self._row()["status"], "error")


class GroupTests(_Base):
    def test_create_and_names_are_unique(self):
        conn = db.connect(self.cfg.db_path)
        try:
            gid = db.add_group(conn, "Story Board", "film")
            self.assertEqual(gid, "grp-story-board")
            row = db.get_channel(conn, gid)
            self.assertEqual((row["kind"], row["active"], row["genre"]),
                             ("single", 0, "film"))
            for bad in ("story board", "Watched", "  "):
                with self.assertRaises(ValueError):
                    db.add_group(conn, bad)
            self.assertNotIn(gid, [c["channel_id"]
                                   for c in db.list_channels(conn)])
        finally:
            conn.close()


class SingleRoutesTests(_Base):
    def setUp(self):
        super().setUp()
        self.gate = threading.Event()
        self.runs = 0

        def fake(cfg):
            self.runs += 1
            self.gate.wait(5)
        p = mock.patch.object(webapp, "_process_single_queue", fake)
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
        self.assertNotIn('http-equiv="refresh"', html)
        self.assertIn('href="/single"', self.client.get("/").get_data(as_text=True))
        self.assertIn('href="/single"',
                      self.client.get("/watched").get_data(as_text=True))

    def test_watched_channels_are_not_offered(self):
        html = self.client.get("/single").get_data(as_text=True)
        self.assertNotIn("UCwatched", html)
        self.assertNotIn(">Watched<", html)
        self.assertIn(f'<option value="{db.UNSORTED_ID}"', html)
        r = self.client.post("/single/add", data={"links": VID,
                                                  "channel": "UCwatched"})
        self.assertIn("Unknown%20group", r.headers["Location"])

    def test_rejects_non_video_links(self):
        r = self.client.post("/single/add", data={
            "links": "https://www.youtube.com/@someone"})
        self.assertIn("Not%20a%20YouTube%20video%20link", r.headers["Location"])
        r = self.client.post("/single/add", data={"links": "  "})
        self.assertIn("Paste%20a%20video%20link", r.headers["Location"])
        self.assertEqual(self.runs, 0)

    def test_more_links_can_be_added_while_it_runs(self):
        r = self.client.post("/single/add", data={
            "links": f"https://youtu.be/{VID}\nhttps://youtu.be/{VID}"})
        self.assertIn("Queued%201%20video", r.headers["Location"])
        time.sleep(0.2)
        html = self.client.get("/single").get_data(as_text=True)
        self.assertIn("you can keep adding links", html)
        self.assertIn('data-busy="1"', html)
        self.assertIn(">queued<", html)
        r2 = self.client.post("/single/add", data={"links": VID2})
        self.assertIn("Queued%201%20video", r2.headers["Location"])
        self.assertIsNotNone(self._row(VID2))
        self.gate.set()
        time.sleep(0.4)
        self.assertEqual(self.runs, 1)    # one worker, it drains the queue

    def test_page_load_resumes_a_leftover_queue(self):
        webapp._queue_single_links(self.cfg, [VID])
        self.client.get("/single")
        time.sleep(0.2)
        self.assertEqual(self.runs, 1)

    def test_groups_create_filter_move_delete(self):
        r = self.client.post("/single/group/add", data={"name": "Scripting"})
        self.assertIn("group=grp-scripting", r.headers["Location"])
        r = self.client.post("/single/group/add", data={"name": "scripting"})
        self.assertIn("already%20exists", r.headers["Location"])
        self.client.post("/single/add", data={"links": VID,
                                              "channel": "grp-scripting"})
        self.client.post("/single/add", data={"links": VID2})
        self.assertEqual(self._row()["channel_id"], "grp-scripting")
        html = self.client.get("/single?group=grp-scripting").get_data(as_text=True)
        self.assertIn(f"watch?v={VID}", html)        # filtered to the group
        self.assertNotIn(f"watch?v={VID2}", html)
        self.assertIn("Scripting (1)", html)
        self.assertIn("delete group", html)
        r = self.client.post("/single/move", data={"video_id": VID2,
                                                   "channel": "grp-scripting"})
        self.assertIn("Moved%20to%20Scripting", r.headers["Location"])
        r = self.client.post("/single/group/delete",
                             data={"group_id": "grp-scripting"})
        self.assertIn("2%20video", r.headers["Location"])
        self.assertEqual(self._row()["channel_id"], db.UNSORTED_ID)
        self.assertEqual(self._row(VID2)["channel_id"], db.UNSORTED_ID)
        r = self.client.post("/single/group/delete",
                             data={"group_id": db.UNSORTED_ID})
        self.assertIn("Unknown%20group", r.headers["Location"])

    def _add_single(self):
        conn = db.connect(self.cfg.db_path)
        db.ensure_unsorted_channel(conn)
        db.add_group(conn, "Storyboard", "film")
        db.upsert_video(conn, db.UNSORTED_ID, _info(), auto=0)
        audio = self.cfg.audio_dir / "general" / f"{VID}.mp3"
        txt = self.cfg.transcripts_dir / "general" / f"{VID}.txt"
        for p in (audio, txt):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x", encoding="utf-8")
        db.set_video(conn, VID, single=1, status="transcribed",
                     audio_path=str(audio), transcript_path=str(txt))
        conn.close()
        return audio, txt

    def test_move_takes_the_files_along(self):
        audio, txt = self._add_single()
        self.assertIn(f"/transcript/{VID}",
                      self.client.get("/single").get_data(as_text=True))
        self.client.post("/single/move", data={"video_id": VID,
                                               "channel": "grp-storyboard"})
        row = self._row()
        self.assertEqual(row["channel_id"], "grp-storyboard")
        self.assertFalse(audio.exists())
        self.assertTrue(Path(row["audio_path"]).exists())
        self.assertIn("film", row["transcript_path"])
        r = self.client.post("/single/move", data={"video_id": VID,
                                                   "channel": "UCwatched"})
        self.assertIn("Unknown%20group", r.headers["Location"])

    def test_retry_and_delete(self):
        self._add_single()
        conn = db.connect(self.cfg.db_path)
        db.set_video(conn, VID, status="error", error="boom")
        conn.close()
        self.assertIn(">Retry<", self.client.get("/single").get_data(as_text=True))
        self.client.post("/single/retry", data={"video_id": VID})
        self.assertEqual(self._row()["status"], "new")
        self.gate.set()
        time.sleep(0.3)
        r = self.client.post("/videos/delete", data={"video_id": VID,
                                                     "back": "single"})
        self.assertTrue(r.headers["Location"].startswith("/single?"))
        self.assertIsNone(self._row())
        r = self.client.post("/videos/delete", data={"video_id": "nope"})
        self.assertTrue(r.headers["Location"].startswith("/?"))


if __name__ == "__main__":
    unittest.main()
