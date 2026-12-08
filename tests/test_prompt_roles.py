"""The prompt writer never sees planning Section 6C, so the rules that keep a picture RIGHT
(who acts, who receives, who owns an object, connected rows) are stated in code and sent
to every channel's prompt writer, whatever the channel's settings."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from whisperradar import briefs  # noqa: E402

BASE = Path(__file__).resolve().parent.parent / "whisperradar"


class PromptRoleRuleTests(unittest.TestCase):
    def test_every_prompt_brief_carries_the_role_rules(self):
        for tpl in ("brief_template.md", "brief_template_compact.md"):
            text = briefs.render_brief((BASE / tpl).read_text(encoding="utf-8"), briefs.STANDARD)
            writer = briefs.prompt_brief(text)
            self.assertIn("WHO DOES WHAT", writer, tpl)
            self.assertIn("never reverse two people's roles", writer, tpl)
            self.assertIn("keep the same clothing, seating sides, positions, props and room", writer, tpl)
            self.assertNotIn("SECTION 6C", writer, tpl)

    def test_a_custom_brief_without_sections_gets_them_too(self):
        self.assertIn("WHO DOES WHAT", briefs.prompt_brief("Plain channel rules."))

    def test_the_checklist_asks_for_the_right_person(self):
        self.assertIn("each action and object is with the right person", briefs.PROMPT_CHECKLIST)

    def test_the_planner_brief_is_unchanged(self):
        self.assertNotIn("WHO DOES WHAT", briefs.storyboard_brief("## SECTION 1 — X\n\ntext"))


if __name__ == "__main__":
    unittest.main()
