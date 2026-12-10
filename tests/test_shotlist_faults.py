"""The shotlist gate's reference rules (no LLM, no filesystem).

The rule added today: a shotlist that declares SUPPLIED references (registry
entries with a path) but attaches none of them is a failure - the brief calls a
plan that never features a supplied character a failure, and the refs stage
would copy the files for nothing.

Run: python -m unittest discover -s tests
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from whisperradar import studio  # noqa: E402
from whisperradar import autorun  # noqa: E402
from unittest import mock  # noqa: E402


def _shotlist(refs=None, image_refs=None, images=2):
    imgs, shots = [], []
    for i in range(images):
        name = f"S01_{i + 1:02d}_SCN_PR.png"
        entry = {"file": name, "prompt": f"a detailed prompt for shot number {i}"}
        if image_refs and i < len(image_refs) and image_refs[i]:
            entry["refs"] = image_refs[i]
        imgs.append(entry)
        shots.append({"cues": str(i + 1), "asset": name, "scene": "S01",
                      "motion": "PR"})
    data = {"shots": shots, "images": imgs}
    if refs is not None:
        data["refs"] = refs
    return data


class GeneratedReferenceCapTests(unittest.TestCase):
    def test_73_and_100_new_references_pass_but_101_is_rejected(self):
        for count, rejected in [(73, False), (100, False), (101, True)]:
            with self.subTest(count=count):
                names = [f"OBJ_ITEM_{i:03d}" for i in range(count)]
                data = _shotlist(refs={name: None for name in names},
                                 image_refs=[names, names])
                data["refPrompts"] = {name: "One plain object." for name in names}
                faults = studio.shotlist_structural_faults(data, 2)
                cap_faults = [f for f in faults if "references would be generated" in f]
                self.assertEqual(bool(cap_faults), rejected, faults)


class SuppliedRefsTests(unittest.TestCase):
    def test_declared_but_unused_supplied_refs_are_a_fault(self):
        data = _shotlist(refs={"MAYA": "refs/MAYA.jpeg"},
                         image_refs=[None, None])
        faults = studio.shotlist_structural_faults(data, 2)
        self.assertTrue(any("supplied reference" in f for f in faults), faults)

    def test_using_one_supplied_ref_is_enough(self):
        data = _shotlist(refs={"MAYA": "refs/MAYA.jpeg"},
                         image_refs=[["MAYA"], None])
        faults = studio.shotlist_structural_faults(data, 2)
        self.assertFalse(any("supplied reference" in f for f in faults), faults)

    def test_a_plan_with_no_refs_is_fine(self):
        data = _shotlist(refs={}, image_refs=[None, None])
        faults = studio.shotlist_structural_faults(data, 2)
        self.assertFalse(any("reference" in f for f in faults), faults)

    def test_an_undeclared_used_ref_is_still_a_fault(self):
        data = _shotlist(refs={}, image_refs=[["MAYA"], None])
        faults = studio.shotlist_structural_faults(data, 2)
        self.assertTrue(any("not declared" in f for f in faults), faults)


class ParseTests(unittest.TestCase):
    def test_a_raw_control_character_in_a_prompt_still_parses(self):
        # the planner sometimes emits a literal newline inside a prompt string;
        # json rejects that by default, which would fail the whole plan
        text = ('{"shots": [{"cues": "1", "asset": "S01_01_SCN_ZI.png", '
                '"scene": "S01", "motion": "ZI"}], "images": [{"file": '
                '"S01_01_SCN_ZI.png", "prompt": "line one\nline two"}]}')
        data, _ = studio.parse_shotlist_output(text)
        self.assertEqual(len(data["images"]), 1)

    def test_a_trailing_comma_still_parses(self):
        # a long plan occasionally slips one (a dropped "refs" leaves `"}",`)
        text = ('{"shots": [{"cues": "1", "asset": "S01_01_SCN_ZI.png", '
                '"scene": "S01", "motion": "ZI"}], "images": [{"file": '
                '"S01_01_SCN_ZI.png", "prompt": "a scene", }, ]}')
        data, _ = studio.parse_shotlist_output(text)
        self.assertEqual(len(data["images"]), 1)


class ContinuationTests(unittest.TestCase):
    def test_the_continuation_carries_the_rule_and_the_tail(self):
        # the brief's Section 11: continue in the next message until every cue
        # is covered, instead of throwing a cut-off plan away
        p = studio.continuation_prompt("BASE PROMPT", "some partial json")
        self.assertIn("BASE PROMPT", p)
        self.assertIn("CUT OFF", p)
        self.assertIn("some partial json", p)
        self.assertIn("Continue from EXACTLY", p)


class AlignmentPromptTests(unittest.TestCase):
    """A single still frame cannot show everything a sentence says (a cat
    appearing every morning, something wired into every human, an urge
    happening inside someone's head). The completeness judge used to treat
    ALL of that as a missing element, which meant narration-heavy content
    could never pass the 90% detail-completeness gate no matter how good the
    prompts were - it wasn't the prompts, it was the judge asking for the
    impossible. These lock in the carve-outs added to fix that."""

    def _prompt(self):
        chunk = [{"cues": "1-2", "asset": "S01_01_SCN_PR.png",
                 "prompt": "DAY. A cat sits near a bus stop."}]
        cues = {1: "There's a stray cat that", 2: "sits near a bus stop"}
        return studio.alignment_prompt(chunk, cues)

    def test_recurrence_and_frequency_are_excluded(self):
        p = self._prompt()
        self.assertIn("recurrence or frequency", p)
        self.assertIn("every morning", p)

    def test_duration_and_timespan_are_excluded(self):
        p = self._prompt()
        self.assertIn("duration or a span of time", p)
        self.assertIn("over decades", p)

    def test_universal_and_statistical_claims_are_excluded(self):
        p = self._prompt()
        self.assertIn("universal or statistical claims", p)

    def test_internal_invisible_states_are_excluded(self):
        p = self._prompt()
        self.assertIn("internal, invisible states", p)
        self.assertIn("before conscious awareness", p)

    def test_causal_explanation_is_excluded_in_favor_of_showing_that(self):
        p = self._prompt()
        self.assertIn("causal or explanatory claims", p.lower())

    def test_the_shot_and_narration_still_appear(self):
        p = self._prompt()
        self.assertIn("S01_01_SCN_PR.png", p)

    def test_exact_numbers_ranges_and_dates_are_excluded(self):
        # a real run flagged prompts "missing" for things like the exact
        # "25-150 Hz" purr-frequency range and "1943" - but this channel's
        # own style.md bans readable numbers/labels in every image, so the
        # judge was demanding a figure the prompt is contractually forbidden
        # from rendering. A relative visual (a gauge, a bar) must be enough.
        p = self._prompt()
        self.assertIn("exact numbers, ranges, dates or units", p)
        self.assertIn("25-150 Hz", p)

    def test_the_channel_style_is_handed_to_the_judge_when_given(self):
        # the judge itself decides the number-exclusion using the style's
        # OWN text policy, rather than a blanket "never required" rule that
        # would be too lenient for a channel whose style allows on-image text
        p = studio.alignment_prompt(
            [{"cues": "1-1", "asset": "S01_01_SCN_PR.png", "prompt": "p"}],
            {1: "text"},
            style_guide="Text policy: no readable words or numbers.")
        self.assertIn("CHANNEL VISUAL STYLE", p)
        self.assertIn("no readable words or numbers", p)
        self.assertIn("WHEN THE CHANNEL STYLE BELOW BANS", p)

    def test_no_style_guide_omits_the_channel_style_block(self):
        p = self._prompt()
        self.assertNotIn("CHANNEL VISUAL STYLE", p)
        self.assertIn("bus stop", p)
        self.assertIn("A cat sits near a bus stop.", p)


class ShotlistFeedbackTests(unittest.TestCase):
    """A re-plan is a FRESH call with no memory of the previous attempt, so
    it can only fix the weak shots actually named in the feedback string -
    truncating that list silently strands the rest at the same weak verdict
    forever, which is why detail % used to plateau across attempts."""

    def _review(self, weak_count):
        weak = [{"asset": f"S01_{i:03d}_SCN_ZI.png", "verdict": "weak",
                 "missing": ["subject"], "reason": "too vague",
                 "narration": f"cue {i}"} for i in range(weak_count)]
        return {"faults": [], "matched": 0, "total": weak_count,
                "weak": weak, "ratio": 0.0, "warnings": []}

    def test_all_weak_shots_are_listed_not_just_the_first_ten(self):
        review = self._review(15)
        feedback = autorun._shotlist_feedback(review, min_align=0.8)
        for i in range(15):
            self.assertIn(f"S01_{i:03d}_SCN_ZI.png", feedback)

    def test_hitting_the_upstream_cap_notes_there_may_be_more(self):
        review = self._review(30)
        feedback = autorun._shotlist_feedback(review, min_align=0.8)
        self.assertIn("and any other prompt that under-specifies", feedback)

    def test_no_stray_data_argument_required(self):
        # data was an unused parameter on the old signature; calling with
        # just (review, min_align) must work
        review = self._review(1)
        self.assertTrue(autorun._shotlist_feedback(review, 0.8))


class ReviewShotlistJudgeFailureTests(unittest.TestCase):
    """A judge call that hard-fails (a gateway error, not a real verdict)
    must not be indistinguishable from a genuinely clean review. Faults come
    from structural/pacing checks that run independent of the judge, so a
    dead judge and a perfect plan both show "0 faults" - `unreviewed` is the
    only way a caller can tell those apart."""

    def _data(self, n):
        shots = [{"cues": f"{i}-{i}", "asset": f"S01_{i:02d}_SCN_ZI.png"}
                 for i in range(1, n + 1)]
        images = [{"file": s["asset"], "prompt": f"a prompt about scene {i}"}
                 for i, s in enumerate(shots, start=1)]
        return {"shots": shots, "images": images}

    def _cues(self, n):
        return [{"index": i, "start": "00:00:00,000", "end": "00:00:02,000",
                "text": f"cue {i}"} for i in range(1, n + 1)]

    def test_a_total_judge_failure_is_reported_as_fully_unreviewed(self):
        def fake_llm(cfg, prompt, provider=None, temperature=1.0,
                    max_tokens=None):
            raise RuntimeError("Unsupported parameter: 'temperature' is not "
                               "supported with this model.")

        data = self._data(5)
        with mock.patch.object(studio, "llm_generate", fake_llm):
            review = studio.review_shotlist(object(), data, self._cues(5),
                                            None, chunk_size=20)
        self.assertEqual(review["unreviewed"], 5)
        self.assertEqual(review["matched"], 0)
        self.assertEqual(review["weak"], [])  # never graded - not "weak"
        # faults come from structural/pacing checks, computed independent of
        # whether the judge ran at all - a caller must not read an empty
        # fault list here as "the plan is fine" (see test_shotlist_pacing.py
        # for those checks in isolation; this fixture happens to also trip
        # the fragmentation heuristic, which is not what this test is about)
        self.assertIsNotNone(review["error"])

    def test_a_partial_judge_failure_only_marks_its_own_chunk_unreviewed(self):
        # Chunk calls now run concurrently AND each gets one retry before
        # being given up on (see _judge_shot_chunks), so the failure trigger
        # has to be tied to WHICH chunk (an asset only that chunk contains),
        # not a shared call counter - a counter races across threads and no
        # longer reliably hits "only the first call" once retries are in
        # play. The first chunk (assets 1-20) fails on BOTH its tries; the
        # second chunk (asset 21) always succeeds.
        def fake_llm(cfg, prompt, provider=None, temperature=1.0,
                    max_tokens=None):
            if "S01_01_SCN_ZI.png" in prompt:
                raise RuntimeError("Unsupported parameter: 'temperature' is "
                                   "not supported with this model.")
            return ('{"shots": [{"asset": "S01_21_SCN_ZI.png", '
                    '"verdict": "ok"}]}')

        data = self._data(21)  # chunk_size=20 -> two chunks (20 + 1)
        with mock.patch.object(studio, "llm_generate", fake_llm):
            review = studio.review_shotlist(object(), data, self._cues(21),
                                            None, chunk_size=20)
        self.assertEqual(review["unreviewed"], 20)  # the failed first chunk
        self.assertEqual(review["matched"], 1)       # the second chunk's ok
        self.assertEqual(review["weak"], [])

    def test_a_clean_review_reports_zero_unreviewed(self):
        def fake_llm(cfg, prompt, provider=None, temperature=1.0,
                    max_tokens=None):
            return '{"shots": [{"asset": "S01_01_SCN_ZI.png", "verdict": "ok"}]}'

        with mock.patch.object(studio, "llm_generate", fake_llm):
            review = studio.review_shotlist(object(), self._data(1),
                                            self._cues(1), None)
        self.assertEqual(review["unreviewed"], 0)

    def test_no_shots_at_all_reports_zero_unreviewed(self):
        review = studio.review_shotlist(object(), {"shots": [], "images": []},
                                        [], None)
        self.assertEqual(review["unreviewed"], 0)


if __name__ == "__main__":
    unittest.main()


class StyleTooLongTests(unittest.TestCase):
    def _data(self, style_len, prompt_len, n=5):
        return {"style": "s" * style_len,
                "images": [{"file": f"a{i}_ZI.png", "prompt": "p" * prompt_len}
                           for i in range(n)],
                "shots": [{"asset": f"a{i}_ZI.png", "cues": str(i + 1), "motion": "ZI"}
                          for i in range(n)]}

    def _faults(self, data):
        from whisperradar import studio
        return [f for f in studio.shotlist_structural_faults(data, 5)
                if "Flow" in f]

    def test_a_style_that_eats_the_budget_is_named_not_the_prompts(self):
        faults = self._faults(self._data(2818, 600))
        self.assertEqual(len(faults), 1)
        self.assertIn("top-level \"style\" field is 2818", faults[0])
        self.assertIn("Rewrite", faults[0])
        self.assertNotIn("Shorten ONLY", faults[0])

    def test_a_normal_style_still_names_the_long_prompts(self):
        faults = self._faults(self._data(1200, 1500))
        self.assertEqual(len(faults), 1)
        self.assertIn("Shorten ONLY those prompts", faults[0])
        self.assertIn("a0_ZI.png", faults[0])


class PresenterRefTests(unittest.TestCase):
    REFS = {"CH_FRIEDA": "refs/CH_FRIEDA.jpg", "CH_MAYA": None}

    def _data(self, prompts, image_refs):
        data = _shotlist(refs=dict(self.REFS), image_refs=image_refs)
        for img, text in zip(data["images"], prompts):
            img["prompt"] = text
        data["refPrompts"] = {"CH_MAYA": "A woman."}
        return data

    def test_a_faceless_plan_still_fails(self):
        faults = studio.shotlist_structural_faults(
            self._data(["a desk", "a desk"], [None, None]), 2)
        self.assertTrue(any("supplied reference" in f for f in faults), faults)

    def test_presenter_and_story_character_each_with_their_own_ref_pass(self):
        faults = studio.shotlist_structural_faults(self._data(
            ["Frieda explains the rule at a desk.", "Maya pays the bill."],
            [["CH_FRIEDA"], ["CH_MAYA"]]), 2)
        self.assertEqual(faults, [])

    def test_a_named_character_without_her_ref_is_a_fault(self):
        faults = studio.shotlist_structural_faults(self._data(
            ["Frieda explains the rule at a desk.", "Frieda smiles."],
            [["CH_FRIEDA"], ["CH_MAYA"]]), 2)
        self.assertTrue(any("belongs only to its own" in f for f in faults), faults)

    def test_one_ref_on_the_other_character_is_a_fault(self):
        faults = studio.shotlist_structural_faults(self._data(
            ["Frieda explains the rule at a desk.", "Maya pays the bill."],
            [["CH_FRIEDA"], ["CH_FRIEDA", "CH_MAYA"]]), 2)
        self.assertTrue(any("belongs only to its own" in f for f in faults), faults)

    def test_presenter_and_story_character_in_one_scene_pass(self):
        faults = studio.shotlist_structural_faults(self._data(
            ["Frieda shows Maya how to set up the transfer.", "Maya pays the bill."],
            [["CH_FRIEDA", "CH_MAYA"], ["CH_MAYA"]]), 2)
        self.assertEqual(faults, [])

    def test_role_words_and_multi_word_refs_are_not_treated_as_names(self):
        data = _shotlist(refs={"CH_HOUSE_CAT": None, "CH_MECHANIC": None},
                         image_refs=[["CH_HOUSE_CAT"], ["CH_MECHANIC"]])
        data["refPrompts"] = {"CH_HOUSE_CAT": "A cat.", "CH_MECHANIC": "A man."}
        data["images"][0]["prompt"] = "The house cat sleeps in the house."
        data["images"][1]["prompt"] = "The mechanic checks the car."
        self.assertEqual(studio.shotlist_structural_faults(data, 2), [])


class RefPromptBudgetTests(unittest.TestCase):
    STYLE = "s" * 1800

    def _data(self, ref_len, path=None):
        data = _shotlist(refs={"CH_JOE": path}, image_refs=[["CH_JOE"], ["CH_JOE"]])
        for img in data["images"]:
            img["prompt"] = "Joe walks to the car."
        data["style"] = self.STYLE
        data["refPrompts"] = {"CH_JOE": "x" * ref_len}
        return data

    def test_a_reference_prompt_over_the_budget_is_a_fault(self):
        faults = studio.shotlist_structural_faults(self._data(700), 2)
        self.assertTrue(any("reference prompt" in f and "CH_JOE" in f
                            for f in faults), faults)

    def test_a_reference_prompt_that_fits_is_not(self):
        room = studio.FLOWBATCH_MAX_PROMPT_CHARS - len(studio.reference_style(self.STYLE)) - 1
        faults = studio.shotlist_structural_faults(self._data(room), 2)
        self.assertFalse(any("reference prompt" in f for f in faults), faults)

    def test_a_reference_that_already_has_a_path_is_not_checked(self):
        faults = studio.shotlist_structural_faults(
            self._data(700, path="refs/CH_JOE.png"), 2)
        self.assertFalse(any("reference prompt" in f for f in faults), faults)

    def test_budget_helper_counts_the_style_and_the_joining_space(self):
        # references are drawn with the reference-only style (studio.reference_style)
        room = studio.FLOWBATCH_MAX_PROMPT_CHARS - len(studio.reference_style(self.STYLE)) - 1
        budget, over = studio.ref_prompts_over_budget(
            {"A": "x" * (room + 1), "B": "x" * room}, self.STYLE)
        self.assertEqual(budget, room)
        self.assertEqual([o[0] for o in over], ["A"])

    def test_refs_job_drops_the_style_and_warns_when_a_ref_prompt_is_too_long(self):
        import tempfile
        refs = {"CH_JOE": {"prompt": "x" * 700}}
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            (pdir / "shotlist.json").write_text(
                '{"style": "' + self.STYLE + '"}', encoding="utf-8")
            with mock.patch.object(studio, "flow_project_url_for",
                                   return_value=(None, "")), \
                    mock.patch.object(studio, "_set_production_warning") as warn, \
                    mock.patch.object(studio, "_clear_ref_style_warning"):
                path = studio._write_refs_job(mock.Mock(), pdir, 7, refs)
            import json
            job = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("style", job)
        warn.assert_called_once()
        self.assertIn("CH_JOE", warn.call_args[0][2])
        self.assertIn(studio.REF_STYLE_WARNING, warn.call_args[0][2])

    def test_refs_job_keeps_the_style_and_clears_the_warning_when_it_fits(self):
        import tempfile
        room = studio.FLOWBATCH_MAX_PROMPT_CHARS - len(studio.reference_style(self.STYLE)) - 1
        refs = {"CH_JOE": {"prompt": "x" * room}}
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            (pdir / "shotlist.json").write_text(
                '{"style": "' + self.STYLE + '"}', encoding="utf-8")
            with mock.patch.object(studio, "flow_project_url_for",
                                   return_value=(None, "")), \
                    mock.patch.object(studio, "_set_production_warning") as warn, \
                    mock.patch.object(studio, "_clear_ref_style_warning") as clear:
                path = studio._write_refs_job(mock.Mock(), pdir, 7, refs)
            import json
            job = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(job["style"], studio.reference_style(self.STYLE))
        warn.assert_not_called()
        clear.assert_called_once()


class CharacterVariantRefTests(unittest.TestCase):
    REFS = {"CH_JOE": "refs/CH_JOE.png", "CH_JOE_OLDER": None,
            "CH_RESCUE_DOG": None}

    def _data(self, prompts, image_refs):
        data = _shotlist(refs=dict(self.REFS), image_refs=image_refs,
                         images=len(prompts))
        for img, text in zip(data["images"], prompts):
            img["prompt"] = text
        data["refPrompts"] = {"CH_JOE_OLDER": "A man.", "CH_RESCUE_DOG": "A dog."}
        return data

    def test_an_older_variant_ref_counts_as_the_same_person(self):
        faults = studio.shotlist_structural_faults(self._data(
            ["Joe walks the dog.", "Joe, age 37, checks his phone."],
            [["CH_JOE", "CH_RESCUE_DOG"], ["CH_JOE_OLDER"]]), 2)
        self.assertEqual(faults, [])

    def test_naming_the_person_without_any_of_their_refs_is_a_fault(self):
        faults = studio.shotlist_structural_faults(self._data(
            ["Joe walks the dog.", "Joe, age 37, checks his phone."],
            [["CH_JOE"], ["CH_RESCUE_DOG"]]), 2)
        self.assertTrue(any("belongs only to its own" in f for f in faults), faults)

    def test_an_image_that_names_no_character_is_not_checked_for_variant_refs(self):
        data = self._data(["Joe walks the dog.", "A dog sleeps on a bed."],
                          [["CH_JOE"], ["CH_JOE_OLDER"]])
        faults = studio.shotlist_structural_faults(data, 2)
        self.assertFalse(any("belongs only to its own" in f for f in faults), faults)
