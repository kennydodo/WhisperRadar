"""Framing follows the information: the one rule is in the storyboard planner, the prompt
writer, the judge and the channel brief template that every production inherits."""
import unittest

from whisperradar import briefs, storyboard as sb

RULE = ("Framing follows the information. Use wide shots only when the environment or "
        "spatial relationship is necessary to understand the scene. Otherwise, frame "
        "characters and actions closely. A location reference establishes continuity; it "
        "does not require the entire room to remain visible.")

ROW = {"starts_with": "a b c", "scene": 1, "type": "SCN", "motion": "ZI", "who": ["Joe"],
       "where": "kitchen", "objects": [], "status": "actual", "action": "Joe reads a letter."}


class RuleWording(unittest.TestCase):
    def test_the_wording_is_exactly_the_one_given(self):
        self.assertEqual(sb.FRAMING_RULE, RULE)

    def test_the_planner_has_it(self):
        text = sb.prompt("Hello.", "", "", "", ["ZI"], 10, 30)
        self.assertIn(RULE, text)
        self.assertIn("ONLY when the environment", text)

    def test_the_prompt_writer_has_it_and_asks_for_face_action_prop(self):
        text = sb.prompts_prompt([ROW], [(1, 1)], [{"index": 1, "text": "He reads."}], "", "")
        self.assertIn(RULE, text)
        self.assertIn("Medium close-up of", text)
        self.assertIn("the face (expression), the action and the relevant prop", text)

    def test_the_judge_flags_unneeded_wide_compositions(self):
        text = sb.prompt_review_prompt([ROW], [(1, 1)], [{"index": 1, "text": "He reads."}],
                                       ["A.png"], {1: {"prompt": "Wide shot of the kitchen."}})
        self.assertIn(RULE, text)
        self.assertIn("10. FRAMING FOLLOWS THE INFORMATION", text)
        self.assertIn("Flag a wide or establishing", text)


class ChannelBrief(unittest.TestCase):
    def setUp(self):
        self.tpl = briefs.read_template()

    def test_the_template_carries_the_section(self):
        self.assertIn("## SECTION 11E", self.tpl)
        self.assertIn(RULE, self.tpl)

    def test_planner_and_writer_sections_include_it(self):
        self.assertIn(RULE, briefs.storyboard_brief(self.tpl))
        self.assertIn(RULE, briefs.prompt_brief(self.tpl))


class ScnMayOpenMedium(unittest.TestCase):
    def _faults(self, typ, prompt):
        row = {"who": ["Joe"], "where": "kitchen", "objects": [], "type": typ}
        return sb.consistency_faults([row], ["A.png"], {1: {"prompt": prompt}},
                                     {"Joe": ["CH_JOE"]}, [["CH_JOE"]])

    def test_an_scn_row_may_open_as_a_medium_close_up(self):
        f = self._faults("SCN", "Medium close-up of Joe (CH_JOE) reading a letter in the kitchen.")
        self.assertFalse(any("SCN" in x for x in f))

    def test_tight_and_plain_close_ups_still_belong_to_cu_rows(self):
        for p in ("Close-up of Joe (CH_JOE) in the kitchen.",
                  "A tight close-up of Joe (CH_JOE) in the kitchen."):
            self.assertTrue(any("SCN" in x for x in self._faults("SCN", p)), p)


if __name__ == "__main__":
    unittest.main()
