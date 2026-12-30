"""Adopting a plan v2 shotlist must pass the same checks against the approved storyboard that a
saved edit passes, keep the old shotlist, and honour the explicit 'use it anyway' box."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from whisperradar import storyboard as sb

ROW = {"starts_with": "x y z", "scene": 1, "type": "SCN", "motion": "ZI", "who": ["Joe"],
       "where": "kitchen", "objects": ["bin"], "status": "actual", "action": "stands",
       "counts": "2 bins", "asset": "S01_01"}
MAPS = {"characters": {"Joe": ["CH_JOE"]}, "locations": {"kitchen": "BG_KITCHEN"},
        "objects": {"bin": "OBJ_BIN"}}
GOOD = "Joe (CH_JOE) stands in the kitchen (BG_KITCHEN) beside two bins (OBJ_BIN)."
BAD = "Joe (CH_JOE) stands in the kitchen (BG_KITCHEN) beside one bin (OBJ_BIN)."
REFS = ["CH_JOE", "BG_KITCHEN", "OBJ_BIN"]
SRT = "1\n00:00:00,000 --> 00:00:02,000\nHello there.\n\n2\n00:00:02,000 --> 00:00:04,000\nSecond cue.\n"


class AdoptChecksTests(unittest.TestCase):
    def setUp(self):
        from tests import wr_tmp  # noqa: F401
        from whisperradar import autorun, db, studio
        from whisperradar.config import load_config
        from whisperradar.webapp import create_app
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(__file__).resolve().parents[1]
        self.cfg = load_config(root / "config.yaml")
        self.cfg.db_path = Path(self.tmp.name) / "wr.db"
        self.cfg.studio_dir = Path(self.tmp.name) / "studio"
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        self.pid = db.create_production(conn, "Adopt Title", "general", None, None)
        db.update_production(conn, self.pid, stage="shots")
        conn.commit()
        conn.close()
        self.pdir = studio.prod_dir(self.cfg, self.pid)
        (self.pdir / "plan_v2").mkdir(parents=True, exist_ok=True)
        (self.pdir / "subtitles.srt").write_text(SRT, encoding="utf-8")
        for patch in (mock.patch.object(studio, "shotlist_structural_faults", return_value=[]),
                      mock.patch.object(autorun, "coverage_gap", return_value=None),
                      mock.patch.object(autorun, "_advance")):
            patch.start()
            self.addCleanup(patch.stop)
        self.client = create_app(self.cfg).test_client()
        self.old = json.dumps({"shots": [], "images": [], "note": "old"})
        (self.pdir / "shotlist.json").write_text(self.old, encoding="utf-8")

    def storyboard(self, approved=True):
        sb.save(self.pdir, [dict(ROW)], [(1, 2)], "style", approved=approved,
                compiled={"S01_01": sb.row_hash(ROW)}, **MAPS)

    def plan2(self, prompt, refs=REFS):
        data = {"shots": [], "images": [{"file": "S01_01", "prompt": prompt, "refs": refs}]}
        (self.pdir / "plan_v2" / "shotlist.json").write_text(json.dumps(data), encoding="utf-8")

    def adopt(self, **form):
        return self.client.post(f"/studio/{self.pid}/plan2/adopt", data=form)

    def current(self):
        return (self.pdir / "shotlist.json").read_text(encoding="utf-8")

    def test_a_plan_that_breaks_the_approved_storyboard_is_not_adopted(self):
        self.storyboard()
        self.plan2(BAD)
        r = self.adopt()
        self.assertEqual(self.current(), self.old)
        self.assertIn("not%20adopted", r.headers["Location"].lower().replace("+", "%20"))
        self.assertFalse(list(self.pdir.glob("shotlist_before_plan2_*.json")))

    def test_a_foreign_background_is_not_adopted(self):
        self.storyboard()
        self.plan2(GOOD, REFS + ["BG_PHARMACY"])
        self.adopt()
        self.assertEqual(self.current(), self.old)

    def test_the_box_adopts_it_anyway_and_keeps_the_old_shotlist(self):
        self.storyboard()
        self.plan2(BAD)
        self.adopt(accept_faults="1")
        self.assertIn("one bin", self.current())
        kept = list(self.pdir.glob("shotlist_before_plan2_*.json"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(encoding="utf-8"), self.old)

    def test_a_clean_plan_is_adopted(self):
        self.storyboard()
        self.plan2(GOOD)
        self.adopt()
        self.assertIn("two bins", self.current())

    def test_no_approved_storyboard_means_no_extra_check(self):
        self.storyboard(approved=False)
        self.plan2(BAD)
        self.adopt()
        self.assertIn("one bin", self.current())

    def test_the_form_has_the_box(self):
        html = (Path(__file__).resolve().parents[1] / "whisperradar" / "templates"
                / "studio_detail.html").read_text(encoding="utf-8")
        self.assertIn('name="accept_faults"', html.split("/plan2/adopt", 1)[1][:900])


if __name__ == "__main__":
    unittest.main()
