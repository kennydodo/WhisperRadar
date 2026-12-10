"""A reference image is drawn with a reference-only style, not the scene style of the shots."""
import unittest

from whisperradar import studio

SHOT_STYLE = (
    "Grounded hand-drawn 2D finance illustration. Clean dark-charcoal outlines, flat color "
    "blocks, restrained cel shading. Palette: muted olive, slate gray and warm cream. "
    "Utilitarian homes, workplaces, streets and shops with selective narrative detail; quiet "
    "backgrounds support the action. Joe matches his reference and Bible. Vary wide "
    "environments, medium character actions, and close views. 16:9 composition. No readable "
    "words, letters or logos. Only relevant numerals may appear. No photorealism, 3D, chibi.\n"
    "Full-bleed, edge-to-edge artwork. No borders or margins.\n"
    "NEGATIVE PROMPT - REFERENCE FIDELITY: No duplicate tables, desks or chairs. Do not add "
    "another working surface.")


class ReferenceStyle(unittest.TestCase):
    def setUp(self):
        self.r = studio.reference_style(SHOT_STYLE)

    def test_it_leads_with_the_one_subject_rule(self):
        self.assertTrue(self.r.startswith(studio.REFERENCE_STYLE_LEAD))

    def test_it_keeps_how_things_are_drawn(self):
        for w in ("dark-charcoal outlines", "Palette: muted olive", "No photorealism"):
            self.assertIn(w, self.r)

    def test_it_drops_scene_cast_framing_and_text_rules(self):
        for w in ("Joe", "Bible", "narrative detail", "wide", "16:9", "numerals", "Full-bleed",
                  "NEGATIVE", "duplicate", "borders"):
            self.assertNotIn(w, self.r.split(studio.REFERENCE_STYLE_LEAD, 1)[1], w)

    def test_it_is_much_shorter_so_reference_prompts_have_room(self):
        self.assertLess(len(self.r), len(SHOT_STYLE))
        budget, over = studio.ref_prompts_over_budget({"OBJ_X": "x" * 2000}, SHOT_STYLE)
        self.assertEqual(budget, studio.FLOWBATCH_MAX_PROMPT_CHARS - len(self.r) - 1)

    def test_empty_style_stays_empty(self):
        self.assertEqual(studio.reference_style("  "), "")


if __name__ == "__main__":
    unittest.main()
