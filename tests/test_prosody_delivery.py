from whisperradar import prosody as P
from whisperradar.prosody import WordTiming as W, Phrase


def _w(*toks, t=0.0, step=0.3):
    out = []
    for tok in toks:
        out.append(W(tok, t, t + step - 0.05))
        t += step
    return out


def test_numbers_are_joined():
    words = P.join_number_tokens(_w("It", "cost", "6", ".58", "and", "$214", ",000", "or", "50", "%", "of", "$", "3", ",100"))
    assert [w.text for w in words] == ["It", "cost", "6.58", "and", "$214,000", "or", "50%", "of", "$3,100"]
    joined = words[2]
    assert joined.start < joined.end


def test_normal_words_not_joined():
    words = P.join_number_tokens(_w("in", "2024", ".", "Then", "we", "left"))
    assert [w.text for w in words][:2] == ["in", "2024"]


def test_function_words_never_emphasised():
    for t in ["the", "your", "from", "and", "to", "of", "was", "with"]:
        assert not P.is_content_word(t), t
    for t in ["never", "not", "only", "house", "$214,000", "6.58", "every"]:
        assert P.is_content_word(t), t


def test_emphasis_limit_and_strongest_win():
    cand = {0: 1.1, 1: 3.0, 2: 2.0, 3: 1.5, 4: 2.5}
    assert P.pick_emphasis(cand, 5) == {1}
    assert P.pick_emphasis(cand, 10) == {1, 4}
    assert P.pick_emphasis(cand, 20) == {1, 4, 2}
    assert P.pick_emphasis({}, 20) == set()


def test_pause_labels_tiered():
    assert P.pause_label(0.40) == "[short pause]"
    assert P.pause_label(0.70) == "[pause]"
    assert "s]" not in P.pause_label(0.70)
    assert P.pause_label(1.20) == "[long pause 1.2s]"
    assert P.pause_label(2.04) == "[break 2.0s]"


def _phrase(text, start, pause=0.0, tags=None):
    ws = _w(*text.split(), t=start)
    p = Phrase(ws, ws[0].start, ws[-1].end, pause_before=pause)
    p.tags = tags or []
    return p


def test_format_no_timestamps_or_falling_by_default():
    ph = [_phrase("You sold the house.", 0.0, tags=["falling"][:0]),
          _phrase("Then nothing happened at all.", 5.0, pause=0.9, tags=["rising"]),
          _phrase("Silence.", 9.0, pause=1.8)]
    out = P.format_delivery_script(ph, {})
    body = [l for l in out.splitlines() if not l.startswith("#")]
    assert "00:00" not in "\n".join(body)
    assert "[pause]" in body            # 0.9s -> medium, no seconds
    assert "[rising] Then nothing happened at all." in body
    assert "[break 1.8s]" in body
    assert "[falling]" not in "\n".join(body)


def test_timestamps_opt_in():
    ph = [_phrase("Hello there friend.", 65.0)]
    assert "[01:05] Hello there friend." in P.format_delivery_script(ph, {}, timestamps=True)


def test_inline_pause_labelled():
    ws = _w("one", "two", t=0.0) + _w("three", t=1.2) + _w("four", t=2.65)
    p = Phrase(ws, 0, ws[-1].end)
    text = P._render_phrase_text(p)
    assert text == "one two [pause] three [long pause 1.2s] four"


# ---------------------------------------------------------------- wrapping --

def _flow(n, start=0.0, step=0.32, dur=0.30, prefix="w", end_every=None):
    """n words of continuous speech (0.02s gaps), optional sentence ends."""
    out = []
    for i in range(n):
        t = f"{prefix}{i}"
        if end_every and i % end_every == end_every - 1:
            t += "."
        out.append(W(t, start + i * step, start + i * step + dur))
    return out


def _body(text):
    return [l for l in text.splitlines() if l and not l.startswith("#")]


def test_continuous_speech_wrapping_never_claims_a_pause():
    words = _flow(60)
    phrases = P.group_into_phrases(words)
    assert [len(p.words) for p in phrases] == [24, 24, 12]   # wrapped for length only
    text = P.format_delivery_script(phrases, {})
    body = "\n".join(_body(text))
    assert "pause" not in body and "break" not in body
    assert "does NOT mean a pause" in text
    assert "new line = short pause" not in text


def test_real_pauses_are_marked_whatever_the_wrapping():
    # (a) real gap at a 24-word wrap point, short tier -> prefix marker on that line
    a = _flow(24) + _flow(5, start=24 * 0.32 + 0.40 - 0.02, prefix="x")
    pa = P.group_into_phrases(a)
    assert len(pa) == 2 and 0.35 <= pa[1].pause_before < 0.6
    assert _body(P.format_delivery_script(pa, {}))[1].startswith("[short pause] x0")
    # (b) real gap 0.7s at a sentence end -> own [pause] line
    b = _flow(3, end_every=3) + _flow(3, start=0.96 + 0.7 - 0.02, prefix="y")
    pb = P.group_into_phrases(b)
    body = _body(P.format_delivery_script(pb, {}))
    assert "[pause]" in body and body.index("[pause]") == 1
    # (c) sentence boundary with only a 0.2s gap -> a new line but NO marker
    c = _flow(3, end_every=3) + _flow(3, start=0.96 + 0.2 - 0.02, prefix="z")
    pc = P.group_into_phrases(c)
    assert len(pc) == 2
    assert all("pause" not in l for l in _body(P.format_delivery_script(pc, {})))
    # (d) long pause and break keep their seconds
    d = _flow(3, end_every=3) + _flow(3, start=0.96 + 1.2 - 0.02, prefix="y") \
        + _flow(3, start=3 * 0.32 * 2 + 1.2 + 2.0, prefix="q")
    out = "\n".join(_body(P.format_delivery_script(P.group_into_phrases(d), {})))
    assert "[long pause 1.2s]" in out and "[break " in out


def test_inline_pause_markers_do_not_depend_on_line_breaks():
    ws = _w("one", "two", t=0.0) + _w("three", t=1.0 + 0.2)
    p = Phrase(ws, 0, ws[-1].end)
    assert "[pause]" in P._render_phrase_text(p)     # 0.65s gap inside a line


# ----------------------------------------------------------- chunked loudness --

def _frames_view(samples, frame_len=640, hop=160):
    import numpy as np
    n = 1 + (len(samples) - frame_len) // hop
    st = samples.strides[0]
    return np.lib.stride_tricks.as_strided(samples, shape=(n, frame_len), strides=(hop * st, st))


def _ref_db(frames):
    import numpy as np
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
    return 20.0 * np.log10(rms + 1e-9)


def test_chunked_loudness_equals_the_all_at_once_result():
    import numpy as np
    rng = np.random.default_rng(7)
    samples = (rng.standard_normal(16000 * 5) * np.linspace(0.01, 0.6, 16000 * 5)).astype(np.float32)
    frames = _frames_view(samples)
    ref = _ref_db(frames)
    for chunk in (1, 7, 100, 4096, 10 ** 9):
        got = P.compute_frame_db(frames, chunk=chunk)
        assert got.shape == ref.shape
        assert np.allclose(got, ref, atol=1e-9), chunk


def test_chunked_loudness_never_holds_a_full_float64_copy():
    import tracemalloc
    import numpy as np
    samples = np.zeros(16000 * 120, dtype=np.float32) + 0.1      # 2 minutes
    frames = _frames_view(samples)
    full_copy = frames.shape[0] * frames.shape[1] * 8            # ~61 MB
    tracemalloc.start()
    try:
        P.compute_frame_db(frames, chunk=512)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < full_copy / 4, (peak, full_copy)


def test_extract_acoustic_contour_uses_the_chunked_db():
    import numpy as np
    sr = 16000
    t = np.arange(sr * 3) / sr
    x = (0.3 * np.sin(2 * np.pi * 140 * t)).astype(np.float32)
    c = P.extract_acoustic_contour(x)
    assert np.allclose(c["db"], _ref_db(_frames_view(x)), atol=1e-9)


# ------------------------------------------------------- failed regeneration --

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from whisperradar import db, pipeline, transcribe
from whisperradar import webapp as webapp_mod
from whisperradar.config import Config


class _RegenBase(unittest.TestCase):
    CH = "UC1234567890123456789012"

    def setUp(self):
        webapp_mod.DELIVERY_FAILURES.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(Path(self.tmp.name), {})
        self.cfg.audio_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.transcripts_dir.mkdir(parents=True, exist_ok=True)
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        db.add_channel(conn, name="TestChan", channel_id=self.CH, kind="primary", genre="tech")
        self.txt = {}
        for vid, title in (("vidAAAAAAAA", "Alpha Video"), ("vidBBBBBBBB", "Beta Video")):
            db.upsert_video(conn, self.CH, {"video_id": vid, "title": title,
                            "url": f"https://www.youtube.com/watch?v={vid}"}, auto=1)
            audio = self.cfg.audio_dir / "tech" / f"{vid}.mp3"
            audio.parent.mkdir(parents=True, exist_ok=True)
            audio.write_bytes(b"x")
            txt = self.cfg.transcripts_dir / "tech" / f"{vid}.txt"
            txt.parent.mkdir(parents=True, exist_ok=True)
            txt.write_text("Clean text.\n", encoding="utf-8")
            db.set_video(conn, vid, status="transcribed", audio_path=str(audio),
                         transcript_path=str(txt), language="en")
            self.txt[vid] = txt
        conn.close()

    def tearDown(self):
        webapp_mod.DELIVERY_FAILURES.clear()
        self.tmp.cleanup()

    def _old_script(self, vid, text="OLD delivery script.\n"):
        P.delivery_path_for(self.txt[vid]).write_text(text, encoding="utf-8")

    @staticmethod
    def _ok(audio, out_txt, **kw):
        P.delivery_path_for(out_txt).write_text("NEW delivery script.\n", encoding="utf-8")
        return {"language": "en", "duration": 1.0, "delivery_summary": {"baseline_wpm": 150},
                "delivery_ok": True, "delivery_error": None}


class FailedRegenerationTests(_RegenBase):
    def test_a_failing_video_makes_the_job_fail_and_is_named(self):
        self._old_script("vidAAAAAAAA")
        with mock.patch.object(transcribe, "transcribe_audio", side_effect=RuntimeError("ffmpeg exploded")):
            with self.assertRaises(RuntimeError) as cm:
                webapp_mod._regenerate_delivery_many(self.cfg, ["vidAAAAAAAA"])
        msg = str(cm.exception)
        assert "0 of 1 regenerated" in msg and "Alpha Video" in msg and "ffmpeg exploded" in msg
        assert "previous delivery script is still shown" in msg
        assert webapp_mod.DELIVERY_FAILURES["vidAAAAAAAA"]["previous_kept"] is True
        # the old script was not touched
        assert P.delivery_path_for(self.txt["vidAAAAAAAA"]).read_text(encoding="utf-8") == "OLD delivery script.\n"

    def test_partial_failure_names_only_the_failed_video(self):
        self._old_script("vidBBBBBBBB")

        def fake(audio, out_txt, **kw):
            if "vidBBBBBBBB" in str(out_txt):
                raise RuntimeError("whisper crashed")
            return self._ok(audio, out_txt)

        with mock.patch.object(transcribe, "transcribe_audio", side_effect=fake):
            with self.assertRaises(RuntimeError) as cm:
                webapp_mod._regenerate_delivery_many(self.cfg, ["vidAAAAAAAA", "vidBBBBBBBB"])
        msg = str(cm.exception)
        assert "1 of 2 regenerated" in msg
        assert "Beta Video" in msg and "Alpha Video" not in msg
        assert set(webapp_mod.DELIVERY_FAILURES) == {"vidBBBBBBBB"}
        assert P.delivery_path_for(self.txt["vidAAAAAAAA"]).read_text(encoding="utf-8") == "NEW delivery script.\n"

    def test_no_previous_script_is_said_plainly(self):
        with mock.patch.object(transcribe, "transcribe_audio", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError) as cm:
                webapp_mod._regenerate_delivery_many(self.cfg, ["vidAAAAAAAA"])
        assert "no delivery script exists yet" in str(cm.exception)
        assert webapp_mod.DELIVERY_FAILURES["vidAAAAAAAA"]["previous_kept"] is False

    def test_a_silent_failure_is_not_counted_as_done(self):
        """transcribe swallows a delivery error when it also wrote the clean text."""
        self._old_script("vidAAAAAAAA")
        silent = {"language": "en", "duration": 1.0, "delivery_summary": {}, "delivery_path": None,
                  "delivery_ok": False, "delivery_error": None}
        with mock.patch.object(transcribe, "transcribe_audio", return_value=silent):
            conn = db.connect(self.cfg.db_path)
            try:
                report = pipeline.regenerate_delivery_report(self.cfg, conn, ["vidAAAAAAAA"])
                count = pipeline.regenerate_delivery(self.cfg, conn, ["vidAAAAAAAA"])
            finally:
                conn.close()
        assert report["done"] == [] and count == 0
        assert report["failed"][0]["previous_kept"] is True

    def test_unknown_video_is_reported(self):
        conn = db.connect(self.cfg.db_path)
        try:
            report = pipeline.regenerate_delivery_report(self.cfg, conn, ["nope1234567"])
        finally:
            conn.close()
        assert report["failed"][0]["error"] == "video not found"

    def test_success_returns_normally_and_clears_an_earlier_failure(self):
        webapp_mod.DELIVERY_FAILURES["vidAAAAAAAA"] = {"video_id": "vidAAAAAAAA", "error": "old", "previous_kept": True}
        with mock.patch.object(transcribe, "transcribe_audio", side_effect=self._ok):
            webapp_mod._regenerate_delivery_many(self.cfg, ["vidAAAAAAAA", "vidBBBBBBBB"])
        assert webapp_mod.DELIVERY_FAILURES == {}

    def test_page_banner_says_the_previous_script_is_displayed(self):
        self._old_script("vidAAAAAAAA", "# OLD page text\n")
        client = webapp_mod.create_app(self.cfg).test_client()
        with mock.patch.object(transcribe, "transcribe_audio", side_effect=RuntimeError("model missing")):
            r = client.post("/transcript/vidAAAAAAAA/regenerate-delivery")
            assert r.status_code in (302, 303)
            for _ in range(100):                      # wait for the background job
                if not client.get("/status").get_json().get("make_running"):
                    break
                time.sleep(0.05)
        page = client.get("/transcript/vidAAAAAAAA").data.decode("utf-8")
        assert "regeneration failed" in page and "model missing" in page
        assert "previous version" in page and "was not updated" in page
        assert "# OLD page text" in page
        # a later success removes the banner
        with mock.patch.object(transcribe, "transcribe_audio", side_effect=self._ok):
            client.post("/transcript/vidAAAAAAAA/regenerate-delivery")
            for _ in range(100):
                if not client.get("/status").get_json().get("make_running"):
                    break
                time.sleep(0.05)
        page = client.get("/transcript/vidAAAAAAAA").data.decode("utf-8")
        assert "regeneration failed" not in page and "NEW delivery script." in page


class WriteFailureTests(_RegenBase):
    """The delivery write fails while the clean transcript is missing and an
    old delivery script exists: this must be reported as a failure."""

    def _run_with_failing_write(self, vid="vidAAAAAAAA"):
        self.txt[vid].unlink()                       # clean transcript missing
        self._old_script(vid, "OLD delivery script.\n")
        seg = SimpleNamespace(text="Hello world.", start=0.0, end=0.9, words=[
            SimpleNamespace(word=" Hello", start=0.0, end=0.4),
            SimpleNamespace(word=" world.", start=0.5, end=0.9)])
        model = mock.MagicMock()
        model.transcribe.return_value = (iter([seg]), SimpleNamespace(language="en", duration=1.0))
        real_write = Path.write_text

        def write(self_, *a, **kw):
            if self_.name.endswith(".delivery.txt"):
                raise OSError("disk full")
            return real_write(self_, *a, **kw)

        with mock.patch.object(transcribe, "_load_model", return_value=(model, "cpu")), \
                mock.patch.object(P, "decode_audio_pcm", return_value=None), \
                mock.patch.object(Path, "write_text", write):
            conn = db.connect(self.cfg.db_path)
            try:
                return pipeline.regenerate_delivery_report(self.cfg, conn, [vid])
            finally:
                conn.close()

    def test_failed_write_with_an_old_script_is_reported_as_failed(self):
        report = self._run_with_failing_write()
        assert report["done"] == []
        assert report["failed"][0]["video_id"] == "vidAAAAAAAA"
        assert report["failed"][0]["previous_kept"] is True
        assert "disk full" in report["failed"][0]["error"]
        old = P.delivery_path_for(self.txt["vidAAAAAAAA"]).read_text(encoding="utf-8")
        assert old == "OLD delivery script.\n"

    def test_transcribe_reports_an_explicit_write_flag(self):
        seg = SimpleNamespace(text="Hello world.", start=0.0, end=0.9, words=[
            SimpleNamespace(word=" Hello", start=0.0, end=0.4),
            SimpleNamespace(word=" world.", start=0.5, end=0.9)])
        model = mock.MagicMock()
        out = self.txt["vidBBBBBBBB"]
        with mock.patch.object(P, "decode_audio_pcm", return_value=None):
            model.transcribe.return_value = (iter([seg]), SimpleNamespace(language="en", duration=1.0))
            ok = transcribe._run(model, Path("a.mp3"), out, "en", title="T", delivery_only=True)
        assert ok["delivery_ok"] is True and ok["delivery_error"] is None
        real_write = Path.write_text

        def write(self_, *a, **kw):
            if self_.name.endswith(".delivery.txt"):
                raise OSError("disk full")
            return real_write(self_, *a, **kw)

        with mock.patch.object(P, "decode_audio_pcm", return_value=None), \
                mock.patch.object(Path, "write_text", write):
            model.transcribe.return_value = (iter([seg]), SimpleNamespace(language="en", duration=1.0))
            bad = transcribe._run(model, Path("a.mp3"), out, "en", title="T", delivery_only=False)
        assert bad["delivery_ok"] is False and "disk full" in bad["delivery_error"]
        assert bad["delivery_summary"] == {}


class DeleteScriptsTests(_RegenBase):
    """Deleting transcripts from the transcript page keeps the audio and the
    video entry, and the page offers to make them again."""

    def _wait(self, client):
        for _ in range(100):
            if not client.get("/status").get_json().get("make_running"):
                return
            time.sleep(0.05)

    def _video(self, vid):
        conn = db.connect(self.cfg.db_path)
        try:
            return db.get_video(conn, vid)
        finally:
            conn.close()

    def test_delete_delivery_only_keeps_clean_and_audio(self):
        self._old_script("vidAAAAAAAA")
        client = webapp_mod.create_app(self.cfg).test_client()
        r = client.post("/transcript/vidAAAAAAAA/delete-scripts", data={"which": "delivery"})
        assert r.status_code in (302, 303)
        assert not P.delivery_path_for(self.txt["vidAAAAAAAA"]).exists()
        assert self.txt["vidAAAAAAAA"].exists()
        row = self._video("vidAAAAAAAA")
        assert row["status"] == "transcribed" and Path(row["audio_path"]).exists()
        page = client.get("/transcript/vidAAAAAAAA").data.decode("utf-8")
        assert "Generate delivery script" in page and "Clean text." in page

    def test_delete_all_keeps_audio_and_page_offers_retranscribe(self):
        self._old_script("vidAAAAAAAA")
        client = webapp_mod.create_app(self.cfg).test_client()
        client.post("/transcript/vidAAAAAAAA/delete-scripts", data={"which": "all"})
        assert not self.txt["vidAAAAAAAA"].exists()
        assert not P.delivery_path_for(self.txt["vidAAAAAAAA"]).exists()
        row = self._video("vidAAAAAAAA")
        assert row is not None and Path(row["audio_path"]).exists()
        assert row["status"] == "downloaded" and not row["transcript_path"]
        r = client.get("/transcript/vidAAAAAAAA")
        assert r.status_code == 200
        page = r.data.decode("utf-8")
        assert "Re-transcribe" in page and "No transcript for this video" in page
        assert "Download clean" not in page
        # the other video is untouched
        assert self.txt["vidBBBBBBBB"].exists()

    def test_manually_deleted_file_shows_the_page_not_a_404(self):
        self.txt["vidAAAAAAAA"].unlink()
        client = webapp_mod.create_app(self.cfg).test_client()
        r = client.get("/transcript/vidAAAAAAAA")
        assert r.status_code == 200 and "Re-transcribe" in r.data.decode("utf-8")

    def test_retranscribe_makes_both_scripts_again(self):
        client = webapp_mod.create_app(self.cfg).test_client()
        client.post("/transcript/vidAAAAAAAA/delete-scripts", data={"which": "all"})

        def fake(audio, out_txt, **kw):
            Path(out_txt).parent.mkdir(parents=True, exist_ok=True)
            Path(out_txt).write_text("Fresh clean text.\n", encoding="utf-8")
            P.delivery_path_for(out_txt).write_text("Fresh delivery.\n", encoding="utf-8")
            return {"language": "en", "duration": 1.0, "device": "cpu",
                    "delivery_ok": True, "delivery_error": None}

        with mock.patch.object(transcribe, "transcribe_audio", side_effect=fake):
            r = client.post("/transcript/vidAAAAAAAA/retranscribe")
            assert r.status_code in (302, 303)
            self._wait(client)
        row = self._video("vidAAAAAAAA")
        assert row["status"] == "transcribed" and row["transcript_path"]
        page = client.get("/transcript/vidAAAAAAAA").data.decode("utf-8")
        assert "Fresh delivery." in page
        assert "Fresh clean text." in client.get("/transcript/vidAAAAAAAA?mode=clean").data.decode("utf-8")

    def test_retranscribe_refuses_when_a_transcript_exists(self):
        client = webapp_mod.create_app(self.cfg).test_client()
        with mock.patch.object(transcribe, "transcribe_audio") as m:
            r = client.post("/transcript/vidAAAAAAAA/retranscribe")
            assert r.status_code in (302, 303) and "already+exists" in r.headers["Location"]
            assert not m.called
        assert self.txt["vidAAAAAAAA"].read_text(encoding="utf-8") == "Clean text.\n"

    def test_unknown_video_is_404(self):
        client = webapp_mod.create_app(self.cfg).test_client()
        assert client.post("/transcript/nope/delete-scripts").status_code == 404
        assert client.post("/transcript/nope/retranscribe").status_code == 404
