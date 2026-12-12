"""Which Flow image model a job asks for: both refs and images default to Nano Banana 2.1,
with channel and per-production overrides to Nano Banana 3."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from whisperradar import db, flow_models, studio
except ImportError:                       # run next to the module
    import flow_models
    db = None
    studio = None


class FlowModelsTest(unittest.TestCase):
    def test_refs_and_images_default_to_nano_banana_2_1(self):
        cfg = SimpleNamespace()
        self.assertEqual(flow_models.ref_model(cfg), "Nano Banana 2.1")
        self.assertEqual(flow_models.image_model(cfg), "Nano Banana 2.1")
        if studio is not None:
            self.assertEqual(studio.flow_refs_model(cfg, 1), "Nano Banana 2.1")
            self.assertEqual(studio.flow_images_model(cfg, 1), "Nano Banana 2.1")

    def test_channel_and_production_precedence(self):
        cfg = SimpleNamespace()
        # Channel = 3, production = inherit (None) -> 3 for both refs and images
        self.assertEqual(flow_models.image_model(cfg, prod={"banana3": None}, channel={"banana3": 1}), "Nano Banana 3")
        self.assertEqual(flow_models.ref_model(cfg, prod={"banana3": None}, channel={"banana3": 1}), "Nano Banana 3")
        # Channel = 3, production = 0 -> production wins (2.1)
        self.assertEqual(flow_models.image_model(cfg, prod={"banana3": 0}, channel={"banana3": 1}), "Nano Banana 2.1")
        self.assertEqual(flow_models.ref_model(cfg, prod={"banana3": 0}, channel={"banana3": 1}), "Nano Banana 2.1")
        # Channel = 0/None, production = 1 -> production wins (3)
        self.assertEqual(flow_models.image_model(cfg, prod={"banana3": 1}, channel={"banana3": 0}), "Nano Banana 3")
        self.assertEqual(flow_models.ref_model(cfg, prod={"banana3": 1}, channel={"banana3": None}), "Nano Banana 3")

    def test_names_can_be_overridden_in_config(self):
        cfg = SimpleNamespace(flow_ref_model="Nano Banana 2.5", flow_image_model="Nano Banana 2.2")
        self.assertEqual(flow_models.ref_model(cfg), "Nano Banana 2.5")
        self.assertEqual(flow_models.image_model(cfg), "Nano Banana 2.2")
        cfg = SimpleNamespace(flow_ref_model=None, flow_image_model=None, flow_image_model_v3="Nano Banana 3.0")
        self.assertEqual(flow_models.ref_model(cfg), "Nano Banana 2.1")
        self.assertEqual(flow_models.image_model(cfg), "Nano Banana 2.1")
        self.assertEqual(flow_models.ref_model(cfg, use_newer=True), "Nano Banana 3.0")
        self.assertEqual(flow_models.image_model(cfg, use_newer=True), "Nano Banana 3.0")
        cfg = SimpleNamespace(flow_ref_model="  ", flow_image_model="", flow_image_model_v3="  ")
        self.assertEqual(flow_models.ref_model(cfg), "Nano Banana 2.1")
        self.assertEqual(flow_models.image_model(cfg), "Nano Banana 2.1")
        self.assertEqual(flow_models.image_model(cfg, use_newer=True), "Nano Banana 3")

    def test_studio_db_resolution_channel_and_production(self):
        if db is None or studio is None:
            self.skipTest("db/studio not importable")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "wr.db"
            conn = db.connect(db_path)
            db.init_db(conn)
            try:
                ch_id = db.create_own_channel(conn, "Test Channel")
                pid = db.create_production(conn, "Test Prod")
                db.update_production(conn, pid, own_channel_id=ch_id)
                cfg = SimpleNamespace(db_path=db_path)

                # Default: both 2.1
                self.assertEqual(studio.flow_refs_model(cfg, pid), "Nano Banana 2.1")
                self.assertEqual(studio.flow_images_model(cfg, pid), "Nano Banana 2.1")

                # Upgrade channel to 3 -> production inherits 3 for refs & images
                db.update_own_channel(conn, ch_id, banana3=1)
                self.assertEqual(studio.flow_refs_model(cfg, pid), "Nano Banana 3")
                self.assertEqual(studio.flow_images_model(cfg, pid), "Nano Banana 3")

                # Override production back to 2.1 -> production wins
                db.update_production(conn, pid, banana3=0)
                self.assertEqual(studio.flow_refs_model(cfg, pid), "Nano Banana 2.1")
                self.assertEqual(studio.flow_images_model(cfg, pid), "Nano Banana 2.1")

                # Reset channel to default (None), override production to 3 -> production wins
                db.update_own_channel(conn, ch_id, banana3=None)
                db.update_production(conn, pid, banana3=1)
                self.assertEqual(studio.flow_refs_model(cfg, pid), "Nano Banana 3")
                self.assertEqual(studio.flow_images_model(cfg, pid), "Nano Banana 3")

                # Reset production to inherit (None) -> back to 2.1
                db.update_production(conn, pid, banana3=None)
                self.assertEqual(studio.flow_refs_model(cfg, pid), "Nano Banana 2.1")
                self.assertEqual(studio.flow_images_model(cfg, pid), "Nano Banana 2.1")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
