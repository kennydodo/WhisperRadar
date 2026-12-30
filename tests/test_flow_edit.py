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

from whisperradar import studio  # noqa: E402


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

    def test_nothing_downloaded_adopts_nothing(self):
        self.assertEqual(studio._adopt_flowbatch_outputs(self.pdir, ["S01_01.png"], "2k"), [])

    def test_flow_asset_is_the_newest_record_of_that_file(self):
        image = self.pdir / "images" / "S01_01.png"
        for job, stamp, url in (("wr-7", "2026-01-01", "old"), ("wr-7-edit", "2026-02-01", "new")):
            (self.repo / "state" / f"{job}.json").write_text(json.dumps({"items": {"s01_01": {
                "files": [str(image)], "updatedAt": stamp, "assetUrl": url}}}), encoding="utf-8")
        self.assertEqual(studio.flow_asset_of(self.repo, 7, image)["url"], "new")

    def test_edit_job_edits_the_existing_picture_and_never_makes_a_project(self):
        (self.pdir / "images" / "S01_01.png").write_bytes(b"PNG")
        (self.pdir / "shotlist.json").write_text(json.dumps(
            {"images": [{"file": "S01_01.png", "prompt": "a red barn"}]}), encoding="utf-8")
        seen = {}

        def fake_stream(cmd, repo, log, cancel, on_line=None):
            seen["cmd"] = cmd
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
            run(SimpleNamespace(renderly_upscale=0), self.pdir, 7, "S01_01.png", "make it blue")
        cmd = seen["cmd"]
        self.assertIn("--no-resume", cmd)
        self.assertNotIn("--new-project", cmd)
        job = json.loads(Path(cmd[cmd.index("--job") + 1]).read_text(encoding="utf-8"))
        self.assertEqual(job["outputsDir"], str(self.pdir / "images"))
        self.assertEqual(job["images"][0]["editInstruction"], "make it blue")
        self.assertEqual(job["images"][0]["editSearchPrompt"], "a red barn")


if __name__ == "__main__":
    unittest.main()
