import sys
import tempfile
import time
import types
import unittest
import wave
from pathlib import Path

from whisperradar import local_tts


class FakeChunk:
    sample_rate = 8000
    sample_width = 2
    sample_channels = 1

    def __init__(self, n):
        self.audio_int16_bytes = b"\x01\x00" * n


class FakeVoice:
    def __init__(self):
        self.calls = []

    @classmethod
    def load(cls, model, config=None):
        return cls()

    def synthesize(self, text, syn_config=None):
        self.calls.append((text, syn_config.length_scale))
        yield FakeChunk(8000)          # one second per paragraph


class Cfg:
    def __init__(self, base):
        self.base_dir = base
        self.studio_local_tts_dir = base / "voices"


def fake_piper():
    mod = types.ModuleType("piper")

    class SynthesisConfig:
        def __init__(self, length_scale=None, **kw):
            self.length_scale = length_scale

    mod.SynthesisConfig = SynthesisConfig
    mod.PiperVoice = FakeVoice
    return mod


class LocalTtsTests(unittest.TestCase):
    def setUp(self):
        self._old = sys.modules.get("piper")
        sys.modules["piper"] = fake_piper()
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = Cfg(self.base)

    def tearDown(self):
        if self._old is None:
            sys.modules.pop("piper", None)
        else:
            sys.modules["piper"] = self._old
        self.tmp.cleanup()

    def add_voice(self, name="en_US-test-medium"):
        d = self.base / "voices"
        d.mkdir(exist_ok=True)
        (d / f"{name}.onnx").write_bytes(b"x")
        (d / f"{name}.onnx.json").write_text("{}")

    def test_clean_text_drops_markdown_markers_only(self):
        t = local_tts.clean_text("# Title\n\nSome **bold** and *it* text.\n- item")
        self.assertEqual(t, "Title\n\nSome bold and it text.\nitem")

    def test_paragraphs_split_on_blank_lines(self):
        self.assertEqual(local_tts.paragraphs("a b\nc\n\n\n d \n\n---\n\n"),
                         ["a b c", "d"])

    def test_speed_is_clamped(self):
        self.assertEqual(local_tts.clamp_speed("9"), 2.0)
        self.assertEqual(local_tts.clamp_speed("x"), 1.0)
        self.assertEqual(local_tts.clamp_speed(0.1), 0.5)

    def test_synthesize_writes_wav_with_pauses_and_speed(self):
        out = self.base / "p" / "local_tts" / "preview.wav"
        v = FakeVoice()
        secs = local_tts.synthesize(v, ["one", "two"], out, 1.25)
        self.assertAlmostEqual(secs, 2 + local_tts.PAUSE_SECONDS, places=2)
        self.assertEqual([c[1] for c in v.calls], [0.8, 0.8])
        with wave.open(str(out)) as w:
            self.assertEqual(w.getframerate(), 8000)
            self.assertAlmostEqual(w.getnframes() / 8000, secs, places=2)
        self.assertFalse(out.with_suffix(".part").exists())

    def test_voices_need_model_and_json(self):
        self.add_voice("a")
        (self.base / "voices" / "b.onnx").write_bytes(b"x")
        self.assertEqual(local_tts.list_voices(self.cfg), ["a"])

    def test_hint_when_no_voice(self):
        self.assertIn("No Piper voice", local_tts.setup_hint(self.cfg))
        self.add_voice()
        self.assertEqual(local_tts.setup_hint(self.cfg), "")

    def test_hint_when_piper_missing(self):
        sys.modules["piper"] = None      # import raises ImportError
        self.assertIn("not installed", local_tts.setup_hint(self.cfg))

    def test_start_runs_in_thread_and_leaves_audio_alone(self):
        self.add_voice()
        pdir = self.base / "prod"
        pdir.mkdir()
        script = pdir / "script.md"
        script.write_text("# Hook\n\nFirst part.\n\nSecond part.\n", encoding="utf-8")
        local_tts._loaded.update(path=None, voice=None)
        err = local_tts.start(self.cfg, 7, pdir, script, "nope", 1.0)
        self.assertIsNone(err)
        for _ in range(100):
            if local_tts.get_status(7)["state"] != "running":
                break
            time.sleep(0.05)
        st = local_tts.get_status(7)
        self.assertEqual(st["state"], "done", st)
        self.assertEqual(st["voice"], "en_US-test-medium")   # fell back
        self.assertTrue(local_tts.preview_path(pdir).is_file())
        self.assertEqual([p.name for p in pdir.iterdir() if p.is_file()], ["script.md"])

    def test_start_reports_empty_script(self):
        self.add_voice()
        pdir = self.base / "prod2"
        pdir.mkdir()
        script = pdir / "script.md"
        script.write_text("\n\n", encoding="utf-8")
        self.assertIn("empty", local_tts.start(self.cfg, 8, pdir, script, "", 1))


if __name__ == "__main__":
    unittest.main()


class RouteTests(unittest.TestCase):
    """The script stage page and the listen routes, end to end with a fake Piper."""

    def setUp(self):
        from tests import wr_tmp
        from whisperradar import db, studio
        from whisperradar.config import load_config
        from whisperradar.webapp import create_app
        self._wr_tmp = wr_tmp
        self._old = sys.modules.get("piper")
        sys.modules["piper"] = fake_piper()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(__file__).resolve().parents[1]
        self.cfg = load_config(root / "config.yaml")
        self.cfg.db_path = Path(self.tmp.name) / "wr.db"
        self.cfg.studio_dir = Path(self.tmp.name) / "studio"
        self.cfg.studio_local_tts_dir = Path(self.tmp.name) / "voices"
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        self.pid = db.create_production(conn, "P", "general", None, None)
        db.update_production(conn, self.pid, stage="script")
        conn.commit()
        conn.close()
        self.pdir = studio.prod_dir(self.cfg, self.pid)
        self.pdir.mkdir(parents=True, exist_ok=True)
        self.client = create_app(self.cfg).test_client()

    def tearDown(self):
        if self._old is None:
            sys.modules.pop("piper", None)
        else:
            sys.modules["piper"] = self._old
        self._wr_tmp.cleanup(self.tmp)

    def test_page_shows_setup_hint_without_voices(self):
        r = self.client.get(f"/studio/{self.pid}?stage=script")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Listen locally", r.data)
        self.assertIn(b"No Piper voice found", r.data)
        audio = self.client.get(f"/studio/{self.pid}?stage=audio")
        self.assertNotIn(b"Listen locally", audio.data)

    def test_listen_needs_a_script(self):
        r = self.client.post(f"/studio/{self.pid}/audio/listen",
                             data={}, follow_redirects=True)
        self.assertIn(b"Write the script first", r.data)

    def test_listen_then_status_then_file(self):
        v = self.cfg.studio_local_tts_dir
        v.mkdir(parents=True)
        (v / "t.onnx").write_bytes(b"x")
        (v / "t.onnx.json").write_text("{}")
        (self.pdir / "script.md").write_text("Hello there.\n\nBye.", encoding="utf-8")
        page = self.client.get(f"/studio/{self.pid}?stage=script")
        self.assertIn(b'<option value="t">t</option>', page.data)
        local_tts._loaded.update(path=None, voice=None)
        r = self.client.post(f"/studio/{self.pid}/audio/listen",
                             data={"local_voice": "t", "local_speed": "1.1"})
        self.assertIn(r.status_code, (302, 303))
        for _ in range(100):
            j = self.client.get(f"/studio/{self.pid}/audio/listen.json").get_json()
            if j["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual(j["state"], "done", j)
        self.assertTrue(j["ready"])
        f = self.client.get(f"/studio/file/{self.pid}/local_tts/preview.wav")
        self.assertEqual(f.status_code, 200)
        self.assertEqual(f.data[:4], b"RIFF")
        from whisperradar import studio
        self.assertIsNone(studio.find_audio(self.pdir))
