"""Manual corrections and pasted shotlists must pass the same checks as the app's own writer,
keep a backup, refuse a stale page, and never hide a mismatch by refreshing a fingerprint."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_storyboard import ALLOWED, make_cues
from whisperradar import storyboard as sb


def srow(**kw):
    base = {"starts_with": "x y z", "scene": 1, "type": "SCN", "motion": "ZI", "who": ["Joe"],
            "where": "kitchen", "objects": ["bin"], "status": "actual", "action": "stands",
            "counts": "2 bins", "asset": "S01_01"}
    base.update(kw)
    return base


MAPS = {"characters": {"Joe": ["CH_JOE"]}, "locations": {}, "objects": {"bin": "OBJ_BIN"}}
GOOD = "Joe (CH_JOE) stands in the kitchen beside two bins (OBJ_BIN)."
BAD = "Joe (CH_JOE) stands in the kitchen beside one bin (OBJ_BIN)."


class SafeCorrectionTests(unittest.TestCase):
    def setUp(self):
        from tests import wr_tmp  # noqa: F401
        from whisperradar import briefs, db, studio
        from whisperradar import webstages as ws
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
        self.pid = db.create_production(conn, "SB Title", "general", None, None)
        db.update_production(conn, self.pid, stage="shots")
        conn.commit()
        conn.close()
        self.pdir = studio.prod_dir(self.cfg, self.pid)
        self.pdir.mkdir(parents=True, exist_ok=True)
        prof = briefs.resolve_profile("custom", custom=json.dumps({"allowed": ALLOWED}))
        plan = {"cues": make_cues(4.0), "profile": prof}
        p = mock.patch.object(ws, "_storyboard_inputs",
                              return_value=({}, plan, prof, 12.0, 0, ALLOWED))
        p.start()
        self.addCleanup(p.stop)
        self.client = create_app(self.cfg).test_client()
        from whisperradar.webapp import _file_version
        self.version = _file_version

    def seed(self, prompt=GOOD, stale=False):
        r = srow()
        sb.save(self.pdir, [r], [(1, 2)], "style", approved=True,
                compiled={"S01_01": "stale" if stale else sb.row_hash(r)}, **MAPS,
                compiled_refs={"S01_01": ["CH_JOE", "OBJ_BIN"]})
        self.shot = {"shots": [], "images": [{"file": "S01_01", "prompt": prompt,
                                              "refs": ["CH_JOE", "OBJ_BIN"]}]}
        (self.pdir / "shotlist.json").write_text(json.dumps(self.shot), encoding="utf-8")

    def post_shotlist(self, text, **form):
        from whisperradar.webapp import _file_version
        form.setdefault("base_version", _file_version(self.pdir / "shotlist.json"))
        return self.client.post(f"/studio/{self.pid}/shotlist/save",
                                data={"shotlist": text, **form})

    def current(self):
        return (self.pdir / "shotlist.json").read_text(encoding="utf-8")

    def backups(self, pattern):
        return sorted(self.pdir.glob(pattern))

    def shot_with(self, prompt):
        d = json.loads(json.dumps(self.shot))
        d["images"][0]["prompt"] = prompt
        return json.dumps(d)

    def test_a_failing_shotlist_is_refused_unless_accepted(self):
        self.seed()
        before = self.current()
        r = self.post_shotlist(self.shot_with(BAD))
        self.assertEqual(self.current(), before)
        self.assertIn("Not%20saved", r.headers["Location"])
        self.assertFalse(self.backups("shotlist_before_save_*.json"))
        self.post_shotlist(self.shot_with(BAD), accept_faults="1")
        self.assertIn("one bin", self.current())
        backups = self.backups("shotlist_before_save_*.json")
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), before)

    def test_a_clean_shotlist_is_saved_with_a_backup(self):
        self.seed()
        before = self.current()
        self.post_shotlist(self.shot_with(GOOD + " Light from the window."))
        self.assertIn("Light from the window", self.current())
        self.assertEqual(self.backups("shotlist_before_save_*.json")[0]
                         .read_text(encoding="utf-8"), before)

    def test_a_page_older_than_the_file_cannot_overwrite_it(self):
        self.seed()
        old_version = self.version(self.pdir / "shotlist.json")
        (self.pdir / "shotlist.json").write_text(self.shot_with(GOOD + " Edited elsewhere."),
                                                 encoding="utf-8")
        before = self.current()
        self.post_shotlist(self.shot_with(GOOD + " From the old page."), base_version=old_version)
        self.assertEqual(self.current(), before)

    def test_no_storyboard_means_no_extra_checks(self):
        (self.pdir / "shotlist.json").write_text("{}", encoding="utf-8")
        self.post_shotlist(json.dumps({"shots": [], "images": [{"file": "a", "prompt": "x"}]}))
        self.assertIn('"prompt": "x"', self.current())

    def test_refresh_only_refreshes_rows_that_pass(self):
        self.seed(prompt=GOOD, stale=True)
        self.assertEqual(sb.out_of_date(sb.load(self.pdir)), ["S01_01"])
        v = self.version(sb.path(self.pdir))
        self.client.post(f"/studio/{self.pid}/storyboard/refresh", data={"base_version": v})
        self.assertEqual(sb.out_of_date(sb.load(self.pdir)), [])
        self.assertTrue(self.backups("storyboard_before_refresh_*.json"))

    def test_refresh_keeps_a_mismatch_visible(self):
        self.seed(prompt=BAD, stale=True)
        self.client.post(f"/studio/{self.pid}/storyboard/refresh", data={})
        self.assertEqual(sb.out_of_date(sb.load(self.pdir)), ["S01_01"])
        self.assertFalse(self.backups("storyboard_before_refresh_*.json"))

    def test_refresh_never_touches_rows_maps_or_prompts(self):
        self.seed(prompt=GOOD, stale=True)
        before = sb.load(self.pdir)
        shot_before = self.current()
        self.client.post(f"/studio/{self.pid}/storyboard/refresh", data={})
        after = sb.load(self.pdir)
        for k in ("rows", "characters", "locations", "objects", "approved", "style"):
            self.assertEqual(before[k], after[k])
        self.assertEqual(self.current(), shot_before)

    def test_refresh_refuses_a_stale_page(self):
        self.seed(prompt=GOOD, stale=True)
        self.client.post(f"/studio/{self.pid}/storyboard/refresh", data={"base_version": "old"})
        self.assertEqual(sb.out_of_date(sb.load(self.pdir)), ["S01_01"])

    def test_storyboard_save_refuses_a_stale_page(self):
        self.seed()
        before = sb.path(self.pdir).read_text(encoding="utf-8")
        self.client.post(f"/studio/{self.pid}/storyboard/save",
                         data={"action_1": "changed", "base_version": "old"})
        self.assertEqual(sb.path(self.pdir).read_text(encoding="utf-8"), before)

    def test_a_save_without_the_version_token_is_refused(self):
        self.seed()
        before = self.current()
        self.client.post(f"/studio/{self.pid}/shotlist/save",
                         data={"shotlist": json.dumps(dict(self.shot, shots=[]))})
        self.assertEqual(self.current(), before)
        before = sb.path(self.pdir).read_text(encoding="utf-8")
        self.client.post(f"/studio/{self.pid}/storyboard/save", data={"action_1": "changed"})
        self.assertEqual(sb.path(self.pdir).read_text(encoding="utf-8"), before)

    def test_edit_page_carries_the_version_and_the_new_fields(self):
        self.seed(stale=True)
        page = self.client.get(f"/studio/{self.pid}/storyboard/edit").data.decode()
        self.assertIn("name='base_version'", page)
        for name in ("positions_1", "counts_1", "screens_1"):
            self.assertIn(f"name='{name}'", page)
        self.assertIn("Check and refresh these shots", page)


class FingerprintTests(unittest.TestCase):
    ROWS = [{"who": ["Joe"], "action": "a"}]

    def fp(self, **over):
        args = dict(rows=self.ROWS, narrations=["one"], style="s", row_refs=[["CH_JOE"]],
                    ref_defs={"CH_JOE": "a man in his fifties"}, bible="b", judge="zai")
        args.update(over)
        return sb.prompt_fingerprint(**args)

    def test_same_inputs_same_fingerprint(self):
        self.assertEqual(self.fp(), self.fp())

    def test_every_input_changes_it(self):
        base = self.fp()
        for over in ({"narrations": ["two"]},
                     {"ref_defs": {"CH_JOE": "a boy of ten"}},
                     {"bible": "other"}, {"judge": ""}, {"style": "t"},
                     {"row_refs": [["CH_JOE_CHILD"]]},
                     {"rows": [{"who": ["Joe"], "action": "a", "positions": "Joe left"}]}):
            self.assertNotEqual(self.fp(**over), base, over)

if __name__ == "__main__":
    unittest.main()
