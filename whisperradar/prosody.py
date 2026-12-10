"""Acoustic prosody & delivery-annotated script builder.

Pairs Whisper word/segment timestamps with frame-level acoustic analysis of the
original recording (decoded via ffmpeg to 16 kHz mono PCM) so the exported
script preserves how it was actually spoken:

- Real breaks & pauses, labelled short / medium / long (seconds only when long)
- Vocal pitch relative to the speaker's own median (high / low) and rising tone
  (a falling tone is the default sentence ending, so it is never tagged)
- Loudness / energy shifts (louder / softer) and the few strongest stressed
  content words per phrase (*emphasis*)
- Speaking pace shifts (fast / slow relative to speaker baseline)

All metrics are self-normalized per recording in perceptually meaningful units
(semitones for pitch, dB for loudness, ratio for speaking rate), so deep and
high voices or loud and quiet mixes are annotated consistently.
"""
from __future__ import annotations

import logging
import math
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("whisperradar")

SAMPLE_RATE = 16000
FRAME_MS = 40
HOP_MS = 10
MIN_F0_HZ = 75.0
MAX_F0_HZ = 420.0

# Pause thresholds (seconds)
INLINE_PAUSE_S = 0.35       # short breath / beat inside a flow -> [short pause]
LINE_BREAK_PAUSE_S = 0.45   # starts a new spoken line (the new line is the short pause)
MEDIUM_PAUSE_S = 0.60       # own marker line -> [pause]
BEAT_PAUSE_S = 0.75         # counted as a "beat" in the summary
LONG_PAUSE_S = 1.00         # [long pause X.Xs]
PARAGRAPH_BREAK_S = 1.50    # explicit [break X.Xs] + blank line

# Delivery tag thresholds (relative to the speaker's own baseline)
PITCH_HIGH_ST = 3.0         # semitones above median pitch
PITCH_LOW_ST = -3.0         # semitones below median pitch
CONTOUR_RISE_ST = 2.5       # end-minus-start semitones (rising only; falling is never tagged)
ENERGY_LOUD_DB = 3.0        # dB above median speech energy
ENERGY_SOFT_DB = -3.5       # dB below median speech energy
PACE_FAST_RATIO = 1.30      # speaking rate vs speaker median
PACE_SLOW_RATIO = 0.72
WORD_EMPHASIS_DB = 3.2      # word louder than its own phrase
WORD_EMPHASIS_ST = 2.6      # word higher than its own phrase
MAX_EMPHASIS_SHORT = 1      # phrases of up to 7 words
MAX_EMPHASIS_MID = 2        # 8..15 words
MAX_EMPHASIS_LONG = 3       # 16+ words

# Function words are never marked as emphasis (negations/quantifiers such as
# "not", "never", "only", "all", "every" are deliberately NOT in this set).
STOPWORDS = frozenset("""
a an the and or but nor so yet if than that this these those there here then
of to in on at by for with from into onto over under about as off up out
is am are was were be been being do does did have has had having will would
can could shall should may might must
i me my mine we us our ours you your yours he him his she her hers it its
they them their theirs who whom whose which what when where why how
just very really also too even still much more most some any
""".split())


@dataclass
class WordTiming:
    text: str
    start: float
    end: float


@dataclass
class Phrase:
    words: list[WordTiming]
    start: float
    end: float
    pause_before: float = 0.0
    tags: list[str] = field(default_factory=list)
    stressed_indices: set[int] = field(default_factory=set)

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


def delivery_path_for(transcript_path: Path | str) -> Path:
    """Sidecar path for the delivery-annotated script next to `<id>.txt`."""
    p = Path(transcript_path)
    return p.with_name(p.stem + ".delivery.txt")


def _fmt_ts(seconds: float) -> str:
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def decode_audio_pcm(audio_path: Path, sample_rate: int = SAMPLE_RATE):
    """Decode any audio file to 1D float32 numpy array in [-1, 1] at sample_rate.

    Uses ffmpeg on PATH. Returns None if ffmpeg or numpy is unavailable or
    decoding fails (the caller then gracefully falls back to timing-only tags).
    """
    try:
        import numpy as np
    except ImportError:
        log.warning("prosody: numpy not installed; skipping acoustic pitch/tone analysis")
        return None
    if shutil.which("ffmpeg") is None:
        log.warning("prosody: ffmpeg not found; skipping acoustic pitch/tone analysis")
        return None
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(audio_path),
        "-vn", "-ac", "1", "-ar", str(sample_rate),
        "-f", "f32le", "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0 or not res.stdout:
        log.warning("prosody: ffmpeg decode failed for %s: %s",
                    audio_path, (res.stderr or b"").decode("utf-8", "replace")[-200:])
        return None
    # Trim trailing partial float if any
    usable = len(res.stdout) - (len(res.stdout) % 4)
    if usable <= 0:
        return None
    return np.frombuffer(res.stdout[:usable], dtype=np.float32)


FRAME_DB_CHUNK = 4096   # frames per block when computing loudness (~21 MB of float64)


def compute_frame_db(frames, chunk: int = FRAME_DB_CHUNK):
    """Per-frame RMS loudness in dB, computed block by block.

    `frames` is the (n_frames, frame_len) strided view over the samples. Casting
    the whole view to float64 at once needs n_frames * frame_len * 8 bytes
    (about 3.4 GiB for two hours of audio), so only `chunk` frames are cast at a
    time. The result is identical to the all-at-once computation.
    """
    import numpy as np

    n = len(frames)
    db = np.empty(n, dtype=np.float64)
    step = max(1, int(chunk))
    for start in range(0, n, step):
        end = min(n, start + step)
        block = frames[start:end].astype(np.float64)
        rms = np.sqrt(np.mean(np.square(block), axis=1) + 1e-12)
        db[start:end] = 20.0 * np.log10(rms + 1e-9)
    return db


def extract_acoustic_contour(samples, sample_rate: int = SAMPLE_RATE) -> dict | None:
    """Compute per-frame RMS energy (dB) and F0 pitch (Hz, NaN when unvoiced).

    Uses a fast vectorized FFT-based normalized autocorrelation estimator
    (YIN/autocorrelation hybrid) with median smoothing so it runs in a fraction
    of a second on CPU even for long videos.
    """
    import numpy as np

    if samples is None or len(samples) < int(sample_rate * FRAME_MS / 1000):
        return None

    frame_len = int(sample_rate * FRAME_MS / 1000)
    hop_len = int(sample_rate * HOP_MS / 1000)
    n_frames = 1 + (len(samples) - frame_len) // hop_len
    if n_frames <= 0:
        return None

    # Build strided frame view (n_frames, frame_len) without copying full audio
    stride = samples.strides[0]
    frames = np.lib.stride_tricks.as_strided(
        samples,
        shape=(n_frames, frame_len),
        strides=(hop_len * stride, stride),
    )

    # Frame RMS energy in dB (block by block: no full-size float64 copy)
    db = compute_frame_db(frames)

    # Speech-activity floor for pitch tracking: ignore frames > 32 dB below 95th pct
    loud_ref = float(np.percentile(db, 95))
    energy_floor = loud_ref - 32.0

    # Lag bounds for F0 in [MIN_F0_HZ, MAX_F0_HZ]
    min_lag = max(2, int(sample_rate / MAX_F0_HZ))
    max_lag = min(frame_len // 2, int(sample_rate / MIN_F0_HZ))
    n_fft = 1 << (2 * frame_len - 1).bit_length()
    window = np.hanning(frame_len).astype(np.float64)

    f0 = np.full(n_frames, np.nan, dtype=np.float64)

    # Process in chunks to keep memory usage tiny even for 2-hour podcasts
    chunk = 2048
    for start in range(0, n_frames, chunk):
        end = min(n_frames, start + chunk)
        active = db[start:end] > energy_floor
        if not np.any(active):
            continue
        sub = frames[start:end][active].astype(np.float64)
        sub = sub - np.mean(sub, axis=1, keepdims=True)
        sub = sub * window

        spec = np.fft.rfft(sub, n=n_fft, axis=1)
        acf = np.fft.irfft(spec * np.conj(spec), n=n_fft, axis=1)[:, :max_lag + 2]
        zero_lag = acf[:, 0]
        valid_e = zero_lag > 1e-9
        if not np.any(valid_e):
            continue

        search = acf[:, min_lag:max_lag + 1]
        peak_rel = np.argmax(search, axis=1)
        peak_lag = peak_rel + min_lag
        peak_val = search[np.arange(len(sub)), peak_rel]
        conf = np.where(valid_e, peak_val / np.maximum(zero_lag, 1e-9), 0.0)

        # Parabolic interpolation around peak for sub-sample frequency accuracy
        idx = np.arange(len(sub))
        y_prev = acf[idx, peak_lag - 1]
        y_curr = acf[idx, peak_lag]
        y_next = acf[idx, np.minimum(peak_lag + 1, acf.shape[1] - 1)]
        denom = (y_prev - 2.0 * y_curr + y_next)
        shift = np.where(np.abs(denom) > 1e-12, 0.5 * (y_prev - y_next) / denom, 0.0)
        shift = np.clip(shift, -0.5, 0.5)
        refined_lag = peak_lag.astype(np.float64) + shift

        # Voicing confidence >= 0.42 filters out unvoiced sibilants / noise
        voiced = valid_e & (conf >= 0.42) & (refined_lag > 0)
        chunk_f0 = np.where(voiced, sample_rate / np.maximum(refined_lag, 1.0), np.nan)

        active_indices = np.flatnonzero(active) + start
        f0[active_indices] = chunk_f0

    # 5-frame median smoothing to suppress isolated octave jumps
    if n_frames >= 5:
        import warnings
        padded = np.pad(f0, 2, mode="edge")
        stack = np.vstack([padded[i:i + n_frames] for i in range(5)])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            med = np.nanmedian(stack, axis=0)
        # Keep unvoiced frames unvoiced
        f0 = np.where(np.isnan(f0), np.nan, med)

    # Speaker baselines across voiced/active frames
    voiced_f0 = f0[~np.isnan(f0)]
    if len(voiced_f0) >= 10:
        st_all = 12.0 * np.log2(voiced_f0 / 100.0)
        baseline_st = float(np.median(st_all))
        baseline_hz = float(np.median(voiced_f0))
    else:
        baseline_st = None
        baseline_hz = None

    speech_db = db[db > energy_floor]
    baseline_db = float(np.median(speech_db)) if len(speech_db) >= 10 else float(np.median(db))

    return {
        "hop_s": hop_len / float(sample_rate),
        "db": db,
        "f0": f0,
        "baseline_db": baseline_db,
        "baseline_st": baseline_st,
        "baseline_hz": baseline_hz,
    }


_CURRENCY = "$£€¥"


def join_number_tokens(words: list[WordTiming]) -> list[WordTiming]:
    """Re-attach number fragments Whisper emits as separate word tokens.

    "6" + ".58" -> "6.58", "$214" + ",000" -> "$214,000", "50" + "%" -> "50%",
    "$" + "3" -> "$3". The merged word spans both tokens' timings.
    """
    out: list[WordTiming] = []
    for w in words:
        if out:
            prev = out[-1]
            t, pt = w.text, prev.text
            glue = (
                (len(t) >= 2 and t[0] in ".," and t[1].isdigit() and pt[-1:].isdigit())
                or (t[:1] == "%" and pt[-1:].isdigit())
                or (pt in tuple(_CURRENCY) and t[:1].isdigit())
            )
            if glue:
                out[-1] = WordTiming(pt + t, prev.start, max(prev.end, w.end))
                continue
        out.append(w)
    return out


def _words_from_segments(segments) -> list[WordTiming]:
    """Flatten Whisper segments into WordTiming objects.

    If word timestamps are missing on a segment, distribute the segment's span
    evenly across its whitespace-delimited words as a fallback.
    """
    out: list[WordTiming] = []
    for seg in segments:
        seg_words = getattr(seg, "words", None)
        if seg_words:
            for w in seg_words:
                txt = (getattr(w, "word", None) or "").strip()
                if not txt:
                    continue
                ws = float(getattr(w, "start", seg.start))
                we = float(getattr(w, "end", seg.end))
                if we < ws:
                    we = ws
                out.append(WordTiming(txt, ws, we))
        else:
            raw = (getattr(seg, "text", None) or "").strip()
            parts = raw.split()
            if not parts:
                continue
            s0 = float(getattr(seg, "start", 0.0))
            s1 = max(s0, float(getattr(seg, "end", s0)))
            step = (s1 - s0) / len(parts) if len(parts) else 0.0
            for i, tok in enumerate(parts):
                out.append(WordTiming(tok, s0 + i * step, s0 + (i + 1) * step))
    return join_number_tokens(out)


def group_into_phrases(words: list[WordTiming]) -> list[Phrase]:
    """Split words into natural spoken phrases based on real pauses & cadence."""
    if not words:
        return []
    phrases: list[Phrase] = []
    buf: list[WordTiming] = []
    phrase_pause = 0.0

    for idx, w in enumerate(words):
        if not buf:
            buf.append(w)
            phrase_pause = 0.0
            continue
        prev = buf[-1]
        gap = max(0.0, w.start - prev.end)
        prev_ends_sentence = prev.text[-1] in ".!?"
        prev_ends_clause = prev.text[-1] in ",;:"

        should_split = (
            gap >= LINE_BREAK_PAUSE_S
            or (prev_ends_sentence and (gap >= 0.18 or len(buf) >= 12))
            or (prev_ends_clause and len(buf) >= 16 and gap >= 0.12)
            or len(buf) >= 24
        )
        if should_split:
            phrases.append(Phrase(
                words=list(buf),
                start=buf[0].start,
                end=buf[-1].end,
                pause_before=phrase_pause,
            ))
            buf = [w]
            phrase_pause = gap
        else:
            buf.append(w)

    if buf:
        phrases.append(Phrase(
            words=list(buf),
            start=buf[0].start,
            end=buf[-1].end,
            pause_before=phrase_pause,
        ))
    return phrases


def _slice_indices(start_s: float, end_s: float, hop_s: float, n_frames: int) -> tuple[int, int]:
    i0 = max(0, min(n_frames, int(round(start_s / hop_s))))
    i1 = max(i0 + 1, min(n_frames, int(round(end_s / hop_s))))
    return i0, i1


def emphasis_limit(n_words: int) -> int:
    if n_words >= 16:
        return MAX_EMPHASIS_LONG
    if n_words >= 8:
        return MAX_EMPHASIS_MID
    return MAX_EMPHASIS_SHORT


def is_content_word(text: str) -> bool:
    clean = text.strip(".,!?;:\"'()-[]{}").lower()
    if len(clean) < 3 and not any(c.isdigit() for c in clean):
        return False
    return clean not in STOPWORDS


def pick_emphasis(candidates: dict[int, float], n_words: int) -> set[int]:
    """Keep only the strongest candidates. `candidates` maps word index -> score."""
    limit = emphasis_limit(n_words)
    best = sorted(candidates.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return {i for i, _ in best}


def annotate_phrases(phrases: list[Phrase], contour: dict | None) -> dict:
    """Attach pitch, tone contour, loudness, pace, and word emphasis to phrases.

    Returns speaker summary metrics dict (baseline_wpm, baseline_hz, etc.).
    """
    if not phrases:
        return {"baseline_wpm": None, "baseline_hz": None, "pauses": 0}

    # Speaking rate (words per second) across phrases with >= 3 words
    rates = []
    for p in phrases:
        dur = max(0.15, p.end - p.start)
        if len(p.words) >= 3:
            rates.append(len(p.words) / dur)
    rates.sort()
    median_wps = rates[len(rates) // 2] if rates else None

    baseline_hz = contour["baseline_hz"] if contour else None
    baseline_st = contour["baseline_st"] if contour else None
    baseline_db = contour["baseline_db"] if contour else None

    if contour is not None:
        import numpy as np
        hop_s = contour["hop_s"]
        db_arr = contour["db"]
        f0_arr = contour["f0"]
        n_frames = len(db_arr)
    else:
        hop_s = db_arr = f0_arr = None
        n_frames = 0

    for p in phrases:
        tags: list[str] = []

        # 1. Pitch & loudness from audio contour
        if contour is not None and n_frames > 0:
            i0, i1 = _slice_indices(p.start, p.end, hop_s, n_frames)
            p_db = db_arr[i0:i1]
            p_f0 = f0_arr[i0:i1]

            phrase_db = float(np.median(p_db)) if len(p_db) else baseline_db
            voiced = p_f0[~np.isnan(p_f0)]
            phrase_st = None

            if baseline_st is not None and len(voiced) >= 4:
                st = 12.0 * np.log2(voiced / 100.0)
                phrase_st = float(np.median(st))
                delta_st = phrase_st - baseline_st
                if delta_st >= PITCH_HIGH_ST:
                    tags.append("high")
                elif delta_st <= PITCH_LOW_ST:
                    tags.append("low")

                # Intonation contour: compare tail vs opening of voiced frames
                if len(st) >= 8:
                    third = max(2, len(st) // 3)
                    slope = float(np.median(st[-third:]) - np.median(st[:third]))
                    if slope >= CONTOUR_RISE_ST:
                        tags.append("rising")
                    # falling is the normal sentence ending: never tagged

            if baseline_db is not None and phrase_db is not None:
                delta_db = phrase_db - baseline_db
                if delta_db >= ENERGY_LOUD_DB:
                    tags.append("louder")
                elif delta_db <= ENERGY_SOFT_DB:
                    tags.append("softer")

            # Word-level stress / emphasis inside multi-word phrases
            if len(p.words) >= 4 and phrase_db is not None:
                cand: dict[int, float] = {}
                for wi, w in enumerate(p.words):
                    if not is_content_word(w.text):
                        continue
                    w0, w1 = _slice_indices(w.start, w.end, hop_s, n_frames)
                    w_db = float(np.percentile(db_arr[w0:w1], 80)) if w1 > w0 else phrase_db
                    w_f0 = f0_arr[w0:w1]
                    w_voiced = w_f0[~np.isnan(w_f0)]
                    d_db = w_db - phrase_db
                    d_st = 0.0
                    if phrase_st is not None and len(w_voiced) >= 2:
                        d_st = float(np.percentile(12.0 * np.log2(w_voiced / 100.0), 80)) - phrase_st
                    if d_db >= WORD_EMPHASIS_DB or d_st >= WORD_EMPHASIS_ST:
                        cand[wi] = max(d_db / WORD_EMPHASIS_DB, d_st / WORD_EMPHASIS_ST)
                p.stressed_indices = pick_emphasis(cand, len(p.words))

        # 2. Speaking pace
        if median_wps and len(p.words) >= 4:
            dur = max(0.15, p.end - p.start)
            ratio = (len(p.words) / dur) / median_wps
            if ratio >= PACE_FAST_RATIO:
                tags.append("fast")
            elif ratio <= PACE_SLOW_RATIO:
                tags.append("slow")

        p.tags = tags

    pause_count = sum(1 for p in phrases if p.pause_before >= BEAT_PAUSE_S)
    return {
        "baseline_wpm": int(round(median_wps * 60)) if median_wps else None,
        "baseline_hz": int(round(baseline_hz)) if baseline_hz else None,
        "pauses": pause_count,
    }


def pause_label(gap: float) -> str:
    """Tiered pause marker; seconds are shown only for long pauses and breaks."""
    if gap >= PARAGRAPH_BREAK_S:
        return f"[break {gap:.1f}s]"
    if gap >= LONG_PAUSE_S:
        return f"[long pause {gap:.1f}s]"
    if gap >= MEDIUM_PAUSE_S:
        return "[pause]"
    return "[short pause]"


def _render_phrase_text(p: Phrase) -> str:
    """Render phrase words with *emphasis* on stressed words and inline brief pauses."""
    parts: list[str] = []
    for idx, w in enumerate(p.words):
        if idx > 0:
            gap = max(0.0, w.start - p.words[idx - 1].end)
            if gap >= INLINE_PAUSE_S:
                parts.append(pause_label(gap))
        tok = w.text
        if idx in p.stressed_indices:
            # Wrap core word, keeping leading/trailing punctuation outside *...*
            lead = ""
            trail = ""
            core = tok
            while core and core[0] in "\"'([{-":
                lead += core[0]
                core = core[1:]
            while core and core[-1] in ".,!?;:\"' )]}":
                trail = core[-1] + trail
                core = core[:-1]
            tok = f"{lead}*{core}*{trail}" if core else tok
        parts.append(tok)
    return " ".join(parts)


def format_delivery_script(
    phrases: list[Phrase],
    summary: dict,
    title: str | None = None,
    timestamps: bool = False,
) -> str:
    """Format annotated phrases into a readable delivery script.

    Line timestamps are off by default: for learning a speaker's style the
    useful timing is the pause length, which has its own marker.
    """
    lines: list[str] = []
    if title:
        lines.append(f"# Delivery Script: {title}")
    else:
        lines.append("# Delivery Script")

    meta_bits: list[str] = []
    if summary.get("baseline_wpm"):
        meta_bits.append(f"Baseline pace: {summary['baseline_wpm']} WPM")
    if summary.get("baseline_hz"):
        meta_bits.append(f"Baseline pitch: {summary['baseline_hz']} Hz")
    if meta_bits:
        lines.append("# " + " | ".join(meta_bits))
    lines.append(
        "# Tags (only clear shifts from the speaker's baseline): [high/low] pitch, "
        "[rising] tone, [louder/softer] volume, [fast/slow] pace, *emphasis* "
        "(strongest content words only)"
    )
    lines.append(
        "# Pauses: every real pause of 0.35s or more is marked, wherever it falls: "
        "[short pause] (under 0.6s), [pause] (0.6-1.0s), [long pause Xs] (1.0s+), "
        "[break Xs] + blank line (1.5s+). A new line only wraps the text and does "
        "NOT mean a pause. Falling tone (the normal sentence ending) is not tagged."
    )
    lines.append("")

    for idx, p in enumerate(phrases):
        if idx > 0 and p.pause_before >= PARAGRAPH_BREAK_S:
            lines.append("")
            lines.append(f"[break {p.pause_before:.1f}s]")
            lines.append("")
        elif idx > 0 and p.pause_before >= MEDIUM_PAUSE_S:
            lines.append(pause_label(p.pause_before))

        # A pause is marked from its real gap alone, never from where the text
        # happened to wrap: a short pause that falls on a line start is a prefix.
        bits: list[str] = []
        if timestamps:
            bits.append(f"[{_fmt_ts(p.start)}]")
        if idx > 0 and INLINE_PAUSE_S <= p.pause_before < MEDIUM_PAUSE_S:
            bits.append(pause_label(p.pause_before))
        if p.tags:
            bits.append("[" + ", ".join(p.tags) + "]")
        bits.append(_render_phrase_text(p))
        lines.append(" ".join(bits))

    return "\n".join(lines).rstrip() + "\n"


def build_delivery_script(
    audio_path: Path | str,
    segments,
    title: str | None = None,
    timestamps: bool = False,
) -> tuple[str, dict]:
    """Build a delivery-annotated script from Whisper segments + original audio."""
    words = _words_from_segments(segments)
    phrases = group_into_phrases(words)
    samples = decode_audio_pcm(Path(audio_path))
    contour = extract_acoustic_contour(samples) if samples is not None else None
    summary = annotate_phrases(phrases, contour)
    text = format_delivery_script(phrases, summary, title=title, timestamps=timestamps)
    return text, summary
