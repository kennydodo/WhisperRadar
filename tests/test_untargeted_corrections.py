"""A correction round may change only the rows it was asked about, and may not redefine a
reference that is already in use."""
import json
import unittest

from tests import test_prompt_judge as tpj
from whisperradar import storyboard as sb

OK = tpj.OK


class AcceptTests(unittest.TestCase):
    def test_only_the_targeted_rows_are_accepted(self):
        fixed = {2: {"prompt": "b"}, 3: {"prompt": "c"}}
        acc, dropped, _m = sb.accept_corrections(fixed, [2])
        self.assertEqual(acc, {2: {"prompt": "b"}})
        self.assertEqual(dropped, [3])

    def test_a_restated_reference_definition_does_not_replace_the_one_in_use(self):
        meta = {"refPrompts": {"CH_JOE": "a boy", "OBJ_NEW": "a new thing"}, "refs": {"x": 1}}
        _a, _d, m = sb.accept_corrections({}, [], meta, {"CH_JOE": "a man in his fifties"})
        self.assertEqual(m["refPrompts"], {"OBJ_NEW": "a new thing"})
        self.assertEqual(m["refs"], {"x": 1})

    def test_nothing_known_keeps_everything(self):
        _a, _d, m = sb.accept_corrections({}, [], {"refPrompts": {"A": "x"}})
        self.assertEqual(m["refPrompts"], {"A": "x"})


class RunTests(unittest.TestCase):
    def test_a_correction_that_also_rewrites_another_row_is_not_applied_to_it(self):
        h = tpj.tsb.RunTests("setup")
        self.addCleanup(h.doCleanups)
        first = [OK[0], {"n": 2, "prompt": "Joe carries a tray past the counter."}, OK[2]]
        fix = h.prompts([{"n": 2, "prompt": "Joe carries a tray past the restaurant counter."},
                         {"n": 3, "prompt": "Someone else entirely walks in a park."}])
        ws, pdir, asked, saved, t = h.setup([h.prompts(first), fix])
        h.approved(pdir)
        ws.run_storyboard_prompts(None, 1, t, "zai", log=lambda m: None, prompt_judge=None)
        imgs = saved[0]["images"]
        self.assertIn("restaurant counter", imgs[1]["prompt"])
        self.assertEqual(imgs[2]["prompt"], OK[2]["prompt"])
        self.assertNotIn("park", json.dumps(saved[0]))


if __name__ == "__main__":
    unittest.main()
