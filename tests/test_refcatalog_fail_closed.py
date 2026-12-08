"""A failed write of the active list must never reopen references the user excluded."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from whisperradar import refcatalog as rc  # noqa: E402

NAMES = ["CH_JOE.png", "CH_JOE_40S.png", "OBJ_PHONE.png"]


class FailClosedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pdir = Path(self.tmp.name)
        (self.pdir / "refs").mkdir()
        for n in NAMES:
            (self.pdir / "refs" / n).write_bytes(b"x")
        (self.pdir / "subtitles.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nJoe in his 40s uses a phone.\n", encoding="utf-8")
        rc.build_catalog(self.pdir)
        rc.set_manual(self.pdir, remove=["CH_JOE_40S"])

    def tearDown(self):
        self.tmp.cleanup()

    def stale(self):
        st = json.loads((self.pdir / rc.ACTIVE).read_text(encoding="utf-8"))
        st["rules"] = 0                      # forces a recompute that wants to save
        (self.pdir / rc.ACTIVE).write_text(json.dumps(st), encoding="utf-8")

    def test_normal_filtering_leaves_the_excluded_one_out(self):
        self.assertEqual(rc.filter_names(self.pdir, NAMES), ["CH_JOE.png", "OBJ_PHONE.png"])

    def test_a_failed_save_does_not_reopen_it(self):
        self.stale()
        with mock.patch.object(rc, "_write_json", side_effect=OSError("locked")):
            self.assertEqual(rc.filter_names(self.pdir, NAMES), ["CH_JOE.png", "OBJ_PHONE.png"])

    def test_if_the_list_itself_cannot_be_computed_the_saved_exclusions_still_apply(self):
        with mock.patch.object(rc, "active_stems", side_effect=OSError("boom")):
            out = rc.filter_names(self.pdir, NAMES)
        self.assertNotIn("CH_JOE_40S.png", out)
        self.assertIn("CH_JOE.png", out)

    def test_without_a_catalog_every_name_stays(self):
        (self.pdir / rc.CATALOG).unlink()
        with mock.patch.object(rc, "active_stems", side_effect=OSError("boom")):
            self.assertEqual(rc.filter_names(self.pdir, NAMES), NAMES)


if __name__ == "__main__":
    unittest.main()
