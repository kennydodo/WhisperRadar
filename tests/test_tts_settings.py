"""Provider-specific TTS settings: validation, inheritance, UI save, and ai33 payload."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import wr_tmp  # noqa: E402
from whisperradar import ai33, channel_io, db, settings, tts_settings  # noqa: E402
from whisperradar.config import load_config  # noqa: E402
from whisperradar.webapp import create_app  # noqa: E402


class TtsSettingsUnitTests(unittest.TestCase):
    def test_clean_clamps_and_drops_unknown_fields(self):
        cleaned = tts_settings.clean_provider_map({
            "ElevenLabs": {
                "model_id": "eleven_v3",
                "stability": 1.8,       # clamped to 1.0
                "similarity_boost": -1, # clamped to 0.0
                "style": "0.15",
                "use_speaker_boost": "1",
                "bogus": "drop",
            },
            "minimax": {
                "pitch": 99,            # clamped to 12
                "emotion": "calm",
            },
            "unknown_provider": {"speed": 1.0},
        })
        self.assertEqual(cleaned["elevenlabs"], {
            "model_id": "eleven_v3",
            "stability": 1.0,
            "similarity_boost": 0.0,
            "style": 0.15,
            "use_speaker_boost": True,
        })
        self.assertEqual(cleaned["minimax"], {"pitch": 12, "emotion": "calm"})
        self.assertNotIn("unknown_provider", cleaned)

    def test_merge_and_for_voice_inherit_per_field(self):
        glob = json.dumps({
            "elevenlabs": {"model_id": "eleven_multilingual_v2", "stability": 0.5, "style": 0.1},
            "minimax": {"model": "speech-02-hd", "pitch": -2},
        })
        chan = json.dumps({
            "elevenlabs": {"stability": 0.42},
        })
        merged = tts_settings.merge(glob, chan)
        self.assertEqual(
            tts_settings.for_voice(merged, "elevenlabs_9BYUod15YOH2aePSd97v"),
            {"model_id": "eleven_multilingual_v2", "stability": 0.42, "style": 0.1},
        )
        self.assertEqual(
            tts_settings.for_voice(merged, "minimax_abc"),
            {"model": "speech-02-hd", "pitch": -2},
        )
        self.assertEqual(tts_settings.for_voice(merged, "edge_en-US-BrianNeural"), {})

    def test_build_ai33_fields_elevenlabs_and_minimax(self):
        el_fields = tts_settings.build_ai33_fields(
            "elevenlabs_9BYUod15YOH2aePSd97v",
            {"model_id": "eleven_multilingual_v2", "stability": 0.5, "style": 0.1,
             "use_speaker_boost": True, "with_loudnorm": True},
        )
        self.assertEqual(el_fields["model_id"], "eleven_multilingual_v2")
        self.assertEqual(el_fields["with_loudnorm"], "true")
        self.assertEqual(el_fields["stability"], 0.5)
        self.assertEqual(el_fields["use_speaker_boost"], "true")
        self.assertEqual(
            json.loads(el_fields["voice_settings"]),
            {"stability": 0.5, "style": 0.1, "use_speaker_boost": True},
        )

        mm_fields = tts_settings.build_ai33_fields(
            "clone_2674281",
            {"model": "speech-02-hd", "pitch": -2, "emotion": "calm"},
        )
        self.assertEqual(mm_fields["model"], "speech-02-hd")
        self.assertEqual(json.loads(mm_fields["voice_setting"]), {"pitch": -2, "emotion": "calm"})

    def test_ai33_generate_includes_provider_fields_in_multipart(self):
        captured = {}

        def fake_request(url, key, *, data=None, headers=None, method="GET"):
            if "text-to-speech" in url:
                captured["body"] = data.decode("utf-8", "replace")
                return b'{"success": true, "task_id": "T1"}'
            return b'{"status": "done", "output_uri": "https://cdn/x.mp3"}'

        class _Cfg:
            studio_ai33_api_key = "k"
            studio_ai33_base_url = None
            db_path = None

        with mock.patch.object(ai33, "_request", fake_request), \
                mock.patch.object(ai33.time, "sleep"):
            url = ai33.generate(
                _Cfg(), "hello", "elevenlabs_abc",
                tts_settings={"model_id": "eleven_v3", "stability": 0.45, "with_loudnorm": True},
                log=lambda m: None,
            )
        self.assertEqual(url, "https://cdn/x.mp3")
        self.assertIn('name="model_id"\r\n\r\neleven_v3', captured["body"])
        self.assertIn('name="stability"\r\n\r\n0.45', captured["body"])
        self.assertIn('name="with_loudnorm"\r\n\r\ntrue', captured["body"])


class TtsSettingsWebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(wr_tmp.cleanup, self.tmp)
        self.cfg = load_config(ROOT / "config.yaml")
        self.cfg.db_path = Path(self.tmp.name) / "wr.db"
        self.cfg.studio_dir = Path(self.tmp.name) / "studio"
        self.conn = db.connect(self.cfg.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.oc = db.create_own_channel(self.conn, "Alpha", default_voice="elevenlabs_abc")
        self.client = create_app(self.cfg).test_client()

    def test_channel_edit_saves_and_for_production_merges(self):
        db.set_setting(self.conn, "tts_settings", json.dumps({
            "elevenlabs": {"model_id": "eleven_multilingual_v2", "stability": 0.55, "style": 0.1},
        }))
        resp = self.client.post("/my-channels/edit", data={
            "id": str(self.oc),
            "name": "Alpha",
            "default_voice": "elevenlabs_abc",
            "tts_settings": json.dumps({"elevenlabs": {"stability": 0.48}}),
        })
        self.assertIn(resp.status_code, (302, 303))
        pid = db.create_production(self.conn, "P1", "general", None, None)
        db.update_production(self.conn, pid, own_channel_id=self.oc)
        eff = settings.for_production(self.conn, db.get_production(self.conn, pid))
        self.assertEqual(eff["tts_settings"], {
            "model_id": "eleven_multilingual_v2",
            "stability": 0.48,
            "style": 0.1,
        })

    def test_channel_io_roundtrip_preserves_tts_settings(self):
        db.update_own_channel(
            self.conn, self.oc,
            tts_settings=json.dumps({"minimax": {"model": "speech-02-hd", "pitch": -3}}),
        )
        doc = json.loads(json.dumps(channel_io.export_channels(self.conn)))
        self.assertEqual(doc["channels"][0]["tts_settings"], {"minimax": {"model": "speech-02-hd", "pitch": -3}})
        db.remove_own_channel(self.conn, self.oc)
        res = channel_io.import_channels(self.conn, self.cfg, doc)
        self.assertEqual(res["created"], ["Alpha"])
        row = db.get_own_channel(self.conn, "Alpha")
        self.assertEqual(json.loads(row["tts_settings"]), {"minimax": {"model": "speech-02-hd", "pitch": -3}})


    def test_settings_page_renders_and_saves_tts_settings(self):
        html = self.client.get("/settings").get_data(as_text=True)
        self.assertIn("data-tts-global", html)
        self.assertIn("wrInitTtsGlobal", html)
        resp = self.client.post("/settings/save", data={
            "tts_settings": json.dumps({
                "elevenlabs": {"model_id": "eleven_multilingual_v2", "stability": 0.5, "style": 0.1},
                "fishaudio": {"temperature": 0.6},
            }),
        })
        self.assertIn(resp.status_code, (302, 303))
        loaded = settings.load(self.conn)
        self.assertEqual(
            json.loads(loaded["tts_settings"]),
            {
                "elevenlabs": {"model_id": "eleven_multilingual_v2", "stability": 0.5, "style": 0.1},
                "fishaudio": {"temperature": 0.6},
            },
        )


if __name__ == "__main__":
    unittest.main()
