"""Furniture and room layout continuity: the row declares the furniture of its place, the
prompt must keep it, neighbouring rows must agree, and a change invalidates cached prompts.
These are WORD checks on text and on file bytes. They do not prove that a drawn picture has
the right geometry; a person still has to look at the frames. Nothing here names a channel."""
import tempfile
import unittest
from pathlib import Path

from whisperradar import external_prompts as ep
from whisperradar import storyboard as sb

LAY = "one table against the back wall, two chairs on the near side"
COUNTER = "one straight counter, staff behind it, customers in front"


def row(**kw):
    base = {"starts_with": "x y z", "scene": 1, "type": "SCN", "motion": "ZI", "who": ["Joe"],
            "where": "office", "objects": [], "status": "actual",
            "action": "Joe writes at the table", "layout": LAY}
    base.update(kw)
    return base


def faults(rows, prompts):
    names = [f"S01_{i:02d}" for i in range(1, len(rows) + 1)]
    by_n = {n: {"prompt": p} for n, p in enumerate(prompts, 1)}
    return sb.context_faults(rows, names, by_n)


class PromptAgainstLayoutTests(unittest.TestCase):
    def test_the_existing_table_is_used_and_passes(self):
        self.assertEqual(faults([row()], ["Joe sits at the one table against the back wall "
                                          "and writes."]), [])

    def test_a_second_table_is_a_fault(self):
        f = faults([row()], ["Joe writes at a second table in front of the wall table."])
        self.assertTrue(any("second table" in x and "1 table" in x for x in f), f)

    def test_a_foreground_desk_is_a_fault(self):
        f = faults([row()], ["Close on Joe, a large foreground desk across the frame, the "
                             "table behind."])
        self.assertTrue(any("foreground" in x for x in f), f)

    def test_two_tables_against_one_is_a_fault(self):
        f = faults([row()], ["Joe at the table between two tables against the wall."])
        self.assertTrue(any("2 tables" in x for x in f), f)

    def test_a_close_framing_of_the_same_table_is_not_a_second_desk(self):
        r = row(type="CU", framing="close on the hands at the table",
                action="Joe's hands write on the table")
        self.assertEqual(faults([r], ["Close-up of Joe's hands writing on the table, the "
                                      "wall behind it."]), [])

    def test_the_layout_must_be_stated_when_the_row_uses_it(self):
        f = faults([row()], ["Joe writes in the room."])
        self.assertTrue(any("never states it" in x for x in f), f)

    def test_a_close_up_that_does_not_use_the_furniture_needs_no_sentence(self):
        r = row(type="CU", action="Joe's face shows worry")
        self.assertEqual(faults([r], ["Close-up of Joe's worried face."]), [])

    def test_a_row_without_layout_is_not_checked(self):
        r = row()
        r.pop("layout")
        self.assertEqual(faults([r], ["Joe writes at a second table."]), [])


class CounterTests(unittest.TestCase):
    def test_a_straight_counter_stays_straight(self):
        r = row(layout=COUNTER, action="Joe waits at the counter")
        f = faults([r], ["Joe at the counter, which has an L-shaped return into the aisle."])
        self.assertTrue(any("straight counter" in x for x in f), f)
        self.assertEqual(faults([r], ["Joe stands in front of the straight counter, the "
                                      "clerk behind it."]), [])

    def test_a_legitimate_l_shaped_counter_is_accepted(self):
        r = row(layout="one L-shaped counter, staff inside the L", action="Joe waits at "
                "the counter")
        self.assertEqual(faults([r], ["Joe at the L-shaped counter, the clerk inside the L."]),
                         [])


class ConnectedRowsTests(unittest.TestCase):
    def test_layouts_in_one_place_must_match(self):
        a, b = row(), row(layout="two tables by the window")
        f = sb.carry_over_faults([a, b], ["a", "b"])
        self.assertTrue(any("layout differs" in x for x in f), f)

    def test_a_row_may_not_drop_the_layout(self):
        b = row()
        b.pop("layout")
        f = sb.carry_over_faults([row(), b], ["a", "b"])
        self.assertTrue(any("repeat it" in x for x in f), f)

    def test_a_declared_change_is_allowed(self):
        b = row(layout="two tables by the window", continuity="a second table is added and the tables are moved "
                                       "to the window")
        self.assertEqual(sb.carry_over_faults([row(), b], ["a", "b"]), [])

    def test_another_place_has_its_own_layout(self):
        b = row(where="kitchen", layout="one table in the centre")
        self.assertEqual(sb.carry_over_faults([row(), b], ["a", "b"]), [])

    def test_check_rows_blocks_a_layout_that_changes(self):
        cues = [{"index": i, "start": float(i), "end": float(i) + 1, "text": f"w{i} x y z."}
                for i in range(1, 3)]
        rows = [row(starts_with="w1 x y z"), row(starts_with="w2 x y z",
                                                   layout="two tables by the window")]
        _, _, fl, _ = sb.check_rows(rows, cues, ["ZI"], 12.0, 0)
        self.assertTrue(any("layout differs" in x for x in fl), fl)


class EveryPathGetsTheLayoutTests(unittest.TestCase):
    def test_planner_asks_for_it(self):
        self.assertIn('"layout"', sb.prompt("script", "", "", "", ["ZI"], 12.0, 30))

    def test_writer_and_judge_receive_it(self):
        cues = [{"index": 1, "text": "one"}]
        w = sb.prompts_prompt([row()], [(1, 1)], cues, "style", "bible",
                              row_refs=[["BG_OFFICE"]], ref_defs={"BG_OFFICE": "an office"})
        self.assertIn(LAY, w)
        self.assertIn("an office", w)
        j = sb.prompt_review_prompt([row()], [(1, 1)], cues, ["S01_01"],
                                    {1: {"prompt": "p"}}, [["BG_OFFICE"]], style="s",
                                    ref_defs={"BG_OFFICE": "an office"})
        self.assertIn(LAY, j)
        self.assertIn("FURNITURE LAYOUT", j)
        self.assertIn("never that a picture is geometrically correct", j)

    def test_external_exports_carry_it(self):
        self.assertIn("layout", sb.TEXT_OPTIONAL)
        sbd = {"approved": True, "rows": [dict(row(), asset="A.png")]}
        data = {"images": [{"file": "A.png", "prompt": "p", "refs": ["BG_OFFICE"]}],
                "refPrompts": {"BG_OFFICE": "an office with one table"}}
        text = ep._approved_notes_block(sbd, data)
        self.assertIn(LAY, text)
        self.assertIn("an office with one table", text)

    def test_the_edit_page_and_retry_carry_it(self):
        from whisperradar import storyboard_view as view
        import inspect
        self.assertIn("layout_", inspect.getsource(view))
        from whisperradar import webstages
        src = inspect.getsource(webstages)
        self.assertIn("counts, layout, screens", src)
        self.assertIn("ref_definitions_block", src)

    def test_apply_edits_saves_it(self):
        r = row()
        r.pop("layout")
        out = sb.apply_edits([r], {"layout_1": "  one table, near wall  "})
        self.assertEqual(out[0]["layout"], "one table, near wall")
        out = sb.apply_edits(out, {"layout_1": ""})
        self.assertNotIn("layout", out[0])


class InvalidationTests(unittest.TestCase):
    def test_a_changed_layout_changes_the_hash_and_the_fingerprint(self):
        a, b = row(), row(layout="two tables by the window")
        self.assertNotEqual(sb.row_hash(a), sb.row_hash(b))
        fp = lambda r: sb.prompt_fingerprint([r], ["n"], "s", [["BG_OFFICE"]],
                                             {"BG_OFFICE": "an office"}, "bible", "")
        self.assertNotEqual(fp(a), fp(b))

    def test_old_rows_keep_their_hash(self):
        r = row()
        h = sb.row_hash(r)
        r.pop("layout")
        self.assertNotEqual(h, sb.row_hash(r))
        self.assertEqual(sb.row_hash(r), sb.row_hash(dict(r)))

    def test_a_changed_reference_description_changes_the_fingerprint(self):
        fp = lambda d: sb.prompt_fingerprint([row()], ["n"], "s", [["BG_OFFICE"]],
                                             {"BG_OFFICE": d}, "bible", "")
        self.assertNotEqual(fp("one table"), fp("two tables"))

    def test_the_out_of_date_list_follows_a_layout_edit(self):
        r = dict(row(), asset="A.png")
        data = {"rows": [dict(r, layout="two tables by the window")],
                "compiled": {"A.png": sb.row_hash(r)}}
        self.assertEqual(sb.out_of_date(data), ["A.png"])


class DuplicateImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def put(self, name, data):
        (self.d / name).write_bytes(data)

    def sbd(self, a, b):
        return {"rows": [dict(a, asset="S05_01.png"), dict(b, asset="S26_06.png")]}

    def test_identical_files_for_unrelated_scenes_are_flagged(self):
        self.put("S05_01.png", b"same")
        self.put("S26_06.png", b"same")
        f = sb.duplicate_image_faults(self.sbd(row(), row(who=["Vernon"], where="garage")),
                                      self.d)
        self.assertEqual(len(f), 1)
        self.assertIn("S05_01.png, S26_06.png", f[0])
        self.assertIn("nothing was deleted", f[0])
        self.assertEqual(sorted(p.name for p in self.d.iterdir()),
                         ["S05_01.png", "S26_06.png"])      # never deleted

    def test_intentional_reuse_of_the_same_scene_is_not_flagged(self):
        self.put("S05_01.png", b"same")
        self.put("S26_06.png", b"same")
        self.assertEqual(sb.duplicate_image_faults(self.sbd(row(), row()), self.d), [])

    def test_different_bytes_are_not_flagged(self):
        self.put("S05_01.png", b"one")
        self.put("S26_06.png", b"two")
        self.assertEqual(sb.duplicate_image_faults(
            self.sbd(row(), row(who=["Vernon"])), self.d), [])

    def test_an_unknown_asset_is_flagged_for_review(self):
        self.put("S05_01.png", b"same")
        self.put("X_99.png", b"same")
        f = sb.duplicate_image_faults({"rows": [dict(row(), asset="S05_01.png")]}, self.d)
        self.assertEqual(len(f), 1)

    def test_the_studio_review_writes_only_its_own_file(self):
        from whisperradar import studio
        (self.d / "images").mkdir()
        (self.d / "images" / "S05_01.png").write_bytes(b"same")
        (self.d / "images" / "S26_06.png").write_bytes(b"same")
        sb.save(self.d, [row(), row(who=["Vernon"], where="garage")], [(1, 1), (2, 2)], "s")
        data = sb.load(self.d)
        data["rows"][0]["asset"], data["rows"][1]["asset"] = "S05_01.png", "S26_06.png"
        sb.path(self.d).write_text(__import__("json").dumps(data), encoding="utf-8")
        f = studio.duplicate_review(self.d)
        self.assertEqual(len(f), 1)
        self.assertTrue((self.d / studio.DUPLICATE_REPORT).exists())
        self.assertEqual(sorted(p.name for p in (self.d / "images").iterdir()),
                         ["S05_01.png", "S26_06.png"])


if __name__ == "__main__":
    unittest.main()


class TightenedChecksTests(unittest.TestCase):
    """Review round: denials, placement, scoped continuity, duplicate reuse."""

    def test_denials_are_not_additions(self):
        r = row()
        for p in ("Joe writes at the one table against the back wall, no second table in "
                  "the room.",
                  "Joe at the table against the back wall without another desk.",
                  "Joe at the table against the back wall, not two tables."):
            self.assertEqual(faults([r], [p]), [], p)
        c = row(layout=COUNTER, action="Joe waits at the counter")
        self.assertEqual(faults([c], ["Joe waits at the straight counter, with no return into "
                                      "the aisle."]), [])
        self.assertTrue(faults([c], ["Joe waits at the counter with a return into the "
                                     "aisle."]))

    def test_the_table_stays_where_the_layout_puts_it(self):
        f = faults([row()], ["Joe writes at the one table in the middle of the room."])
        self.assertTrue(any("centre" in x and "back wall" in x for x in f), f)
        f = faults([row()], ["Joe writes at the one table against the left wall."])
        self.assertTrue(any("left wall" in x for x in f), f)
        f = faults([row()], ["Joe writes at the one table set diagonally across the room."])
        self.assertTrue(any("diagonal" in x for x in f), f)
        f = faults([row()], ["Joe writes at the table."])
        self.assertTrue(any("not where it stands" in x for x in f), f)
        self.assertEqual(faults([row()], ["Joe writes at the one table against the far "
                                          "wall."]), [])

    def test_close_up_may_omit_the_wall_but_not_move_the_table(self):
        r = row(type="CU", action="Joe's hands write on the table")
        self.assertEqual(faults([r], ["Close-up of Joe's hands on the table."]), [])
        self.assertTrue(faults([r], ["Close-up of Joe's hands on the table in the middle of "
                                     "the room."]))

    def test_unrelated_continuity_does_not_excuse_a_table_change(self):
        b = row(layout="two tables by the window", continuity="the door is open")
        f = sb.carry_over_faults([row(), b], ["a", "b"])
        self.assertTrue(any("layout differs" in x for x in f), f)
        a = row(counts="1 table")
        b = row(counts="2 tables", continuity="the door is open")
        self.assertTrue(sb.carry_over_faults([a, b], ["a", "b"]))
        b = row(counts="2 tables", continuity="a second table is added")
        self.assertEqual(sb.carry_over_faults([a, b], ["a", "b"]), [])

    def test_later_rows_follow_a_legitimate_change(self):
        b = row(layout="two tables by the window", continuity="a second table is added and "
                "the tables are moved to the window")
        c = row(layout="two tables by the window")
        self.assertEqual(sb.carry_over_faults([row(), b, c], ["a", "b", "c"]), [])
        d = row()                       # back to the old layout with no reason: a fault
        self.assertTrue(any("layout differs" in x for x in
                            sb.carry_over_faults([row(), b, d], ["a", "b", "d"])))

    def test_same_cast_and_place_is_not_enough_for_a_duplicate(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "A.png").write_bytes(b"same")
            (d / "B.png").write_bytes(b"same")
            sign = dict(row(), asset="A.png", action="Joe signs the form")
            photo = dict(row(), asset="B.png", action="Joe photographs the form")
            f = sb.duplicate_image_faults({"rows": [sign, photo]}, d)
            self.assertEqual(len(f), 1)
            self.assertIn("action", f[0])
            same = dict(sign, asset="B.png")
            self.assertEqual(sb.duplicate_image_faults({"rows": [sign, same]}, d), [])


class SubjectAndScopeTests(unittest.TestCase):
    """Review round 3: a place belongs to the subject it is written about, a denial only
    covers what it sits next to, and a continuity note must say the furniture changed."""

    def test_the_place_goes_to_its_own_subject(self):
        r = row()
        self.assertEqual(faults([r], ["The one table stands against the back wall, while Joe "
                                      "stands in the middle of the room."]), [])
        self.assertEqual(faults([r], ["Joe stands in the middle of the room and the one "
                                      "table stands against the back wall."]), [])
        self.assertEqual(faults([r], ["Joe sits at the one table, set against the back "
                                      "wall."]), [])
        f = faults([r], ["The one table stands in the middle of the room, Joe beside it."])
        self.assertTrue(any("centre" in x for x in f), f)

    def test_a_denial_covers_only_what_it_sits_next_to(self):
        r = row()
        self.assertEqual(faults([r], ["The one table against the back wall is not rotated."]),
                         [])
        f = faults([r], ["Joe has no apron and writes at a second table against the back "
                         "wall."])
        self.assertTrue(any("second table" in x for x in f), f)

    def test_continuity_must_say_the_furniture_changed(self):
        one, two = row(), row(layout="two tables against the back wall")
        for note in ("Joe opens the notebook on the table", "the table does not move",
                     "Joe puts his bag on the table"):
            f = sb.carry_over_faults([one, dict(two, continuity=note)], ["a", "b"])
            self.assertTrue(any("layout differs" in x for x in f), (note, f))
        for note in ("a second table is added", "Joe brings in another table"):
            self.assertEqual(sb.carry_over_faults([one, dict(two, continuity=note)],
                                                  ["a", "b"]), [])

    def test_a_count_change_needs_a_note_about_that_thing(self):
        a, b = row(counts="1 table"), row(counts="2 tables")
        for note in ("Joe opens the notebook on the table", "the table does not move"):
            self.assertTrue(sb.carry_over_faults([a, dict(b, continuity=note)], ["a", "b"]),
                            note)

    def test_putting_something_on_the_table_does_not_change_the_table_count(self):
        a, b = row(counts="1 table"), row(counts="2 tables")
        self.assertTrue(sb.carry_over_faults(
            [a, dict(b, continuity="Joe puts his bag on the table")], ["a", "b"]))


class SubjectOfDenialAndChangeTests(unittest.TestCase):
    """Review round 4: a denial covers the phrase it governs, and a change verb must have
    the furniture itself as its subject or object."""

    def test_a_denied_place_is_not_a_place(self):
        r = row()
        self.assertEqual(faults([r], ["The one table stands against the back wall, not in "
                                      "the middle of the room."]), [])
        self.assertEqual(faults([r], ["The one table is against the back wall and not "
                                      "against the left wall."]), [])
        self.assertTrue(faults([r], ["The one table stands in the middle of the room."]))

    def test_a_denial_that_belongs_to_another_noun_does_not_cancel_the_fault(self):
        r = row()
        for p in ("Joe wears no apron at another table against the back wall.",
                  "Joe has no apron and sits at a second table against the back wall.",
                  "Joe has no bag, writes at an extra table against the back wall."):
            f = faults([r], [p])
            self.assertTrue(any("another table" in x or "second table" in x
                                or "extra table" in x for x in f), (p, f))
        self.assertEqual(faults([r], ["Joe at the one table against the back wall, with no "
                                      "another desk."]), [])

    def test_a_person_moving_near_the_table_is_not_a_furniture_change(self):
        one, two = row(), row(layout="two tables against the back wall")
        for note in ("Joe moves closer to the table", "Joe carries his bag to the table",
                     "Joe moves to the table", "Joe brings coffee to the table"):
            f = sb.carry_over_faults([one, dict(two, continuity=note)], ["a", "b"])
            self.assertTrue(any("layout differs" in x for x in f), (note, f))
            a, b = row(counts="1 table"), row(counts="2 tables", continuity=note)
            self.assertTrue(sb.carry_over_faults([a, b], ["a", "b"]), note)

    def test_the_furniture_as_subject_or_object_is_a_change(self):
        one, two = row(), row(layout="two tables against the back wall")
        for note in ("Joe brings in a second table", "a second table appears",
                     "Joe adds another table", "a second table is wheeled in"):
            self.assertEqual(sb.carry_over_faults([one, dict(two, continuity=note)],
                                                  ["a", "b"]), [], note)

    def test_a_denied_change_is_not_a_change(self):
        one, two = row(), row(layout="two tables against the back wall")
        for note in ("the table is not moved", "Joe does not add another table"):
            self.assertTrue(sb.carry_over_faults([one, dict(two, continuity=note)],
                                                 ["a", "b"]), note)

    def test_a_side_change_still_needs_the_person_to_move(self):
        a = row(who=["Vernon", "Joe"], positions="Vernon left, Joe right")
        b = row(who=["Vernon", "Joe"], positions="Vernon right, Joe left")
        for note in ("Vernon and Joe swap seats", "they swap"):
            self.assertEqual(sb.carry_over_faults([a, dict(b, continuity=note)], ["a", "b"]),
                             [], note)
        # one person moving explains only that person: Joe's change is still unexplained
        f = sb.carry_over_faults([a, dict(b, continuity="Vernon moves to the right")],
                                 ["a", "b"])
        self.assertTrue(f and "joe" in f[0] and "vernon" not in f[0], f)
        solo_a = row(who=["Vernon", "Joe"], positions="Vernon left")
        solo_b = row(who=["Vernon", "Joe"], positions="Vernon right",
                     continuity="Vernon moves to the right")
        self.assertEqual(sb.carry_over_faults([solo_a, solo_b], ["a", "b"]), [])
        for note in ("Vernon opens the door", "the door is open", "Vernon does not move"):
            self.assertTrue(sb.carry_over_faults([a, dict(b, continuity=note)], ["a", "b"]),
                            note)


class WholePhraseAndKindOfChangeTests(unittest.TestCase):
    """Review round 5."""

    def test_a_long_denial_covers_the_whole_phrase(self):
        r = row()
        for p in ("Joe at the one table against the back wall, without a second foreground "
                  "table.",
                  "Joe at the one table against the back wall with no extra foreground "
                  "table.",
                  "Joe at the one table against the back wall, not a large foreground desk."):
            self.assertEqual(faults([r], [p]), [], p)
        for p in ("Joe at the one table against the back wall, a second foreground table in "
                  "front.", "Joe at the one table against the back wall and an extra "
                  "foreground table."):
            self.assertTrue(faults([r], [p]), p)
        self.assertTrue(faults([r], ["Joe wears no apron beside a large foreground table, "
                                     "the one table against the back wall."]))

    def test_moving_or_rotating_does_not_explain_a_second_table(self):
        one, two = row(), row(layout="two tables against the back wall")
        for note in ("Joe moves the table against the left wall",
                     "the existing table is rotated", "the table is pushed to the window"):
            f = sb.carry_over_faults([one, dict(two, continuity=note)], ["a", "b"])
            self.assertTrue(any("layout differs" in x for x in f), (note, f))
            a, b = row(counts="1 table"), row(counts="2 tables", continuity=note)
            self.assertTrue(sb.carry_over_faults([a, b], ["a", "b"]), note)

    def test_adding_a_table_does_not_explain_moving_the_one_there_is(self):
        one = row()
        moved = row(layout="one table against the left wall")
        self.assertTrue(sb.carry_over_faults(
            [one, dict(moved, continuity="a second table is added")], ["a", "b"]))
        self.assertEqual(sb.carry_over_faults(
            [one, dict(moved, continuity="the table is pushed against the left wall")],
            ["a", "b"]), [])

    def test_count_and_place_both_changing_need_both_explained(self):
        one = row()
        both = row(layout="two tables against the left wall")
        self.assertTrue(sb.carry_over_faults(
            [one, dict(both, continuity="a second table is added")], ["a", "b"]))
        self.assertEqual(sb.carry_over_faults(
            [one, dict(both, continuity="a second table is added and the tables are moved "
                                        "against the left wall")], ["a", "b"]), [])
