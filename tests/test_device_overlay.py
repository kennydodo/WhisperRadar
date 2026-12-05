"""The per-channel "phone / laptop screens" setting: a device carries no readable screen,
its figures float beside it as a small neutral overlay. Profile flag, brief block,
storyboard writer, channel form, export/import and the compact brief's cast section."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from whisperradar import briefs, db  # noqa: E402

BASE = Path(__file__).resolve().parent.parent / "whisperradar"
COMPACT = (BASE / "brief_template_compact.md").read_text(encoding="utf-8")
BLOCK = "SECTION 7D"


def render(**kw):
    prof = briefs.resolve_profile("", **kw)
    return briefs.render_brief(COMPACT, prof)


class ProfileTests(unittest.TestCase):
    def test_off_by_default(self):
        self.assertFalse(briefs.resolve_profile("").device_overlay)
        self.assertNotIn(BLOCK, render())

    def test_on_sets_the_flag(self):
        self.assertTrue(briefs.resolve_profile("", device_overlay=1).device_overlay)
        self.assertFalse(briefs.resolve_profile("", device_overlay=0).device_overlay)


class BlockTests(unittest.TestCase):
    def test_block_sits_before_section_8(self):
        text = render(device_overlay=1)
        self.assertIn(BLOCK, text)
        self.assertLess(text.index(BLOCK), text.index("## SECTION 8 "))

    def test_a_visible_screen_may_show_the_narrated_figure(self):
        b = briefs.device_overlay_block().lower()
        self.assertIn("visible", b)
        self.assertIn("exactly what the narration says", b)

    def test_a_hidden_screen_gets_a_small_neutral_overlay(self):
        b = briefs.device_overlay_block().lower()
        for phrase in ("hidden", "screen faces away", "small-to-medium", "neutral", "never large"):
            self.assertIn(phrase, b)

    def test_no_color_is_named_by_negation(self):
        for flag in (False, True):
            b = briefs.device_overlay_block(text_drawn=flag).lower()
            for word in ("gold", "yellow", "amber"):
                self.assertNotIn(word, b)       # naming a color can prime the generator

    def test_text_drawn_variant_agrees_with_section_7c(self):
        b = briefs.device_overlay_block(text_drawn=True)
        c = briefs.text_overlay_block()
        # 7C: the renderer shows narrated numbers itself and no overlay is written for them
        self.assertIn("do NOT write overlays for those", c)
        self.assertIn("write no `overlays` entry", b)
        self.assertNotIn("figures go into the shot's `overlays`", b)
        self.assertIn("NO readable text", b)

    def test_works_next_to_the_text_overlay_setting(self):
        text = render(device_overlay=1, text_overlays=1)
        self.assertIn(BLOCK, text)
        self.assertLess(text.index(BLOCK), text.index("## SECTION 8 "))

    def test_the_brief_stays_compact_with_both_blocks(self):
        prof = briefs.resolve_profile("", device_overlay=1, text_overlays=1)
        long_ = briefs.render_brief((BASE / "brief_template.md").read_text(encoding="utf-8"), prof)
        both = briefs.render_brief(COMPACT, prof)
        self.assertLess(len(both) / len(long_), 0.67)

    def test_storyboard_writer_sees_the_block_and_the_cast_section(self):
        sb = briefs.storyboard_brief(render(device_overlay=1))
        self.assertIn(BLOCK, sb)
        self.assertIn("SECTION 6C", sb)


class JudgeRuleTests(unittest.TestCase):
    def rules(self, **kw):
        from whisperradar import external_prompts as ep
        prof = briefs.resolve_profile("", **kw)
        return ep._hard_rules({"profile": prof, "max_hold": 12.0, "allow_refs": False}, {}, {}, 10)

    def test_the_judge_has_no_device_rule_when_the_setting_is_off(self):
        self.assertNotIn("DEVICE SCREENS", self.rules())

    def test_the_judge_checks_screens_when_it_is_on(self):
        r = self.rules(device_overlay=1)
        self.assertIn("DEVICE SCREENS", r)
        self.assertIn("SMALL or MEDIUM", r)
        self.assertIn("is a fault", r)

    def test_the_judge_accepts_a_figure_left_out_when_no_device_fits(self):
        # the writer may leave the figure out (Section 7D); the judge must not call that a fault
        r = self.rules(device_overlay=1)
        self.assertIn("may leave a narrated figure out", r)
        self.assertNotIn("with no device and no overlay in its shot", r)
        self.assertIn("leave the figure out", briefs.device_overlay_block())

    def test_the_judge_rule_follows_the_text_drawn_setting(self):
        r = self.rules(device_overlay=1, text_overlays=1)
        self.assertIn("no readable text or numbers on its screen", r)
        self.assertNotIn("SMALL or MEDIUM", r)

    def test_the_prompt_differs_with_the_setting(self):
        self.assertNotEqual(self.rules(), self.rules(device_overlay=1))


class CastSectionTests(unittest.TestCase):
    def test_cast_section_is_in_the_compact_brief_before_the_shots(self):
        text = render()
        self.assertIn("SECTION 6C", text)
        self.assertLess(text.index("SECTION 6C"), text.index("## SECTION 7"))

    def test_unused_references_are_allowed(self):
        low = render().lower()
        self.assertNotIn("each supplied character must appear", low)
        self.assertIn("never faulted", low)


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "wr.db")
        db.init_db(self.conn)
        self.cid = db.create_own_channel(self.conn, "Ch", style="s", bible="b")

    def tearDown(self):
        self.conn.close()
        try:
            self.tmp.cleanup()
        except OSError:
            pass

    def test_column_exists_and_saves(self):
        db.update_own_channel(self.conn, self.cid, brief_device_overlay=1)
        row = self.conn.execute("select brief_device_overlay from own_channels where id=?",
                                (self.cid,)).fetchone()
        self.assertEqual(row[0], 1)

    def test_reaches_the_effective_settings(self):
        from whisperradar import settings
        pid = db.create_production(self.conn, "P", "general", None, None)
        db.update_production(self.conn, pid, own_channel_id=self.cid)
        eff = settings.for_production(self.conn, db.get_production(self.conn, pid))
        self.assertEqual(eff["brief_device_overlay"], 0)
        db.update_own_channel(self.conn, self.cid, brief_device_overlay=1)
        eff = settings.for_production(self.conn, db.get_production(self.conn, pid))
        self.assertEqual(eff["brief_device_overlay"], 1)

    def test_export_range_accepts_zero_and_one(self):
        from whisperradar import channel_io
        self.assertEqual(channel_io._INT["brief_device_overlay"], (0, 1))


class TemplateTests(unittest.TestCase):
    def test_the_channel_page_offers_the_setting(self):
        html = (BASE / "templates" / "channels.html").read_text(encoding="utf-8")
        self.assertIn('name="brief_device_overlay"', html)



class FormTests(unittest.TestCase):
    """The channel page's brief form saves the setting."""

    def setUp(self):
        from whisperradar.config import load_config
        from whisperradar.webapp import create_app
        root = Path(__file__).resolve().parents[1]
        self.cfg = load_config(root / "config.yaml")
        self.cfg.db_path = Path(tempfile.mkdtemp()) / "wr.db"
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        self.oc = db.create_own_channel(conn, "Ch")
        conn.commit()
        conn.close()
        self.client = create_app(self.cfg).test_client()

    def _value(self):
        conn = db.connect(self.cfg.db_path)
        try:
            return db.get_own_channel(conn, self.oc)["brief_device_overlay"]
        finally:
            conn.close()

    def _post(self, **fields):
        resp = self.client.post("/my-channels/brief", data={"id": str(self.oc), **fields})
        self.assertIn(resp.status_code, (302, 303))

    def test_on_and_back_off(self):
        self.assertFalse(self._value())
        self._post(brief_device_overlay="1")
        self.assertEqual(self._value(), 1)
        self._post(brief_device_overlay="")
        self.assertFalse(self._value())

    def test_a_form_without_the_field_leaves_it_alone(self):
        self._post(brief_device_overlay="1")
        self._post(brief_sfx="")
        self.assertEqual(self._value(), 1)


if __name__ == "__main__":
    unittest.main()
