"""The finished prompt (with the channel style in front) against the approved row: person
version and age, place, ownership, object state, device orientation, and a prompt that
contradicts itself. Sitting sides (`positions`) are not touched here."""
import unittest

from whisperradar import storyboard as sb


def row(**kw):
    base = {"starts_with": "x y z", "scene": 1, "type": "SCN", "motion": "ZI", "who": ["Joe"],
            "where": "pharmacy counter", "objects": [], "status": "actual", "action": "waits"}
    base.update(kw)
    return base


CH = {"Joe": ["CH_JOE_TEEN", "CH_JOE"]}
RV = {"CH_JOE_TEEN": {"when": "past", "age": "15"}, "CH_JOE": {"when": "present", "age": "52"}}
LOC = {"pharmacy counter": "BG_PHARMACY", "Frieda's kitchen": "BG_KITCHEN"}


def rf(r, prompt, ch=CH, rv=RV, loc=LOC, style="", names=("S01_01",)):
    return sb.record_faults([r], list(names), {1: {"prompt": prompt}}, ch, rv, loc, style)


class VersionAgeTests(unittest.TestCase):
    def test_an_age_that_is_not_the_attached_versions_is_named(self):
        f = rf(row(status="remembered"), "Joe (CH_JOE_TEEN), a 52-year-old man, waits.")
        self.assertTrue(any("age 52" in x and "CH_JOE_TEEN" in x and "age 15" in x for x in f), f)

    def test_the_matching_age_passes(self):
        self.assertEqual(rf(row(status="remembered"), "Joe, a 15-year-old boy, waits."), [])

    def test_the_age_of_another_person_is_not_the_persons(self):
        r = row(who=["Joe", "Hazel"], status="remembered")
        ch = dict(CH, Hazel=["CH_HAZEL"])
        self.assertEqual(rf(r, "Joe waits beside Hazel, a 40-year-old nurse.", ch=ch), [])

    def test_no_age_metadata_means_no_check(self):
        self.assertEqual(rf(row(), "Joe, a 52-year-old man, waits.", rv={}), [])

    def test_an_unresolved_version_is_left_to_the_version_check(self):
        self.assertEqual(rf(row(status="hypothetical"), "Joe, a 30-year-old, waits."), [])


class PlaceTests(unittest.TestCase):
    def test_another_place_of_the_production_is_named(self):
        f = rf(row(), "Joe waits at the pharmacy counter, a kitchen table behind him.", rv={})
        self.assertTrue(any("kitchen" in x and "another place" in x for x in f), f)

    def test_the_rows_own_place_passes(self):
        self.assertEqual(rf(row(), "Joe waits at the pharmacy counter.", rv={}), [])

    def test_a_place_the_action_itself_names_is_allowed(self):
        r = row(action="remembers Frieda's kitchen while he waits")
        self.assertEqual(rf(r, "Joe waits at the pharmacy counter, thinking of the kitchen.",
                            rv={}), [])


class OwnerTests(unittest.TestCase):
    def test_another_persons_name_on_an_owned_object(self):
        r = row(objects=["Joe's phone"], who=["Joe", "Marisol"])
        ch = {"Joe": ["CH_JOE"], "Marisol": ["CH_MARISOL"]}
        f = rf(r, "Joe waits. Marisol's phone lies on the counter.", ch=ch, rv={})
        self.assertTrue(any("Marisol" in x and "Joe's phone" in x for x in f), f)

    def test_the_right_owner_passes(self):
        r = row(objects=["Joe's phone"])
        self.assertEqual(rf(r, "Joe's phone lies on the counter.", rv={}), [])

    def test_two_phones_in_the_row_are_not_checked(self):
        r = row(objects=["Joe's phone", "Marisol's phone"], who=["Joe", "Marisol"])
        ch = {"Joe": ["CH_JOE"], "Marisol": ["CH_MARISOL"]}
        self.assertEqual(rf(r, "Marisol's phone and Joe's phone lie there.", ch=ch, rv={}), [])


class ObjectStateTests(unittest.TestCase):
    def test_one_object_in_two_opposite_states(self):
        r = row(objects=["legal pad"])
        f = rf(r, "An open legal pad lies on the counter, the legal pad closed beside him.", rv={})
        self.assertTrue(any("legal pad" in x and "both" in x for x in f), f)

    def test_the_declared_state_against_the_prompt(self):
        r = row(objects=["legal pad"], states="legal pad: open")
        f = rf(r, "A closed legal pad lies on the counter.", rv={})
        self.assertTrue(any("states say" in x and "closed" in x for x in f), f)

    def test_the_declared_state_passes(self):
        r = row(objects=["legal pad"], states="legal pad: open")
        self.assertEqual(rf(r, "An open legal pad lies on the counter.", rv={}), [])

    def test_a_denied_state_is_not_a_second_state(self):
        r = row(objects=["legal pad"])
        self.assertEqual(rf(r, "An open legal pad, not closed, lies there.", rv={}), [])

    def test_an_undeclared_object_is_not_checked(self):
        self.assertEqual(rf(row(), "An open door and a closed door stand behind him.", rv={}), [])


class AssembledTests(unittest.TestCase):
    def test_a_style_orientation_against_the_prompt(self):
        r = row(objects=["phone"])
        f = sb.state_faults([r], ["S01_01"], {1: {"prompt": "A phone lies face up."}},
                            style="Every phone screen is turned away from the viewer.")
        self.assertTrue(any("two orientations" in x for x in f), f)

    def test_a_style_without_orientation_changes_nothing(self):
        r = row(objects=["phone"], states="phone: face down")
        self.assertEqual(sb.state_faults([r], ["S01_01"], {1: {"prompt": "A phone lies face down."}},
                                         style="Flat doodles, soft colours."), [])


class SeatsUntouchedTests(unittest.TestCase):
    def test_positions_are_not_read_by_these_checks(self):
        r = row(positions="Joe left; Hazel right", who=["Joe", "Hazel"])
        ch = {"Joe": ["CH_JOE"], "Hazel": ["CH_HAZEL"]}
        self.assertEqual(rf(r, "Hazel on the left, Joe on the right at the pharmacy counter.",
                            ch=ch, rv={}), [])


class WiringTests(unittest.TestCase):
    def test_the_shotlist_check_uses_the_style_and_the_record(self):
        r = dict(row(objects=["Joe's phone"], states="Joe's phone: face down"), asset="S01_01")
        sbd = {"approved": True, "rows": [r], "characters": {"Joe": ["CH_JOE"]},
               "locations": {"pharmacy counter": "BG_PHARMACY", "Frieda's kitchen": "BG_KITCHEN"},
               "objects": {}}
        data = {"style": "x", "images": [{"file": "S01_01", "refs": ["CH_JOE", "BG_PHARMACY"],
                "prompt": "Joe (CH_JOE) at the pharmacy counter (BG_PHARMACY), "
                          "a kitchen table behind him, his phone face down."}]}
        f = sb.shotlist_context_faults(sbd, data)
        self.assertTrue(any("another place" in x for x in f), f)


from tests import test_storyboard as _tsb  # noqa: E402


class NarrationReviewTests(_tsb.StoryboardJudgePromptTests):
    """The storyboard reviewer compares the planner fields with the narration and the scene."""

    def text(self, **kw):
        rows = [dict(r, **kw) for r in _tsb.THREE]
        sb.save(self.pdir, rows, [(1, 2), (3, 4), (5, 6)], "style")
        d = self.post(mode="inline").get_json()
        return d["prompt"] + "".join(f["text"] for f in d["files"])

    def test_planner_fields_get_a_narration_rule(self):
        p = self.text(states="tray: empty")
        self.assertIn("PLANNER FIELDS AGAINST THE NARRATION", p)
        self.assertIn("is NOT a fault when an earlier row of the place carries it", p)
        self.assertIn("Name the row, the field and the narration words", p)

    def test_without_planner_fields_the_prompt_is_unchanged(self):
        self.assertNotIn("PLANNER FIELDS AGAINST THE NARRATION", self.text())


for _n in [n for n in dir(_tsb.StoryboardJudgePromptTests) if n.startswith("test_")]:
    setattr(NarrationReviewTests, _n, None)


if __name__ == "__main__":
    unittest.main()


class ReviewPassTests(unittest.TestCase):
    def prompt(self, **kw):
        rows = [row(objects=["Joe's phone"], states="Joe's phone: face down")]
        return sb.prompt_review_prompt(
            rows, [(1, 1)], [{"index": 1, "text": "Joe waits."}], ["S01_01"],
            {1: {"prompt": "Joe waits."}}, [["CH_JOE_TEEN"]], style="Flat doodles",
            ref_defs={"CH_JOE_TEEN": "a boy of fifteen"}, **kw)

    def test_the_review_checks_version_state_orientation_and_one_instruction(self):
        p = self.prompt(ref_versions=RV)
        for needle in ("PERSON VERSION", "OBJECT STATE AND DEVICE ORIENTATION",
                       "ONE INSTRUCTION", "CHANNEL VISUAL STYLE", '"states": "Joe\'s phone: face down"',
                       "PERSON VERSIONS (reference: when it is shown, age)",
                       "CH_JOE_TEEN: past, age 15"):
            self.assertIn(needle, p)
        self.assertNotIn("CH_JOE: present", p)            # only the references in use

    def test_no_versions_block_without_metadata(self):
        self.assertNotIn("PERSON VERSIONS (reference", self.prompt())


class ApprovalTests(unittest.TestCase):
    def test_a_state_of_an_unlisted_object_blocks_approval_on_the_review_page(self):
        from tests import test_safe_corrections as t
        class T(t.SafeCorrectionTests):
            def runTest(self):
                pass
        x = T()
        x.setUp()
        self.addCleanup(x.doCleanups)
        x.seed()
        v = x.version(sb.path(x.pdir))
        x.client.post(f"/studio/{x.pid}/storyboard/save",
                      data={"base_version": v, "states_1": "laptop: closed", "approve": "1"})
        data = sb.load(x.pdir)
        self.assertFalse(data["approved"])
        self.assertTrue(any("laptop" in f for f in data["faults"]), data["faults"])
