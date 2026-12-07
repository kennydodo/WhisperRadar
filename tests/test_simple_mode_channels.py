"""Settings > Simple mode on the Channels page: it only HIDES brief sections 2 (Pacing),
3 (Shot types & host) and 5 (Presentation), plus Auto Run and Quality gates. Section 1
(Motion) and section 4 (Reveals, text & sound) stay. Every field stays in the form."""
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import wr_tmp  # noqa: E402

from whisperradar import db, settings  # noqa: E402
from whisperradar.config import load_config  # noqa: E402
from whisperradar.webapp import create_app  # noqa: E402

HTML = (ROOT / "whisperradar" / "templates" / "channels.html").read_text(encoding="utf-8")
SCRIPT = HTML.split("Settings > Simple mode: hides brief sections")[1].split("</script>")[0]


class ChannelsSimpleModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = load_config(ROOT / "config.yaml")
        self.cfg.db_path = Path(self.tmp.name) / "wr.db"
        self.cfg.studio_dir = Path(self.tmp.name) / "studio"
        self.conn = db.connect(self.cfg.db_path)
        db.init_db(self.conn)
        self.client = create_app(self.cfg).test_client()

    def tearDown(self):
        self.conn.close()
        wr_tmp.cleanup(self.tmp)

    def page(self):
        return self.client.get("/my-channels").get_data(as_text=True)

    def test_off_by_default(self):
        self.assertIn("var WR_SIMPLE_ON = false", self.page())

    def test_on_follows_the_settings_switch(self):
        settings.save(self.conn, {"simple_mode": "1"})
        self.assertIn("var WR_SIMPLE_ON = true", self.page())

    def test_hidden_sections_are_two_three_five_only(self):
        m = re.search(r"HIDE = \[([^\]]*)\]", SCRIPT)
        self.assertEqual(re.findall(r"'(\d)'", m.group(1)), ["2", "3", "5"])

    def test_auto_run_and_quality_gates_hidden_explainer_not(self):
        self.assertIn('details[id$="-autorun"], details[id$="-gates"]', SCRIPT)
        self.assertNotIn("explainer", SCRIPT)

    def test_all_five_sections_and_their_fields_stay_in_the_form(self):
        self.assertEqual(re.findall(r'<h4 class="brief-sec"[^>]*>(\d)\.', HTML), ["1", "2", "3", "4", "5"])
        for name in ("brief_motion", "brief_reveal", "brief_text_overlays", "brief_device_overlay", "brief_sfx",
                     "brief_min_hold", "brief_max_hold", "brief_presentation"):
            self.assertIn(f'name="{name}"', HTML)

    def test_hiding_is_display_only(self):
        for bad in ("disabled", "removeChild", ".remove()"):
            self.assertNotIn(bad, SCRIPT)


if __name__ == "__main__":
    unittest.main()
