"""Step 1 of plan2: parse the script and the SRT, and align them.

Script = WHAT is said (the words the planner reads).
SRT    = WHEN it is said (timing only; its text is never shown to a planner).

Output is a list of sentences, each with start/end in milliseconds, the cue
range it falls in and a match confidence. Timeline is contiguous and monotonic.
Uncertain sentences are flagged, never guessed silently.

Generic on purpose: no names, places or story rules.
"""
from __future__ import annotations

import argparse
import bisect
import difflib
import json
import re
import sys
from pathlib import Path

LOW_CONFIDENCE = 0.6          # below this a sentence is flagged
_ABBREV = {"mr.", "mrs.", "ms.", "dr.", "st.", "jr.", "sr.", "vs.", "etc.",
           "no.", "inc.", "e.g.", "i.e.", "mt.", "prof."}
_NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
    "eleven": "11", "twelve": "12", "thirteen": "13", "fourteen": "14",
    "fifteen": "15", "sixteen": "16", "seventeen": "17", "eighteen": "18",
    "nineteen": "19", "twenty": "20", "thirty": "30", "forty": "40",
    "fifty": "50", "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90",
}
_STOP = {"a", "an", "the", "and", "or", "of", "to", "in", "on", "at", "it", "is",
         "s", "t", "i", "you", "he", "she", "we", "they", "that", "this", "for"}


# ---- SRT ---------------------------------------------------------------------

_TIME = re.compile(
    r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def _ms(h, m, s, f) -> int:
    f = (f + "000")[:3]
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(f)


def parse_srt(text: str) -> list[dict]:
    """Cues as {index, start_ms, end_ms, text}, in file order."""
    cues: list[dict] = []
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [ln for ln in block.split("\n") if ln.strip() != ""]
        for i, ln in enumerate(lines):
            m = _TIME.search(ln)
            if m:
                g = m.groups()
                body = " ".join(x.strip() for x in lines[i + 1:])
                cues.append({"index": len(cues) + 1,
                             "start_ms": _ms(*g[:4]), "end_ms": _ms(*g[4:]),
                             "text": body})
                break
    return cues


# ---- script ------------------------------------------------------------------

def split_sentences(paragraph: str) -> list[str]:
    """Split one paragraph into sentences. Dialogue stays attached to its tag
    ('"Bye," she says.' is one sentence)."""
    text = " ".join(paragraph.split())
    if not text:
        return []
    text = re.sub(r"([.!?]+[\"\u201d\u2019')\]]*)\s+(?=[\"\u201c\u2018(\[]?[A-Z0-9$])",
                  "\\1\x00", text)
    pieces = text.split("\x00")
    out: list[str] = []
    for p in pieces:
        if out and out[-1].split()[-1].lower().strip("\"\u201d\u2019')]") in _ABBREV:
            out[-1] += " " + p
        else:
            out.append(p)
    return [p.strip() for p in out if p.strip()]


def parse_script(text: str) -> tuple[list[dict], list[str]]:
    """Sentences as {id, paragraph, text}. Lines starting with '#' are headings
    (not narrated) and are returned separately so the caller can show them."""
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    sentences: list[dict] = []
    skipped: list[str] = []
    para = 0
    for block in re.split(r"\n\s*\n", text):
        lines = []
        for ln in block.split("\n"):
            if ln.lstrip().startswith("#"):
                skipped.append(ln.strip())
            elif ln.strip():
                lines.append(ln.strip())
        if not lines:
            continue
        para += 1
        for s in split_sentences(" ".join(lines)):
            sentences.append({"id": len(sentences) + 1, "paragraph": para, "text": s})
    return sentences, skipped


# ---- tokens ------------------------------------------------------------------

def tokens(text: str) -> list[str]:
    """Lowercase alphanumeric tokens. '$1,450' and '$1 ,450' both give 1, 450;
    '5:40' and '5 .40' both give 5, 40; spelled numbers become digits."""
    return [_NUMBER_WORDS.get(t, t) for t in re.findall(r"[a-z0-9]+", text.lower())]


# ---- alignment ---------------------------------------------------------------

def _find_cue(starts: list[int], ends: list[int], t: int) -> int:
    """0-based cue holding time t; a time in a gap belongs to the next cue."""
    i = bisect.bisect_right(starts, t) - 1
    if i < 0:
        return 0
    if t >= ends[i] and i + 1 < len(starts):
        return i + 1
    return i


def align(sentences: list[dict], cues: list[dict]) -> dict:
    """Give every sentence start_ms/end_ms, cue_first/cue_last (1-based),
    confidence and a flag. Returns {"sentences": [...], "stats": {...}}."""
    if not cues:
        raise ValueError("no cues in the SRT")
    if not sentences:
        raise ValueError("no sentences in the script")

    s_tok: list[str] = []
    s_sent: list[int] = []
    for si, s in enumerate(sentences):
        for t in tokens(s["text"]):
            s_tok.append(t)
            s_sent.append(si)

    c_tok: list[str] = []
    c_time: list[float] = []                       # start time of each cue token
    for c in cues:
        toks = tokens(c["text"])
        n = len(toks)
        dur = max(0, c["end_ms"] - c["start_ms"])
        for k, t in enumerate(toks):
            c_tok.append(t)
            c_time.append(c["start_ms"] + (k / n) * dur)

    matcher = difflib.SequenceMatcher(None, s_tok, c_tok, autojunk=False)
    anchor: dict[int, float] = {}
    for a, b, size in matcher.get_matching_blocks():
        for k in range(size):
            tok = s_tok[a + k]
            if size >= 2 or (len(tok) > 3 and tok not in _STOP):
                anchor[a + k] = c_time[b + k]

    n_tok = len(s_tok)
    first_t = float(cues[0]["start_ms"])
    last_t = float(cues[-1]["end_ms"])
    idx = sorted(anchor)
    times = [0.0] * n_tok
    prev_i, prev_t = -1, first_t
    for i in idx + [n_tok]:
        nxt_t = anchor[i] if i < n_tok else last_t
        span = i - prev_i
        for j in range(prev_i + 1, i):
            times[j] = prev_t + (nxt_t - prev_t) * (j - prev_i) / span
        if i < n_tok:
            times[i] = nxt_t
        prev_i, prev_t = i, nxt_t

    per_sent: dict[int, list[int]] = {}
    for i, si in enumerate(s_sent):
        per_sent.setdefault(si, []).append(i)

    starts_ms: list[int] = []
    run = int(first_t)
    for si in range(len(sentences)):
        ids = per_sent.get(si)
        t = int(round(times[ids[0]])) if ids else run
        run = max(run, t)                          # monotonic
        starts_ms.append(run)
    starts_ms[0] = int(first_t)

    cue_starts = [c["start_ms"] for c in cues]
    cue_ends = [c["end_ms"] for c in cues]
    out = []
    matched_total = 0
    for si, s in enumerate(sentences):
        start = starts_ms[si]
        end = starts_ms[si + 1] if si + 1 < len(sentences) else int(last_t)
        ids = per_sent.get(si, [])
        hit = sum(1 for i in ids if i in anchor)
        matched_total += hit
        conf = (hit / len(ids)) if ids else 0.0
        cf = _find_cue(cue_starts, cue_ends, start)
        cl = max(cf, _find_cue(cue_starts, cue_ends, max(start, end - 1)))
        out.append({**s, "start_ms": start, "end_ms": end,
                    "cue_first": cf + 1, "cue_last": cl + 1,
                    "confidence": round(conf, 3),
                    "flagged": conf < LOW_CONFIDENCE})
    stats = {
        "cues": len(cues), "sentences": len(out),
        "script_tokens": n_tok, "matched_tokens": matched_total,
        "match_ratio": round(matched_total / n_tok, 4) if n_tok else 0.0,
        "flagged": sum(1 for s in out if s["flagged"]),
        "start_ms": out[0]["start_ms"], "end_ms": out[-1]["end_ms"],
    }
    return {"sentences": out, "stats": stats}


def check(result: dict) -> list[str]:
    """Faults in an alignment: timeline must be contiguous, monotonic, and
    every sentence must sit in a valid cue range."""
    faults = []
    ss = result["sentences"]
    for i, s in enumerate(ss):
        if s["end_ms"] < s["start_ms"]:
            faults.append(f"sentence {s['id']}: ends before it starts")
        if i and s["start_ms"] != ss[i - 1]["end_ms"]:
            faults.append(f"sentence {s['id']}: gap or overlap with the previous one")
        if s["cue_last"] < s["cue_first"]:
            faults.append(f"sentence {s['id']}: cue range is backwards")
    return faults


def format_ms(ms: int) -> str:
    h, rem = divmod(int(ms), 3600000)
    m, rem = divmod(rem, 60000)
    return f"{h:02d}:{m:02d}:{rem / 1000:06.3f}"


def run(script_path: Path, srt_path: Path, out_dir: Path) -> dict:
    cues = parse_srt(Path(srt_path).read_text(encoding="utf-8-sig"))
    sentences, skipped = parse_script(Path(script_path).read_text(encoding="utf-8-sig"))
    result = align(sentences, cues)
    result["skipped_headings"] = skipped
    result["faults"] = check(result)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "sentences.json").write_text(
        json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    return result


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="plan2 step 1: align script to SRT timing")
    ap.add_argument("script")
    ap.add_argument("srt")
    ap.add_argument("--out", required=True, help="folder for sentences.json (e.g. <production>/plan_v2)")
    a = ap.parse_args(argv)
    r = run(Path(a.script), Path(a.srt), Path(a.out))
    st = r["stats"]
    print(f"cues {st['cues']}, sentences {st['sentences']}, "
          f"{format_ms(st['start_ms'])} -> {format_ms(st['end_ms'])}")
    print(f"matched tokens {st['matched_tokens']}/{st['script_tokens']} "
          f"({st['match_ratio']:.1%}), flagged sentences {st['flagged']}, "
          f"faults {len(r['faults'])}")
    for f in r["faults"][:10]:
        print("FAULT:", f)
    return 1 if r["faults"] else 0


if __name__ == "__main__":
    sys.exit(main())
