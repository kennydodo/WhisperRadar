"""Contradictions the prompt writer flags hold the candidate back until acknowledged."""
import tempfile
import unittest
from pathlib import Path

from whisperradar import storyboard as sb, storyboard_view as view

ROW = {"scene": 1, "who": ["CH_A"], "where": "kitchen", "status": "actual",
       "action": "A stirs the pot", "starts_with": "She stirs"}   # a FRESH row: no asset yet
NARR = "She stirs the pot while he talks."


def make(tmp, row=ROW):
    pdir = Path(tmp)
    sb.save(pdir, [dict(row)], [(1, 1)], approved=True)
    return pdir


def flag(row=ROW, narration=NARR, text="B speaks"):
    return sb.make_flag("S01_01", row, narration, text)


class WriterFlagTests(unittest.TestCase):
    def test_flags_persist_and_survive_save(self):
        with tempfile.TemporaryDirectory() as t:
            pdir = make(t)
            sb.set_prompt_flags(pdir, [flag()])
            sb.save(pdir, [dict(ROW)], [(1, 1)], approved=True)
            d = sb.load(pdir)
            self.assertEqual(len(sb.pending_flags(d)), 1)
            self.assertEqual(d["rows"][0]["action"], ROW["action"])   # row never rewritten

    def test_acknowledging_covers_exactly_that_conflict(self):
        with tempfile.TemporaryDirectory() as t:
            pdir = make(t)
            sb.set_prompt_flags(pdir, [flag()])
            self.assertEqual(sb.acknowledge_flags(pdir), 1)
            self.assertEqual(sb.pending_flags(sb.load(pdir)), [])
            self.assertEqual(sb.acknowledge_flags(pdir), 0)
            ok = {a["key"] for a in sb.load(pdir)["flags_ok"]}
            self.assertIn(flag()["key"], ok)                          # same conflict: accepted
            # a different conflict on the same row and narration is NOT accepted
            self.assertNotIn(flag(text="the narration names Mia, not A")["key"], ok)
            # the same words against other narration is NOT accepted
            self.assertNotIn(flag(narration="He leaves the kitchen.")["key"], ok)
            # a changed row version is NOT accepted
            self.assertNotIn(flag(row=dict(ROW, action="A leaves"))["key"], ok)
            # wording that differs only in case or spacing is the same conflict
            self.assertIn(flag(text="  b   SPEAKS ")["key"], ok)

    def test_a_new_conflict_for_the_same_row_is_pending_again(self):
        with tempfile.TemporaryDirectory() as t:
            pdir = make(t)
            sb.set_prompt_flags(pdir, [flag()])
            sb.acknowledge_flags(pdir)
            sb.set_prompt_flags(pdir, [flag(text="a different contradiction")])
            self.assertEqual(len(sb.pending_flags(sb.load(pdir))), 1)

    def test_editing_a_fresh_row_clears_its_old_flag_without_any_asset(self):
        with tempfile.TemporaryDirectory() as t:
            pdir = make(t)
            self.assertNotIn("asset", sb.load(pdir)["rows"][0])
            sb.set_prompt_flags(pdir, [flag()])
            self.assertEqual(len(sb.pending_flags(sb.load(pdir))), 1)
            sb.save(pdir, [dict(ROW, action="A leaves")], [(1, 1)])
            self.assertEqual(sb.pending_flags(sb.load(pdir)), [])

    def test_editing_another_row_leaves_the_flag_alone(self):
        rows = [dict(ROW), dict(ROW, action="A sits", starts_with="She sits")]
        with tempfile.TemporaryDirectory() as t:
            pdir = Path(t)
            sb.save(pdir, rows, [(1, 1), (2, 2)], approved=True)
            sb.set_prompt_flags(pdir, [sb.make_flag("S01_01", rows[0], NARR, "x")])
            sb.save(pdir, [rows[0], dict(rows[1], action="A reads")], [(1, 1), (2, 2)])
            self.assertEqual(len(sb.pending_flags(sb.load(pdir))), 1)

    def test_storyboard_page_shows_pending_flags_and_the_button(self):
        with tempfile.TemporaryDirectory() as t:
            pdir = make(t)
            sb.set_prompt_flags(pdir, [flag(text="narration says B")])
            page = view.render_edit_html(sb.load(pdir), "T", 7, {1: "n"}, sb.STATUSES,
                                         sb.beatsmod.TYPE_CODES)
            self.assertIn("narration says B", page)
            self.assertIn("/studio/7/storyboard/flags", page)
            self.assertIn("were NOT used", page)
            sb.acknowledge_flags(pdir)
            page = view.render_edit_html(sb.load(pdir), "T", 7, {1: "n"}, sb.STATUSES,
                                         sb.beatsmod.TYPE_CODES)
            self.assertNotIn("/studio/7/storyboard/flags", page)


if __name__ == "__main__":
    unittest.main()
