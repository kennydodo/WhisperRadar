import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from whisperradar import beats, storyboard as sb, studio  # noqa: E402

CHARS = {"Joe": ["CH_JOE"], "Claire": ["CH_CLAIRE"]}
LOCS = {"home kitchen": "BG_HOME_KITCHEN"}
OBJS = {"laptop": "OBJ_LAPTOP"}
ROW = {"who": ["Joe", "Claire"], "where": "home kitchen", "objects": ["laptop"]}
REFS = ["CH_JOE", "CH_CLAIRE", "BG_HOME_KITCHEN", "OBJ_LAPTOP"]


class NameRefsTests(unittest.TestCase):
    def test_every_ref_is_named_after_its_subject(self):
        out = sb.name_refs("Joe sits left and Claire right at the table in the home kitchen "
                           "looking at the laptop.", ROW, REFS, CHARS, LOCS, OBJS)
        self.assertIn("Joe (CH_JOE) sits", out)
        self.assertIn("Claire (CH_CLAIRE) right", out)
        self.assertIn("home kitchen (BG_HOME_KITCHEN)", out)
        self.assertIn("laptop (OBJ_LAPTOP)", out)

    def test_idempotent_and_only_first_mention(self):
        once = sb.name_refs("Joe and Joe again in the kitchen.", ROW, REFS, CHARS, LOCS, OBJS)
        self.assertEqual(once.count("(CH_JOE)"), 1)
        self.assertEqual(sb.name_refs(once, ROW, REFS, CHARS, LOCS, OBJS), once)

    def test_place_matches_the_last_word_when_the_phrase_is_not_there(self):
        out = sb.name_refs("Joe stands in the kitchen.", ROW, REFS, CHARS, LOCS, OBJS)
        self.assertIn("the kitchen (BG_HOME_KITCHEN)", out)

    def test_missing_subject_is_left_and_reported(self):
        prompt = "Claire reads quietly."
        out = sb.name_refs(prompt, ROW, REFS, CHARS, LOCS, OBJS)
        self.assertIn("Claire (CH_CLAIRE)", out)
        faults = sb.consistency_faults([dict(ROW, status="actual")], ["A.png"],
                                       {1: {"prompt": out}}, CHARS, [REFS])
        self.assertTrue(any("missing: CH_JOE" in f for f in faults))


class ContinuesTests(unittest.TestCase):
    def test_parse_prompts_keeps_a_row_number(self):
        reply = '```json\n{"prompts": [{"n": 1, "prompt": "a"}, {"n": 2, "prompt": "b", "continues": 1}, ' \
                '{"n": 3, "prompt": "c", "continues": "x"}]}\n```'
        got, _ = sb.parse_prompts(reply)
        self.assertEqual(got[2]["continues"], 1)
        self.assertNotIn("continues", got[1])
        self.assertNotIn("continues", got[3])

    def test_consistency_rejects_later_row_and_chain(self):
        rows = [dict(ROW, where="kitchen")] * 3
        p = {1: {"prompt": "Joe and Claire in the kitchen."},
             2: {"prompt": "Joe and Claire in the kitchen.", "continues": 1},
             3: {"prompt": "Joe and Claire in the kitchen.", "continues": 2}}
        faults = sb.consistency_faults(rows, ["A", "B", "C"], p)
        self.assertTrue(any(f.startswith("C") and "first row of the run" in f for f in faults))
        p[1]["continues"] = 2
        self.assertTrue(any(f.startswith("A") and "EARLIER" in f
                            for f in sb.consistency_faults(rows, ["A", "B", "C"], p)))

    def test_build_shotlist_writes_continues(self):
        beat = lambda n: {"scene": 1, "type": "SCN", "motion": "ZI", "prompt": f"p{n}",
                          "starts_with": "x"}
        b = [beat(1), dict(beat(2), continues="S01_01_SCN_ZI.png")]
        data, names = beats.build_shotlist(b, [(1, 2), (3, 4)], "style")
        self.assertNotIn("continues", data["images"][0])
        self.assertEqual(data["images"][1]["continues"], names[0])

    def test_structural_continuity_faults(self):
        imgs = [{"file": "A.png"}, {"file": "B.png", "continues": "A.png"},
                {"file": "C.png", "continues": "B.png"}, {"file": "D.png", "continues": "Z.png"},
                {"file": "E.png", "continues": "F.png"}, {"file": "F.png"}]
        f = studio.shotlist_continuity_faults(imgs)
        self.assertEqual(len(f), 3)
        self.assertTrue(any("C.png" in x and "itself continues" in x for x in f))
        self.assertTrue(any("D.png" in x and "not an image" in x for x in f))
        self.assertTrue(any("E.png" in x and "not come earlier" in x for x in f))


class PrepareJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "images").mkdir()
        (self.dir / "refs").mkdir()
        (self.dir / "refs" / "CH_JOE.png").write_bytes(b"joe")
        self.data = {"style": "s", "refs": {"CH_JOE": "refs/CH_JOE.png"}, "shots": [],
                     "images": [{"file": "S01_01_SCN_ZI.png", "prompt": "a", "refs": ["CH_JOE"]},
                                {"file": "S01_02_SCN_ZI.png", "prompt": "b", "refs": ["CH_JOE"],
                                 "continues": "S01_01_SCN_ZI.png"}]}
        (self.dir / "shotlist.json").write_text(json.dumps(self.data), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_prepare(self):
        with mock.patch.object(studio, "production_frame", return_value="16:9"), \
             mock.patch.object(studio, "flow_project_url_for", return_value=(None, "")), \
             mock.patch.object(studio, "FLOWBATCH_ASPECT_BY_MOTION", {}):
            try:
                return studio.prepare_flowbatch_job(mock.MagicMock(), self.dir, 1)
            except Exception as exc:  # noqa: BLE001
                return exc

    def jobs(self):
        out = self.dir / "flow"
        return [json.loads(p.read_text(encoding="utf-8")) for p in out.glob("*.json")] if out.exists() else []

    def test_anchor_missing_holds_the_shot_back(self):
        res = self.run_prepare()
        job_path, names = res
        job = json.loads(Path(job_path).read_text(encoding="utf-8"))
        self.assertEqual([i["file"] for i in job["images"]], ["S01_01_SCN_ZI.png"])

    def test_only_the_held_shot_left_explains_itself(self):
        (self.dir / "images" / "S01_01_SCN_ZI.png").write_bytes(b"a")
        # anchor accepted: both shots are not missing... S01_02 is, and now attaches the anchor
        res = self.run_prepare()
        job_path, names = res
        job = json.loads(Path(job_path).read_text(encoding="utf-8"))
        item = job["images"][0]
        self.assertEqual(item["file"], "S01_02_SCN_ZI.png")
        extra = [r for r in item["refs"] if r.startswith("PREV_S01_01_SCN_ZI_")]
        self.assertEqual(len(extra), 1)
        self.assertEqual(item["refs"][0], "CH_JOE")
        path = Path(job["refs"][extra[0]])
        self.assertEqual(path.stem, extra[0])          # uploaded asset title == reference name
        self.assertEqual(path.read_bytes(), b"a")
        self.assertNotEqual(path.parent, self.dir / "images")

    def test_regenerated_anchor_is_a_new_reference_name(self):
        a = self.dir / "images" / "S01_01_SCN_ZI.png"
        a.write_bytes(b"one")
        n1 = studio.continuity_ref_name(a)
        a.write_bytes(b"two")
        self.assertNotEqual(n1, studio.continuity_ref_name(a))

    def test_all_held_raises_a_clear_error(self):
        data = dict(self.data, images=[self.data["images"][1]])
        (self.dir / "shotlist.json").write_text(json.dumps(data), encoding="utf-8")
        res = self.run_prepare()
        self.assertIsInstance(res, RuntimeError)
        self.assertIn("continue an image that is not in images", str(res))


class ExtraObjectNamingTests(unittest.TestCase):
    def test_object_added_by_the_writer_is_named_and_checked(self):
        row = {"who": ["Joe"], "where": "kitchen", "objects": []}
        refs = ["CH_JOE", "BG_KITCHEN", "OBJ_CUP"]
        out = sb.name_refs("Joe holds a cup in the kitchen.", row, refs,
                           {"Joe": ["CH_JOE"]}, {"kitchen": "BG_KITCHEN"}, {})
        self.assertIn("cup (OBJ_CUP)", out)
        unnamed = sb.consistency_faults([row], ["A.png"], {1: {"prompt": "Joe holds a cup in the kitchen."}},
                                        {"Joe": ["CH_JOE"]}, [refs])
        self.assertTrue(any("OBJ_CUP" in f for f in unnamed))


class StrayNameTests(unittest.TestCase):
    def test_a_name_in_the_prompt_that_is_not_attached_is_a_fault(self):
        row = {"who": ["Joe"], "where": "kitchen", "objects": []}
        chars = {"Joe": ["CH_JOE"]}
        prompt = "Joe (CH_JOE) holds a cup (OBJ_CUP) in the kitchen."
        faults = sb.consistency_faults([row], ["A.png"], {1: {"prompt": prompt}}, chars,
                                       [["CH_JOE"]])
        self.assertTrue(any("not attached" in f and "OBJ_CUP" in f for f in faults))
        ok = sb.consistency_faults([row], ["A.png"], {1: {"prompt": prompt}}, chars,
                                   [["CH_JOE", "OBJ_CUP"]])
        self.assertFalse(any("OBJ_CUP" in f for f in ok))


class CloseUpFramingTests(unittest.TestCase):
    def _faults(self, typ, prompt):
        row = {"who": ["Joe"], "where": "kitchen", "objects": [], "type": typ}
        return sb.consistency_faults([row], ["A.png"], {1: {"prompt": prompt}},
                                     {"Joe": ["CH_JOE"]}, [["CH_JOE"]])

    def test_a_cu_row_must_be_framed_close(self):
        bad = self._faults("CU", "Medium shot of Joe (CH_JOE) in the kitchen holding a receipt.")
        self.assertTrue(any("close-up" in f.lower() for f in bad))
        ok = self._faults("CU", "Close-up of Joe's (CH_JOE) hands holding a receipt in the kitchen.")
        self.assertFalse(any("close-up" in f.lower() for f in ok))

    def test_the_word_close_elsewhere_does_not_make_a_cu(self):
        bad = self._faults("CU", "Wide shot of Joe (CH_JOE) in the kitchen beside a closed laptop.")
        self.assertTrue(any("CU" in f for f in bad))

    def test_agreed_cu_openings_pass(self):
        for p in ("Close-up of Joe (CH_JOE) in the kitchen.",
                  "A tight close-up of Joe (CH_JOE) in the kitchen.",
                  "Extreme close-up of Joe (CH_JOE) in the kitchen.",
                  "Medium close-up of Joe (CH_JOE) in the kitchen."):
            self.assertFalse(any("CU" in f for f in self._faults("CU", p)), p)

    def test_a_tight_close_up_is_not_an_scn(self):
        bad = self._faults("SCN", "A tight close-up of Joe (CH_JOE) in the kitchen.")
        self.assertTrue(any("SCN" in f for f in bad))

    def test_diagram_types_are_not_checked_for_close_or_wide(self):
        for typ in ("INF", "CMP", "PROC", "HYB", "OVR"):
            f = self._faults(typ, "Side by side comparison of two statements on a kitchen counter "
                                  "with Joe (CH_JOE) beside them.")
            self.assertFalse(any("close-up" in x.lower() for x in f), typ)

    def test_the_prompts_keep_the_diagram_types(self):
        text = sb.prompt("Hello.", "", "", "", ["ZI"], 10, 30)
        self.assertNotIn("every other row is SCN", text)
        self.assertIn("INF, CMP, PROC, HYB or OVR", text)

    def test_an_scn_row_must_not_open_as_a_close_up(self):
        bad = self._faults("SCN", "Close-up of Joe (CH_JOE) in the kitchen.")
        self.assertTrue(any("SCN" in f for f in bad))
        ok = self._faults("SCN", "Medium shot of Joe (CH_JOE) in the kitchen.")
        self.assertFalse(any("SCN" in f for f in ok))


class FollowUpPassTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "images").mkdir()
        data = {"style": "s", "shots": [],
                "images": [{"file": "S01_01_SCN_ZI.png", "prompt": "a"},
                           {"file": "S01_02_SCN_ZI.png", "prompt": "b",
                            "continues": "S01_01_SCN_ZI.png"}]}
        (self.dir / "shotlist.json").write_text(json.dumps(data), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def once(self, *a, **k):
        # first call renders the anchor, the second the dependent
        name = "S01_01_SCN_ZI.png" if not self.calls else "S01_02_SCN_ZI.png"
        self.calls.append(name)
        (self.dir / "images" / name).write_bytes(b"x")
        return 1

    def run_it(self, chunk):
        self.calls = []
        with mock.patch.object(studio, "_run_imagegen_flowbatch_once", side_effect=self.once), \
             mock.patch.object(studio, "image_batch_limits", return_value=(chunk, False, 3, 600, 600)):
            return studio.run_imagegen_flowbatch(mock.MagicMock(), self.dir, 1, log=lambda m: None)

    def test_dependent_is_rendered_in_a_follow_up_pass(self):
        self.assertEqual(self.run_it(0), 2)
        self.assertEqual(self.calls, ["S01_01_SCN_ZI.png", "S01_02_SCN_ZI.png"])
        self.assertEqual(studio.continuation_ready(self.dir), [])

    def test_batch_limit_leaves_it_for_the_next_run(self):
        self.assertEqual(self.run_it(5), 1)
        self.assertEqual(self.calls, ["S01_01_SCN_ZI.png"])
        self.assertEqual(studio.continuation_ready(self.dir), ["S01_02_SCN_ZI.png"])


if __name__ == "__main__":
    unittest.main()
