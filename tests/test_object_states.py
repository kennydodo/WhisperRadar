"""Object states and device orientation: a state belongs to a listed object, a device has ONE
orientation in the prompt, and it is the one the row's `states` give. A state is placement, not
identity, so nothing here needs another reference image."""
import json
import unittest

from whisperradar import storyboard as sb


def row(**kw):
    base = {"starts_with": "x y z", "scene": 1, "type": "SCN", "motion": "ZI", "who": ["Joe"],
            "where": "kitchen", "objects": ["Joe's phone"], "status": "actual", "action": "sits"}
    base.update(kw)
    return base


def faults(r, prompt):
    return sb.state_faults([r], ["S01_01"], {1: {"prompt": prompt}})


class OrientationTests(unittest.TestCase):
    def test_phrases(self):
        self.assertEqual(sb.orientations("a phone lies face down"), {"away": "face down"})
        self.assertEqual(sb.orientations("the phone is face-up"), {"toward": "face-up"})
        self.assertIn("away", sb.orientations("its screen turned away from the viewer"))
        self.assertIn("away", sb.orientations("the back of the phone to the viewer"))
        self.assertIn("toward", sb.orientations("the screen facing the viewer"))
        self.assertEqual(sb.orientations("a phone on a table"), {})

    def test_a_denied_orientation_does_not_count(self):
        self.assertEqual(sb.orientations("the phone is not face down"), {})

    def test_parse_states(self):
        self.assertEqual(sb.parse_states("Joe's phone: face down; legal pad: open"),
                         [("Joe's phone", "face down"), ("legal pad", "open")])
        self.assertEqual(sb.parse_states("nonsense"), [])


class PromptTests(unittest.TestCase):
    def test_a_prompt_that_contradicts_the_row_is_refused(self):
        f = faults(row(states="Joe's phone: face down"),
                   "Joe sits with his phone face up on the table.")
        self.assertTrue(any("states say" in x and "face up" in x for x in f), f)

    def test_one_device_two_orientations_is_refused_even_without_states(self):
        f = faults(row(), "Joe's phone lies face up. Later its back is toward the viewer, "
                          "the back of the phone catching the light.")
        self.assertTrue(any("two orientations" in x for x in f), f)

    def test_two_orientations_in_one_sentence(self):
        f = faults(row(), "A phone face up on the table with its screen turned away.")
        self.assertTrue(any("two orientations" in x for x in f), f)

    def test_the_declared_orientation_passes(self):
        self.assertEqual(faults(row(states="Joe's phone: face down"),
                                "Joe's phone lies face down on the table."), [])

    def test_the_prompt_must_state_a_declared_orientation(self):
        f = faults(row(states="Joe's phone: face down"), "Joe sits with his phone on the table.")
        self.assertTrue(any("must say so" in x for x in f), f)

    def test_a_state_without_an_orientation_is_not_checked_against_the_prompt(self):
        self.assertEqual(faults(row(objects=["legal pad"], states="legal pad: open"),
                                "Joe writes on the legal pad."), [])

    def test_two_phones_are_left_to_their_own_states(self):
        r = row(objects=["Joe's phone", "Marisol's phone"],
                states="Joe's phone: face down; Marisol's phone: face up")
        self.assertEqual(faults(r, "Joe's phone lies face down; Marisol's phone lies face up."), [])

    def test_a_phone_and_a_laptop_in_one_sentence_are_told_apart(self):
        r = row(objects=["phone", "laptop"], states="phone: face down")
        self.assertEqual(faults(r, "A phone face down beside a laptop whose screen is visible."), [])

    def test_a_row_without_a_device_state_and_one_orientation_passes(self):
        self.assertEqual(faults(row(), "Joe holds his phone with the screen facing the viewer."), [])


class RowTests(unittest.TestCase):
    def test_a_state_of_an_unlisted_object_is_a_fault(self):
        f = sb.state_row_faults([row(states="laptop: closed")], ["row 1"])
        self.assertTrue(any("laptop" in x and "not one of" in x for x in f), f)

    def test_a_short_name_matches_the_listed_object(self):
        self.assertEqual(sb.state_row_faults([row(states="phone: face down")], ["row 1"]), [])

    def test_two_states_for_one_object_are_a_fault(self):
        f = sb.state_row_faults([row(states="phone: face down; Joe's phone: face up")], ["row 1"])
        self.assertTrue(any("two states" in x for x in f), f)

    def test_states_are_part_of_the_approved_row(self):
        self.assertNotEqual(sb.row_hash(row()), sb.row_hash(row(states="phone: face down")))
        self.assertIn("states", sb.EDITABLE)
        self.assertIn("states", sb.TEXT_OPTIONAL)

    def test_check_rows_reports_a_state_of_an_unlisted_object(self):
        from tests.test_storyboard import ALLOWED, make_cues
        rows = [row(starts_with="You can sit in a", states="laptop: closed")]
        _s, _r, found, _w = sb.check_rows(rows, make_cues(4.0), ALLOWED, 40.0, 0)
        self.assertTrue(any("laptop" in x and "not one of" in x for x in found), found)


class WiringTests(unittest.TestCase):
    def test_the_planner_is_told_about_states(self):
        text = sb.prompt("script", "", "", "", ["ZI"], 12.0, 30)
        self.assertIn('"states"', text)
        self.assertIn("never needs a reference of its own", text)

    def test_the_writer_is_told_to_give_a_device_one_orientation(self):
        text = sb.prompts_prompt([row(states="Joe's phone: face down")], [(1, 1)],
                                 [{"index": 1, "text": "one"}], "style", "bible")
        self.assertIn("ONE orientation", text)
        self.assertIn('"states": "Joe\'s phone: face down"', text)

    def test_the_shotlist_check_catches_it_too(self):
        r = dict(row(states="Joe's phone: face down"), asset="S01_01")
        sbd = {"approved": True, "rows": [r], "characters": {"Joe": ["CH_JOE"]}, "locations": {},
               "objects": {}}
        data = {"images": [{"file": "S01_01", "refs": ["CH_JOE"],
                            "prompt": "Joe (CH_JOE) in the kitchen, his phone face up."}]}
        f = sb.shotlist_context_faults(sbd, data)
        self.assertTrue(any("states say" in x for x in f), f)

    def test_the_review_page_has_the_cell(self):
        import tempfile
        from pathlib import Path
        from whisperradar import storyboard_view
        src = Path(storyboard_view.__file__).read_text(encoding="utf-8")
        self.assertIn("name='states_{n}'", src)


if __name__ == "__main__":
    unittest.main()


class AddDeclaredStatesTests(unittest.TestCase):
    def add(self, prompt, **kw):
        return sb.add_declared_states(prompt, row(**kw))

    def test_a_missing_orientation_is_written_from_the_record(self):
        out = self.add("Joe sits at the kitchen table", states="Joe's phone: face down")
        self.assertEqual(out, "Joe sits at the kitchen table. Joe's phone face down.")
        self.assertEqual(faults(row(states="Joe's phone: face down"), out), [])

    def test_a_prompt_that_already_says_it_is_left_alone(self):
        p = "Joe's phone lies face down on the table."
        self.assertEqual(self.add(p, states="Joe's phone: face down"), p)

    def test_a_contradiction_is_not_patched_over(self):
        p = "Joe holds his phone face up."
        self.assertEqual(self.add(p, states="Joe's phone: face down"), p)

    def test_twice_changes_nothing_more(self):
        once = self.add("Joe sits.", states="Joe's phone: face down")
        self.assertEqual(self.add(once, states="Joe's phone: face down"), once)

    def test_other_states_and_two_phones_are_not_written(self):
        self.assertEqual(self.add("Joe writes.", objects=["legal pad"], states="legal pad: open"),
                         "Joe writes.")
        r = dict(objects=["Joe's phone", "Marisol's phone"], states="Joe's phone: face down")
        self.assertEqual(self.add("Two people sit.", **r), "Two people sit.")

    def test_no_states_no_change(self):
        self.assertEqual(self.add("Joe sits."), "Joe sits.")


class PromptStageStatesTests(unittest.TestCase):
    def test_the_prompt_stage_writes_a_declared_orientation_the_writer_left_out(self):
        from tests import test_prompt_judge as tpj
        h = tpj.tsb.RunTests("setup")
        self.addCleanup(h.doCleanups)
        ws, pdir, asked, saved, tr = h.setup([h.prompts(tpj.OK)])
        rows = [dict(r) for r in tpj.tsb.THREE]
        rows[0].update(objects=["Joe's phone"], states="Joe's phone: face down")
        sb.save(pdir, rows, [(1, 2), (3, 4), (5, 6)], "Flat doodles", approved=True)
        ws.run_storyboard_prompts(None, 1, tr, "zai", log=lambda m: None, prompt_judge=None)
        self.assertEqual(len(saved), 1)
        self.assertIn("Joe's phone face down.", saved[0]["images"][0]["prompt"])
        self.assertNotIn("face down", saved[0]["images"][1]["prompt"])
