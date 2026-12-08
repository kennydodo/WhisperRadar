"""A row of two or more cues can be split, so it only gets a small tolerance over the cap; a
single cue cannot be split and keeps the wider one. The planner is told the true rule."""
import unittest
from dataclasses import replace

from whisperradar import beats, briefs, storyboard as sb, external_prompts as ep


def cues(*lengths):
    out, t = [], 0.0
    for i, d in enumerate(lengths, 1):
        def ts(x):
            return f"00:{int(x // 60):02d}:{x % 60:06.3f}".replace(".", ",")
        out.append({"index": i, "start": ts(t), "end": ts(t + d), "text": f"line {i}"})
        t += d
    return out


STD = briefs.STANDARD


class ToleranceTests(unittest.TestCase):
    def test_limits(self):
        self.assertAlmostEqual(briefs.row_hold_limit(12, 1, STD), 14.4)      # cannot be split
        self.assertAlmostEqual(briefs.row_hold_limit(12, 2, STD), 12.6)      # can be split
        self.assertAlmostEqual(briefs.row_hold_limit(12, 5, STD), 12.6)

    def test_a_strict_channel_stays_strict_everywhere(self):
        strict = replace(STD, max_hold_tol=0.0)
        self.assertAlmostEqual(briefs.row_hold_limit(12, 1, strict), 12.0)
        self.assertAlmostEqual(briefs.row_hold_limit(12, 3, strict), 12.0)

    def test_the_channel_can_set_the_split_tolerance(self):
        loose = replace(STD, max_hold_split_tol=0.10)
        self.assertAlmostEqual(briefs.row_hold_limit(12, 2, loose), 13.2)
        self.assertAlmostEqual(briefs.row_hold_limit(12, 2, replace(STD, max_hold_split_tol=0.0)), 12.0)
        # never wider than the single-cue tolerance
        self.assertAlmostEqual(briefs.row_hold_limit(12, 2, replace(STD, max_hold_split_tol=0.5)), 14.4)

    def test_the_custom_box_reads_tol_split(self):
        prof = briefs.custom_profile({"allowed": ["ZI", "ZO"], "tol_split": 8})
        self.assertAlmostEqual(prof.max_hold_split_tol, 0.08)
        self.assertAlmostEqual(briefs.custom_profile({"allowed": ["ZI", "ZO"]}).max_hold_split_tol
                               if briefs.custom_profile({"allowed": ["ZI", "ZO"]}).max_hold_split_tol
                               is not None else briefs.SPLIT_HOLD_TOLERANCE, 0.05)

    def test_a_splittable_beat_over_the_small_limit_is_a_fault(self):
        c = cues(6.5, 6.5)                        # 13.0s over two cues
        f = beats.hold_faults([{}], [(1, 2)], c, 12, 0.20, STD)
        self.assertEqual(len(f), 1)
        self.assertIn("12.6s limit", f[0])
        self.assertIn("split it", f[0])

    def test_a_splittable_beat_inside_the_small_limit_passes(self):
        self.assertEqual(beats.hold_faults([{}], [(1, 2)], cues(6.2, 6.3), 12, 0.20, STD), [])

    def test_one_long_cue_keeps_the_wide_limit(self):
        self.assertEqual(beats.hold_faults([{}], [(1, 1)], cues(14.0), 12, 0.20, STD), [])
        f = beats.hold_faults([{}], [(1, 1)], cues(15.0), 12, 0.20, STD)
        self.assertEqual(len(f), 1)
        self.assertIn("cannot be split", f[0])

    def test_check_rows_warns_at_the_cap(self):
        c = cues(6.1, 6.1)                        # 12.2s: inside the tolerance, over the cap
        row = sb.clean_row({"starts_with": "line 1", "scene": 1, "type": "SCN", "motion": "ZI",
                            "who": [], "where": "office", "status": "actual", "action": "A talks."})
        _s, _r, faults, warns = sb.check_rows([row], c, ["ZI", "ZO"], 12.0, 0.20, profile=STD)
        self.assertFalse([f for f in faults if "lasts" in f], faults)
        self.assertTrue(any("over the 12s cap" in w for w in warns), warns)
        _s, _r, _f, warns = sb.check_rows([row], cues(5.0, 5.0), ["ZI", "ZO"], 12.0, 0.20, profile=STD)
        self.assertFalse(any("cap" in w for w in warns), warns)

    def test_the_shotlist_check_applies_the_same_split_rule(self):
        from whisperradar import studio

        def faults(cue_text, shot_cues):
            shots = [{"cues": shot_cues, "asset": "S01_01_SCN_ZI.png", "scene": "S01",
                      "motion": "ZI"}]
            images = [{"file": "S01_01_SCN_ZI.png", "prompt": "p"}]
            f, _ = studio.shotlist_pacing({"shots": shots, "images": images}, cue_text, 12.0, STD)
            return [x for x in f if "maximum" in x]
        self.assertTrue(faults(cues(6.5, 6.5), "1-2"))           # 13s, two cues: split it
        self.assertEqual(faults(cues(6.2, 6.3), "1-2"), [])      # 12.5s: inside 12.6s
        self.assertEqual(faults(cues(14.0), "1-1"), [])          # one long cue: 14.4s allowed
        self.assertTrue(faults(cues(15.0), "1-1"))

    def test_the_planner_is_told_the_true_rule(self):
        text = ep.storyboard_pacing(STD, 1362.0, 12.0)
        self.assertIn("at most 12 seconds", text)
        self.assertIn("single subtitle line", text)
        self.assertIn("cannot be split", text)


if __name__ == "__main__":
    unittest.main()
