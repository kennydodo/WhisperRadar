import unittest
from whisperradar import storyboard as sb, external_prompts as ep


class DirectingRulesTests(unittest.TestCase):
    def test_prompt_writer_gets_the_approved_objects(self):
        rows = [{"who": ["Ana"], "where": "kitchen", "objects": ["phone", "mug"], "status": "actual",
                 "action": "Ana reads.", "motion": "ZI", "type": "SCN"}]
        cues = [{"index": 1, "text": "She reads."}]
        text = sb.prompts_prompt(rows, [(1, 1)], cues, "", "")
        self.assertIn('"objects": ["phone", "mug"]', text)
        self.assertIn("row's `objects`", text)

    def test_place_and_object_thresholds_agree_with_the_reviewer(self):
        self.assertEqual(sb.MIN_PLACE_ROWS, 3)
        self.assertEqual(sb.MIN_OBJECT_ROWS, 3)

    def test_no_close_up_quota_and_no_forced_variety(self):
        import inspect
        src = inspect.getsource(sb)
        self.assertNotIn("six or seven", src)
        self.assertNotIn("Do not repeat an action in", src)
        self.assertIn("filler close-up", src)
        self.assertIn("something new", src)

    def test_reviewer_accepts_a_seated_conversation(self):
        import inspect
        src = inspect.getsource(ep)
        self.assertIn("a continuous conversation may stay", src)
        self.assertNotIn("no repeated action or a long run", src)

    def _cues(self, texts):
        return [{"index": i + 1, "start": f"00:00:{i * 4:02d},000", "end": f"00:00:{i * 4 + 4:02d},000",
                 "text": t} for i, t in enumerate(texts)]

    def _row(self, start, action, who=("Joe", "Boss"), where="conference room"):
        return {"starts_with": start, "scene": 1, "type": "SCN", "motion": "ZI", "who": list(who),
                "where": where, "objects": [], "status": "actual", "action": action}

    def test_seated_conversation_with_new_beats_gets_no_posture_warning(self):
        texts = ["the boss announces the promotion", "the trainee accepts with a smile",
                 "nobody around the table objects", "joe realizes nobody objects at all",
                 "his shoulders drop slowly", "the boss moves on to the next item"]
        actions = ["The boss sits at the conference table and announces the promotion.",
                   "The trainee sits across the table and accepts, smiling.",
                   "Everyone stays seated, nodding, nobody objects.",
                   "Joe sits very still, eyes wide with sudden realization.",
                   "Joe sits with his shoulders dropping, looking down at his notebook.",
                   "The boss sits and turns the page to the next item."]
        rows = [self._row(t, a) for t, a in zip(texts, actions)]
        warns = sb.check_rows(rows, self._cues(texts), ["ZI", "ZO"], 12, 0)[3]
        self.assertFalse([w for w in warns if "in a row" in w], warns)

    def test_a_run_of_the_same_seated_beat_still_gets_one(self):
        texts = ["alpha beta gamma delta", "epsilon zeta eta theta", "iota kappa lambda mu",
                 "nu xi omicron pi", "rho sigma tau upsilon", "phi chi psi omega"]
        rows = [self._row(t, f"Joe and the boss sit at the table {i}.") for i, t in enumerate(texts)]
        warns = sb.check_rows(rows, self._cues(texts), ["ZI", "ZO"], 12, 0)[3]
        self.assertTrue([w for w in warns if "sitting rows in a row" in w], warns)


if __name__ == "__main__":
    unittest.main()
