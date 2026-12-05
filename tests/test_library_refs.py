"""A supplied library image is used for the story's character / place / object.

Run: python -m unittest discover -s tests
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from whisperradar import storyboard as sb, webstages  # noqa: E402

LIB = {"CH_JOE": [], "OBJ_PHONE": [], "OBJ_LAPTOP": ["laptop computer"],
       "BG_APARTMENT": ["small apartment"], "BG_KITCHEN": [], "BG_KITCHEN_OLD": []}


class MatchLibrary(unittest.TestCase):
    def test_same_words_any_order_and_plural(self):
        lib = {"BG_LIVING_ROOM": []}
        self.assertEqual(sb.match_library("BG", "Living room", lib), "BG_LIVING_ROOM")
        self.assertEqual(sb.match_library("BG", "the living rooms", lib), "BG_LIVING_ROOM")
        self.assertEqual(sb.match_library("BG", "room living", lib), "BG_LIVING_ROOM")

    def test_possessive_and_alias(self):
        self.assertEqual(sb.match_library("BG", "Small apartment", LIB), "BG_APARTMENT")
        self.assertEqual(sb.match_library("OBJ", "laptop computer", LIB), "OBJ_LAPTOP")

    def test_compound_word_ends_in_entry_word(self):
        self.assertEqual(sb.match_library("OBJ", "smartphone", LIB), "OBJ_PHONE")

    def test_ambiguous_or_unrelated_is_no_match(self):
        self.assertEqual(sb.match_library("BG", "kitchen", LIB), "BG_KITCHEN")
        lib = {"BG_KITCHEN": [], "BG_KITCHEN_OLD": [], "BG_KITCHENETTE": ["kitchen"]}
        self.assertEqual(sb.match_library("BG", "kitchen", lib), "")
        self.assertEqual(sb.match_library("OBJ", "phone booth", LIB), "")
        self.assertEqual(sb.match_library("OBJ", "phone", {}), "")

    def test_kind_prefix_is_respected(self):
        self.assertEqual(sb.match_library("BG", "phone", LIB), "")


class SyncUsesLibrary(unittest.TestCase):
    ROWS = [{"who": ["Joe"], "where": "small apartment", "objects": ["smartphone"]}]

    def test_library_wins_below_the_row_thresholds(self):
        self.assertEqual(sb.sync_locations(self.ROWS, library=LIB), {"small apartment": "BG_APARTMENT"})
        self.assertEqual(sb.sync_objects(self.ROWS, library=LIB), {"smartphone": "OBJ_PHONE"})
        self.assertEqual(sb.sync_characters(self.ROWS, library=LIB), {"Joe": ["CH_JOE"]})

    def test_without_library_nothing_changes(self):
        self.assertEqual(sb.sync_locations(self.ROWS), {"small apartment": ""})
        self.assertEqual(sb.sync_objects(self.ROWS), {"smartphone": ""})

    def test_what_the_person_set_is_kept(self):
        self.assertEqual(sb.sync_objects(self.ROWS, {"smartphone": ""}, library=LIB), {"smartphone": ""})
        self.assertEqual(sb.sync_locations(self.ROWS, {"small apartment": "BG_X"}, library=LIB),
                         {"small apartment": "BG_X"})
        self.assertEqual(sb.sync_characters(self.ROWS, {"Joe": []}, library=LIB), {"Joe": []})


class RegisterRefs(unittest.TestCase):
    def test_only_used_refs_are_registered(self):
        meta = {"refs": {"OBJ_OLD": None, "CH_JOE": "refs/CH_JOE.png"},
                "refPrompts": {"OBJ_OLD": "x"}}
        webstages.register_refs(meta, {"CH_JOE": "refs/CH_JOE.png", "OBJ_PHONE": "refs/OBJ_PHONE.png"},
                                {"CH_JOE"})
        self.assertEqual(meta["refs"], {"CH_JOE": "refs/CH_JOE.png"})
        self.assertNotIn("OBJ_OLD", meta["refPrompts"])

    def test_used_supplied_ref_replaces_a_prompt(self):
        meta = {"refs": {"OBJ_PHONE": None}, "refPrompts": {"OBJ_PHONE": "a phone"}}
        webstages.register_refs(meta, {"OBJ_PHONE": "refs/OBJ_PHONE.png"}, {"OBJ_PHONE"})
        self.assertEqual(meta["refs"], {"OBJ_PHONE": "refs/OBJ_PHONE.png"})
        self.assertEqual(meta["refPrompts"], {})

    def test_declared_new_ref_that_rows_use_stays(self):
        meta = {"refs": {"BG_NEW": None}, "refPrompts": {"BG_NEW": "a room"}}
        webstages.register_refs(meta, {}, {"BG_NEW"})
        self.assertEqual(meta["refs"], {"BG_NEW": None})


class EditPage(unittest.TestCase):
    def test_edit_page_suggests_the_library_image(self):
        from whisperradar import beats, storyboard_view as sv
        data = {"rows": [{"n": 1, "who": ["Joe"], "where": "small apartment",
                          "objects": ["smartphone"], "action": "a", "cues": "1-1"}],
                "characters": {}, "locations": {}, "objects": {}}
        page = sv.render_edit_html(data, "T", 1, {}, sb.STATUSES, beats.TYPE_CODES, [], library=LIB)
        self.assertIn("OBJ_PHONE", page)
        self.assertIn("BG_APARTMENT", page)


if __name__ == "__main__":
    unittest.main()
