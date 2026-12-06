"""Grouped topics belong to one own channel, not to everyone."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from whisperradar import db, topics  # noqa: E402
from whisperradar.config import load_config  # noqa: E402
from whisperradar.webapp import create_app  # noqa: E402


class TopicsScopeTests(unittest.TestCase):
    def test_each_channel_sees_only_its_own_topics(self):
        tmp = tempfile.mkdtemp()
        cfg = load_config(ROOT / "config.yaml")
        cfg.db_path = Path(tmp) / "wr.db"
        cfg.studio_dir = Path(tmp) / "studio"
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        a = db.create_own_channel(conn, "Steady Mind")
        b = db.create_own_channel(conn, "Cash Instinct")
        conn.close()
        topics.save_topics(topics.scoped(cfg, a), {"topics": [
            {"name": "Habit stacking topic", "title": "Habit stacking topic", "angle": "a", "best": 5.0, "channels": 2, "median": 3.0, "views": 1000, "videos": [{"video_id": "v1", "title": "Habit video", "channel_name": "Ch", "channel_id": "UCx", "views": 1000, "multiplier": 5.0, "url": "https://youtu.be/v1", "age_days": 3, "thumb": "", "vph": 2.0}]}], "made_at": "2026-12-06T10:00:00Z", "genre": "Personal Development"})
        web = create_app(cfg).test_client()
        mine = web.get(f"/research?tab=topics&scope={a}").get_data(as_text=True)
        other = web.get(f"/research?tab=topics&scope={b}").get_data(as_text=True)
        allc = web.get("/research?tab=topics&scope=all").get_data(as_text=True)
        self.assertIn("Habit stacking topic", mine)
        self.assertNotIn("Habit stacking topic", other)
        self.assertNotIn("Habit stacking topic", allc)
        self.assertTrue((Path(tmp) / f"research_topics_{a}.json").exists())


if __name__ == "__main__":
    unittest.main()
