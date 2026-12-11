"""Tests for prosody extraction, delivery scripts, and regeneration routes."""
from __future__ import annotations

import io
import math
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from whisperradar import db, pipeline, prosody, transcribe
from whisperradar.config import Config
from whisperradar.webapp import create_app


def _mk_word(text: str, start: float, end: float):
    return SimpleNamespace(word=f" {text}", start=start, end=end)


def _mk_seg(words, start=None, end=None):
    return SimpleNamespace(
        text=" ".join(w.word.strip() for w in words),
        start=words[0].start if start is None else start,
        end=words[-1].end if end is None else end,
        words=words,
    )


class ProsodyFormattingTests(unittest.TestCase):
    def test_pauses_and_breaks_are_preserved(self):
        segs = [
            _mk_seg([
                _mk_word("First", 0.0, 0.3),
                _mk_word("line", 0.35, 0.6),
                _mk_word("here.", 0.65, 1.0),
                # 1.0s beat pause -> [long pause 1.0s]
                _mk_word("Second", 2.0, 2.3),
                _mk_word("beat.", 2.35, 2.7),
                # 2.1s long break -> [break 2.1s]
                _mk_word("New", 4.8, 5.0),
                _mk_word("section.", 5.05, 5.4),
            ])
        ]
        words = prosody._words_from_segments(segs)
        phrases = prosody.group_into_phrases(words)
        self.assertEqual(len(phrases), 3)
        self.assertAlmostEqual(phrases[1].pause_before, 1.0, places=2)
        self.assertAlmostEqual(phrases[2].pause_before, 2.1, places=2)

        summary = prosody.annotate_phrases(phrases, contour=None)
        text = prosody.format_delivery_script(phrases, summary, title="Demo")
        self.assertIn("# Delivery Script: Demo", text)
        self.assertIn("[long pause 1.0s]", text)
        self.assertIn("[break 2.1s]", text)
        self.assertIn("First line here.", text)
        self.assertIn("Second beat.", text)
        self.assertIn("New section.", text)

    def test_acoustic_pitch_high_low_and_loudness(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")

        sr = prosody.SAMPLE_RATE

        def tone(freq_hz: float, dur_s: float, amp: float) -> "np.ndarray":
            t = np.arange(int(sr * dur_s), dtype=np.float64) / sr
            # Include slight 2nd harmonic like real speech
            sig = amp * (0.8 * np.sin(2 * math.pi * freq_hz * t)
                         + 0.2 * np.sin(4 * math.pi * freq_hz * t))
            return sig.astype(np.float32)

        def glide(f0: float, f1: float, dur_s: float, amp: float) -> "np.ndarray":
            t = np.arange(int(sr * dur_s), dtype=np.float64) / sr
            freqs = np.linspace(f0, f1, len(t))
            phase = 2 * math.pi * np.cumsum(freqs) / sr
            return (amp * np.sin(phase)).astype(np.float32)

        # Build 4 spoken segments separated by 0.6s silences:
        # 0-2s: baseline (140 Hz, amp 0.20)
        # 2.6-4.6s: baseline (140 Hz, amp 0.20)
        # 5.2-7.2s: high + louder (210 Hz, amp 0.45)
        # 7.8-9.8s: low + softer (100 Hz, amp 0.08)
        # 10.4-12.4s: rising contour (120 -> 210 Hz, amp 0.20)
        sil = np.zeros(int(sr * 0.6), dtype=np.float32)
        samples = np.concatenate([
            tone(140.0, 2.0, 0.20), sil,
            tone(140.0, 2.0, 0.20), sil,
            tone(210.0, 2.0, 0.45), sil,
            tone(100.0, 2.0, 0.08), sil,
            glide(120.0, 210.0, 2.0, 0.20),
        ])
        contour = prosody.extract_acoustic_contour(samples, sr)
        self.assertIsNotNone(contour)
        self.assertIsNotNone(contour["baseline_hz"])
        self.assertTrue(125.0 <= contour["baseline_hz"] <= 155.0,
                        f"unexpected baseline_hz={contour['baseline_hz']}")

        phrases = [
            prosody.Phrase([prosody.WordTiming("base", 0.1, 1.9)], 0.1, 1.9),
            prosody.Phrase([prosody.WordTiming("base2", 2.7, 4.5)], 2.7, 4.5, pause_before=0.6),
            prosody.Phrase([prosody.WordTiming("high", 5.3, 7.1)], 5.3, 7.1, pause_before=0.6),
            prosody.Phrase([prosody.WordTiming("low", 7.9, 9.7)], 7.9, 9.7, pause_before=0.6),
            prosody.Phrase([prosody.WordTiming("rise", 10.5, 12.3)], 10.5, 12.3, pause_before=0.6),
        ]
        prosody.annotate_phrases(phrases, contour)
        self.assertIn("high", phrases[2].tags)
        self.assertIn("louder", phrases[2].tags)
        self.assertIn("low", phrases[3].tags)
        self.assertIn("softer", phrases[3].tags)
        self.assertIn("rising", phrases[4].tags)

    def test_steady_voice_with_background_music_produces_no_false_tags(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")

        sr = prosody.SAMPLE_RATE
        # Continuous soft background music (262 Hz piano-like tone, -18 dB below speech)
        total_s = 16.0
        t_all = np.arange(int(sr * total_s), dtype=np.float64) / sr
        bg = (0.025 * np.sin(2 * math.pi * 262.0 * t_all)).astype(np.float32)

        def add_speech(buf, start_s: float, dur_s: float, freq_hz: float, amp: float):
            i0 = int(start_s * sr)
            i1 = min(len(buf), i0 + int(dur_s * sr))
            t = np.arange(i1 - i0, dtype=np.float64) / sr
            sig = amp * (0.8 * np.sin(2 * math.pi * freq_hz * t)
                         + 0.2 * np.sin(4 * math.pi * freq_hz * t))
            buf[i0:i1] += sig.astype(np.float32)

        samples = bg.copy()
        phrases = []
        # 6 steady neutral phrases (135..145 Hz, amp ~0.20) separated by 0.6s music pauses
        for idx, freq in enumerate([138.0, 142.0, 140.0, 137.0, 143.0, 140.0]):
            s0 = idx * 2.0
            words = []
            for wi, txt in enumerate(["calm", "steady", "story", "narration", "here."]):
                ws = s0 + wi * 0.26
                we = ws + 0.23
                add_speech(samples, ws, 0.23, freq, 0.20)
                words.append(prosody.WordTiming(txt, ws, we))
            phrases.append(prosody.Phrase(words, words[0].start, words[-1].end,
                                          pause_before=0.6 if idx else 0.0))

        # 7th phrase: genuine low/soft drop (95 Hz, amp 0.07)
        s0 = 12.6
        drop_words = [
            prosody.WordTiming("not", s0, s0 + 0.4),
            prosody.WordTiming("once.", s0 + 0.45, s0 + 0.95),
        ]
        add_speech(samples, s0, 0.95, 95.0, 0.07)
        phrases.append(prosody.Phrase(drop_words, drop_words[0].start, drop_words[-1].end,
                                      pause_before=0.6))

        contour = prosody.extract_acoustic_contour(samples, sr)
        prosody.annotate_phrases(phrases, contour)

        # None of the 6 steady phrases should have any tags or word emphasis
        for p in phrases[:6]:
            self.assertEqual(p.tags, [])
            self.assertEqual(p.stressed_indices, set())

        # The genuine drop is tagged
        self.assertIn("low", phrases[6].tags)
        self.assertIn("softer", phrases[6].tags)


class TranscribeAndWebRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = Config(self.base, {})
        self.cfg.audio_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.transcripts_dir.mkdir(parents=True, exist_ok=True)
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        db.add_channel(conn, name="TestChan", channel_id="UC1234567890123456789012",
                       kind="primary", genre="tech")
        db.upsert_video(conn, "UC1234567890123456789012", {
            "video_id": "vid12345678",
            "title": "My Great Video",
            "url": "https://www.youtube.com/watch?v=vid12345678",
        }, auto=1)
        self.audio = self.cfg.audio_dir / "tech" / "vid12345678.mp3"
        self.audio.parent.mkdir(parents=True, exist_ok=True)
        self.audio.write_bytes(b"fake-mp3")
        self.txt = self.cfg.transcripts_dir / "tech" / "vid12345678.txt"
        self.txt.parent.mkdir(parents=True, exist_ok=True)
        self.txt.write_text("Clean original text.\n", encoding="utf-8")
        db.set_video(conn, "vid12345678", status="transcribed",
                     audio_path=str(self.audio),
                     transcript_path=str(self.txt),
                     language="en")
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_delivery_only_preserves_clean_transcript(self):
        fake_segs = [_mk_seg([_mk_word("Hello", 0.0, 0.4), _mk_word("world.", 0.5, 0.9)])]
        fake_info = SimpleNamespace(language="en", duration=1.0)
        fake_model = mock.MagicMock()
        fake_model.transcribe.return_value = (iter(fake_segs), fake_info)

        with mock.patch.object(prosody, "decode_audio_pcm", return_value=None):
            meta = transcribe._run(
                fake_model, self.audio, self.txt, "en",
                title="My Great Video", delivery_only=True,
            )

        self.assertEqual(self.txt.read_text(encoding="utf-8"), "Clean original text.\n")
        dpath = prosody.delivery_path_for(self.txt)
        self.assertTrue(dpath.exists())
        self.assertEqual(meta["delivery_path"], str(dpath))
        self.assertIn("Hello world.", dpath.read_text(encoding="utf-8"))

    def test_web_view_download_export_and_delete(self):
        dpath = prosody.delivery_path_for(self.txt)
        dpath.write_text("# Delivery Script: My Great Video\n\n[00:00] [high] Hello.\n",
                         encoding="utf-8")

        app = create_app(self.cfg)
        client = app.test_client()

        # Default view shows delivery when available
        r = client.get("/transcript/vid12345678")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"[high] Hello.", r.data)
        self.assertIn(b"Regenerate delivery script", r.data)

        # Clean toggle shows clean text
        r_clean = client.get("/transcript/vid12345678?mode=clean")
        self.assertEqual(r_clean.status_code, 200)
        self.assertIn(b"Clean original text.", r_clean.data)

        # Download clean vs delivery
        with client.get("/file/vid12345678") as dl_clean:
            self.assertEqual(dl_clean.status_code, 200)
            self.assertEqual(dl_clean.data.decode("utf-8").replace("\r\n", "\n"),
                             "Clean original text.\n")

        with client.get("/file/vid12345678?mode=delivery") as dl_deliv:
            self.assertEqual(dl_deliv.status_code, 200)
            self.assertIn("[high] Hello.", dl_deliv.data.decode("utf-8"))

        # Export all delivery zip
        with client.get("/export_all?mode=delivery") as z_resp:
            self.assertEqual(z_resp.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(z_resp.data)) as zf:
                names = zf.namelist()
                self.assertEqual(len(names), 1)
                self.assertTrue(names[0].endswith(".delivery.txt"))

        # Deleting the video also deletes the .delivery.txt sidecar
        del_resp = client.post("/videos/delete", data={"video_id": "vid12345678"})
        self.assertEqual(del_resp.status_code, 302)
        self.assertFalse(self.txt.exists())
        self.assertFalse(dpath.exists())


if __name__ == "__main__":
    unittest.main()
