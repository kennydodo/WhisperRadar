"""The planner and the prompt writer each get only the brief sections they need, cut AFTER the
brief is rendered, so the sections render_brief() inserts (presentation, reveals, renderer
text, device screens) survive. The checks run on the assembled text, for both templates."""
import dataclasses
import unittest
from pathlib import Path

from whisperradar import briefs, storyboard as sb

HERE = Path(briefs.__file__).parent
TEMPLATES = {"standard": briefs.read_template(),
             "compact": (HERE / "brief_template_compact.md").read_text(encoding="utf-8")}
OPTIONS = dataclasses.replace(briefs.STANDARD, text_overlays=True, device_overlay=True,
                              reveal=True, sfx="pop")
PRESENTATION = "Maya, the presenter, appears on screen for the introduction and the conclusion."


def render(name, profile, presentation=""):
    return briefs.render_brief(TEMPLATES[name], profile, presentation)


class FocusedBriefTests(unittest.TestCase):
    def each(self):
        for name in TEMPLATES:
            for profile, pres in ((briefs.STANDARD, ""), (OPTIONS, PRESENTATION)):
                yield name, profile, pres, render(name, profile, pres)

    def test_the_planner_gets_planning_rules_and_no_output_format(self):
        for name, profile, pres, text in self.each():
            plan = briefs.storyboard_brief(text)
            self.assertIn("SECTION 1 ", plan, name)
            self.assertIn("SECTION 2 ", plan, name)
            for gone in ("SECTION 7 ", "SECTION 9 ", "SECTION 12 "):
                self.assertNotIn(gone, plan, (name, gone))
            # the cut rule is the original one: a new fact, person, place or action is a new
            # image; the slow-pace exception is the only softening
            self.assertIn("deserves its own visual", plan, name)
            self.assertIn("PACING MATH block says this is a slow-paced channel", plan, name)
            for soft in ("does not require a cut", "does not need its own image",
                         "can still show clearly", "cannot show clearly"):
                self.assertNotIn(soft, plan, (name, soft))

    def test_inserted_sections_reach_both_steps(self):
        for name in TEMPLATES:
            text = render(name, OPTIONS, PRESENTATION)
            plan, writer = briefs.storyboard_brief(text), briefs.prompt_brief(text)
            for sid, phrase in (("6B", "SECTION 6B"), ("7C", "SECTION 7C"), ("7D", "SECTION 7D")):
                self.assertIn(phrase, plan, (name, sid))
                self.assertIn(phrase, writer, (name, sid))
            # a storyboard row has no reveal or sound field: 7B is in neither step
            self.assertNotIn("SECTION 7B", plan, name)
            self.assertNotIn("SECTION 7B", writer, name)
            self.assertIn(PRESENTATION, plan)
            self.assertIn(PRESENTATION, writer)
        plain = briefs.prompt_brief(render("standard", briefs.STANDARD))
        for phrase in ("SECTION 6B", "SECTION 7B", "SECTION 7C", "SECTION 7D"):
            self.assertNotIn(phrase, plain)

    def test_7b_is_in_neither_section_list(self):
        self.assertNotIn("7B", briefs.STORYBOARD_SECTIONS)
        self.assertNotIn("7B", briefs.PROMPT_SECTIONS)

    def test_flashback_wording_follows_the_rows_cast(self):
        for name in TEMPLATES:
            text = render(name, briefs.STANDARD)
            writer = briefs.prompt_brief(text)
            self.assertNotIn("only mentioned, on the phone or remembered", writer, name)
            self.assertNotIn("on the phone or remembered is not in the frame", text, name)
            self.assertIn("remembered", writer, name)
        self.assertIn("a remembered event shows the people who took part in it",
                      TEMPLATES["compact"])
        rules = briefs.PROMPT_REFERENCE_RULES
        self.assertIn("only on the phone, is not in the frame", rules)
        self.assertIn("`remembered` row shows the people the row lists", rules)

    def test_the_prompt_writer_drops_planning_and_keeps_picture_rules(self):
        for name, profile, pres, text in self.each():
            writer = briefs.prompt_brief(text)
            for gone in ("SECTION 1 ", "SECTION 2 ", "SECTION 3 ", "SECTION 4 ", "SECTION 6C",
                         "SECTION 7 ", "SECTION 9 ", "SECTION 10 ", "SECTION 11 ", "SECTION 12 ",
                         "RECURRING-SUBJECT", "Recurring-subject", "CONTINUITY", "Continuity",
                         "STORY decides", "Every supplied character"):
                self.assertNotIn(gone, writer, (name, gone))
            for kept in ("SECTION 5 ", "SECTION 6 ", "SECTION 8 ", "SECTION 11A", "SECTION 11B",
                         "SECTION 11C", "SECTION 11D", "REFERENCES IN PROMPTS",
                         "NARRATION AND STORYBOARD", "BEFORE YOU OUTPUT"):
                self.assertIn(kept, writer, (name, kept))
            self.assertRegex(writer, r"(?i)name every ref in its prompt")
            self.assertRegex(writer, r"(?i)describes ONLY the subject itself")
            self.assertLess(len(writer), 0.7 * len(text), name)

    def test_the_assembled_prompt_keeps_the_rules_and_the_approved_rows(self):
        rows = [{"who": ["Ana"], "where": "kitchen", "objects": ["phone"], "status": "actual",
                 "action": "Ana reads a message.", "motion": "ZI", "type": "SCN"}]
        cues = [{"index": 1, "text": "She reads it."}]
        for name in TEMPLATES:
            writer = briefs.prompt_brief(render(name, OPTIONS, PRESENTATION))
            full = sb.prompts_prompt(rows, [(1, 1)], cues, "STYLE TEXT", "BIBLE TEXT",
                                     channel_context=writer, refs_note="REFS NOTE")
            for phrase in ("CHANNEL RULES FOR THE PROMPTS", "PROMPT ADAPTER", "SECTION 7D",
                           "SECTION 7C", "STYLE TEXT", "BIBLE TEXT", "REFS NOTE",
                           '"objects": ["phone"]', "`flag`"):
                self.assertIn(phrase, full, (name, phrase))
            self.assertNotIn("PLANNING BRIEF", full)

    def test_a_custom_brief_without_numbered_sections_is_passed_whole(self):
        custom = "Show what the narration says. Keep faces readable."
        # NEW behaviour: the planner used to receive nothing from such a brief
        self.assertEqual(briefs.storyboard_brief(custom), custom)
        writer = briefs.prompt_brief(custom)
        self.assertTrue(writer.startswith(custom))
        self.assertIn("REFERENCES IN PROMPTS", writer)

    def test_a_flag_survives_parsing(self):
        reply = ('```json\n{"prompts": [{"n": 1, "prompt": "A kitchen.", "flag": "narration says '
                 'night, row says day"}]}\n```')
        got, _ = sb.parse_prompts(reply)
        self.assertEqual(got[1]["flag"], "narration says night, row says day")


if __name__ == "__main__":
    unittest.main()
