"""The "Research for" picker in a real browser (Playwright). Skipped if
Playwright or its browser is not installed.

This exists because HTTP-only tests send `scope` directly and never run the
picker's JavaScript. An inline onchange once crashed there ("URL is not a
constructor": inside an inline handler `URL` is document.URL), so selecting a
channel never reached the server."""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    from playwright.sync_api import sync_playwright
except ImportError:           # pragma: no cover
    sync_playwright = None


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class PickerBrowserTests(unittest.TestCase):
    def test_picking_a_channel_changes_the_address_and_survives_tab_clicks(self):
        from werkzeug.serving import make_server
        from whisperradar import db
        from whisperradar.config import load_config
        from whisperradar.webapp import create_app
        tmp = tempfile.mkdtemp()
        cfg = load_config(ROOT / "config.yaml")
        cfg.db_path = Path(tmp) / "wr.db"
        cfg.studio_dir = Path(tmp) / "studio"
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        steady = db.create_own_channel(conn, "Steady Mind")
        cash = db.create_own_channel(conn, "Cash Instinct")
        conn.close()
        srv = make_server("127.0.0.1", 0, create_app(cfg))
        port = srv.server_port
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        time.sleep(0.3)
        try:
            with sync_playwright() as p:
                try:
                    browser = p.chromium.launch()
                except Exception as exc:  # noqa: BLE001
                    self.skipTest(f"no browser: {exc}")
                page = browser.new_page()
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                base = f"http://127.0.0.1:{port}"
                page.goto(f"{base}/research?scope={steady}")
                page.select_option("#scope-pick", str(cash))
                page.wait_for_url(f"**scope={cash}*")
                self.assertEqual(page.input_value("#scope-pick"), str(cash))
                for tab in ("For You", "Keywords", "Videos", "My channel", "Insights"):
                    page.click(f".tabs >> text={tab}")
                    page.wait_for_load_state()
                    self.assertIn(f"scope={cash}", page.url, tab)
                    self.assertEqual(page.input_value("#scope-pick"), str(cash), tab)
                # an in-page link that used to carry no channel
                page.goto(f"{base}/research?scope={cash}")
                page.click("text=Show all >> nth=0")
                page.wait_for_load_state()
                self.assertEqual(page.input_value("#scope-pick"), str(cash))
                self.assertEqual(errors, [])
                browser.close()
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
