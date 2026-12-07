"""Contextual disambiguation: the planner and reviewer read figurative words by the narration
around them, the local checker warns on a literal picture of an idiom, and a literal meaning
stays allowed."""
import unittest

from whisperradar import storyboard as sb

CASES = {
    "pilot": ("The company launched a pilot program in March.",
              "A man in an airline captain's uniform walks through the cockpit.",
              "The pilot landed the plane and the passengers clapped.",
              "The pilot lands an airliner at dusk, passengers watching from the windows."),
    "senior": ("Senior leadership signed off on the plan.",
               "Two elderly men with white hair sit on a bench.",
               "Our grandmother was a senior citizen who retired young.",
               "An elderly woman with white hair sits on a bench."),
    "running": ("She kept the department running through the winter.",
                "Large gears and machinery turn in a factory.",
                "He kept the assembly line running all night, oiling the machine.",
                "A worker oils the machinery of the assembly line."),
    "ceiling": ("He hit a career ceiling at thirty-five.",
                "A man stares at the ceiling of his bedroom.",
                "The plasterer finished the ceiling before the paint dried.",
                "A plasterer stands on a ladder smoothing the ceiling."),
}


class MeaningTests(unittest.TestCase):
    def test_a_figurative_phrase_drawn_literally_is_warned(self):
        for name, (narr, bad, _lit_n, _lit_a) in CASES.items():
            w = sb.meaning_warnings(narr, bad)
            self.assertEqual(len(w), 1, (name, w))

    def test_a_scene_that_fits_the_meaning_is_not_warned(self):
        good = {"pilot": "A team lead explains a trial run to four colleagues at a meeting table.",
                "senior": "Three managers in suits sit at a boardroom table signing a document.",
                "running": "A manager and two staff sort files and answer phones in an office.",
                "ceiling": "A woman in an office looks at a posting for a role she cannot reach."}
        for name, (narr, _b, _n, _a) in CASES.items():
            self.assertEqual(sb.meaning_warnings(narr, good[name]), [], name)

    def test_the_literal_meaning_stays_allowed_when_the_narration_is_literal(self):
        for name, (_n, _b, narr, action) in CASES.items():
            self.assertEqual(sb.meaning_warnings(narr, action), [], name)

    def test_the_warning_reaches_check_rows_as_advice_not_a_fault(self):
        cues = [{"index": 1, "start": "00:00:00,000", "end": "00:00:04,000",
                 "text": "The company launched a pilot program in March."}]
        row = sb.clean_row({"starts_with": "The company", "scene": 1, "type": "SCN",
                            "motion": "ZI", "who": [], "where": "office", "status": "actual",
                            "action": "A pilot in uniform walks through the cockpit."})
        _s, _r, faults, warns = sb.check_rows([row], cues, ["ZI"], 12.0, 0.0)
        self.assertTrue(any("pilot program is a trial initiative" in w for w in warns), warns)
        self.assertFalse(any("pilot" in f for f in faults), faults)

    def test_doubt_is_kept_shown_edited_and_is_not_part_of_the_approval(self):
        row = sb.clean_row({"starts_with": "x", "scene": 1, "type": "SCN", "motion": "ZI",
                            "who": [], "where": "office", "status": "actual", "action": "A talks.",
                            "doubt": "'run' could mean a trial or a race"})
        self.assertEqual(row["doubt"], "'run' could mean a trial or a race")
        base = dict(row)
        base.pop("doubt")
        self.assertEqual(sb.row_hash(row), sb.row_hash(base))
        cues = [{"index": 1, "start": "00:00:00,000", "end": "00:00:04,000", "text": "x"}]
        warns = sb.check_rows([row], cues, ["ZI"], 12.0, 0.0)[3]
        self.assertTrue(any("unsure of the meaning" in w for w in warns), warns)
        self.assertNotIn("doubt", sb.apply_edits([row], {"doubt_1": ""})[0])

    def test_planner_prompt_carries_the_meaning_rules_and_the_literal_exception(self):
        text = sb.prompt("One.", "", "style", "", ["ZI"], 12.0, 30)
        for phrase in ("pilot program", "senior leadership", "kept the department running",
                       "career ceiling", "a pilot landing a plane is an airline pilot",
                       "Do not fall back on a dashboard", "\"doubt\""):
            self.assertIn(phrase, text)

    def test_planner_keeps_the_earlier_rules(self):
        text = sb.prompt("One.", "", "style", "", ["ZI"], 12.0, 30)
        for phrase in ("never a filler close-up", "Neighbouring rows must each give",
                       "No invented metaphors"):
            self.assertIn(phrase, text)


if __name__ == "__main__":
    unittest.main()
