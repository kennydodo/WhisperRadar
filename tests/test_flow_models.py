"""Which Flow image model a job asks for: both refs and images default to Nano Banana 3."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from whisperradar import flow_models, studio
except ImportError:                       # run next to the module
    import flow_models
    studio = None


class FlowModelsTest(unittest.TestCase):
    def test_refs_and_images_default_to_nano_banana_3(self):
        cfg = SimpleNamespace()
        self.assertEqual(flow_models.ref_model(cfg), "Nano Banana 3")
        self.assertEqual(flow_models.image_model(cfg), "Nano Banana 3")
        if studio is not None:
            self.assertEqual(studio.flow_images_model(cfg, 1), "Nano Banana 3")

    def test_names_can_be_overridden_in_config(self):
        cfg = SimpleNamespace(flow_ref_model="Nano Banana 3.1", flow_image_model="Nano Banana 3.2")
        self.assertEqual(flow_models.ref_model(cfg), "Nano Banana 3.1")
        self.assertEqual(flow_models.image_model(cfg), "Nano Banana 3.2")
        cfg = SimpleNamespace(flow_ref_model=None, flow_image_model=None, flow_image_model_v3="Nano Banana 3.0")
        self.assertEqual(flow_models.ref_model(cfg), "Nano Banana 3")
        self.assertEqual(flow_models.image_model(cfg), "Nano Banana 3.0")
        cfg = SimpleNamespace(flow_ref_model="  ", flow_image_model="", flow_image_model_v3="  ")
        self.assertEqual(flow_models.ref_model(cfg), "Nano Banana 3")
        self.assertEqual(flow_models.image_model(cfg), "Nano Banana 3")


if __name__ == "__main__":
    unittest.main()
