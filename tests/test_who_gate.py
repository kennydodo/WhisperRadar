"""One shot with nobody in it must not switch off the reviewed-ref check.

A storyboard row with who=[] used to lose its "who" key in build_shotlist; the
gate then treated the WHOLE shotlist as not storyboard-built and fell back to a
case-sensitive name match, which rejected "his father (CH_FATHER)".

Run: python -m unittest discover -s tests
"""
import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from whisperradar import beats, studio  # noqa: E402

CUES = [{"index": i, "start": f"00:00:{(i - 1) * 4:02d},000",
         "end": f"00:00:{(i - 1) * 4 + 3:02d},500", "text": f"cue {i}."}
        for i in range(1, 4)]


def _beats(empty_who=True):
    return [
        {"scene": 1, "type": "SCN", "motion": "ZI", "who": ["Joe", "Father"],
         "where": "kitchen", "objects": [], "status": "actual", "action": "a",
         "prompt": "Medium shot: Joe (CH_JOE) listens while his father (CH_FATHER) speaks."},
        {"scene": 1, "type": "SCN", "motion": "ZO", "who": [] if empty_who else ["Joe"],
         "where": "crawl space", "objects": [], "status": "actual", "action": "b",
         "prompt": "Wide shot of a dark crawl space under wooden joists."},
        {"scene": 1, "type": "SCN", "motion": "ZI", "who": ["Joe"], "where": "kitchen",
         "objects": [], "status": "actual", "action": "c",
         "prompt": "Medium shot of Joe (CH_JOE) washing his hands."},
    ]


def _data(bs):
    meta = {"refs": {"CH_JOE": None, "CH_FATHER": None},
            "refPrompts": {"CH_JOE": "A man.", "CH_FATHER": "An older man."}}
    for b, refs in zip(bs, (["CH_JOE", "CH_FATHER"], [], ["CH_JOE"])):
        if refs:
            b["refs"] = refs
    data, _ = beats.build_shotlist(bs, [(1, 1), (2, 2), (3, 3)], "style", meta, CUES)
    data["characters"] = {"Joe": ["CH_JOE"], "Father": ["CH_FATHER"]}
    data["locations"] = {}
    data["objects"] = {}
    return data


class EmptyWhoTests(unittest.TestCase):
    def test_empty_who_is_kept_as_an_empty_list(self):
        data = _data(_beats())
        self.assertEqual(data["shots"][1]["who"], [])
        self.assertEqual(data["shots"][0]["who"], ["Joe", "Father"])

    def test_no_who_key_for_a_non_storyboard_beat(self):
        bs = [{"scene": 1, "type": "SCN", "motion": "ZI", "prompt": "p one"}]
        data, _ = beats.build_shotlist(bs, [(1, 3)], "style", None, CUES)
        self.assertNotIn("who", data["shots"][0])

    def test_lowercase_father_passes_with_an_empty_scene_present(self):
        data = _data(_beats())
        self.assertEqual(studio.shotlist_structural_faults(data, 3), [])

    def test_old_shotlist_without_who_on_the_empty_shot_still_passes(self):
        data = _data(_beats())
        del data["shots"][1]["who"]
        self.assertEqual(studio.shotlist_structural_faults(data, 3), [])

    def test_reviewed_check_still_catches_a_missing_ref(self):
        data = _data(_beats())
        data["images"][0]["refs"] = ["CH_JOE"]          # Father is pictured, ref gone
        faults = studio.shotlist_structural_faults(data, 3)
        self.assertTrue(any("reviewed references" in f and "CH_FATHER" in f for f in faults), faults)

    def test_reviewed_check_still_catches_a_ref_for_an_empty_scene(self):
        data = _data(_beats())
        data["images"][1]["refs"] = ["CH_JOE"]
        faults = studio.shotlist_structural_faults(data, 3)
        self.assertTrue(any("reviewed references" in f and "CH_JOE" in f for f in faults), faults)


class FallbackNameCheckTests(unittest.TestCase):
    """Shotlists with no storyboard keep the name-based check."""

    def _plain(self, prompt, refs):
        data = {"shots": [{"cues": "1", "asset": "S01_01_SCN_ZI.png", "scene": "S01",
                           "motion": "ZI"}],
                "images": [{"file": "S01_01_SCN_ZI.png", "prompt": prompt, "refs": refs}],
                "refs": {"CH_JOE": None, "CH_FATHER": None},
                "refPrompts": {"CH_JOE": "A man.", "CH_FATHER": "An older man."}}
        return studio.shotlist_structural_faults(data, 1)

    def test_lowercase_use_counts_as_naming_the_attached_ref(self):
        self.assertEqual(self._plain(
            "Joe (CH_JOE) talks with his father (CH_FATHER) in the kitchen.",
            ["CH_JOE", "CH_FATHER"]), [])

    def test_attached_ref_never_named_is_flagged_with_the_name_to_write(self):
        faults = self._plain("Joe (CH_JOE) sits alone in the kitchen.",
                             ["CH_JOE", "CH_FATHER"])
        self.assertEqual(len(faults), 1)
        self.assertIn("CH_FATHER", faults[0])
        self.assertIn("Father", faults[0])
        self.assertIn("never writes", faults[0])

    def test_named_character_without_the_ref_is_flagged(self):
        faults = self._plain("Joe (CH_JOE) hugs Father in the kitchen.", ["CH_JOE"])
        self.assertTrue(any("CH_FATHER" in f and "not attached" in f for f in faults), faults)


if __name__ == "__main__":
    unittest.main()
