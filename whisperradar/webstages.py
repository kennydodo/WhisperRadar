"""Run the script and shotlist stages in web chats (no API).

The prompts are the EXTERNAL-LLM ones from `external_prompts` (the same text
you would copy by hand), so the bar is the one the Studio already states:

    script    writer (z.ai)  -> judge (DeepSeek) -> the judge's feedback goes
              back to the SAME writer chat -> judge again, up to `rounds`
    shotlist  writer plans   -> judge reviews the whole plan -> weak prompts go
              back as a narrow patch request (hard faults as a full re-issue)
              -> judge again

The judge always starts a NEW chat, so it never sees the writer's reasoning.
Results are saved exactly where the Studio's own save routes put them. A run
that never passes still saves its best draft for you to read, but does NOT move
the production to the next stage.

The transport is anything with `ask(site, prompt, files, new_chat)`; the real
one drives the browser (`webchat.py`), tests use a fake.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Callable

from . import autorun, beats as beatsmod, briefs, db, external_prompts as ep, handover, lean_shots as leanshotsmod, prodfiles, storyboard as sbmod, studio, webchat

# Above this the prompt is split into attached files (external_prompts' files
# mode). Both chat boxes took 30k+ characters when tried by hand.
INLINE_MAX_CHARS = 60000
# sites that cannot take attachments from the automation: never switch to files.
# ChatGPT: the attached narration.txt was not seen by the chat (it answered
# "Missing: narration.txt" on every run), while the same prompt pasted into the
# message worked - so its prompts always go in the message itself.
INLINE_ONLY_SITES = frozenset({"qwen", "chatgpt"})
# None = no limit: the loop runs until the judge passes the work (or you stop
# it). Only an explicit `rounds=` caps it.
MAX_ROUNDS = None
SOFT_ROUNDS = 6          # an uncapped loop stops here and takes the best
SOFT_MARGIN = 1.0        # ... if it has no blocker and is within this of the bar
MAX_CONTINUES = 8

# A follow-up message carries no attachment, and the prompt tells the chat to
# answer "Missing: <file>" when a required file is not attached to the message
# it is reading - so say plainly that the files are already in this chat.
CONTINUE_MESSAGE = (
    "continue - this is the same task, not a new one: the attached files are "
    "already in this chat, do not check for them again. Output ONLY the "
    "remaining JSON as text in this chat (no file, no download), starting at "
    "the next entry after the last complete one, and close every bracket.")
# the chat asked for the reference bible (the brief's "bible gate") although the
# prompt says the channel has none
BIBLE_MESSAGE = (
    "This channel has NO reference bible, and the inputs above say so - do not ask for "
    "one again. Plan without a bible now, using the narration, the visual style and "
    "any elements listed in the inputs, and reply with the COMPLETE shotlist JSON in "
    "ONE ```json block, as text in this chat.")
_ASKS_FOR_BIBLE = re.compile(r"\bbible\b", re.I)
# the chat answered with a file / download / prose instead of the JSON itself
PASTE_MESSAGE = (
    "I cannot open files or downloads from this chat. Paste the complete "
    "shotlist JSON here as text in ONE ```json code block - not as a file, "
    "canvas, artifact or download link. The attached files are already in "
    "this chat; do not check for them again.")
_CHROME_LINES = {"json", "copy", "download", "copy code", "code"}


class StageFailed(RuntimeError):
    """The loop ran out of rounds; the message says what was still wrong."""


# ---- transport ----------------------------------------------------------------

# what each site's mode switches default to when the run does not say
DEFAULT_OPTIONS = {"zai": {"thinking": "Low", "model": "flash"},
                   "deepseek": {"deepthink": True, "search": True},
                   **{key: {"deepthink": True, "search": True}
                      for key in webchat.DEEPSEEK_ACCOUNTS}}


NO_IMAGES_NOTE = ("\n\n(Reply with text only - do not create, draw or generate "
                  "any images.)")


class WebTransport:
    def __init__(self, chat: "webchat.WebChat", log: Callable[[str], None],
                 options: dict | None = None):
        self.chat, self.log = chat, log
        self.options = {k: dict(v) for k, v in DEFAULT_OPTIONS.items()}
        for site, opts in (options or {}).items():
            self.options.setdefault(site, {}).update(opts or {})

    def ask(self, site: str, prompt: str, files=(), new_chat: bool = True,
            ready=None):
        if site not in webchat.BUILTIN_KEYS and (prompt or "").strip():
            # ChatGPT draws an image when a prompt talks about thumbnails and
            # then runs into the free plan's image limit
            prompt = prompt.rstrip() + NO_IMAGES_NOTE
        # a judge's JSON verdict: a reply that stopped without it is given a
        # nudge after seconds, not after the 5 minute default
        extra = ({"ready_wait": JUDGE_READY_WAIT}
                 if ready in (_is_json_verdict, _is_script_verdict,
                              _is_shotlist_verdict) else {})
        if ready is not None and getattr(ready, "ready_wait", None) is not None:
            extra["ready_wait"] = ready.ready_wait
        t0 = time.monotonic()
        try:
            reply = self.chat.ask(site, prompt, list(files), new_chat=new_chat,
                                  options=self.options.get(site), ready=ready,
                                  log=self.log, **extra)
        except BaseException as exc:
            self.log(f"{site}: round trip failed after "
                     f"{time.monotonic() - t0:.0f}s ({type(exc).__name__})")
            raise
        # one line per exchange: a slow stage can be attributed to a site (or
        # the model's capacity wait) from the production log alone - the dumps
        # only record when a reply LANDED, never how long its ask took
        self.log(f"{site}: reply of {len(reply or ''):,} chars after "
                 f"{time.monotonic() - t0:.0f}s "
                 f"(prompt {len(prompt or ''):,} chars, "
                 f"{'new' if new_chat else 'same'} chat)")
        return reply

    def set_stop(self, should_stop) -> None:
        """Let a wait for model capacity end when the user stops the run."""
        self.chat.should_stop = should_stop

    def adopt(self, site: str, url: str) -> None:
        self.chat.adopt(site, url)

    def urls(self) -> dict:
        return self.chat.urls()


@contextlib.contextmanager
def web_transport(cfg, log: Callable[[str], None] = print,
                  options: dict | None = None):
    root = Path(cfg.db_path).parent / "webchat"
    with webchat.WebChat(root) as chat:
        yield WebTransport(chat, log, options)


_CHATS_FILE = "webchat_chats.json"


def _chats_path(cfg, pid: int) -> Path:
    return prodfiles.path(studio.prod_dir(cfg, pid), _CHATS_FILE)


def load_chats(cfg, pid: int) -> dict:
    """The chat URLs the last run of this production kept (site -> url)."""
    try:
        data = json.loads(_chats_path(cfg, pid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return ({k: v for k, v in data.items() if isinstance(v, str) and v}
            if isinstance(data, dict) else {})


def save_chats(cfg, pid: int, transport) -> None:
    """Remember where each chat is, so the NEXT stage can continue in it (the
    LLMs then know the script when they plan the shotlist, as when you do it
    by hand in one chat)."""
    urls = getattr(transport, "urls", None)
    if not callable(urls):
        return
    try:
        found = {k: v for k, v in urls().items() if v}
        if not found:
            return
        merged = load_chats(cfg, pid)
        merged.update(found)
        prodfiles.wpath(studio.prod_dir(cfg, pid), _CHATS_FILE).write_text(
            json.dumps(merged, indent=1), encoding="utf-8")
    except OSError:
        pass


def adopt_chats(cfg, pid: int, transport, sites, log) -> set:
    """Point the transport at the saved chats of `sites`; returns the sites
    that have one to continue."""
    adopt = getattr(transport, "adopt", None)
    saved = load_chats(cfg, pid)
    out = set()
    if not callable(adopt):
        return out
    for site in sites:
        if saved.get(site):
            adopt(site, saved[site])
            out.add(site)
    if out:
        log("continuing in the chats of the previous stage: "
            + ", ".join(sorted(out)))
    return out


def _send_in(transport, site: str, build, log, continuing: bool, ready=None):
    """_send in the saved chat when `continuing`; a chat that cannot be
    reopened falls back to a new one. Returns (reply, still_continuing)."""
    if continuing:
        try:
            return _send(transport, site, build, log, new_chat=False,
                         ready=ready), True
        except webchat.ChatLost:
            log(f"{site}: the previous chat cannot be reopened - starting a "
                f"new one")
    return _send(transport, site, build, log, new_chat=True,
                 ready=ready), False


def _send(transport, site: str, build: Callable, log,
          new_chat: bool = True, ready=None, uploads=(),
          force_files: bool = False):
    """Build the prompt inline; switch to attached files when it is too big
    (or when `force_files` asks for it: a style guide longer than the inline
    prompt can carry). `uploads` are extra files (e.g. inspiration images)
    always attached alongside the prompt."""
    text = build(None)
    files = None
    # Qwen's page ignores files set on its upload input (nothing shows up and
    # the run stalls), so everything goes in the message itself
    if ((len(text) > INLINE_MAX_CHARS or force_files)
            and site not in INLINE_ONLY_SITES):
        files = []
        text = build(files)
    tmp, paths = None, list(uploads)
    try:
        if files:
            tmp = tempfile.mkdtemp(prefix="wr_webchat_")
            for f in files:
                p = Path(tmp) / f["name"]
                p.write_text(f["text"], encoding="utf-8")
                paths.append(str(p))
        log(f"{site}: sending {len(text):,} characters"
            + (f" + {len(paths)} attached file(s)" if paths else ""))
        return transport.ask(site, text, paths, new_chat=new_chat,
                             ready=ready)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def ensure_brief(cfg, pid: int, transport, who: str, log,
                 continuing: bool = False) -> tuple[str, bool]:
    """The production's keyword brief (<=100 words + keywords), asked from
    `who` - the chat that may see the original - when none is cached.
    Returns (brief text, whether a chat of `who` is now open)."""
    ctx = ep._context(cfg, pid)
    pdir = ctx["pdir"]
    source = autorun._source_transcript_text(cfg, pid)
    have = ep._read(pdir / autorun.RESEARCH_NOTES_FILE)
    if have and autorun._notes_cache_valid(pdir, have, source):
        return have, False
    if not source.strip():
        return have, False
    log(f"{who}: writing the keyword brief (topic + keywords, no names or "
        f"plot)")
    first = [True]

    def ask(prompt: str) -> str:
        if first[0]:
            first[0] = False
            return _send_in(transport, who, lambda f: prompt, log,
                            continuing)[0]
        return _send(transport, who, lambda f: prompt, log, new_chat=False)

    brief = autorun.make_brief(ask, source, ctx["prod"]["title"],
                               ctx["prod"]["genre"], log)
    autorun.save_brief(pdir, brief, source)
    log("keyword brief saved")
    return brief, True


# A judge that announces an audit ("I'll audit the key claims before
# scoring.") and then ends its turn has not answered. Give it a short nudge in
# the SAME chat instead of waiting minutes and re-sending the whole prompt.
JUDGE_READY_WAIT = 45.0
JUDGE_NUDGE = ("Your last reply had no JSON verdict. Do any checking you "
               "still need NOW, in this same reply, and finish with ONLY the "
               "JSON verdict in the format you were given.")


def _nudge_judge(transport, judge: str, log, ready=None) -> str:
    log(f"{judge}: no verdict yet - asking for it in the same chat")
    return _send(transport, judge, lambda f: JUDGE_NUDGE, log,
                 new_chat=False, ready=ready or _is_json_verdict)


def _is_json_verdict(text: str) -> bool:
    return bool(studio._parse_json_object(text))


def _is_script_verdict(text: str) -> bool:
    """A script judge's verdict: a JSON object with a score. Any other JSON
    on the page (an older answer, the format example) is not one."""
    d = studio._parse_json_object(text)
    return bool(d) and "score" in d


def _is_shotlist_verdict(text: str) -> bool:
    """A shotlist judge's verdict: a JSON object with faults and pass."""
    d = studio._parse_json_object(text)
    return bool(d) and "faults" in d and "pass" in d


def _has_json(text: str) -> bool:
    return "{" in (text or "")


# ---- reading replies -------------------------------------------------------------

def _clean_script(reply: str) -> str:
    text = (reply or "").strip()
    text = re.sub(r"^```[a-z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _json_chunk(reply: str, first: bool) -> str:
    """The JSON text inside a reply: fences and the chat's 'json / Copy /
    Download' chrome removed. The first chunk starts at its first '{'."""
    lines = []
    for ln in (reply or "").splitlines():
        if ln.strip().startswith("```"):
            continue
        if ln.strip().lower() in _CHROME_LINES:
            continue
        lines.append(ln)
    text = "\n".join(lines).strip()
    if first and "{" in text:
        text = text[text.index("{"):]
    return text


_FILE_KEY = re.compile(r'"file"\s*:\s*"([^"]+)"')


def _join_chunks(body: str, chunk: str) -> str:
    """Append a 'continue' reply to the JSON read so far. A chat often
    restarts the entry it was cut in the middle of (the second reply begins
    with `{ "file": "S12_04..."` although the first one already held a
    half-written copy of it). Drop that half entry, then append."""
    body, chunk = body.rstrip(), chunk.lstrip()
    m = _FILE_KEY.search(chunk[:400])
    if m:
        pat = re.compile(r'"file"\s*:\s*"' + re.escape(m.group(1)) + '"')
        hits = list(pat.finditer(body))
        if hits:
            cut = body.rfind("{", 0, hits[-1].start() + 1)
            if cut != -1:
                return body[:cut].rstrip() + "\n" + chunk
    # the cut can fall before the entry's file name is finished (`{ "file":` or
    # `{ "file": "S09_13_PRO`), so the name cannot be matched: a reply that
    # starts a new entry while the text so far ends inside an unclosed one is
    # a restart of that entry - drop the half entry
    if chunk.startswith("{"):
        last = body.rfind("{")
        if last != -1 and webchat._balanced_end(body, last, "{", "}") is None:
            return body[:last].rstrip() + "\n" + chunk
    return body + "\n" + chunk


def _plan_from_text(body: str) -> dict | None:
    """The shotlist object in `body`: the normal parser first, then the
    biggest balanced {...} that holds both a shots[] and an images[] list
    (a reply may carry commentary, or a stray small object before the plan)."""
    try:
        return studio.parse_shotlist_output(body)[0]
    except RuntimeError:
        pass
    best, n = None, len(body)
    for i, ch in enumerate(body):
        if ch != "{":
            continue
        end = webchat._balanced_end(body, i, "{", "}")
        if end is None or (best is not None and end - i <= best[0]):
            continue
        try:
            obj = json.loads(body[i:end])
        except ValueError:
            continue
        if (isinstance(obj, dict) and isinstance(obj.get("shots"), list)
                and obj["shots"] and isinstance(obj.get("images"), list)
                and obj["images"]):
            best = (end - i, obj)
    return best[1] if best else None


def _dump(cfg, pid: int, name: str, text: str) -> None:
    """Keep every raw chat reply in the production folder, so a parsing
    problem can be looked at afterwards (webchat_debug/<name>.txt)."""
    try:
        d = prodfiles.wpath(studio.prod_dir(cfg, pid), "webchat_debug")
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.txt").write_text(text or "", encoding="utf-8")
    except OSError:
        pass


def _saved_plan(cfg, pid: int, tag: str = "plan_reply") -> dict | None:
    """The plan in the raw replies a previous run kept (plan_reply_1.txt,
    plan_reply_2.txt, ...), joined the way the loop joins them."""
    d = prodfiles.path(studio.prod_dir(cfg, pid), "webchat_debug")
    body = ""
    for i in range(1, MAX_CONTINUES + 2):
        f = d / f"{tag}_{i}.txt"
        if not f.exists():
            break
        try:
            chunk = _json_chunk(f.read_text(encoding="utf-8"), i == 1)
        except OSError:
            break
        body = chunk if i == 1 else _join_chunks(body, chunk)
        data = _plan_from_text(body)
        if data is not None:
            return data
    return None


def _collect_plan(transport, site: str, reply: str, log,
                  dump: Callable[[str, str], None] = lambda n, t: None,
                  tag: str = "plan_reply") -> dict:
    """The shotlist JSON from a reply, sending 'continue' only while the JSON
    is really cut off (the planner prompt's own convention)."""
    dump(f"{tag}_1", reply)
    body = _json_chunk(reply, True)
    for i in range(MAX_CONTINUES + 1):
        data = _plan_from_text(body)
        if data is not None:
            return data
        if i == MAX_CONTINUES:
            break
        log(f"{site}: no complete shotlist in the reply yet "
            f"({len(body):,} characters read) - sending 'continue' "
            f"({i + 1}/{MAX_CONTINUES})")
        if "{" in body:
            message = CONTINUE_MESSAGE
        elif _ASKS_FOR_BIBLE.search(body):
            message = BIBLE_MESSAGE
        else:
            message = PASTE_MESSAGE
        reply = transport.ask(site, message, (), new_chat=False, ready=_has_json)
        dump(f"{tag}_{i + 2}", reply)
        body = _join_chunks(body, _json_chunk(reply, False))
    raise StageFailed(
        f"{site} never gave a readable shotlist ({len(body):,} characters "
        f"read). The raw replies are in the production's webchat_debug "
        f"folder.")


# ---- saving (the same steps as the Studio's own save routes) -----------------------

def save_script(cfg, pid: int, text: str, detail: str, advance: bool) -> None:
    from . import textfiles
    from . import openings
    text = openings.capture(cfg, pid, text)
    pdir = studio.prod_dir(cfg, pid)
    textfiles.write_text(pdir / "script.md", text.strip() + "\n")
    from . import script_readiness
    script_readiness.ensure(pdir)
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        db.add_step(conn, pid, "script", "web chat", detail=detail)
    finally:
        conn.close()
    if advance:
        autorun._advance(cfg, pid, "script")


def save_shotlist(cfg, pid: int, data: dict, detail: str,
                  advance: bool) -> str | None:
    """Returns the coverage gap (a plan that stops early), or None."""
    pdir = studio.prod_dir(cfg, pid)
    (pdir / "shotlist.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8")
    gap = autorun.coverage_gap(pdir)
    if gap or not advance:
        return gap
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        db.add_step(conn, pid, "shots", "web chat", detail=detail)
    finally:
        conn.close()
    autorun._advance(cfg, pid, "shots")
    return None


# ---- script -----------------------------------------------------------------------

def _wc(text: str) -> int:
    """Word count the way a word processor counts it: runs of text between
    spaces, so "don't", "$1,200" and "well-known" are one word each. The typed
    Target words range is checked with this count."""
    return len((text or "").split())


def _length_delta(words: int, target: int, floor: int | None = None) -> str:
    if floor:
        hi = studio.script_length_range(target)[1]
        if words < floor:
            return (f"Your draft was {words} words, {floor - words} under the "
                    f"required minimum of {floor} (the creator asked for "
                    f"{target}, so write {floor}-{hi}). Add new material "
                    "(a mechanism, a concrete example, a consequence), never "
                    "repetition or padding.")
        return (f"Your draft was {words} words; the required range is "
                f"{floor}-{hi}. Keep it inside that range.")
    return (f"Your draft was {words} words; {target} is a flexible guide, "
            "not a requirement. Change length only to improve completeness "
            "or pacing, never to meet a count.")


def _script_feedback(words: int, target: int, reasons: list[str],
                     judged: dict, truncated: bool,
                     direction: str = "", floor: int | None = None) -> str:
    lines = [f"The editor did NOT accept this draft. Why: "
             f"{'; '.join(reasons) or 'see below'}."]
    if truncated:
        lines.append("The draft looks cut off - it must end on a complete "
                     "sentence.")
    if judged.get("must_fix"):
        lines.append("MANDATORY corrections (the script cannot be accepted "
                     "until each is fixed):")
        lines += [f"- {m}" for m in judged["must_fix"]]
    if judged.get("feedback"):
        lines.append("Editor's feedback (optional polish - keep what works):")
        lines += [f"- {f}" for f in judged["feedback"]]
    if judged.get("weak_spans"):
        lines.append("Passages the editor flagged as weak:")
        lines += [f"- {w}" for w in judged["weak_spans"]]
    lines.append(
        f"Rewrite the COMPLETE script, fixing required corrections above and keeping "
        f"what the editor did not criticise. {_length_delta(words, target, floor)} "
        f"Keep keywords natural; do not add filler or cut useful content just "
        f"to reach the guide. The story, research "
        f"and wording stay your own. Same reply format as before: the finished script "
        f"as plain text only, no notes before or after it."
        + _creator_block(direction, "YOU, THE WRITER"))
    return "\n".join(lines)


def run_script(cfg, pid: int, transport, writer: str = "zai",
               judge: str = "deepseek", rounds: int | None = MAX_ROUNDS,
               log: Callable[[str], None] = print, title: str = "",
               should_stop: Callable[[], bool] = lambda: False) -> str:
    ctx = ep._context(cfg, pid)
    eff = ctx["eff"]
    target = ep._target_words(cfg, pid, None)
    # a typed Target words number is a requirement: a draft under 95% of it fails
    floor = (studio.script_length_range(target)[0]
             if studio.script_words_override(ctx["prod"]) is not None else None)
    ceiling = (studio.script_max_words(target)
               if studio.script_words_override(ctx["prod"]) is not None else None)
    lean = autorun.lean_script(cfg)     # Settings > Lean script
    # lean: the writer and the judge get only the formula (and the title);
    # no original, so no brief from it and no overlap or story-order check
    source = "" if lean else autorun._source_transcript_text(cfg, pid)
    if lean:
        if not ep._writing_style(ctx).strip():
            raise StageFailed(
                "Lean script is on, but this production has no formula. "
                "Paste or upload one in its Writing style box (or generate "
                "one on a watched channel from its 5 most viewed scripts), "
                "then run the script again.")
        log("Lean script: only the title and the formula go to the writer "
            "and the judge")
    min_rating = float(eff["script_min_rating"])
    max_overlap = float(eff["script_max_overlap"])
    hard_overlap = float(eff["script_hard_overlap"])
    soft = rounds is None
    if soft:
        rounds = SOFT_ROUNDS
    hand = handover.for_production(cfg, ctx["prod"], "script")
    writer_dir = handover.instruction(cfg, ctx["prod"], "script")
    judge_dir = handover.instruction(cfg, ctx["prod"], "script_judge")
    if writer_dir or judge_dir:
        log(f"instructions in force - writer: {len(writer_dir)} chars, "
            f"judge: {len(judge_dir)} chars (repeated every round)")

    def long_enough(text: str) -> bool:        # not just "Thinking..." / a stub
        return _wc(text) >= 0.5 * target

    brief_text, _chat = (("", False) if lean else
                         ensure_brief(cfg, pid, transport, judge, log))

    # a style guide over the inline limit is attached whole, never cut
    attach_style = ep.style_needs_file(cfg, pid)
    if attach_style:
        size = len(ep._writing_style(ctx))
        for who, what in ((writer, "writer"), (judge, "judge")):
            log(f"the style guide is {size:,} characters: "
                + (f"written in full into the {what}'s message ({who} takes "
                   f"no attachments)" if who in INLINE_ONLY_SITES else
                   f"attached as a file for the {what} ({who})"))

    reply = _send(transport, writer,
                  lambda f: ep.script_writer_prompt(cfg, pid, title, None,
                                                    None, None, f,
                                                    full_style=writer in INLINE_ONLY_SITES), log,
                  ready=long_enough, force_files=attach_style)
    attempts = []
    rnd = 0
    judge_open = False          # the judge keeps ONE chat, like the writer
    while True:
        rnd += 1
        from . import openings
        script = _clean_script(openings.capture(cfg, pid, reply))
        writer_dir = handover.instruction(cfg, ctx["prod"], "script")
        judge_dir = handover.instruction(cfg, ctx["prod"], "script_judge")
        words = _wc(script)
        if words < 20:
            raise StageFailed(
                f"{writer} did not return a usable script (got {words} "
                f"word(s): \"{script[:80]}\"). Nothing was sent to the "
                f"judge.")
        overlap = studio.overlap_ratio(script, source) if source.strip() else 0.0
        _dump(cfg, pid, f"script_draft_round{rnd}", script)
        log(f"round {rnd}: draft of {words} words (target {target}), "
            f"overlap {overlap:.1%} - asking {judge} to judge it")
        struct0 = (studio.structure_copy(script, source) if source.strip()
                   else None)
        for attempt in (1, 2):      # a judge reply with no score is asked again
            if attempt == 2:
                raw = _nudge_judge(transport, judge, log, _is_script_verdict)
            elif judge_open:
                raw = _send(transport, judge,
                            lambda f: _script_followup(script, words, target,
                                                       None if lean else overlap,
                                                       studio.script_looks_truncated(script),
                                                       struct0, judge_dir), log,
                            new_chat=False, ready=_is_script_verdict)
            else:
                raw = _send(transport, judge,
                            lambda f: ep.script_judge_prompt(
                                cfg, pid, script, title, None, None, None, f,
                                full_style=judge in INLINE_ONLY_SITES),
                            log, ready=_is_script_verdict,
                            force_files=attach_style)
            _dump(cfg, pid, f"script_judge_reply_round{rnd}", raw)
            verdict = studio._parse_json_object(raw, want=("score",))
            if verdict:
                judge_open = True
            try:
                score = round(float(verdict.get("score")), 1)
            except (TypeError, ValueError):
                score = None
            if score is not None:
                break
            log(f"{judge} gave no usable score" + (" - asking once more"
                                                    if attempt == 1 else ""))
        judged = {
            "feedback": [str(x) for x in (verdict.get("feedback") or [])
                         if str(x).strip()],
            "weak_spans": [str(x) for x in (verdict.get("weak_spans") or [])
                           if str(x).strip()]}
        # what reaches the writer: all parts, scrubbed (handover.py)
        must, unver = studio.verdict_blockers(verdict)
        (judged["must_fix"], judged["feedback"], judged["weak_spans"],
         gone) = handover.script_notes(hand, must, judged["feedback"],
                                       judged["weak_spans"], script, source,
                                       allow=brief_text)
        if gone:
            log(f"dropped {gone} judge note(s) that carried details of the "
                f"original")
        sent = (judged["must_fix"] + judged["feedback"]
                + judged["weak_spans"])
        if sent:
            log(f"round {rnd}: points for the writer, in this order: "
                + " | ".join(f"{i}. {' '.join(n.split())[:60]}"
                             for i, n in enumerate(sent, 1)))
        if unver:
            log(f"{judge} left {unver} claim(s) unverified")
        err = None if score is not None else (
            "no usable score in the judge's reply: "
            + " ".join(str(raw or "").split())[:120])
        passed, reasons, too_long, too_short = autorun._script_gate(
            words, target, overlap, score, min_rating, max_overlap,
            hard_overlap, err, min_words=floor, max_words=ceiling)
        cut = studio.script_looks_truncated(script)
        struct = (studio.structure_copy(script, source) if source.strip()
                  else {"flag": False})
        if source.strip():
            log(f"round {rnd}: structure vs source - "
                f"{struct.get('matched', 0):.0%} of sentences echo the "
                f"source, order {struct.get('order', 0):.0%}"
                + (" - TOO CLOSE" if struct["flag"] else ""))
        if struct["flag"]:
            passed = False
            reasons.append(studio.structure_reason(struct))
            judged["feedback"].append(studio.structure_reason(struct))
        if judged.get("must_fix"):
            passed = False
            reasons.append(f"{len(judged['must_fix'])} correction(s) "
                           f"required by the judge")
        from . import plan as _plan
        meta = _plan.meta_mentions(script)
        if meta:
            passed = False
            reasons.append("the script mentions the video's packaging ("
                           + ", ".join(meta) + ") - remove every mention; "
                           "narration never refers to the thumbnail or title")
            judged["feedback"].append(
                "Remove every mention of the " + "/".join(meta)
                + ": the script is spoken narration and must never refer to "
                "the thumbnail, cover or title.")
        if cut:
            passed = False
            reasons.append("the script looks cut off")
        log(f"round {rnd}: score {score if score is not None else 'n/a'} "
            f"(min {min_rating:g}) - " + ("PASSED" if passed else
                                          "not accepted: " + "; ".join(reasons)))
        attempts.append({"script": script, "score": score or 0.0,
                         "judge_score": score,
                         "too_short": too_short, "cut": cut, "too_long": too_long,
                         "reasons": reasons, "words": words,
                         "overlap": overlap, "passed": passed,
                         "criteria": verdict.get("criteria") or {},
                         "feedback": judged["feedback"],
                         "weak_spans": judged["weak_spans"],
                         "must_fix": judged.get("must_fix") or [],
                         "struct": bool(struct.get("flag")),
                         "error": err})
        _keep_attempts(cfg, pid, attempts)
        if passed:
            save_script(cfg, pid, script, f"web chat {writer}/{judge}: round "
                        f"{rnd}, score {score}, {words} words, overlap "
                        f"{overlap:.1%}", advance=True)
            log("script saved; next stage unlocked")
            return script
        if rounds is not None and rnd >= rounds:
            break
        if should_stop():
            log("stopped by you")
            break
        to_writer = _script_feedback(words, target, reasons, judged, cut,
                                     writer_dir, floor)
        _dump(cfg, pid, f"script_to_writer_round{rnd}", to_writer)
        reply = transport.ask(
            writer, to_writer, (),
            new_chat=False, ready=long_enough)
    best = max(attempts, key=lambda a: (not a["cut"], a["score"]))
    if soft and attempts and not should_stop():
        # the round cap was reached: a draft with no mandatory fix, a sound
        # ending, no copying and a score near the bar is taken
        ok = [a for a in attempts
              if not a["must_fix"] and not a["cut"] and not a.get("struct")
              and not a["too_short"] and not a["too_long"]
              and a["overlap"] <= hard_overlap and a["score"]
              and a["score"] >= min_rating - SOFT_MARGIN]
        if ok:
            pick = max(ok, key=lambda a: a["score"])
            save_script(cfg, pid, pick["script"],
                        f"web chat {writer}/{judge}: best of {rounds} "
                        f"rounds, score {pick['score']} (bar "
                        f"{min_rating:g}), no mandatory fixes",
                        advance=True)
            log(f"round cap reached: took the best draft (score "
                f"{pick['score']}, no mandatory fixes); next stage unlocked")
            return pick["script"]
    save_script(cfg, pid, best["script"],
                f"web chat {writer}/{judge}: NOT accepted after {rounds} "
                f"rounds ({'; '.join(best['reasons'])})", advance=False)
    raise StageFailed(
        f"No draft passed in {rounds} rounds. The best one was saved as the "
        f"script for you to read, but the production was not advanced. "
        f"Last problems: {'; '.join(best['reasons'])}")


# ---- shotlist ---------------------------------------------------------------------

def _weak_list(verdict: dict) -> list[dict]:
    out = []
    for w in verdict.get("shots") or []:
        if isinstance(w, dict) and w.get("asset"):
            out.append({"asset": str(w["asset"]),
                        "verdict": str(w.get("verdict") or "weak"),
                        "missing": [str(m) for m in (w.get("missing") or [])],
                        "reason": str(w.get("reason") or "")})
    return out


def _narration_for(data: dict, cues: list[dict], asset: str) -> str:
    for shot in data.get("shots") or []:
        if isinstance(shot, dict) and shot.get("asset") == asset:
            rng = studio.cue_range(shot.get("cues"))
            if rng:
                a, b = rng
                return " ".join(c["text"] for c in cues
                                if a <= c["index"] <= b)[:600]
    return ""


def _plan_followup(text: str, files) -> str:
    """Short re-review request for a judge chat that has already seen the
    narration, the rules and its own earlier verdict."""
    head = (
        "The writer corrected the shotlist after your review. Review it "
        "again under the SAME rules and reply in exactly the SAME JSON format "
        "as before. First check that every point you raised earlier is now "
        "fixed, then check that nothing else regressed. Do not invent new "
        "faults for things that are correct. The narration is unchanged "
        "(use the original narration supplied earlier in this chat).\n\n")
    if files is None:
        return head + "The revised shotlist:\n\n" + text
    files.append({"name": "shotlist.json", "text": text.strip() + "\n",
                  "about": "the revised shotlist"})
    return head + ("The revised shotlist is attached as shotlist.json - "
                   "REQUIRED: if it is not attached or you cannot read it in "
                   "full, reply with ONLY `Missing: shotlist.json` and stop.")


def _keep_attempts(cfg, pid: int, attempts: list[dict]) -> None:
    """Every judged round as versions/script/attempt-N.md + review.json (the
    same files the API loop writes), so the Studio's saved versions list and
    the reason a draft was rejected survive the run."""
    try:
        d = studio.prod_dir(cfg, pid) / "versions" / "script"
        d.mkdir(parents=True, exist_ok=True)
        for n, a in enumerate(attempts, 1):
            (d / f"attempt-{n}.md").write_text(a["script"] + "\n",
                                               encoding="utf-8")
        (d / "review.json").write_text(json.dumps([
            {"attempt": n, "score": a.get("judge_score"),
             "overlap": round(a.get("overlap", 0.0), 4),
             "passed": bool(a.get("passed")), "words": a["words"],
             "too_long": bool(a.get("too_long")), "is_baseline": False,
             "reasons": a.get("reasons") or [],
             "criteria": a.get("criteria") or {},
             "feedback": a.get("feedback") or [],
             "weak_spans": a.get("weak_spans") or [],
             "judge_error": a.get("error")}
            for n, a in enumerate(attempts, 1)], indent=2,
            ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        pass


def _creator_block(text: str, who: str) -> str:
    """The creator's typed instructions, repeated in every later message so a
    long chat does not drift away from them."""
    text = (text or "").strip()
    return (f"\n\nCREATOR'S INSTRUCTIONS FOR {who} (still in force - follow "
            f"them to the letter, they win over the defaults on what you "
            f"write, how it is worded and the order of your points):\n"
            f"{text}" if text else "")


def _script_followup(script: str, words: int | None = None,
                     target: int | None = None, overlap: float | None = None,
                     cut: bool = False, struct: dict | None = None,
                     direction: str = "") -> str:
    measured = ""
    if words is not None and target:
        measured = (f"Measured by software, do not re-estimate: length "
                    f"{words} words (flexible guide {target}, not enforced)"
                    + (f"; overlap {overlap:.1%}" if overlap is not None else "")
                    + f"; ending {'LOOKS CUT OFF' if cut else 'is complete'}. "
                    f"Length alone never fails or lowers the score.\n"
                    + (f"Story order vs the source (measured): "
                       f"{struct['matched']:.0%} of the script's sentences "
                       f"echo a source sentence, {struct['order']:.0%} of "
                       f"those in the source's order"
                       f"{' - TOO CLOSE, fail it' if struct['flag'] else ''}"
                       f". Judge beat by beat whether the story order is "
                       f"the writer's own.\n" if struct else "")
                    + "\n")
    return measured + (
        "The writer revised the script after your review. Judge it again "
        "under the SAME rules and reply in exactly the SAME JSON format as "
        "before. First check whether each point you raised earlier is now "
        "addressed, then re-read the COMPLETE revised script for material "
        "errors (do not carry the earlier approval forward blindly). Keep "
        "the same severity rules: a NEW must_fix only for a real error that "
        "would mislead the viewer or contradict the script, at most 3 in "
        "total; new polish goes in feedback and never blocks. Fill "
        "\"claims\" and \"must_fix\" again. "
        "Source material and "
        "rules are unchanged (use the ones from earlier in this chat), "
        "including: the script must never mention the thumbnail, cover, "
        "title or packaging - fail it and quote the sentence if it does."
        + _creator_block(direction, "YOU, THE JUDGE") + "\n\n"
        "The revised script:\n\n" + script)


def _plan_feedback(faults: list[str], weak: list[dict], fixes: list[str],
                   verdict: dict | None = None,
                   local: list[str] | None = None) -> str:
    """What goes back to the writer. With the judge's `verdict` the writer
    gets it VERBATIM (the JSON, as you would paste it by hand); without one
    (recovery, tests) the points are listed from `faults` / `weak` / `fixes`."""
    # without a verdict no reviewer was called: the app's own code checks found
    # the problems, and the writer is told so
    lines = ["The reviewer found problems with your shotlist." if verdict else
             "The app's own automatic checks (no reviewer was called) found "
             "problems with your shotlist."]
    if verdict:
        if local:
            lines.append("Rule checks run by code on your plan (fix these "
                         "too):")
            lines += [f"- {f}" for f in local]
        lines.append("The reviewer's verdict, verbatim (JSON):")
        lines.append(json.dumps(verdict, ensure_ascii=False, indent=1)[:40000])
    else:
        if faults:
            lines.append("Hard-rule violations (each one must be fixed):")
            lines += [f"- {f}" for f in faults]
        if weak:
            lines.append("Image prompts that do not state what their "
                         "narration needs:")
            for w in weak:
                lines.append(f"- {w['asset']}"
                             + (f": missing {', '.join(w['missing'])}"
                                if w["missing"] else "")
                             + (f" ({w['reason']})" if w["reason"] else ""))
        if fixes:
            lines.append("Most useful changes, in order:")
            lines += [f"- {x}" for x in fixes[:8]]
    lines.append(
        "Reply with the COMPLETE corrected shotlist JSON under the same "
        "output rules as before (one ```json block; if you run out of room, "
        "stop after the last complete entry and I will say \"continue\"). "
        "Change ONLY the shots and image prompts the points above name. "
        "Every other shot and prompt must be copied exactly, character for "
        "character: do not reword, renumber or reflow anything that was not "
        "criticised. If a fix renames an image file, change it in BOTH "
        "shots and images.")
    return "\n".join(lines)


def _changed_prompts(old: dict, new: dict) -> tuple[int, int]:
    """(images whose prompt changed or are new, images in the new plan)."""
    before = {i.get("file"): i.get("prompt")
              for i in (old.get("images") or []) if isinstance(i, dict)}
    imgs = [i for i in (new.get("images") or []) if isinstance(i, dict)]
    changed = sum(1 for i in imgs if before.get(i.get("file")) != i.get("prompt"))
    return changed, len(imgs)


def _corrected_plan(transport, writer: str, prev: dict, reply: str,
                    log, dump, rnd: int) -> dict:
    """A corrected plan from `reply`, logged with how much the writer moved
    (on every path, including after a lost-chat recovery)."""
    data = _collect_plan(transport, writer, reply, log, dump,
                         tag=f"plan_round{rnd + 1}")
    changed, total = _changed_prompts(prev, data)
    log(f"{writer} changed {changed} of {total} image prompts"
        + (" - a large rewrite" if total and changed > 0.25 * total else ""))
    return data


def _fix_in_place(cfg, pid: int, transport, writer: str, data: dict, hard: list,
                  weak: list, cues: list, plan: dict, ctx: dict, log, dump,
                  rnd: int) -> dict | None:
    """Ask the writer for a DELTA - only the shots and images that change - and
    apply it in code, so the writer never has to re-send (and quietly repeat)
    the whole plan. Returns the corrected plan, or None when the writer's reply
    is not usable or changes nothing (the caller then asks for the whole plan,
    as before)."""
    cue_text = {c["index"]: c["text"] for c in cues}
    prompt = studio.shotlist_fix_prompt(
        data, list(hard), list(weak), cue_text, len(cues), plan["max_hold"],
        style_guide=ctx["visual_style"], bible=ctx["bible"],
        allow_refs=plan["allow_refs"])
    try:
        reply = transport.ask(writer, prompt, (), new_chat=False,
                              ready=_has_json)
    except webchat.ChatLost:
        return None                  # the caller starts a new chat with the plan
    tag = f"fix_round{rnd}"
    dump(f"{tag}_1", reply)
    body = _json_chunk(reply, True)
    fix = None
    for i in range(MAX_CONTINUES + 1):
        try:
            fix = studio.parse_shotlist_fix(body)
            break
        except RuntimeError as exc:
            if i == MAX_CONTINUES or "{" not in body:
                log(f"{writer}: the fix reply is not usable ({str(exc)[:100]})")
                return None
            log(f"{writer}: the fix reply is cut off - sending 'continue' "
                f"({i + 1}/{MAX_CONTINUES})")
            more = transport.ask(writer, CONTINUE_MESSAGE, (), new_chat=False,
                                 ready=_has_json)
            dump(f"{tag}_{i + 2}", more)
            body = _join_chunks(body, _json_chunk(more, False))
    new, changed, summary = studio.apply_shotlist_fix(data, fix)
    if not changed:
        log(f"{writer}: the fix changed nothing")
        return None
    log(f"{writer}: fix applied in place - {summary}")
    return new


def _recovery_prompt(cfg, pid: int, plan_text: str, feedback: str):
    """A fresh writer chat that continues the work: the original planner
    prompt, the plan so far, and the reviewer's points."""
    def build(files):
        base = ep.shotlist_planner_prompt(cfg, pid, files)
        head = (
            "\n\n---\nCONTEXT: this is a continuation. You already wrote a "
            "shotlist for the task above (included below), and a reviewer "
            "found problems with it. Do NOT start from scratch: fix the "
            "problems and keep everything that was not criticised exactly as "
            "it was.\n\n")
        if files is None:
            body = "YOUR PREVIOUS SHOTLIST:\n" + plan_text + "\n\n"
        else:
            files.append({"name": "previous_shotlist.json",
                          "text": plan_text.strip() + "\n",
                          "about": "your previous shotlist"})
            body = ("YOUR PREVIOUS SHOTLIST is attached as "
                    "previous_shotlist.json.\n\n")
        return base + head + body + feedback
    return build


# faults the app's own code checks already decide (with the tolerance): when
# those checks came back clean, the judge's arithmetic on them is wrong
# Whatever label the judge puts in front ("MAXIMUM HOLD", "MAXIMUM ST HOLD",
# "MOTION MIX: ... is ST and holds 5s, over the 4.8s limit"), a fault that
# does hold-length arithmetic ("holds/holding N s ... over/exceeds ...
# limit/cap") is one the app's own check already decided. Judges have
# phrased it both ways.
_CODE_DECIDED = re.compile(
    r"^\s*(?:(?:MAXIMUM (?:ST |STATIC )?HOLD|STATIC HOLD|ST HOLD)\b"
    r"|.*?\bhold(?:s|ing)?\s+\d+(?:\.\d+)?\s*s\b[^;]*?"
    r"\b(?:over|exceed\w*|above|>)\b[^;]*?\b(?:limit|cap|maximum)\b)", re.I)


# The pre-check runs the app's whole mechanical battery (coverage, assets,
# holds with tolerance, motion mix and codes) BEFORE the judge sees the plan
# - a judge round only happens when all of that is clean. So a judge fault
# carrying one of these labels re-derives what the code already measured.
# Prod 40: deepseek returned seven in a row ("COVERAGE: shot with cues
# 488-491 is followed by 492-496, but ... No—checking order: ..."), each
# answering its own question, none true - the app's check found nothing.
_MECHANICAL_LABELS = re.compile(
    r"^\s*(?:COVERAGE|ASSETS|MAXIMUM (?:ST |STATIC )?HOLD|STATIC HOLD"
    r"|ST HOLD|MOTION MIX|MOTION CODES)\b", re.I)


def _false_hold_fault(fault: str, data: dict, cues: list[dict],
                      profile) -> bool:
    """True when a judge fault blames a shot's hold length the app measures
    under the limit - the judge summed rounded narration durations instead
    of the cue span (once: 1.68 + 2.74 + 0.26 = 4.68s read as "holding 6.0s,
    exceeding the 5.0s ST hold cap"). The app's own measurement decides: a
    fault that cites a real over-limit hold stays (the return is False), a
    fault that cites a shot the app measures within its limit is dropped."""
    m = re.search(r"\bhold(?:s|ing)?\s+(\d+(?:\.\d+)?)\s*s\b", fault, re.I)
    if not m:
        return False
    shots = [s for s in (data.get("shots") or [])
             if isinstance(s, dict) and s.get("asset")
             and str(s["asset"]) in fault]
    if len(shots) != 1:                      # no / several candidates: unsure
        return False
    rng = studio.cue_range(shots[0].get("cues"))
    by_index = {c["index"]: c for c in cues}
    if not rng or rng[0] not in by_index or rng[1] not in by_index:
        return False
    span = (studio._srt_seconds(by_index[rng[1]]["end"])
            - studio._srt_seconds(by_index[rng[0]]["start"]))
    motion = (shots[0].get("motion") or "").upper()
    if motion == "ST" and profile.st_max_hold is not None:
        limit = briefs.hold_limit(profile.st_max_hold, profile.st_hold_tol)
    elif profile.max_hold is not None:
        limit = briefs.row_hold_limit(profile.max_hold, rng[1] - rng[0] + 1, profile)
    else:
        return False
    return span <= limit + 1e-9


def _auto_split_long(data: dict, cues: list[dict], limit: float) -> int:
    """Split every shot held longer than `limit` seconds in two at the cue
    nearest its middle; both halves keep the picture and motion. Returns how
    many shots were split. Used instead of asking the writer to rewrite a
    plan it has never seen as JSON (line-by-line flow)."""
    by_index = {c["index"]: c for c in cues}
    out, split = [], 0
    for shot in data.get("shots") or []:
        rng = studio.cue_range(shot.get("cues")) if isinstance(shot, dict) else None
        if not rng or rng[0] not in by_index or rng[1] not in by_index:
            out.append(shot)
            continue
        a, b = rng
        start = studio._srt_seconds(by_index[a]["start"])
        hold = studio._srt_seconds(by_index[b]["end"]) - start
        if hold <= limit + 1e-9 or b <= a:
            out.append(shot)
            continue
        mid = start + hold / 2
        at = min((c for c in range(a + 1, b + 1) if c in by_index),
                 key=lambda c: abs(studio._srt_seconds(by_index[c]["start"]) - mid))
        first, second = dict(shot), dict(shot)
        first["cues"] = str(a) if at - 1 == a else f"{a}-{at - 1}"
        second["cues"] = str(at) if at == b else f"{at}-{b}"
        out += [first, second]
        split += 1
    data["shots"] = out
    return split


def run_shotlist(cfg, pid: int, transport, writer: str = "zai",
                 judge: str = "deepseek", rounds: int | None = MAX_ROUNDS,
                 log: Callable[[str], None] = print,
                 should_stop: Callable[[], bool] = lambda: False,
                 resume: bool = False, same_chats: bool = False) -> dict:
    ctx = ep._context(cfg, pid)
    plan = ep._plan_inputs(cfg, pid, ctx)
    cues = plan["cues"]

    def dump(name: str, text: str) -> None:
        _dump(cfg, pid, name, text)

    kept = (adopt_chats(cfg, pid, transport, {writer, judge}, log)
            if same_chats else set())
    data = _saved_plan(cfg, pid) if resume else None
    if data is not None:
        log(f"reusing the plan from the saved {writer} replies "
            f"(the writer is not asked again)")
    else:
        if resume:
            log("no readable saved plan - asking the writer as usual")
        reply, w_cont = _send_in(
            transport, writer,
            lambda f: ep.shotlist_planner_prompt(cfg, pid, f), log,
            writer in kept, ready=_has_json)
        data = _collect_plan(transport, writer, reply, log, dump)
    log(f"{writer}: plan received ({len(data.get('shots') or [])} shots, "
        f"{len(data.get('images') or [])} images)")

    last_problem = ""
    judge_open = False          # the judge keeps ONE chat, like the writer
    judge_cont = judge in kept  # ...and may start in the previous stage's
    best = None                     # (badness, data, problem): the plan to keep
    rnd = 0
    prev_text, same_run = None, 0   # the writer handing back the SAME plan
    while True:
        rnd += 1
        text = json.dumps(data, ensure_ascii=False, indent=1)
        local: list[str] = []

        def build(f, follow=judge_open):
            # always run the full builder: it also yields the local checks
            prompt, loc = ep.shotlist_judge_prompt(
                cfg, pid, text, [] if follow else f)
            local[:] = list(loc or [])
            return _plan_followup(text, f) if follow else prompt

        # CODE CHECKS FIRST: the same mechanical checks the judge prompt
        # carries (cue coverage, holds over the channel cap, motion mix, the
        # animated-opening window, invented refs) run in the app for free.
        # When code already knows the plan is broken, sending it to the judge
        # wastes a ~2-3 minute browser round trip to hear the same thing back;
        # the writer fixes the code faults immediately and the judge only sees
        # a plan that could pass. A pre-check that itself errors falls through
        # to the normal judge path rather than killing the run.
        try:
            _, pre = ep.shotlist_judge_prompt(cfg, pid, text, [])
            pre = [str(x) for x in (pre or [])]
        except (ep.PromptError, RuntimeError, ValueError):
            pre = []
        if pre:
            log(f"round {rnd}: {len(pre)} code-check fault(s) - straight "
                f"back to {writer} without a judge round")
            verdict, faults, weak, fixes = None, pre, [], []
            hard = list(pre)
            last_problem = "; ".join(hard[:3])
            badness = len(hard) * 3
        else:
            log(f"round {rnd}: asking {judge} to review the whole plan"
                + (" (same chat)" if judge_open else ""))
            def send_judge():
                nonlocal judge_cont
                fresh = not (judge_open or judge_cont)
                try:
                    return _send(transport, judge, build, log, new_chat=fresh,
                                 ready=_is_shotlist_verdict)
                except webchat.ChatLost:
                    if judge_open or not judge_cont:
                        raise
                    log(f"{judge}: the previous chat cannot be reopened - "
                        f"starting a new one")
                    judge_cont = False
                    return _send(transport, judge, build, log, new_chat=True,
                                 ready=_is_shotlist_verdict)

            raw = send_judge()
            dump(f"judge_reply_round{rnd}", raw)
            verdict = studio._parse_json_object(raw, want=("pass", "faults"))
            if not verdict:
                log(f"{judge} gave no usable verdict - asking once more")
                try:
                    raw = _nudge_judge(transport, judge, log,
                                       _is_shotlist_verdict)
                except webchat.ChatLost:
                    raw = send_judge()
                verdict = studio._parse_json_object(
                    raw, want=("pass", "faults"))
            if verdict:
                judge_open = True
            if not verdict:
                last_problem = f"{judge} never returned a usable verdict"
                break
            faults = [str(x) for x in (verdict.get("faults") or [])]
            # the code checks above came back clean (with the tolerance), so
            # the judge's own hold arithmetic is the thing that is wrong:
            # recognise the phrasings and re-measure the shot the fault names
            dropped = [f for f in faults if _CODE_DECIDED.match(f)
                       or _false_hold_fault(f, data, cues, plan["profile"])
                       or _MECHANICAL_LABELS.match(f)]
            if dropped:
                faults = [f for f in faults if f not in dropped]
                log(f"ignored {len(dropped)} judge fault(s): the app's own "
                    f"checks (with tolerance) measure the plan clean, and a "
                    f"mechanical category re-derived here cannot beat that")
            hard = local + [f for f in faults if f not in local]
            weak = _weak_list(verdict)
            fixes = [str(x) for x in (verdict.get("fixes") or [])]
            # a weak or missing shot is never accepted: it goes back to the
            # writer as a patch and is re-checked, whatever the ratio says
            passed = verdict.get("pass") is True and not hard and not weak
            ratio = verdict.get("detailed_ratio")
            log(f"round {rnd}: {len(hard)} fault(s), {len(weak)} weak shot(s), "
                f"detailed {ratio} - "
                + ("PASSED" if passed else "not accepted"))
            if passed:
                gap = save_shotlist(
                    cfg, pid, data, f"web chat {writer}/{judge}: round {rnd}, "
                    f"{len(data.get('images') or [])} image(s)", advance=True)
                if gap:
                    raise StageFailed("Shotlist saved but NOT accepted: " + gap)
                log("shotlist saved; next stage unlocked")
                return data
            last_problem = "; ".join(hard[:3]) or (
                f"{len(weak)} image prompt(s) still weak")
            # a corrected plan can come back WORSE than the one before; keep the
            # best one seen so a stop or a failure never saves the worst
            badness = len(hard) * 3 + len(weak)
        if best is None or badness < best[0]:
            best = (badness, data, last_problem)
        log(f"best so far: {best[0]} (3 x faults + weak prompts), this "
            f"round: {badness}")
        if rounds is not None and rnd >= rounds:
            break
        if should_stop():
            log("stopped by you")
            break
        # the writer returning the same plan again and again cannot fix what
        # is still flagged: stop instead of looping for hours
        same_run = same_run + 1 if text == prev_text else 0
        prev_text = text
        if same_run >= 2:
            log(f"{writer} sent back the same plan {same_run + 1} rounds in a "
                f"row - stopping; still flagged: {last_problem}")
            break
        if not hard and weak:
            asked = [w["asset"] for w in weak]
            items = studio.with_current_prompts(weak, data)
            for w in items:
                w["narration"] = _narration_for(data, cues, w["asset"])
            prompt = studio.shotlist_patch_prompt(
                items, ctx["visual_style"], ctx["bible"])
            log(f"sending {len(asked)} weak prompt(s) back to {writer}")
            try:
                got = transport.ask(writer, prompt, (), new_chat=False,
                                    ready=lambda t: bool(
                                        studio.parse_shotlist_patch(t)))
            except webchat.ChatLost:
                got = None
            if got is None:
                log(f"the {writer} chat is gone - starting a new one with "
                    f"the plan and the points to fix")
                reply = _send(transport, writer, _recovery_prompt(
                    cfg, pid, text, _plan_feedback(hard, weak, fixes, verdict, local)), log,
                    ready=_has_json)
                data = _corrected_plan(transport, writer, data, reply,
                                       log, dump, rnd)
                continue
            good, unknown, missing = studio.check_shotlist_patch(
                studio.parse_shotlist_patch(got), asked)
            if unknown or missing:
                log(f"patch check: {len(unknown)} unknown key(s), "
                    f"{len(missing)} asset(s) not answered")
            data = studio.apply_shotlist_patch(data, good)
        else:
            log(f"sending the faults back to {writer} for a corrected plan")
            prev = data
            fixed = _fix_in_place(cfg, pid, transport, writer, data, hard, weak,
                                  cues, plan, ctx, log, dump, rnd)
            if fixed is not None:
                data = fixed
                continue
            log(f"asking {writer} for the whole corrected plan instead")
            try:
                reply = transport.ask(
                    writer, _plan_feedback(hard, weak, fixes, verdict, local),
                    (), new_chat=False, ready=_has_json)
            except webchat.ChatLost:
                log(f"the {writer} chat is gone - starting a new one with "
                    f"the plan and the points to fix")
                reply = _send(transport, writer, _recovery_prompt(
                    cfg, pid, text, _plan_feedback(hard, weak, fixes, verdict, local)), log,
                    ready=_has_json)
            data = _corrected_plan(transport, writer, prev, reply, log, dump,
                                   rnd)
    if best is not None:
        _bad, data, last_problem = best
    save_shotlist(cfg, pid, data,
                  f"web chat {writer}/{judge}: NOT accepted ({last_problem})",
                  advance=False)
    raise StageFailed(
        f"The plan did not pass after {rnd} round(s). The best plan seen "
        f"was saved as shotlist.json for you to read, but the production "
        f"was not advanced. Still wrong: {last_problem}")


# ---- entry points the web app calls --------------------------------------------------

def run_elements(cfg, pid: int, transport, writer: str = "zai",
                 log: Callable[[str], None] = print,
                 should_stop: Callable[[], bool] = lambda: False) -> list[dict]:
    """Ask the writer chat for the production's element list (recurring
    characters, places, objects with one fixed look) and save it as
    elements.json / elements.md. One retry when the reply has no usable list."""
    from . import elements
    ctx = ep._context(cfg, pid)
    pdir = ctx["pdir"]
    script = ""
    try:
        script = (pdir / "script.md").read_text(encoding="utf-8")
    except OSError:
        pass
    from . import planning_audit
    element_source = "script"
    srt = studio.find_srt(pdir)
    if srt:
        narration = "\n".join(c["text"] for c in studio.parse_srt_cues(srt.read_text(encoding="utf-8-sig")))
        if narration.strip():
            for warning in planning_audit.source_report(pdir, narration)["warnings"]:
                log("WARNING: " + warning)
            script = narration
            element_source = "subtitles"
            log("Elements use the recorded subtitle narration so they match the image plan.")
    if not script.strip():
        raise StageFailed("There is no script or subtitle narration yet - write the script first.")
    reply = _send(transport, writer,
                  lambda f: elements.prompt(script, ctx["visual_style"]), log,
                  ready=_has_json)
    _dump(cfg, pid, "elements_reply_1", reply)
    found = elements.parse(reply)
    if not found and should_stop():
        raise StageFailed("Stopped by you.")
    if not found:
        log(f"{writer}: no usable element list in the reply - asking once more")
        reply = transport.ask(
            writer,
            "That was not the JSON I asked for. Reply with ONLY the JSON object "
            '{"elements": [{"name": ..., "kind": "character|place|object", '
            '"description": ...}]} in one ```json block, as text in this chat '
            "(no file, no download).", (), new_chat=False, ready=_has_json)
        _dump(cfg, pid, "elements_reply_2", reply)
        found = elements.parse(reply)
    if not found:
        raise StageFailed(f"{writer} never gave a readable element list. The raw "
                          f"replies are in the production's webchat_debug folder.")
    elements.save(pdir, found)
    (pdir / "elements_source.json").write_text(json.dumps({
        "fingerprint": planning_audit.fingerprint(script), "source": element_source
    }, indent=2), encoding="utf-8")
    log(f"{len(found)} element(s) saved to elements.md: "
        + ", ".join(e["name"] for e in found[:12])
        + (" ..." if len(found) > 12 else ""))
    return found


def elements_job(cfg, pid: int, writer: str, judge: str, log,
                 should_stop: Callable[[], bool] = lambda: False,
                 options: dict | None = None) -> None:
    with web_transport(cfg, log, options) as t:
        log(f"settings: {t.options}")
        t.set_stop(should_stop)
        try:
            run_elements(cfg, pid, t, writer, log, should_stop)
        finally:
            save_chats(cfg, pid, t)


# ---- beats (script-first planning) ---------------------------------------------------

BEATS_CONTINUE = (
    "continue - same task. Output ONLY the remaining beats as more entries "
    "({...}, {...}) in a new ```json block, as text in this chat (no file), starting at "
    "the next beat after the last complete one, then close the list and the object "
    "with ] }.")
BEATS_MAX_ROUNDS = 12


def _collect_beats(transport, site: str, reply: str, log, dump, allowed) -> dict:
    """The beats object from a reply, sending 'continue' only while the JSON is
    really cut off."""
    dump("beats_reply_1", reply)
    body = _json_chunk(reply, True)
    for i in range(MAX_CONTINUES + 1):
        got = beatsmod.parse(body, allowed)
        if got:
            return got
        if i == MAX_CONTINUES:
            break
        log(f"{site}: no complete beat list in the reply yet ({len(body):,} characters "
            f"read) - sending 'continue' ({i + 1}/{MAX_CONTINUES})")
        if "{" in body:
            message = BEATS_CONTINUE
        elif _ASKS_FOR_BIBLE.search(body):
            message = BIBLE_MESSAGE
        else:
            message = PASTE_MESSAGE
        reply = transport.ask(site, message, (), new_chat=False, ready=_has_json)
        dump(f"beats_reply_{i + 2}", reply)
        body = beatsmod.join_continuation(body, _json_chunk(reply, False))
    raise StageFailed(f"{site} never gave a readable beat list ({len(body):,} characters "
                      f"read). The raw replies are in the production's webchat_debug folder.")


def run_beats(cfg, pid: int, transport, writer: str = "zai",
              log: Callable[[str], None] = print,
              should_stop: Callable[[], bool] = lambda: False,
              quality_judge: str | None = None, same_chats: bool = False) -> dict:
    """Plan the video from the NARRATION: the writer returns beats (one image
    each, with the first words of the narration they begin at); the app finds
    those words in the subtitles, so every cue is covered once by construction,
    builds shotlist.json and runs the usual code checks. Faults go back to the
    writer as small per-beat fixes. No judge round (the code checks are the
    gate)."""
    ctx = ep._context(cfg, pid)
    plan = ep._plan_inputs(cfg, pid, ctx)
    cues, profile, pdir = plan["cues"], plan["profile"], ctx["pdir"]
    cap, tol = plan["max_hold"], profile.max_hold_tol
    allowed = list(profile.allowed or briefs.MOTION_CODES)
    from . import elements
    from . import planning_audit
    from datetime import datetime, timezone
    from uuid import uuid4
    if quality_judge == writer:
        raise StageFailed("Choose a different chat site/account for the quality judge.")
    run_dir = prodfiles.path(pdir, "webchat_debug") / "beats_runs" / (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid4().hex[:8])
    run_dir.mkdir(parents=True, exist_ok=True)

    def dump(name: str, text: str) -> None:
        _dump(cfg, pid, name, text)
        (run_dir / (name + ".txt")).write_text(text, encoding="utf-8")

    # the narration is what the audio says (the subtitles), so a quote of it always
    # matches; script.md can be a newer draft than the audio
    narration = "\n".join(c["text"] for c in cues)
    source = planning_audit.source_report(pdir, narration)
    for warning in source["warnings"]:
        log("WARNING: " + warning)
    auto_numbers, renderer_text = planning_audit.number_mode(cfg, ctx)
    log(f"Numerical coverage: automatic renderer values {'on' if auto_numbers else 'off'}; "
        f"renderer text {'enabled' if renderer_text else 'disabled'}.")
    log(f"Full beats diagnostics: {run_dir}")
    judge_open = False
    max_words = beatsmod.words_per_beat(cap, briefs.split_hold_tol(profile, tol), narration,
                                        plan["total_s"])
    min_hold = getattr(profile, "min_hold", None) or 0
    min_words = (beatsmod.min_words_per_beat(min_hold, narration, plan["total_s"])
                 if min_hold else 0)
    elements_md = elements.load_text(pdir)
    channel_context = ep.planning_context_prompt(
        cfg, ctx, plan, "Read the NARRATION below; beats use exact opening words instead of cue numbers.")
    supplied = {Path(f).stem: f"refs/{f}" for f in studio.find_supplied_refs(pdir)}
    if not plan["allow_refs"]:
        supplied = {}
    animation_note = ep._animation_note(ctx.get("eff", {}), cues)
    if animation_note:
        from . import motion
        last = motion.window_last_cue(cues, ctx["eff"]["animate_seconds"], studio._srt_seconds)
        boundary = next((c["text"] for c in cues if int(c["index"]) == last), "")
        animation_note = animation_note.replace(
            f"cues 1-{last} ONLY", f"the narration from its beginning through: {boundary!r}")
        animation_note = animation_note.replace(
            f"Shots after cue {last}", "Beats beginning after that narration")
    log(f"{len(cues)} cues, {len(narration.split())} words; a beat is asked to stay under "
        f"about {max_words} words ({cap:g}s limit + {tol:.0%} tolerance); "
        + (f"elements.md used" if elements_md else "no elements.md"))
    def build_beats_prompt(files):
        text = beatsmod.prompt(beatsmod.sentences(cues), elements_md, ctx["visual_style"],
                               ctx["bible"], allowed, cap, max_words,
                               animation_note=animation_note, channel_context=channel_context,
                               min_words=min_words)
        dump("beats_prompt", text)
        return text
    kept = (adopt_chats(cfg, pid, transport,
                        {writer, quality_judge} - {None}, log)
            if same_chats else set())
    judge_open = judge_open or (quality_judge in kept)
    reply, _ = _send_in(transport, writer, build_beats_prompt, log,
                        writer in kept, ready=_has_json)
    got = _collect_beats(transport, writer, reply, log, dump, allowed)
    beats, style = got["beats"], got["style"] or ctx["visual_style"]
    plan_meta = beatsmod.metadata(got)
    log(f"{writer}: {len(beats)} beat(s) received")

    prev_faults, same = None, 0
    for rnd in range(1, BEATS_MAX_ROUNDS + 2):
        if should_stop():
            raise StageFailed("Stopped by you.")
        if supplied:
            plan_meta.setdefault("refs", {}).update(supplied)
            for name in supplied:
                plan_meta.get("refPrompts", {}).pop(name, None)
        starts, ranges, faults = beatsmod.check(beats, cues, allowed, cap, tol,
                                              allow_reveal=profile.reveal, profile=profile)
        data, names = beatsmod.build_shotlist(beats, ranges, style, plan_meta, cues)
        if not plan["allow_refs"] and studio.shotlist_uses_refs(data):
            faults.append("References are disabled for this channel: remove refs/refPrompts "
                          "registries and refs on every beat and reveal image.")
        numbers = planning_audit.numerical_report(data, cues, auto=auto_numbers,
                                                  overlays_enabled=renderer_text)
        faults.extend(numbers["faults"])
        pacing = planning_audit.pacing_report(data, cues, profile)
        if not faults:
            try:
                _, loc = ep.shotlist_judge_prompt(
                    cfg, pid, json.dumps(data, ensure_ascii=False, indent=1), [])
                faults = [str(x) for x in (loc or [])]
            except (ep.PromptError, RuntimeError, ValueError) as e:
                log(f"code checks could not run: {e}")
                faults.append(f"Code checks could not run: {e}")
        verdict = None
        judge_unavailable = False
        if not faults and quality_judge:
            if should_stop():
                raise StageFailed("Stopped by you.")
            log(f"round {rnd}: code checks passed; asking {quality_judge} for a quality review")
            judge_note = ("\nReview visual specificity, concrete props, financial comparisons and ONE "
                             "depictable moment per still. Check current channel rules. Automatic numeric "
                             "overlays are already audited by code; do not demand duplicate baked-in text.\n"
                          + json.dumps(numbers, ensure_ascii=False))
            def build_beats_judge(files):
                # None means inline; a list must be populated with the files
                # that the prompt names. _send decides which mode to deliver.
                prompt, _ = ep.shotlist_judge_prompt(
                    cfg, pid, json.dumps(data, ensure_ascii=False, indent=1), files)
                prompt += judge_note
                dump(f"beats_judge_prompt_round{rnd}", prompt)
                return prompt
            dump(f"beats_checks_round{rnd}", json.dumps({
                "round": rnd, "source": source, "pacing": pacing, "numbers": numbers,
                "faults": faults, "status": "awaiting_quality_review"}, ensure_ascii=False, indent=2))
            raw, _ = _send_in(transport, quality_judge, build_beats_judge, log,
                              judge_open, ready=_is_shotlist_verdict)
            dump(f"beats_judge_round{rnd}", raw)
            verdict = studio._parse_json_object(raw, want=("pass", "faults"))
            if not verdict:
                raw = _nudge_judge(transport, quality_judge, log, _is_shotlist_verdict)
                dump(f"beats_judge_round{rnd}_retry", raw)
                verdict = studio._parse_json_object(raw, want=("pass", "faults"))
            if not verdict or not isinstance(verdict.get("faults"), list):
                faults.append("Quality judge returned no usable verdict; retry the review.")
                judge_unavailable = True
            else:
                judge_open = True
                faults.extend(str(f) for f in verdict.get("faults", []))
                weak = _weak_list(verdict)
                ratio = verdict.get("detailed_ratio")
                passed = (verdict.get("pass") is True and not faults
                          and isinstance(ratio, (int, float)) and ratio >= plan["min_align"])
                if not passed:
                    faults.extend(f"{w.get('asset')}: {w.get('reason', '')}; "
                                  + "; ".join(w.get("missing") or []) for w in weak)
                    if not faults:
                        faults.append("Quality review did not pass: " + "; ".join(
                            str(x) for x in verdict.get("fixes", [])))
        report = {"round": rnd, "source": source, "pacing": pacing, "numbers": numbers,
                  "faults": faults, "quality_verdict": verdict,
                  "status": "needs_correction" if faults else "checks_passed"}
        dump(f"beats_checks_round{rnd}", json.dumps(report, ensure_ascii=False, indent=2))
        for warning in pacing["warnings"]:
            log("WARNING: " + warning)
        beatsmod.save(pdir, beats, ranges, names, style, plan_meta)
        if judge_unavailable:
            raise StageFailed("Quality judge returned no usable verdict; previous shotlist preserved. "
                              f"See {run_dir} for the full replies.")
        if not faults:
            old = pdir / "shotlist.json"
            if old.exists():
                shutil.copyfile(old, pdir / "shotlist_before_beats.json")
            gap = save_shotlist(cfg, pid, data,
                                f"web chat {writer}: {len(beats)} beats from the script, "
                                f"round {rnd}", advance=True)
            log(f"round {rnd}: no faults - shotlist saved ({len(data['shots'])} shots)"
                + (f"; coverage gap: {gap}" if gap else "; next stage unlocked"))
            dump("beats_result", json.dumps({"status": "accepted" if not gap else "not_advanced",
                                              "round": rnd, "coverage_gap": gap}, indent=2))
            return data
        log(f"round {rnd}: {len(faults)} fault(s): " + " | ".join(f[:140] for f in faults[:3]))
        key = "\n".join(faults)
        same = same + 1 if key == prev_faults else 0
        prev_faults = key
        if same >= 2 or rnd > BEATS_MAX_ROUNDS:
            break
        if verdict is not None and beatsmod.needs_whole_revision(faults, names, beats):
            log(f"round {rnd}: the reviewer's feedback is about the plan as a whole - "
                f"asking {writer} to revise the whole plan")
            revised = None
            try:
                rev = transport.ask(
                    writer,
                    beatsmod.revise_prompt(
                        faults, [str(x) for x in (verdict.get("fixes") or [])], beats, style,
                        plan_meta, allowed, cap, max_words, min_words,
                        channel_context=channel_context + animation_note),
                    (), new_chat=False, ready=_has_json)
                revised = _collect_beats(
                    transport, writer, rev, log,
                    lambda n, txt: dump(f"beats_revise_round{rnd}_{n}", txt), allowed)
            except StageFailed as e:
                log(f"{writer}: no usable revised plan ({e}) - correcting beat by beat instead")
            if revised and revised["beats"]:
                log(f"plan revised: {len(beats)} -> {len(revised['beats'])} beats")
                beats = revised["beats"]
                style = revised["style"] or style
                for key, entries in beatsmod.metadata(revised).items():
                    if entries:
                        plan_meta.setdefault(key, {}).update(entries)
                continue
        msg = beatsmod.fix_prompt(faults, beats, ranges, cues, names, allowed, cap,
                                 plan_meta=plan_meta,
                                 channel_context=channel_context + animation_note)
        got_fix = None
        for attempt in (1, 2):
            dump(f"beats_fix_prompt_round{rnd}_{attempt}", msg)
            fixed = transport.ask(writer, msg,
                                  (), new_chat=False, ready=_has_json)
            dump(f"beats_fix_round{rnd}_{attempt}", fixed)
            got_fix = beatsmod.parse_fix(fixed, allowed)
            if got_fix:
                if not allow_ai_motion:
                    for _, repl in got_fix.get("replace") or []:
                        for b in repl:
                            b.pop("ai_motion", None)
                for n_idx, repl in got_fix.get("replace") or []:
                    if len(repl) == 1 and 1 <= n_idx <= len(beats):
                        orig = beats[n_idx - 1]
                        for meta_k in ("location", "framing", "positions"):
                            if meta_k not in repl[0] and meta_k in orig:
                                repl[0][meta_k] = orig[meta_k]
                try:
                    updated = beatsmod.apply_fix(beats, got_fix)
                except ValueError as e:
                    log(f"fix rejected: {e}")
                    msg = f"Your correction was rejected: {e}\n\n" + msg
                    got_fix = None
                else:
                    break
            else:
                msg = 'Reply with ONLY the {"replace": [...]} JSON object.\n\n' + msg
        if not got_fix:
            log(f"{writer} gave no usable fix")
            break
        before = len(beats)
        beats = updated
        for key, entries in beatsmod.metadata(got_fix).items():
            if entries:
                plan_meta.setdefault(key, {}).update(entries)
            else:
                plan_meta[key] = {}
        if got_fix["style"]:
            style = got_fix["style"]
        log(f"fix applied: {len(got_fix['replace'])} beat(s) replaced, {before} -> {len(beats)} beats")
    dump("beats_result", json.dumps({"status": "failed", "round": rnd,
                                      "last_faults": prev_faults}, ensure_ascii=False, indent=2))
    raise StageFailed(
        f"The beat plan did not pass the code checks. beats.json holds the last try; "
        f"shotlist.json was not changed. Still wrong: {(prev_faults or '')[:300]}")


# ---- storyboard (decide what each shot shows BEFORE any prompt is written) -----------------

STORYBOARD_CONTINUE = (
    "continue - same task. Output ONLY the remaining rows as more entries ({...}, {...}) in a "
    "new ```json block, as text in this chat (no file), starting at the next row after the "
    "last complete one, then close the list and the object with ] }.")
PROMPTS_CONTINUE = (
    "continue - same task. Output ONLY the remaining prompts as more entries ({...}, {...}) "
    "in a new ```json block, as text in this chat (no file), starting at the next n after "
    "the last complete one, then close the list and the object with ] }.")
STORYBOARD_MAX_ROUNDS = 3
STORYBOARD_PROMPT_ROUNDS = 6


def _collect_list(transport, site: str, reply: str, log, dump, name: str, key: str,
                  parse_fn, ident, message: str):
    """What `parse_fn` reads from the reply, sending 'continue' only while the
    JSON is really cut off."""
    dump(f"{name}_reply_1", reply)
    body = _json_chunk(reply, True)
    for i in range(MAX_CONTINUES + 1):
        got = parse_fn(body)
        if got:
            return got
        if i == MAX_CONTINUES:
            break
        log(f"{site}: no complete {key} list in the reply yet ({len(body):,} characters "
            f"read) - sending 'continue' ({i + 1}/{MAX_CONTINUES})")
        ask = message if "{" in body else (
            BIBLE_MESSAGE if _ASKS_FOR_BIBLE.search(body) else PASTE_MESSAGE)
        reply = transport.ask(site, ask, (), new_chat=False, ready=_has_json)
        dump(f"{name}_reply_{i + 2}", reply)
        body = sbmod.join_continuation(body, _json_chunk(reply, False), key, ident)
    raise StageFailed(f"{site} never gave a readable {key} list ({len(body):,} characters "
                      f"read). The raw replies are in the production's webchat_debug folder.")


def _storyboard_inputs(cfg, pid: int):
    ctx = ep._context(cfg, pid)
    plan = ep._plan_inputs(cfg, pid, ctx)
    profile = plan["profile"]
    cap, tol = plan["max_hold"], profile.max_hold_tol
    allowed = list(profile.allowed or briefs.MOTION_CODES)
    return ctx, plan, profile, cap, tol, allowed


def _storyboard_parts(cfg, pid: int):
    """Everything the pass-1 storyboard prompt is built from (shared by the web-chat
    run and the copy-for-an-external-LLM button, so both send the same prompt)."""
    from . import elements
    ctx, plan, profile, cap, tol, allowed = _storyboard_inputs(cfg, pid)
    cues, pdir = plan["cues"], ctx["pdir"]
    narration = "\n".join(c["text"] for c in cues)
    max_words = beatsmod.words_per_beat(cap, briefs.split_hold_tol(profile, tol), narration,
                                        plan["total_s"])
    min_hold = getattr(profile, "min_hold", None) or 0
    min_words = (beatsmod.min_words_per_beat(min_hold, narration, plan["total_s"])
                 if min_hold else 0)
    elements_md = elements.load_text(pdir)
    channel_context = ep.storyboard_context(cfg, ctx, plan)
    animation_note = ep._animation_note(ctx.get("eff", {}), cues)
    return (ctx, plan, profile, cap, tol, allowed, cues, pdir, narration, max_words,
            min_words, elements_md, channel_context, animation_note)


def storyboard_prompt_text(cfg, pid: int) -> str:
    """The exact pass-1 prompt, for copying into an external LLM. No chat, no job."""
    (ctx, plan, profile, cap, tol, allowed, cues, pdir, narration, max_words,
     min_words, elements_md, channel_context, animation_note) = _storyboard_parts(cfg, pid)
    return sbmod.prompt(beatsmod.sentences(cues), elements_md, ctx["visual_style"],
                        ctx["bible"], allowed, cap, max_words,
                        channel_context=channel_context, min_words=min_words,
                        animation_note=animation_note,
                        min_hold_s=getattr(profile, "min_hold", None) or 0,
                        timing=plan.get("narration") or "")


def run_storyboard(cfg, pid: int, transport, writer: str = "zai",
                   log: Callable[[str], None] = print,
                   should_stop: Callable[[], bool] = lambda: False,
                   same_chats: bool = False) -> dict:
    """Pass 1: the writer returns storyboard ROWS (who, where, status, action; no
    prompt). The app finds each row's cue range, runs the checks and saves
    storyboard.json as an unapproved draft. shotlist.json is never touched."""
    ctx, plan, profile, cap, tol, allowed, cues, pdir, narration, max_words, \
        min_words, elements_md, channel_context, animation_note = _storyboard_parts(cfg, pid)

    def dump(name: str, text: str) -> None:
        _dump(cfg, pid, name, text)

    log(f"{len(cues)} cues, {len(narration.split())} words; a row is asked to stay under "
        f"about {max_words} words ({cap:g}s limit); "
        + ("elements.md used" if elements_md else "no elements.md"))

    def build(files):
        text = sbmod.prompt(beatsmod.sentences(cues), elements_md, ctx["visual_style"],
                            ctx["bible"], allowed, cap, max_words,
                            channel_context=channel_context, min_words=min_words,
                            animation_note=animation_note,
                            min_hold_s=getattr(profile, "min_hold", None) or 0,
                        timing=plan.get("narration") or "")
        dump("storyboard_prompt", text)
        return text

    kept = adopt_chats(cfg, pid, transport, {writer}, log) if same_chats else set()
    reply, _ = _send_in(transport, writer, build, log, writer in kept, ready=_has_json)
    parse_rows = lambda body: sbmod.parse(body, allowed)
    got = _collect_list(transport, writer, reply, log, dump, "storyboard", "rows",
                        parse_rows, sbmod.row_ident, STORYBOARD_CONTINUE)
    rows = got["rows"]
    log(f"{writer}: {len(rows)} row(s) received")
    for rnd in range(1, STORYBOARD_MAX_ROUNDS + 1):
        if should_stop():
            raise StageFailed("Stopped by you.")
        starts, ranges, faults, warnings = sbmod.check_rows(
            rows, cues, allowed, cap, tol, profile=profile, allow_reveal=profile.reveal)
        log(f"round {rnd}: {len(faults)} fault(s), {len(warnings)} warning(s)")
        if not faults or rnd == STORYBOARD_MAX_ROUNDS:
            break
        reply = transport.ask(writer, sbmod.fix_prompt(faults, rows), (), new_chat=False,
                              ready=_has_json)
        try:
            fixed = _collect_list(transport, writer, reply, log, dump, f"storyboard_fix{rnd}",
                                  "rows", parse_rows, sbmod.row_ident, STORYBOARD_CONTINUE)
        except StageFailed as e:
            log(f"no usable correction ({e}) - keeping the rows as they are")
            break
        rows = fixed["rows"]
    old = sbmod.path(pdir)
    if old.is_file():
        shutil.copyfile(old, pdir / "storyboard_before.json")
    data = sbmod.save(pdir, rows, ranges, ctx["visual_style"], faults, warnings, approved=False)
    log(f"storyboard.json saved ({len(rows)} rows, not approved)"
        + (f"; {len(faults)} fault(s) must be fixed on the page before you can approve"
           if faults else "; read it on the page, edit what you want, then approve"))
    return data


def register_refs(plan_meta: dict, supplied: dict, used) -> None:
    """The shotlist's reference registry: only references some image attaches. A supplied
    image the story merely suggests (OBJ_ITEM next to a generated OBJ_ITEM_ALT) stays out,
    and a leftover entry from an earlier plan that no row uses any more is dropped."""
    used = set(used)
    refs = plan_meta.setdefault("refs", {})
    for name, path in supplied.items():
        if name in used:
            refs[name] = path
            plan_meta.get("refPrompts", {}).pop(name, None)
    for name in [n for n in refs if n not in used]:
        refs.pop(name, None)
        plan_meta.get("refPrompts", {}).pop(name, None)


PROMPT_CANDIDATE_FILE = "storyboard_prompts_candidate.json"


def _save_prompt_candidate(path: Path, fingerprint: str, by_n: dict, plan_meta: dict) -> None:
    """The writer's prompts, kept so a retry after an unusable review does not ask the
    writer for all of them again."""
    path.write_text(json.dumps({"fingerprint": fingerprint,
                                "by_n": {str(n): v for n, v in by_n.items()},
                                "plan_meta": plan_meta}, ensure_ascii=False, indent=1),
                    encoding="utf-8")


def _load_prompt_candidate(path: Path, fingerprint: str) -> dict | None:
    """The saved candidate when it was written for exactly these approved rows, style and
    references; anything else (a changed storyboard, a damaged file) is ignored."""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        if d.get("fingerprint") != fingerprint:
            return None
        by_n = {int(n): v for n, v in (d.get("by_n") or {}).items() if isinstance(v, dict)}
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return {"by_n": by_n, "plan_meta": d.get("plan_meta") or {}} if by_n else None


def run_storyboard_prompts(cfg, pid: int, transport, writer: str = "zai",
                           log: Callable[[str], None] = print,
                           should_stop: Callable[[], bool] = lambda: False,
                           same_chats: bool = False, prompt_judge: str | None = None) -> dict:
    """Pass 2: prompts for an APPROVED storyboard only. The casting, place, status
    and action of every row are fixed; faults go back to the writer as per-row
    prompt corrections. shotlist.json is written only when the checks pass.

    `prompt_judge` (a chat site, or None for no review): after the code checks pass, a second
    chat reviews who does what, who owns what and continuity against the narration. An
    unusable verdict holds the candidate (saved for a retry, reused without asking the writer
    again) and leaves the active shotlist untouched."""
    from . import planning_audit
    ctx, plan, profile, cap, tol, allowed = _storyboard_inputs(cfg, pid)
    cues, pdir = plan["cues"], ctx["pdir"]
    sb = sbmod.load(pdir)
    if not sb or not sb.get("approved"):
        raise StageFailed("Approve the storyboard first; prompts are only written from an "
                          "approved storyboard.")
    rows = [dict(r) for r in sb["rows"]]
    starts, ranges, faults, _w = sbmod.check_rows(
        rows, cues, allowed, cap, tol, profile=profile, allow_reveal=profile.reveal)
    if faults:
        raise StageFailed("The approved storyboard no longer fits the subtitles: "
                          + " | ".join(sbmod.relabel(f, sbmod.row_ids(rows)) for f in faults[:3])
                          + ". Open the storyboard, fix it and approve again.")
    style = (sb.get("style") or ctx["visual_style"] or "").strip()
    auto_numbers, renderer_text = planning_audit.number_mode(cfg, ctx)

    def dump(name: str, text: str) -> None:
        _dump(cfg, pid, name, text)

    # references: what the production already has, plus the supplied ones
    old_path = pdir / "shotlist.json"
    old = {}
    if old_path.is_file():
        try:
            old = json.loads(old_path.read_text(encoding="utf-8"))
        except ValueError:
            old = {}
    plan_meta: dict = {}
    for k in ("refs", "refPrompts"):
        if isinstance(old.get(k), dict):
            plan_meta[k] = dict(old[k])
    supplied = ({Path(f).stem: f"refs/{f}" for f in studio.find_supplied_refs(pdir)}
                if plan["allow_refs"] else {})
    refs_note, ref_budget = "", 0
    disk_needed: dict = {}
    have = sorted(set(plan_meta.get("refs", {})) | set(supplied))
    library = sbmod.library_refs(pdir) if plan["allow_refs"] else {}
    characters = sbmod.sync_characters(rows, sb.get("characters"), known=have, library=library)
    locations = sbmod.sync_locations(rows, sb.get("locations"), library=library)
    objects = sbmod.sync_objects(rows, sb.get("objects"), library=library)
    # the references of every row are decided by the reviewed maps, not by the writer
    row_refs = [sbmod.expected_refs(r, characters, locations, objects, sb.get("ref_versions"))
                if plan["allow_refs"] else []
                for r in rows]
    if plan["allow_refs"]:
        ref_budget = max(200, studio.FLOWBATCH_MAX_PROMPT_CHARS - (len(style) + 1 if style else 0))
        needed = sorted({x for rr in row_refs for x in rr})
        # every image on disk counts as provided, not only this story's active ones: a row
        # that maps to an object image from the library must not be generated a second time
        on_disk = {Path(f).stem: f"refs/{f}" for f in studio.find_supplied_refs(pdir, active_only=False)}
        disk_needed = {n: on_disk[n] for n in needed if n in on_disk and n not in supplied}
        provided = set(supplied) | set(on_disk) | {n for n, v in plan_meta.get("refs", {}).items()
                                                   if isinstance(v, str) and v.strip()}
        todo = [x for x in needed if x not in provided]
        if len(todo) > studio.REFS_ON_THE_FLY_CAP:
            sbmod.set_prompt_faults(pdir, [f"{len(todo)} new references are needed and the cap "
                                           f"is {studio.REFS_ON_THE_FLY_CAP}: {', '.join(todo)}"])
            raise StageFailed(
                f"The reviewed character and place maps need {len(todo)} new references and "
                f"the cap is {studio.REFS_ON_THE_FLY_CAP}. Nothing was sent to the writer. Open "
                f"the storyboard, merge places (same BG_ name) or clear references you do not "
                f"need, and approve again. New references: {', '.join(todo)}.")
        refs_note = ("REFERENCES ARE DECIDED. Each row below carries its `refs`: the app "
                     "attaches exactly those to the image, so the prompt must show those people "
                     "and that place and no other reference. Existing files: "
                     + (", ".join(sorted(supplied)) or "none")
                     + ". Declare in top-level \"refs\" (name: null) AND write a `refPrompts` "
                       "entry for every one of these that has no file: "
                     + (", ".join(todo) or "none")
                     + ". A CH_ prompt describes the person alone on a plain neutral "
                       "background; a BG_ prompt describes the empty location with its own "
                       "furniture and no people; an OBJ_ prompt describes the single object "
                       "alone, empty, on a plain background. Do not invent other references.")
    else:
        refs_note = "References are disabled for this channel: omit `refs` everywhere."

    def final_refs(by_n, n):
        """What image n really attaches: the decided refs, then any OBJ_ the writer added
        (never twice - FlowBatch refuses a duplicate reference)."""
        if not plan["allow_refs"]:
            return []
        out = list(row_refs[n - 1])
        for x in ((by_n.get(n) or {}).get("refs") or []):
            if str(x).startswith("OBJ_") and str(x) not in out:
                out.append(str(x))
        return out

    def merged_beats(by_n):
        out = []
        for n, r in enumerate(rows, 1):
            b = dict(r)
            b["prompt"] = (by_n.get(n) or {}).get("prompt", "")
            b["refs"] = final_refs(by_n, n)
            if not b["refs"]:
                b.pop("refs")
            b["note"] = sbmod.note_for(r)
            cont = (by_n.get(n) or {}).get("continues")
            if cont and 1 <= int(cont) < n:
                b["continues"] = names[int(cont) - 1]   # asset file of the earlier row
            out.append(b)
        return out

    names = beatsmod.build_shotlist(
        [dict(r, prompt="x") for r in rows], ranges, style, None, cues)[1]
    by_n: dict[int, dict] = {}

    def build(files):
        text = sbmod.prompts_prompt(
            rows, ranges, cues, style, ctx["bible"],
            channel_context=ep.prompt_writer_context(
                cfg, ctx, plan, "The storyboard rows below are approved; write their prompts."),
            refs_note=refs_note, ref_budget=ref_budget, row_refs=row_refs,
            ref_defs=plan_meta.get("refPrompts"))
        dump("storyboard_prompts_prompt", text)
        return text

    parse_p = lambda body: (lambda r: r if r[0] else None)(sbmod.parse_prompts(body))
    cand_path = pdir / PROMPT_CANDIDATE_FILE
    # a saved candidate is reused only while everything it was written from is the same: the
    # rows (with every note), the narration under each row, the style, the bible, the
    # references of each row and what each reference shows, and the review setting
    row_narr = [" ".join(c["text"] for c in cues
                         if ranges[i][0] <= int(c["index"]) <= ranges[i][1])
                for i in range(len(rows))]
    fingerprint = sbmod.prompt_fingerprint(
        rows, row_narr, style, row_refs, plan_meta.get("refPrompts"), ctx["bible"],
        prompt_judge or "")
    saved = _load_prompt_candidate(cand_path, fingerprint) if prompt_judge else None
    if saved:
        by_n.update(saved["by_n"])
        for k, v in (saved.get("plan_meta") or {}).items():
            if isinstance(v, dict) and v:
                plan_meta.setdefault(k, {}).update(v)
        log(f"reusing the saved candidate ({len(by_n)} prompt(s)): the writer is not asked "
            "again; only the review runs")
    else:
        kept = adopt_chats(cfg, pid, transport, {writer}, log) if same_chats else set()
        reply, _ = _send_in(transport, writer, build, log, writer in kept, ready=_has_json)
        got, meta = _collect_list(transport, writer, reply, log, dump, "storyboard_prompts",
                                  "prompts", parse_p, sbmod.prompt_ident, PROMPTS_CONTINUE)
        by_n.update(got)
        for k, v in (meta or {}).items():
            if v:
                plan_meta.setdefault(k, {}).update(v)
        log(f"{writer}: {len(by_n)} prompt(s) of {len(rows)} received")
    judge_open = False
    # Contradiction flags live apart from the prompts: a repair round replaces a row's
    # entry in by_n, and a reply that leaves `flag` out must not clear what was reported.
    flags_by_n: dict = {}

    def keep_flags(items):
        for n_, v_ in sorted(items.items()):
            if v_.get("flag") and flags_by_n.get(n_) != v_["flag"]:
                flags_by_n[n_] = v_["flag"]
                log(f"{writer}: row {n_} flagged - {v_['flag']}")
    keep_flags(by_n)
    prev_faults, same = None, 0
    for rnd in range(1, STORYBOARD_PROMPT_ROUNDS + 2):
        if should_stop():
            raise StageFailed("Stopped by you.")
        if plan["allow_refs"]:
            register_refs(plan_meta, {**supplied, **disk_needed},
                          {x for n in range(1, len(rows) + 1) for x in final_refs(by_n, n)})
        for n, r in enumerate(rows, 1):             # a declared device orientation the writer left out
            if (by_n.get(n) or {}).get("prompt"):
                by_n[n]["prompt"] = sbmod.add_declared_states(by_n[n]["prompt"], r)
        if plan["allow_refs"]:
            for n, r in enumerate(rows, 1):         # write each ref's name after its subject
                if (by_n.get(n) or {}).get("prompt"):
                    by_n[n]["prompt"] = sbmod.name_refs(
                        by_n[n]["prompt"], r, final_refs(by_n, n), characters, locations, objects)
        faults = sbmod.consistency_faults(
            rows, names, by_n, characters,
            [final_refs(by_n, n) for n in range(1, len(rows) + 1)] if plan["allow_refs"] else None)
        # what the approved rows declare (sides, counts, props, people on screens) against what
        # the prompts say and against the rows around them
        faults += sbmod.context_faults(
            rows, names, by_n, characters, objects if plan["allow_refs"] else None,
            [final_refs(by_n, n) for n in range(1, len(rows) + 1)] if plan["allow_refs"] else None,
            style)
        if plan["allow_refs"]:
            faults += sbmod.version_faults(rows, names, characters, sb.get("ref_versions"))
            faults += sbmod.record_faults(rows, names, by_n, characters,
                                          sb.get("ref_versions"), locations, style)
        beats = merged_beats(by_n)
        data, _ = beatsmod.build_shotlist(beats, ranges, style, plan_meta, cues)
        if plan["allow_refs"]:
            data["characters"] = {k: v for k, v in characters.items() if v}
            data["locations"] = {k: v for k, v in locations.items() if v}
            data["objects"] = {k: v for k, v in objects.items() if v}
        if not plan["allow_refs"] and studio.shotlist_uses_refs(data):
            faults.append("References are disabled for this channel: remove refs/refPrompts "
                          "registries and refs on every image.")
        if not faults:
            numbers = planning_audit.numerical_report(
                data, cues, auto=auto_numbers, overlays_enabled=renderer_text)
            faults.extend(numbers["faults"])
            try:
                _, loc = ep.shotlist_judge_prompt(
                    cfg, pid, json.dumps(data, ensure_ascii=False, indent=1), [])
                faults.extend(str(x) for x in (loc or []))
            except (ep.PromptError, RuntimeError, ValueError) as e:
                faults.append(f"Code checks could not run: {e}")
        if not faults and prompt_judge:
            if should_stop():
                raise StageFailed("Stopped by you.")
            log(f"round {rnd}: code checks passed; asking {prompt_judge} to review who does "
                "what, ownership and continuity")

            def build_review(files):
                text_ = sbmod.prompt_review_prompt(
                    rows, ranges, cues, names, by_n, row_refs if plan["allow_refs"] else None,
                    channel_context=ep.prompt_writer_context(
                        cfg, ctx, plan, "Review the finished prompts for these approved rows."),
                    style=style, bible=ctx["bible"], ref_defs=plan_meta.get("refPrompts"),
                    ref_versions=sb.get("ref_versions"))
                dump(f"storyboard_prompts_judge_prompt_round{rnd}", text_)
                return text_
            try:
                raw, _ = _send_in(transport, prompt_judge, build_review, log, judge_open,
                                  ready=_is_shotlist_verdict)
                dump(f"storyboard_prompts_judge_round{rnd}", raw)
                verdict = studio._parse_json_object(raw, want=("pass", "faults"))
                if not verdict:
                    raw = _nudge_judge(transport, prompt_judge, log, _is_shotlist_verdict)
                    dump(f"storyboard_prompts_judge_round{rnd}_retry", raw)
                    verdict = studio._parse_json_object(raw, want=("pass", "faults"))
            except Exception:
                # the judge chat is unavailable (closed, signed out, stopped): keep the
                # candidate so a retry only repeats the review, then report as usual
                _save_prompt_candidate(cand_path, fingerprint, by_n, plan_meta)
                log(f"{prompt_judge} could not be reached - candidate kept for a retry")
                raise
            jf = sbmod.review_faults(verdict, names) if verdict else []
            # usable = a boolean "pass" and a "faults" list that agree with each other
            usable = (bool(verdict) and isinstance(verdict.get("faults"), list)
                      and isinstance(verdict.get("pass"), bool)
                      and (verdict["pass"] is bool(not jf)))
            if not usable:
                _save_prompt_candidate(cand_path, fingerprint, by_n, plan_meta)
                log(f"{prompt_judge} gave no usable verdict - candidate kept for a retry")
                raise StageFailed(
                    f"The review by {prompt_judge} returned no usable verdict. shotlist.json "
                    f"was not changed; the candidate is saved ({PROMPT_CANDIDATE_FILE}) and a "
                    "retry reuses it without asking the writer again.")
            judge_open = True
            faults.extend(jf)
        if not faults:
            # The writer saw the narration and an approved row disagree. That is the
            # person's call: keep the candidate, show it on the storyboard page and do not
            # replace the active shotlist or advance until each flag is acknowledged
            # (or the row is edited). The approved row is never rewritten.
            ok = {str(a.get("key")) for a in (sbmod.load(pdir) or {}).get("flags_ok") or []}
            rids = sbmod.row_ids(rows)
            flags = [sbmod.make_flag(
                         rids[n - 1], r,
                         " ".join(c["text"] for c in cues
                                  if ranges[n - 1][0] <= int(c["index"]) <= ranges[n - 1][1]),
                         flags_by_n[n])
                     for n, r in enumerate(rows, 1) if flags_by_n.get(n)]
            sbmod.set_prompt_flags(pdir, flags)
            held = [f for f in flags if f["key"] not in ok]
            if held:
                (pdir / "shotlist_flagged_candidate.json").write_text(
                    json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
                log(f"round {rnd}: held - {len(held)} row(s) the writer flagged as "
                    "contradicting the narration: " + "; ".join(f["id"] for f in held[:8])
                    + ". Resolve or acknowledge them on the storyboard page, then run again.")
                raise StageFailed(
                    f"{len(held)} row(s) were flagged by the prompt writer as contradicting "
                    "the narration. shotlist.json was not changed; the candidate is kept in "
                    "shotlist_flagged_candidate.json. Review them on the storyboard page.")
        if not faults:
            if old_path.is_file():
                shutil.copyfile(old_path, pdir / "shotlist_before_storyboard.json")
            gap = save_shotlist(cfg, pid, data,
                                f"web chat {writer}: {len(rows)} prompts from the approved "
                                f"storyboard, round {rnd}", advance=True)
            sb_rows = []
            compiled = {}
            compiled_refs = {}
            compiled_fields = {}
            for r, nm, rr in zip(rows, names, row_refs):
                d = dict(r, asset=nm)
                sb_rows.append(d)
                compiled[nm] = sbmod.row_hash(r)
                compiled_fields[nm] = sbmod.field_hashes(r)
                if plan["allow_refs"]:          # references off: nothing to track
                    compiled_refs[nm] = list(rr)
            sbmod.save(pdir, sb_rows, ranges, style, [], sb.get("warnings") or [],
                       approved=True, compiled=compiled,
                       characters=characters, locations=locations, objects=objects,
                       compiled_refs=compiled_refs, compiled_fields=compiled_fields)
            sbmod.set_prompt_faults(pdir, [])
            (pdir / "shotlist_flagged_candidate.json").unlink(missing_ok=True)
            cand_path.unlink(missing_ok=True)
            log(f"round {rnd}: no faults - shotlist saved ({len(data['shots'])} shots)"
                + (f"; coverage gap: {gap}" if gap else "; next stage unlocked"))
            return data
        log(f"round {rnd}: {len(faults)} fault(s): " + " | ".join(f[:140] for f in faults[:3]))
        # the complete list and the candidate that failed, for inspection
        dump(f"storyboard_prompts_faults_round{rnd}", "\n".join(faults))
        sbmod.set_prompt_faults(pdir, [sbmod.relabel(f, sbmod.row_ids(rows)) for f in faults])
        dump(f"storyboard_prompts_candidate_round{rnd}",
             json.dumps(data, ensure_ascii=False, indent=1))
        key = "\n".join(faults)
        same = same + 1 if key == prev_faults else 0
        prev_faults = key
        if same >= 2 or rnd > STORYBOARD_PROMPT_ROUNDS:
            break
        bad = sorted({n for n, nm in enumerate(names, 1)
                      if any(f.startswith(nm) or nm in f for f in faults)})
        if not bad:
            bad = [n for n in range(1, len(rows) + 1) if n not in by_n] or list(range(1, len(rows) + 1))
        lines = [f"- {f}" for f in faults[:40]]
        asked = [dict(n=n, narration=" ".join(c["text"] for c in cues
                                              if ranges[n - 1][0] <= int(c["index"]) <= ranges[n - 1][1]),
                      who=rows[n - 1]["who"], where=rows[n - 1]["where"],
                      status=rows[n - 1]["status"], action=rows[n - 1]["action"],
                      objects=rows[n - 1].get("objects") or [],
                      type=rows[n - 1].get("type") or "SCN",
                      **{k: rows[n - 1][k] for k in sbmod.TEXT_OPTIONAL + sbmod.LIST_OPTIONAL
                         if rows[n - 1].get(k)},
                      **({"refs": row_refs[n - 1]} if plan["allow_refs"] else {}),
                      prompt=(by_n.get(n) or {}).get("prompt", "")) for n in bad[:60]]
        msg = ("Fix ONLY these rows' prompts. Every field of the rows below except `prompt` is "
               "the APPROVED scene specification and is fixed: keep who, where, objects, status, "
               "action, type, framing, continuity, positions, counts, layout, screens and refs exactly as "
               "given, show every listed "
               "object, write each ref's name after its subject, and change only the prompt "
               "wording. Reply with ONE ```json block: {\"prompts\": [{\"n\": N, \"prompt\": "
               "\"...\", \"refs\": [...]}]} containing ONLY the rows below.\n\nFAULTS:\n"
               + "\n".join(lines) + "\n\nROWS:\n"
               + "\n".join(json.dumps(a, ensure_ascii=False) for a in asked) + "\n")
        if plan["allow_refs"]:      # the same reference definitions the first write was given
            msg += sbmod.ref_definitions_block(
                plan_meta.get("refPrompts"),
                {r_ for n in bad[:60] for r_ in row_refs[n - 1]}) + "\n"
        dump(f"storyboard_prompts_fix_prompt_round{rnd}", msg)
        reply = transport.ask(writer, msg, (), new_chat=False, ready=_has_json)
        try:
            fixed, meta = _collect_list(transport, writer, reply, log, dump,
                                        f"storyboard_prompts_fix{rnd}", "prompts", parse_p,
                                        sbmod.prompt_ident, PROMPTS_CONTINUE)
        except StageFailed as e:
            log(f"no usable correction ({e})")
            break
        # only the rows that were asked about may change, and a ref already defined keeps its
        # definition: a reply that rewrites another row or restates a reference is not applied
        fixed, dropped, meta = sbmod.accept_corrections(
            fixed, bad[:60], meta, plan_meta.get("refPrompts"))
        if dropped:
            log(f"{writer}: ignored the correction for row(s) {dropped} - they were not asked "
                "about, so their prompts stay as they were")
        by_n.update(fixed)
        keep_flags(fixed)
        for k, v in (meta or {}).items():
            if v:
                plan_meta.setdefault(k, {}).update(v)
    raise StageFailed("The prompts did not pass the checks; shotlist.json was not changed. "
                      f"Still wrong: {(prev_faults or '')[:300]}")


def storyboard_job(cfg, pid: int, writer: str, judge: str, log,
                   should_stop: Callable[[], bool] = lambda: False,
                   options: dict | None = None) -> None:
    options = dict(options or {})
    same_chats = bool(options.pop("beats_same_chats", False))
    with web_transport(cfg, log, options) as t:
        log(f"settings: {t.options}")
        t.set_stop(should_stop)
        try:
            run_storyboard(cfg, pid, t, writer, log, should_stop, same_chats=same_chats)
        finally:
            save_chats(cfg, pid, t)


def plan2_job(cfg, pid: int, writer: str, judge: str, log,
              should_stop: Callable[[], bool] = lambda: False,
              options: dict | None = None) -> None:
    """plan2 (breakdown, placement, prompt writer, export) in the web chat of ``writer``.
    Everything lands in <production>\\plan_v2; the production's shotlist.json is not touched."""
    from .plan2 import stage as plan2_stage
    options = dict(options or {})
    same_chats = bool(options.pop("beats_same_chats", False))
    with web_transport(cfg, log, options) as t:
        log(f"settings: {t.options}")
        t.set_stop(should_stop)
        try:
            plan2_stage.run_plan2(cfg, pid, t, writer, log, should_stop, same_chats=same_chats)
        finally:
            save_chats(cfg, pid, t)


def storyboard_prompts_job(cfg, pid: int, writer: str, judge: str, log,
                           should_stop: Callable[[], bool] = lambda: False,
                           options: dict | None = None) -> None:
    options = dict(options or {})
    same_chats = bool(options.pop("beats_same_chats", False))
    review = bool(options.pop("prompt_judge", False))
    with web_transport(cfg, log, options) as t:
        log(f"settings: {t.options}")
        t.set_stop(should_stop)
        try:
            run_storyboard_prompts(cfg, pid, t, writer, log, should_stop, same_chats=same_chats,
                                   prompt_judge=judge if review else None)
        finally:
            save_chats(cfg, pid, t)



def run_lean_shots(cfg, pid: int, transport, writer: str = "zai",
                   log: Callable[[str], None] = print,
                   should_stop: Callable[[], bool] = lambda: False,
                   same_chats: bool = False) -> dict:
    """Lean Stage 5 planner (no brief_template.md): plans directly from
    timestamped narration using the channel's MotionProfile limits, visual
    style, and active refs, enforcing framing variety and L/R screen direction."""
    ctx = ep._context(cfg, pid)
    plan = ep._plan_inputs(cfg, pid, ctx)
    cues, profile, pdir = plan["cues"], plan["profile"], ctx["pdir"]
    cap, tol = plan["max_hold"], profile.max_hold_tol
    allowed = list(profile.allowed or briefs.MOTION_CODES)
    min_hold = getattr(profile, "min_hold", None) or 0.0
    supplied = {Path(f).stem: f"refs/{f}" for f in studio.find_supplied_refs(pdir)}
    if not plan["allow_refs"]:
        supplied = {}
    animation_note = ep._animation_note(ctx.get("eff", {}), cues)
    allow_ai_motion = bool((animation_note or "").strip())
    eff = ctx.get("eff") or {}
    presentation = (eff.get("brief_presentation") or "").strip()
    prod = ctx.get("prod")
    prod_notes = (str(prod["notes"] or "").strip()
                  if prod is not None and "notes" in prod.keys() else "")
    if prod_notes:
        presentation = (presentation + "\n\nPRODUCTION NOTES:\n" + prod_notes).strip()

    def dump(name: str, text: str) -> None:
        _dump(cfg, pid, name, text)

    def build_prompt(_files):
        text = leanshotsmod.prompt(
            cues, ctx["visual_style"], ctx["bible"], allowed, cap,
            min_hold=min_hold, presentation=presentation,
            allow_refs=plan["allow_refs"], supplied_refs=supplied,
            animation_note=animation_note,
            types_spec=getattr(profile, "types", None),
        )
        dump("lean_shots_prompt", text)
        return text

    kept = (adopt_chats(cfg, pid, transport, {writer}, log)
            if same_chats else set())
    reply, _ = _send_in(transport, writer, build_prompt, log,
                        writer in kept, ready=_has_json)
    dump("lean_shots_reply_1", reply)
    body = _json_chunk(reply, True)
    got = None
    for i in range(MAX_CONTINUES + 1):
        got = leanshotsmod.parse(body, allowed, allow_ai_motion=allow_ai_motion)
        if got:
            break
        if i == MAX_CONTINUES:
            break
        log(f"{writer}: no complete beats in lean reply yet - sending 'continue' ({i + 1}/{MAX_CONTINUES})")
        chunk = transport.ask(
            writer,
            "continue - same task. Output ONLY the remaining beat objects in ONE ```json block and end with ] }.",
            (), new_chat=False, ready=_has_json,
        )
        dump(f"lean_shots_reply_{i + 2}", chunk)
        body = leanshotsmod.join_continuation(body, _json_chunk(chunk, False))
    if not got:
        raise StageFailed(f"{writer} returned no usable beats JSON for lean shots.")

    beats, style = got["beats"], got["style"] or ctx["visual_style"]
    plan_meta = beatsmod.metadata(got)
    log(f"{writer}: {len(beats)} lean beat(s) received")

    prev_faults, same = None, 0
    for rnd in range(1, BEATS_MAX_ROUNDS + 2):
        if should_stop():
            raise StageFailed("Stopped by you.")
        if supplied:
            plan_meta.setdefault("refs", {}).update(supplied)
            for name in supplied:
                plan_meta.get("refPrompts", {}).pop(name, None)
        starts, ranges, faults = leanshotsmod.check(
            beats, cues, allowed, cap, tol,
            allow_reveal=profile.reveal, profile=profile, plan_meta=plan_meta,
        )
        data, names = beatsmod.build_shotlist(beats, ranges, style, plan_meta, cues)
        if not plan["allow_refs"] and studio.shotlist_uses_refs(data):
            faults.append("References are disabled for this channel: remove refs/refPrompts.")
        if not faults:
            try:
                _, loc = ep.shotlist_judge_prompt(
                    cfg, pid, json.dumps(data, ensure_ascii=False, indent=1), []
                )
                faults.extend(str(x) for x in (loc or []))
            except (ep.PromptError, RuntimeError, ValueError) as e:
                log(f"code checks could not run: {e}")
                faults.append(f"Code checks could not run: {e}")
        beatsmod.save(pdir, beats, ranges, names, style, plan_meta)
        if not faults:
            old = pdir / "shotlist.json"
            if old.exists():
                shutil.copyfile(old, pdir / "shotlist_before_lean.json")
            gap = save_shotlist(
                cfg, pid, data,
                f"web chat {writer}: {len(beats)} lean beats (no brief), round {rnd}",
                advance=True,
            )
            log(f"round {rnd}: no faults - shotlist saved ({len(data['shots'])} shots)"
                + (f"; coverage gap: {gap}" if gap else "; next stage unlocked"))
            return data
        log(f"round {rnd}: {len(faults)} fault(s): " + " | ".join(f[:140] for f in faults[:3]))
        key = "\n".join(faults)
        same = same + 1 if key == prev_faults else 0
        prev_faults = key
        if same >= 2 or rnd > BEATS_MAX_ROUNDS:
            break
        # Cap faults per round so the writer's replace JSON stays under output limits
        batch_faults = faults[:12]
        msg = beatsmod.fix_prompt(batch_faults, beats, ranges, cues, names, allowed, cap,
                                 plan_meta=plan_meta, channel_context=animation_note)
        msg += '\nKeep "location", "framing", and "positions" on every beat.'
        if not allow_ai_motion:
            msg = re.sub(
                r'For opening beats include "ai_motion":[^.]*\. Keep existing ai_motion when fixing another field\. ',
                'Do NOT include "ai_motion" (animated opening is turned off). ',
                msg,
            )
        got_fix = None
        for attempt in (1, 2):
            dump(f"lean_shots_fix_prompt_round{rnd}_{attempt}", msg)
            fixed = transport.ask(writer, msg, (), new_chat=False, ready=_has_json)
            dump(f"lean_shots_fix_round{rnd}_{attempt}", fixed)
            got_fix = leanshotsmod.parse_fix(fixed, allowed, allow_ai_motion=allow_ai_motion)
            if got_fix:
                if not allow_ai_motion:
                    for _, repl in got_fix.get("replace") or []:
                        for b in repl:
                            b.pop("ai_motion", None)
                for n_idx, repl in got_fix.get("replace") or []:
                    if len(repl) == 1 and 1 <= n_idx <= len(beats):
                        orig = beats[n_idx - 1]
                        for meta_k in ("location", "framing", "positions"):
                            if meta_k not in repl[0] and meta_k in orig:
                                repl[0][meta_k] = orig[meta_k]
                try:
                    updated = beatsmod.apply_fix(beats, got_fix)
                except ValueError as e:
                    msg = f"Your correction was rejected: {e}\n\n" + msg
                    got_fix = None
                else:
                    break
            else:
                msg = 'Reply with ONLY the {"replace": [...]} JSON object.\n\n' + msg
        if not got_fix:
            break
        beats = updated
        for key_m, entries in beatsmod.metadata(got_fix).items():
            if entries:
                plan_meta.setdefault(key_m, {}).update(entries)
        if got_fix["style"]:
            style = got_fix["style"]
    raise StageFailed(
        f"The lean shot plan did not pass checks. beats.json holds the last try; "
        f"shotlist.json was not changed. Still wrong: {(prev_faults or '')[:300]}"
    )


def lean_shots_job(cfg, pid: int, writer: str, judge: str, log,
                   should_stop: Callable[[], bool] = lambda: False,
                   options: dict | None = None) -> None:
    options = dict(options or {})
    same_chats = bool(options.pop("beats_same_chats", False))
    with web_transport(cfg, log, options) as t:
        log(f"settings: {t.options}")
        t.set_stop(should_stop)
        try:
            run_lean_shots(cfg, pid, t, writer, log, should_stop,
                           same_chats=same_chats)
        finally:
            save_chats(cfg, pid, t)


def beats_job(cfg, pid: int, writer: str, judge: str, log,
              should_stop: Callable[[], bool] = lambda: False,
              options: dict | None = None) -> None:
    options = dict(options or {})
    quality = bool(options.pop("beats_quality_judge", False))
    same_chats = bool(options.pop("beats_same_chats", False))
    with web_transport(cfg, log, options) as t:
        log(f"settings: {t.options}")
        t.set_stop(should_stop)
        try:
            run_beats(cfg, pid, t, writer, log, should_stop,
                      quality_judge=judge if quality else None,
                      same_chats=same_chats)
        finally:
            save_chats(cfg, pid, t)



def script_job(cfg, pid: int, writer: str, judge: str, log,
               should_stop: Callable[[], bool] = lambda: False,
               options: dict | None = None) -> None:
    with web_transport(cfg, log, options) as t:
        log(f"settings: {t.options}")
        t.set_stop(should_stop)
        try:
            run_script(cfg, pid, t, writer, judge, log=log,
                       should_stop=should_stop)
        finally:
            save_chats(cfg, pid, t)


def shotlist_job(cfg, pid: int, writer: str, judge: str, log,
                 should_stop: Callable[[], bool] = lambda: False,
                 options: dict | None = None, resume: bool = False,
                 same_chats: bool = True) -> None:
    with web_transport(cfg, log, options) as t:
        log(f"settings: {t.options}")
        t.set_stop(should_stop)
        try:
            run_shotlist(cfg, pid, t, writer, judge, log=log,
                         should_stop=should_stop, resume=resume,
                         same_chats=same_chats)
        finally:
            save_chats(cfg, pid, t)
