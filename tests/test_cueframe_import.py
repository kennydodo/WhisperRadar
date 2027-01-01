"""Import from CueFrame: four files per video, no duplicates, CueFrame untouched.

Uses made-up projects and tiny ffmpeg-made media; no network, no paid services.
"""
import array
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import wr_tmp  # noqa: E402

from whisperradar import cueframe_import as cf, db, studio  # noqa: E402
from whisperradar.config import load_config  # noqa: E402
from whisperradar.webapp import create_app  # noqa: E402


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def pcm(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le",
                          "-ac", "1", "-ar", "8000", "-"], capture_output=True,
                         check=True).stdout
    return array.array("h", raw)


def loud(samples, second):
    window = samples[int(second * 8000):int((second + 0.2) * 8000)]
    return max(map(abs, window)) > 1000


def snapshot(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*") if p.is_file()}


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class CueFrameImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(wr_tmp.cleanup, self.tmp)
        base = Path(self.tmp.name)
        self.cfg = load_config(ROOT / "config.yaml")
        self.cfg.db_path = base / "wr.db"
        self.cfg.studio_dir = base / "studio"
        self.root = base / "productions"
        self.root.mkdir()
        self.projects = base / "cueframe" / "projects"
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        db.set_setting(conn, "productions_root", str(self.root))
        db.set_setting(conn, cf.SETTING, str(self.projects))
        self.chan = db.create_own_channel(conn, "Alicia")
        conn.execute("INSERT INTO channels (name, channel_id) VALUES ('Rival', 'c1')")
        conn.execute("INSERT INTO videos (channel_id, video_id, title, url)"
                     " VALUES ('c1', 'vid1', 'Their video', 'u')")
        conn.commit()
        conn.close()
        self.pdir = self.make_project("proj_a", "Why we save")
        app = create_app(self.cfg)
        app.config["TESTING"] = True
        self.client = app.test_client()

    def make_project(self, pid, title):
        folder = self.projects / pid
        (folder / "assets" / "audio").mkdir(parents=True)
        (folder / "exports").mkdir()
        for name in ("one", "two"):
            ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                   str(folder / "assets" / "audio" / f"{name}.mp3"))
        address = f"/api/projects/{pid}/assets/audio/"
        words = lambda *w: [{"word": t, "startSec": s, "endSec": e} for t, s, e in w]
        self.data = {
            "id": pid, "title": title, "fps": 30, "activeFormat": "16:9",
            "audioMode": "per_segment", "updatedAt": "2020-01-01T00:00:00.000Z",
            "sourceScript": "Money first.<#0.6#>Then rest.",
            "style": {"intro": {"durationSec": 1}},
            "narrationSegments": [
                {"label": "Hook", "text": "Money first.", "startSec": 0, "endSec": 1,
                 "audioAssetPath": address + "one.mp3",
                 "words": words(("Money", 0, 0.4), ("first.", 0.4, 0.9))},
                {"label": "Body", "text": "Then rest.", "startSec": 3, "endSec": 4,
                 "audioAssetPath": address + "two.mp3",
                 "words": words(("<#0.6#>", 3, 3.1), ("Then", 3.1, 3.4),
                                ("rest.", 3.4, 3.8))}]}
        self.save(folder)
        self.export(folder, "v_16x9_a.mp4", 6)
        return folder

    def save(self, folder):
        (folder / "project.json").write_text(json.dumps(self.data), encoding="utf-8")

    def export(self, folder, name, seconds):
        ffmpeg("-f", "lavfi", "-i", f"color=c=black:s=64x36:d={seconds}",
               "-pix_fmt", "yuv420p", str(folder / "exports" / name))

    def post(self, url="/cueframe/import", **form):
        data = {"project": "proj_a", "export": "v_16x9_a.mp4", "title": "Why we save",
                "own_channel_id": str(self.chan), "status": "ready", **form}
        response = self.client.post(url, data=data)
        self.assertEqual(response.status_code, 302)
        from urllib.parse import unquote
        return unquote(response.headers["Location"])

    def productions(self):
        conn = db.connect(self.cfg.db_path)
        try:
            return [dict(r) for r in db.list_productions(conn)]
        finally:
            conn.close()

    def test_imports_four_files_as_ready_and_leaves_cueframe_alone(self):
        before = snapshot(self.projects)
        self.assertIn("Imported", self.post(inspired="Their video [vid1]"))
        self.assertEqual(snapshot(self.projects), before)
        (prod,) = self.productions()
        self.assertEqual((prod["status"], prod["stage"], prod["own_channel_id"],
                          prod["source_video_id"]),
                         ("ready", "review", self.chan, "vid1"))
        out = studio.prod_dir(self.cfg, prod["id"])
        self.assertEqual(out.parent.name, "Alicia")
        for name in cf.FILES:
            self.assertTrue((out / name).is_file(), name)
        self.assertEqual((out / "script.md").read_text(encoding="utf-8"),
                         "Money first. Then rest.\n")
        srt = (out / "subtitles.srt").read_text(encoding="utf-8")
        self.assertIn("00:00:01,000 --> 00:00:02,050\nMoney first.", srt)
        self.assertIn("Then rest.", srt)
        self.assertNotIn("<#", srt)
        # 1s intro, then voice at 1-2s and 4-5s, silent elsewhere, video length
        sound = pcm(out / "audio.mp3")
        self.assertAlmostEqual(len(sound) / 8000, 6, delta=0.15)
        self.assertEqual([loud(sound, t) for t in (0.4, 1.4, 2.8, 4.4, 5.6)],
                         [False, True, False, True, False])
        conn = db.connect(self.cfg.db_path)
        self.assertEqual(db.get_video(conn, "vid1")["produced"], 1)
        conn.close()
        conn = db.connect(self.cfg.db_path)
        self.assertLessEqual({"script", "audio", "srt", "merge", "review"},
                             set(db.latest_steps(conn, prod["id"])))
        conn.close()
        self.assertIn(b"Why we save", self.client.get("/finished").data)
        self.assertEqual(list(self.root.rglob(".cueframe-import-*")), [])

    def test_a_second_import_is_refused(self):
        self.post()
        self.assertIn("already in the catalogue", self.post(title="Renamed"))
        self.assertEqual(len(self.productions()), 1)

    def test_already_published_keeps_the_date_given(self):
        self.post(status="published", published_on="2026-05-04")
        (prod,) = self.productions()
        self.assertEqual((prod["status"], prod["published_at"]),
                         ("published", "2026-05-04 12:00:00"))

    def test_missing_voice_piece_means_no_narration_file_and_says_which(self):
        (self.pdir / "assets" / "audio" / "two.mp3").unlink()
        self.assertIn("no voice recording for Body", self.post())
        out = studio.prod_dir(self.cfg, self.productions()[0]["id"])
        self.assertTrue((out / "final.mp4").is_file())
        self.assertFalse((out / "audio.mp3").exists())

    def test_an_unfinished_export_is_not_offered_or_imported(self):
        (self.pdir / "exports" / "v_16x9_b.mp4").write_bytes(b"half written")
        page = self.client.get("/cueframe?project=proj_a").data
        self.assertNotIn(b"v_16x9_b.mp4", page)
        self.assertIn("still rendering", self.post(export="v_16x9_b.mp4"))
        self.assertEqual(self.productions(), [])

    def test_a_failed_copy_leaves_nothing_behind(self):
        with mock.patch.object(cf.shutil, "copyfile", side_effect=OSError("disk full")):
            self.assertIn("disk full", self.post())
        self.assertEqual(self.productions(), [])
        self.assertEqual([p.name for p in self.root.rglob("*") if p.is_file()], [])

    def test_update_replaces_files_and_keeps_the_entry(self):
        self.post(title="My own title")
        (before,) = self.productions()
        time.sleep(0.05)
        self.export(self.pdir, "v_16x9_b.mp4", 8)
        self.data["sourceScript"] = "A new script."
        self.save(self.pdir)
        self.assertIn(b"Newer export available", self.client.get("/cueframe").data)
        self.assertIn("Tick the box", self.post("/cueframe/update", export="v_16x9_b.mp4"))
        self.assertIn("Updated", self.post("/cueframe/update", export="v_16x9_b.mp4",
                                           confirm="1"))
        (after,) = self.productions()
        self.assertEqual((after["id"], after["title"], after["status"]),
                         (before["id"], "My own title", "ready"))
        self.assertEqual(after["cueframe_export"], "v_16x9_b.mp4")
        out = studio.prod_dir(self.cfg, after["id"])
        self.assertEqual((out / "script.md").read_text(encoding="utf-8"),
                         "A new script.\n")
        self.assertAlmostEqual(len(pcm(out / "audio.mp3")) / 8000, 8, delta=0.15)

    def test_asset_paths_cannot_leave_the_project(self):
        outside = self.projects / "secret.mp3"
        outside.write_bytes(b"x")
        project = cf.load_project(self.pdir)
        self.assertIsNone(cf._asset(
            project, "/api/projects/proj_a/assets/../../secret.mp3"))


if __name__ == "__main__":
    unittest.main()
