"""Regression tests from production 197 (a sold-house POV story): references and prompts
that were tagged correctly but wrong in context. Nothing here names a channel: the checks
read only what the approved rows declare."""
import json
import tempfile
import unittest
from pathlib import Path

from whisperradar import storyboard as sb


def row(**kw):
    base = {"starts_with": "x y z", "scene": 1, "type": "SCN", "motion": "ZI", "who": [],
            "where": "kitchen", "objects": [], "status": "actual", "action": "does a thing"}
    base.update(kw)
    return base


def faults(rows, prompts, characters=None, objects=None, row_refs=None):
    names = [f"S01_{i:02d}" for i in range(1, len(rows) + 1)]
    by_n = {n: {"prompt": p} for n, p in enumerate(prompts, 1)}
    return sb.context_faults(rows, names, by_n, characters, objects, row_refs)


class ParseTests(unittest.TestCase):
    def test_positions(self):
        self.assertEqual(sb.parse_positions("Vernon left, Joe right"),
                         {"vernon": "left", "joe": "right"})
        self.assertEqual(sb.parse_positions("Joe on the right"), {"joe": "right"})
        self.assertEqual(sb.parse_positions("nothing here"), {})

    def test_counts(self):
        self.assertEqual(sb.parse_counts("2 bins"), {"bin": 2})
        self.assertEqual(sb.parse_counts("two blue bins, one check"), {"bin": 2, "check": 1})


class SidesTests(unittest.TestCase):
    """Shot 151: Vernon changed sides between neighbouring rows."""

    def test_prompt_with_the_opposite_side_is_a_fault(self):
        r = [row(who=["Vernon", "Joe"], positions="Vernon left, Joe right")]
        f = faults(r, ["Vernon (CH_VERNON) stands on the right, Joe (CH_JOE) on the left, "
                       "in the kitchen."])
        self.assertTrue(any("Vernon" in x.lower() or "vernon" in x for x in f), f)
        self.assertTrue(any("left" in x and "right" in x for x in f), f)

    def test_matching_sides_pass_even_with_both_words_in_the_sentence(self):
        r = [row(who=["Vernon", "Joe"], positions="Vernon left, Joe right")]
        self.assertEqual(faults(r, ["Joe (CH_JOE) sits on the right, Vernon (CH_VERNON) on "
                                    "the left, in the kitchen."]), [])

    def test_side_must_be_written(self):
        r = [row(who=["Vernon", "Joe"], positions="Vernon left, Joe right")]
        f = faults(r, ["Vernon and Joe talk in the kitchen."])
        self.assertTrue(any("must say so" in x for x in f), f)

    def test_side_change_between_rows_needs_a_reason(self):
        a = row(who=["Vernon", "Joe"], positions="Vernon left, Joe right")
        b = row(who=["Vernon", "Joe"], positions="Vernon right, Joe left")
        names = ["a", "b"]
        self.assertTrue(sb.carry_over_faults([a, b], names))
        b2 = dict(b, continuity="they swap seats")
        self.assertEqual(sb.carry_over_faults([a, b2], names), [])
        b3 = dict(b, where="garage")
        self.assertEqual(sb.carry_over_faults([a, b3], names), [])


class CountsTests(unittest.TestCase):
    """Shot 167: two bins became one."""

    def test_wrong_number(self):
        r = [row(objects=["bin"], counts="2 bins")]
        f = faults(r, ["One bin stands at the curb in the kitchen."])
        self.assertTrue(any("2 bin" in x for x in f), f)

    def test_count_must_be_stated(self):
        r = [row(objects=["bin"], counts="2 bins")]
        self.assertTrue(faults(r, ["A bin stands... no: bins stand by the kitchen door."]))
        self.assertEqual(faults(r, ["Two bins stand by the kitchen door."]), [])

    def test_count_change_between_rows(self):
        a = row(objects=["bin"], counts="2 bins")
        b = row(objects=["bin"], counts="1 bin")
        self.assertTrue(sb.carry_over_faults([a, b], ["a", "b"]))


class UndeclaredPropTests(unittest.TestCase):
    """Shots 134 and 167: the reference existed, the row never listed the prop."""

    OBJS = {"folded check": "OBJ_FOLDED_CHECK", "phone": "OBJ_PHONE",
            "Marisol's phone": "OBJ_PHONE_MARISOL"}

    def test_prop_shown_but_not_listed(self):
        r = [row(who=["Joe"], objects=[])]
        f = faults(r, ["Joe (CH_JOE) holds a folded check in the kitchen."], objects=self.OBJS)
        self.assertTrue(any("folded check" in x and "does not list" in x for x in f), f)

    def test_listed_prop_must_be_shown(self):
        r = [row(who=["Joe"], objects=["folded check"])]
        f = faults(r, ["Joe (CH_JOE) stands in the kitchen."], objects=self.OBJS)
        self.assertTrue(any("never shows" in x for x in f), f)

    def test_a_prop_named_with_what_it_holds_is_found_by_its_noun(self):
        r = [row(who=["Joe"], objects=["plastic bin of drawings"])]
        self.assertEqual(faults(r, ["Joe (CH_JOE) carries a plastic bin full of art in the "
                                    "kitchen."], objects=self.OBJS), [])

    def test_owner_named_prop_does_not_trip_the_generic_one(self):
        """Shots 43/90/109: "phone" inside the listed "Marisol's phone" is the same prop."""
        r = [row(who=["Marisol"], objects=["Marisol's phone"])]
        self.assertEqual(faults(r, ["Marisol (CH_MARISOL) reads Marisol's phone (OBJ_PHONE_MARISOL) "
                                    "in the kitchen."], objects=self.OBJS), [])


class ScreensTests(unittest.TestCase):
    """Shot 59: a person who is only a photo on a phone still needs a reference."""

    def test_screens_people_are_cast_named_and_hashed(self):
        r = row(who=["Joe"], screens=["Hazel"])
        self.assertEqual(sb.people(r), ["Joe", "Hazel"])
        chars = {"Joe": ["CH_JOE"], "Hazel": ["CH_HAZEL_YOUNG"]}
        self.assertEqual(sb.expected_refs(r, chars, {}, {}), ["CH_JOE", "CH_HAZEL_YOUNG"])
        self.assertNotEqual(sb.row_hash(r), sb.row_hash(row(who=["Joe"])))
        names = ["S01_01"]
        f = sb.consistency_faults([r], names, {1: {"prompt": "Joe (CH_JOE) looks at his phone in "
                                                            "the kitchen."}}, chars)
        self.assertTrue(any("Hazel" in x for x in f), f)

    def test_rows_without_the_new_fields_keep_their_fingerprint(self):
        r = row(who=["Joe"], objects=["mug"])
        self.assertEqual(sb.row_hash(r), sb.row_hash(dict(r)))
        legacy = sb.row_hash({k: v for k, v in r.items()})
        self.assertEqual(legacy, sb.row_hash(r))

    def test_new_fields_survive_clean_and_edit(self):
        raw = {"starts_with": "a b c", "who": ["Joe"], "action": "x", "status": "actual",
               "positions": "Joe left", "counts": "2 bins", "screens": ["Hazel"]}
        c = sb.clean_row(raw)
        self.assertEqual((c["positions"], c["counts"], c["screens"]),
                         ("Joe left", "2 bins", ["Hazel"]))
        out = sb.apply_edits([c], {"screens_1": "", "counts_1": ""})
        self.assertNotIn("screens", out[0])
        self.assertNotIn("counts", out[0])
        self.assertEqual(out[0]["positions"], "Joe left")


class JudgeContextTests(unittest.TestCase):
    def test_reviewer_gets_the_full_context(self):
        rows = [row(who=["Joe"], objects=["bin"], framing="wide", continuity="same",
                    positions="Joe left", counts="2 bins", screens=["Hazel"]),
                row(who=["Joe"], where="kitchen")]
        cues = [{"index": 1, "text": "one"}, {"index": 2, "text": "two"}]
        text = sb.prompt_review_prompt(
            rows, [(1, 1), (2, 2)], cues, ["A", "B"],
            {1: {"prompt": "first prompt"}, 2: {"prompt": "second prompt"}},
            [["CH_JOE"], ["CH_JOE"]], channel_context="rules", style="STYLE-X", bible="BIBLE-X",
            ref_defs={"CH_JOE": "a man in his fifties", "OBJ_UNUSED": "never shown"})
        for needle in ("STYLE-X", "BIBLE-X", "a man in his fifties", "\"positions\": \"Joe left\"",
                       "\"counts\": \"2 bins\"", "\"screens\": [\"Hazel\"]", "\"framing\": \"wide\"",
                       "\"continuity\": \"same\"", "\"previous_prompt\": \"first prompt\"",
                       "REFERENCE FIT", "OWNER AND SIDE"):
            self.assertIn(needle, text)
        self.assertNotIn("never shown", text)

    def test_writer_gets_the_same_row_facts_and_definitions(self):
        rows = [row(who=["Joe"], positions="Joe left", counts="2 bins", screens=["Hazel"])]
        cues = [{"index": 1, "text": "one"}]
        text = sb.prompts_prompt(rows, [(1, 1)], cues, "style", "bible", row_refs=[["CH_JOE"]],
                                 ref_defs={"CH_JOE": "a man in his fifties"})
        for needle in ("\"positions\": \"Joe left\"", "\"counts\": \"2 bins\"",
                       "\"screens\": [\"Hazel\"]", "REFERENCE DEFINITIONS",
                       "a man in his fifties"):
            self.assertIn(needle, text)

    def test_planner_asks_for_the_new_fields(self):
        text = sb.prompt("script", "", "", "", ["ZI"], 12.0, 30)
        for k in ('"screens"', '"positions"', '"counts"', "owner", "different ages or versions"):
            self.assertIn(k, text)


class ShotlistContextTests(unittest.TestCase):
    """The same checks on a finished shotlist (hand-edited, or from an external LLM)."""

    def sb_and_data(self, prompt, refs):
        rows = [dict(row(who=["Joe"], objects=["bin"], counts="2 bins"), asset="S01_01")]
        sbd = {"approved": True, "rows": rows,
               "characters": {"Joe": ["CH_JOE"]}, "locations": {}, "objects": {"bin": "OBJ_BIN"}}
        data = {"images": [{"file": "S01_01", "prompt": prompt, "refs": refs}]}
        return sbd, data

    def test_clean_shotlist(self):
        sbd, data = self.sb_and_data("Joe (CH_JOE) with two bins (OBJ_BIN) in the kitchen.",
                                     ["CH_JOE", "OBJ_BIN"])
        self.assertEqual(sb.shotlist_context_faults(sbd, data), [])

    def test_wrong_count_and_missing_ref(self):
        sbd, data = self.sb_and_data("Joe (CH_JOE) with one bin in the kitchen.", ["CH_JOE"])
        f = sb.shotlist_context_faults(sbd, data)
        self.assertTrue(any("2 bin" in x for x in f), f)
        self.assertTrue(any("OBJ_BIN" in x for x in f), f)

    def test_unapproved_or_unmatched_storyboard_is_not_checked(self):
        sbd, data = self.sb_and_data("anything", [])
        sbd["approved"] = False
        self.assertEqual(sb.shotlist_context_faults(sbd, data), [])
        self.assertEqual(sb.shotlist_context_faults({}, data), [])


if __name__ == "__main__":
    unittest.main()


class ExternalExportTests(unittest.TestCase):
    """The notes an external judge sees are the ones the app's own writer was given."""

    def test_approved_notes_block(self):
        from whisperradar import external_prompts as ep
        sbd = {"rows": [dict(row(who=["Joe"], positions="Joe left", counts="2 bins",
                                 screens=["Hazel"], continuity="same"), asset="S01_01"),
                        dict(row(who=["Joe"]), asset="S01_02")]}
        data = {"images": [{"file": "S01_01", "prompt": "p", "refs": ["CH_JOE"]},
                           {"file": "S01_02", "prompt": "q", "refs": []}],
                "refPrompts": {"CH_JOE": "a man in his fifties", "CH_OTHER": "unused"}}
        text = ep._approved_notes_block(sbd, data)
        for needle in ("\"positions\": \"Joe left\"", "\"counts\": \"2 bins\"",
                       "\"screens\": [\"Hazel\"]", "a man in his fifties", "APPROVED STORYBOARD NOTES"):
            self.assertIn(needle, text)
        self.assertNotIn("S01_02", text)           # nothing declared on that row
        self.assertNotIn("unused", text)
        self.assertEqual(ep._approved_notes_block({"rows": []}, {"images": []}), "")

    def test_storyboard_judge_rows_carry_the_new_notes(self):
        import inspect
        from whisperradar import external_prompts as ep
        src = inspect.getsource(ep.storyboard_judge_prompt)
        self.assertIn("LIST_OPTIONAL", src)
        self.assertIn("carry_over_faults", src)


class BypassTests(unittest.TestCase):
    """Review findings: renamed assets, undeclared people, objects in the wrong place."""

    def sbd(self, **rowkw):
        r = dict(row(who=["Joe"], objects=["bin"], counts="2 bins", **rowkw), asset="S01_01")
        return {"approved": True, "rows": [r],
                "characters": {"Joe": ["CH_JOE"], "Vernon": ["CH_VERNON"]}, "locations": {},
                "objects": {"bin": "OBJ_BIN"}}

    def data(self, prompt="Joe (CH_JOE) beside two bins (OBJ_BIN) in the kitchen.",
             file="S01_01", extra=()):
        return {"shots": [], "images": [{"file": file, "prompt": prompt,
                                         "refs": ["CH_JOE", "OBJ_BIN"]}, *extra]}

    def test_a_renamed_asset_is_not_skipped(self):
        f = sb.shotlist_context_faults(self.sbd(), self.data(file="S01_01_renamed"))
        self.assertTrue(any("matches no approved row" in x for x in f), f)
        self.assertTrue(any("no image" in x and "S01_01" in x for x in f), f)

    def test_extra_missing_and_duplicate_images(self):
        extra = [{"file": "S09_09", "prompt": "x", "refs": []}]
        f = sb.shotlist_context_faults(self.sbd(), self.data(extra=extra))
        self.assertTrue(any(x.startswith("S09_09") and "matches no approved row" in x for x in f))
        dup = [{"file": "S01_01", "prompt": "again", "refs": []}]
        f = sb.shotlist_context_faults(self.sbd(), self.data(extra=dup))
        self.assertTrue(any("more than once" in x for x in f), f)
        self.assertTrue(sb.shotlist_context_faults(self.sbd(), {"images": []}))

    def test_reveal_images_are_not_extra(self):
        d = self.data(extra=[{"file": "S01_02", "prompt": "reveal", "refs": []}])
        d["shots"] = [{"asset": "S01_01", "reveal": {"assets": ["S01_01", "S01_02"]}}]
        self.assertEqual(sb.shotlist_context_faults(self.sbd(), d), [])

    def test_storyboard_without_assets_is_not_checked(self):
        s = self.sbd()
        s["rows"][0].pop("asset")
        self.assertEqual(sb.shotlist_context_faults(s, self.data(file="whatever")), [])

    def test_a_character_the_row_never_places_is_a_fault(self):
        s = self.sbd()
        f = sb.shotlist_context_faults(
            s, self.data("Joe (CH_JOE) and Vernon beside two bins (OBJ_BIN) in the kitchen."))
        self.assertTrue(any("Vernon" in x and "not in this row" in x for x in f), f)

    def test_an_absent_person_the_action_mentions_is_allowed(self):
        s = self.sbd()
        s["rows"][0]["action"] = "Joe takes a call from Vernon"
        f = sb.shotlist_context_faults(
            s, self.data("Joe (CH_JOE) takes a call from Vernon beside two bins (OBJ_BIN) in "
                         "the kitchen."))
        self.assertFalse(any("Vernon" in x for x in f), f)

    def test_a_declared_prop_replaced_by_another_is_caught(self):
        s = self.sbd()
        s["rows"][0]["objects"] = ["bin", "folded check"]
        f = sb.shotlist_context_faults(
            s, self.data("Joe (CH_JOE) holds a torn slip beside two bins (OBJ_BIN) in the "
                         "kitchen."))
        self.assertTrue(any("folded check" in x and "never shows" in x for x in f), f)


class ObjectPlacementTests(unittest.TestCase):
    """An object's place in the frame is declared like a person's and checked the same way."""

    def test_object_on_the_wrong_side(self):
        r = [row(who=["Joe"], objects=["bin"], positions="Joe left, bins right")]
        f = faults(r, ["Joe (CH_JOE) on the left, two bins on the left of the door."],
                   objects={"bin": "OBJ_BIN"})
        self.assertTrue(any("bins" in x and "right" in x for x in f), f)

    def test_object_on_the_right_side_passes_with_a_plural(self):
        r = [row(who=["Joe"], objects=["bin"], positions="Joe left, bin right")]
        self.assertEqual(faults(r, ["Joe (CH_JOE) on the left, two bins on the right by the "
                                    "door."], objects={"bin": "OBJ_BIN"}), [])

    def test_object_side_must_be_written(self):
        r = [row(who=["Joe"], objects=["bin"], positions="Joe left, bin right")]
        f = faults(r, ["Joe (CH_JOE) on the left, with a bin by the door."],
                   objects={"bin": "OBJ_BIN"})
        self.assertTrue(any("must say so" in x for x in f), f)

    def test_object_moving_between_rows_needs_a_reason(self):
        a = row(positions="bin left")
        b = row(positions="bin right")
        self.assertTrue(sb.carry_over_faults([a, b], ["a", "b"]))
        self.assertEqual(sb.carry_over_faults([a, dict(b, continuity="the bin moves")],
                                              ["a", "b"]), [])
