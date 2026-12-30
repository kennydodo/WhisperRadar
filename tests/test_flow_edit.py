"""Images download straight into images\\, and Edit in Flow edits one of them."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import wr_tmp  # noqa: E402

from whisperradar import image_versions, studio  # noqa: E402


class FlowImagesFolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pdir = Path(self.tmp.name) / "prod"
        self.repo = Path(self.tmp.name) / "repo"
        (self.pdir / "images").mkdir(parents=True)
        (self.repo / "state").mkdir(parents=True)

    def tearDown(self):
        wr_tmp.cleanup(self.tmp)

    def test_a_picture_saved_under_another_extension_gets_the_shot_name(self):
        (self.pdir / "images" / "S01_01.jpg").write_bytes(b"JPG")
        adopted = studio._adopt_flowbatch_outputs(self.pdir, ["S01_01.png"], "2k")
        self.assertEqual(adopted, ["S01_01.png"])
        self.assertEqual([p.name for p in (self.pdir / "images").iterdir()], ["S01_01.png"])

    def test_flow_links_outlast_the_run_state(self):
        state = self.repo / "state" / "wr-7.json"
        image = self.pdir / "images" / "S01_01.png"
        image.write_bytes(b"PNG")
        state.write_text(json.dumps({"items": {"S01_01": {
            "files": [str(image)], "assetUrl": "https://flow/edit/1"}}}), encoding="utf-8")
        studio.remember_flow_assets(self.pdir, self.repo, 7)
        state.write_text(json.dumps({"items": {}}), encoding="utf-8")
        studio.remember_flow_assets(self.pdir, self.repo, 7)
        self.assertEqual(studio.flow_asset_of(self.repo, 7, image)["url"],
                         "https://flow/edit/1")

    def test_a_deleted_picture_is_kept_aside_and_does_not_come_back(self):
        old = self.pdir / "flow_images"
        old.mkdir()
        for p in ("S01_01.png", "S01_01_2k.png", "S02_01.png"):
            (old / p).write_bytes(b"OLD")
        for _ in range(2):
            (self.pdir / "images" / "S01_01.png").write_bytes(b"NEW")
            self.assertTrue(studio.delete_image(self.pdir, "S01_01.png", keep=True))
        deleted = self.pdir / "deleted"
        self.assertEqual(sorted(p.name for p in deleted.glob("*.png")),
                         ["S01_01.png", "S01_01_2.png"])
        self.assertEqual(sorted(p.name for p in (deleted / "flow_images").iterdir()),
                         ["S01_01.png", "S01_01_2k.png"])
        self.assertEqual([p.name for p in old.iterdir()], ["S02_01.png"])
        self.assertEqual(studio._adopt_flowbatch_outputs(self.pdir, ["S01_01.png"], "2k"), [])
        self.assertFalse(studio.delete_image(self.pdir, "../x.png", keep=True))

    def test_an_unfinished_earlier_run_shows_at_the_start(self):
        out = self.pdir / "flow_images"
        out.mkdir()
        (out / "S01_01.png").write_bytes(b"MASTER")
        (out / "S01_01_2k.png").write_bytes(b"UPSCALED")
        (out / "S01_02.png").write_bytes(b"UNFINISHED")
        (self.pdir / "shotlist.json").write_text(json.dumps({"images": [
            {"file": n, "prompt": "p"} for n in ("S01_01.png", "S01_02.png")]}),
            encoding="utf-8")
        (self.repo / "state" / "wr-7.json").write_text(json.dumps({"items": {
            "a": {"status": "done", "files": [str(out / "S01_01.png"),
                                              str(out / "S01_01_2k.png")]},
            "b": {"status": "running", "files": []}}}), encoding="utf-8")
        self.assertEqual(studio.adopt_left_behind(self.pdir, self.repo, 7), ["S01_01.png"])
        image = self.pdir / "images" / "S01_01.png"
        self.assertEqual(image.read_bytes(), b"UPSCALED")
        self.assertEqual((out / "S01_01.png").read_bytes(), b"MASTER")
        image.unlink()                       # deleted to be drawn again
        self.assertEqual(studio.adopt_left_behind(self.pdir, self.repo, 7), [])

    def test_nothing_downloaded_adopts_nothing(self):
        self.assertEqual(studio._adopt_flowbatch_outputs(self.pdir, ["S01_01.png"], "2k"), [])

    def test_flow_asset_is_the_newest_record_of_that_file(self):
        image = self.pdir / "images" / "S01_01.png"
        for job, stamp, url in (("wr-7", "2026-01-01", "old"), ("wr-7-edit", "2026-02-01", "new")):
            (self.repo / "state" / f"{job}.json").write_text(json.dumps({"items": {"s01_01": {
                "files": [str(image)], "updatedAt": stamp, "assetUrl": url}}}), encoding="utf-8")
        self.assertEqual(studio.flow_asset_of(self.repo, 7, image)["url"], "new")

    def _edit(self, **kwargs):
        (self.pdir / "images" / "S01_01.png").write_bytes(b"PNG")
        (self.pdir / "refs").mkdir(exist_ok=True)
        (self.pdir / "refs" / "Maya.png").write_bytes(b"R")
        (self.pdir / "shotlist.json").write_text(json.dumps(
            {"images": [{"file": "S01_01.png", "prompt": "a red barn", "refs": ["Maya"]}]}),
            encoding="utf-8")
        seen = {}

        def fake_stream(cmd, repo, log, cancel, on_line=None):
            seen["cmd"] = cmd
            job = json.loads(Path(cmd[cmd.index("--job") + 1]).read_text(encoding="utf-8"))
            seen["job"] = job
            out = Path(job["outputsDir"]) / job["images"][0]["file"]
            out.write_bytes(b"EDITED")
            (self.repo / "state" / "wr-7-edit.json").write_text(json.dumps({"items": {"x": {
                "files": [str(out)], "updatedAt": "2026", "assetUrl": "https://x/edit/9"}}}),
                encoding="utf-8")
            return 0, []

        run = studio.run_flowbatch_edit.__wrapped__
        with mock.patch.object(studio, "flowbatch_ready", return_value=True), \
                mock.patch.object(studio, "flowbatch_dir", return_value=self.repo), \
                mock.patch.object(studio, "flow_project_url_for", return_value=("https://x/project/1", "t")), \
                mock.patch.object(studio, "production_frame", return_value="16:9"), \
                mock.patch.object(studio, "flow_images_model", return_value="m"), \
                mock.patch.object(studio, "set_flowbatch_tier"), \
                mock.patch.object(studio, "_flowbatch_stream", side_effect=fake_stream), \
                mock.patch("whisperradar.chrome_profile.apply"):
            seen["version"] = run(SimpleNamespace(renderly_upscale=0), self.pdir, 7,
                                  "S01_01.png", "make it blue", **kwargs)
        return seen

    def test_without_a_flow_link_the_picture_is_uploaded_and_changed(self):
        seen = self._edit(refs=["Maya"])
        item = seen["job"]["images"][0]
        self.assertNotIn("editInstruction", item)
        self.assertEqual(item["refs"][0]["path"], str(self.pdir / "images" / "S01_01.png"))
        self.assertTrue(item["refs"][0]["uploadName"].startswith("S01_01_edit_source_"))
        self.assertEqual(item["refs"][1], "Maya")
        self.assertIn("Change: make it blue", item["prompt"])

    def test_an_edit_is_saved_as_a_version_and_leaves_the_picture_alone(self):
        (self.repo / "state" / "wr-7.json").write_text(json.dumps({"items": {"S01_01": {
            "files": ["S01_01.png"], "assetUrl": "https://x/edit/1"}}}), encoding="utf-8")
        seen = self._edit(refs=["Maya"])
        self.assertIn("--no-resume", seen["cmd"])
        self.assertNotIn("--new-project", seen["cmd"])
        item = seen["job"]["images"][0]
        self.assertEqual(item["editInstruction"], "make it blue")
        self.assertEqual(item["editSearchPrompt"], "a red barn")
        self.assertEqual(item["refs"], ["Maya"])
        self.assertEqual(item["editRefPaths"], [str((self.pdir / "refs" / "Maya.png").resolve())])
        self.assertEqual((self.pdir / "images" / "S01_01.png").read_bytes(), b"PNG")
        found = image_versions.versions(self.pdir, "S01_01.png")
        self.assertEqual([v["current"] for v in found], [True, False])
        self.assertEqual(found[1]["file"], seen["version"])

    def test_picking_a_version_keeps_the_replaced_one(self):
        seen = self._edit()
        image_versions.pick(self.pdir, "S01_01.png", seen["version"], {})
        self.assertEqual((self.pdir / "images" / "S01_01.png").read_bytes(), b"EDITED")
        self.assertEqual(image_versions.current_asset(self.pdir, "S01_01.png")["url"],
                         "https://x/edit/9")
        was = image_versions.versions(self.pdir, "S01_01.png")[0]["file"]
        image_versions.pick(self.pdir, "S01_01.png", was, {})
        self.assertEqual((self.pdir / "images" / "S01_01.png").read_bytes(), b"PNG")
        self.assertEqual(len(image_versions.versions(self.pdir, "S01_01.png")), 2)

    def test_picking_something_that_is_not_a_version_is_refused(self):
        (self.pdir / "images" / "S01_01.png").write_bytes(b"PNG")
        with self.assertRaises(RuntimeError):
            image_versions.pick(self.pdir, "S01_01.png", "..\\..\\x.png", {})

if __name__ == "__main__":
    unittest.main()
