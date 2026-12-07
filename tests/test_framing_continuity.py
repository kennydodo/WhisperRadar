"""Optional `framing` and `continuity` row fields: parsed, edited, kept in the approval hash,
sent to the prompt writer and the planner schema."""
import json
import tempfile
import unittest
from pathlib import Path

from whisperradar import storyboard as sb

BASE = {"starts_with": "She sits down", "scene": 1, "type": "SCN", "motion": "ZI",
        "who": ["Mia", "Joe"], "where": "kitchen", "objects": [], "status": "actual",
        "action": "Mia and Joe talk at the table."}


class FieldTests(unittest.TestCase):
    def test_parse_keeps_the_fields_and_cleans_them(self):
        raw = dict(BASE, framing="  over   Mia's shoulder ", continuity="Joe on the left")
        r = sb.clean_row(raw)
        self.assertEqual(r["framing"], "over Mia's shoulder")
        self.assertEqual(r["continuity"], "Joe on the left")
        reply = "```json\n" + json.dumps({"rows": [raw]}) + "\n```"
        self.assertEqual(sb.parse(reply)["rows"][0]["continuity"], "Joe on the left")

    def test_absent_or_empty_fields_are_not_stored(self):
        r = sb.clean_row(dict(BASE, framing="", continuity="   "))
        self.assertNotIn("framing", r)
        self.assertNotIn("continuity", r)

    def test_a_long_note_is_kept_whole_and_is_a_fault_not_a_cut(self):
        note = "keep Joe on the left, " + "and " * 60 + "never swap sides"
        self.assertGreater(len(note), sb.OPTIONAL_MAX)
        r = sb.clean_row(dict(BASE, framing=note, continuity="x " * 100))
        self.assertTrue(r["framing"].endswith("never swap sides"))       # nothing dropped
        self.assertEqual(sb.apply_edits([r], {"framing_1": note})[0]["framing"], r["framing"])
        cues = [{"index": 1, "start": "00:00:00,000", "end": "00:00:04,000", "text": "x"}]
        faults = sb.check_rows([r], cues, ["ZI"], 12.0, 0.0)[2]
        self.assertTrue(any("row 1: framing is" in f and "shorten" in f for f in faults), faults)
        self.assertTrue(any("row 1: continuity is" in f for f in faults), faults)
        ok = sb.check_rows([sb.clean_row(dict(BASE, framing="x" * sb.OPTIONAL_MAX))], cues,
                           ["ZI"], 12.0, 0.0)[2]
        self.assertFalse(any("framing is" in f for f in ok), ok)

    def test_edit_sets_changes_and_clears(self):
        rows = [sb.clean_row(dict(BASE, framing="wide"))]
        out = sb.apply_edits(rows, {"framing_1": "close on hands", "continuity_1": "cup on right"})
        self.assertEqual(out[0]["framing"], "close on hands")
        self.assertEqual(out[0]["continuity"], "cup on right")
        out = sb.apply_edits(out, {"framing_1": ""})
        self.assertNotIn("framing", out[0])
        self.assertEqual(out[0]["continuity"], "cup on right")     # untouched fields stay
        self.assertEqual(sb.apply_edits(out, {})[0]["continuity"], "cup on right")

    def test_hash_is_unchanged_without_the_fields_and_changes_with_them(self):
        r = sb.clean_row(BASE)
        old = sb.row_hash({k: r[k] for k in ("who", "where", "status", "action")})
        self.assertEqual(sb.row_hash(r), old)                      # approvals stay valid
        h = {sb.row_hash(r), sb.row_hash(dict(r, framing="wide")),
             sb.row_hash(dict(r, continuity="wide")),
             sb.row_hash(dict(r, framing="wide", continuity="x"))}
        self.assertEqual(len(h), 4)                                # and the two are distinct

    def test_a_changed_note_makes_the_shot_out_of_date(self):
        with tempfile.TemporaryDirectory() as t:
            r = dict(sb.clean_row(BASE), asset="A1.png")
            sb.save(Path(t), [r], [(1, 1)], approved=True, compiled={"A1.png": sb.row_hash(r)})
            self.assertEqual(sb.out_of_date(sb.load(Path(t))), [])
            sb.save(Path(t), [dict(r, continuity="Joe on the left")], [(1, 1)], approved=True,
                    compiled={"A1.png": sb.row_hash(r)})
            self.assertEqual(sb.out_of_date(sb.load(Path(t))), ["A1.png"])

    def test_survive_a_save_and_load(self):
        with tempfile.TemporaryDirectory() as t:
            r = sb.clean_row(dict(BASE, framing="wide", continuity="Joe on the left"))
            sb.save(Path(t), [r], [(1, 1)])
            back = sb.load(Path(t))["rows"][0]
            self.assertEqual((back["framing"], back["continuity"]), ("wide", "Joe on the left"))

    def test_prompt_writer_payload_and_rule(self):
        r = sb.clean_row(dict(BASE, framing="wide", continuity="Joe on the left"))
        plain = sb.clean_row(BASE)
        text = sb.prompts_prompt([r, plain], [(1, 1), (2, 2)],
                                 [{"index": 1, "text": "a"}, {"index": 2, "text": "b"}], "", "")
        lines = [l for l in text.splitlines() if l.startswith('{"n"')]
        self.assertIn('"framing": "wide"', lines[0])
        self.assertIn('"continuity": "Joe on the left"', lines[0])
        self.assertNotIn("framing", lines[1])
        self.assertIn("When the row has `framing`", text)
        self.assertIn("part of the approved row", text)

    def test_planner_schema_offers_both_as_optional(self):
        text = sb.prompt("One.", "", "style", "", ["ZI"], 12.0, 30)
        self.assertIn('- "framing" (optional', text)
        self.assertIn('- "continuity" (optional', text)
        self.assertIn('"framing": "optional", "continuity": "optional"', text)


if __name__ == "__main__":
    unittest.main()
