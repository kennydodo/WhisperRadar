"""Transport-agnostic runner for the unified Flow Director pipeline.

``ask(step_name, prompt) -> reply_text`` works identically across:
  - Web-chat LLMs (z.ai / DeepSeek / ChatGPT)
  - API LLM providers
  - Copy-paste external chats
  - Offline unit test doubles
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .. import studio
from .bible_pass import (
    BIBLE_FILE,
    bible_prompt,
    load_bible,
    parse_bible,
    save_bible,
    validate_bible,
)
from .breakdown import (
    BREAKDOWN_FILE,
    breakdown_prompt,
    chunk_cues,
    merge_chunks,
    parse_breakdown,
)
from .compiler import compile_shotlist
from .gates import check_shotlist, repair_prompt, scorecard
from .policy import ChannelPolicy


@dataclass
class DirectorResult:
    ok: bool
    shotlist: dict
    bible: dict
    scorecard: dict
    faults: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)


def _narration_text(cues: list[dict]) -> str:
    return " ".join(" ".join(str(c.get("text") or "").split()) for c in cues)


def run_director(
    pdir: str | Path,
    cues: list[dict],
    policy: ChannelPolicy,
    ask: Callable[[str, str], str],
    *,
    existing_bible_text: str = "",
    max_chunk_cues: int = 48,
    max_bible_rounds: int = 2,
    max_repair_rounds: int = 2,
    pause_after_bible: bool = False,
    log: Callable[[str], None] | None = None,
) -> DirectorResult:
    """Run Pass 1 (Bible) -> Pass 2 (Chunked SRT Breakdown) -> Pass 3 (Compile) -> Pass 4 (18 Gates)."""
    p = Path(pdir)
    messages: list[str] = []

    def emit(msg: str) -> None:
        messages.append(msg)
        if log:
            log(msg)

    def _dump(step: str, reply_text: str) -> None:
        try:
            dbg = p / "webchat_debug"
            dbg.mkdir(parents=True, exist_ok=True)
            (dbg / f"director_{step}.txt").write_text(str(reply_text or ""), encoding="utf-8")
        except OSError:
            pass

    narration = _narration_text(cues)
    supplied_stems = {Path(x).stem for x in policy.supplied_refs}

    # --- Pass 1: Production Bible ---
    bible = load_bible(p)
    if bible is not None:
        cached_faults = validate_bible(bible, narration, policy)
        if cached_faults:
            emit(
                f"Director Pass 1: cached {BIBLE_FILE} failed validation "
                f"({len(cached_faults)} issue(s)) — regenerating."
            )
            bible = None
    if bible is None:
        emit(f"Director Pass 1: building Production Bible ({len(cues)} cues, style={len(policy.master_style)} chars)...")
        feedback = ""
        last_parsed = None
        last_faults: list[str] = []
        for rnd in range(1, max_bible_rounds + 1):
            bp = bible_prompt(narration, policy, existing_bible=existing_bible_text, feedback=feedback)
            reply = ask(f"bible_r{rnd}", bp)
            _dump(f"bible_r{rnd}", reply)
            parsed = parse_bible(reply, supplied_stems=supplied_stems)
            if not parsed:
                snippet = " ".join(str(reply or "").split())[:160]
                feedback = "Reply was not valid JSON matching the bible schema. Return ONLY a single ```text JSON block."
                emit(f"  bible round {rnd}: unparseable JSON ({len(str(reply or ''))} chars: {snippet!r}), retrying...")
                continue
            bfaults = validate_bible(parsed, narration, policy)
            last_parsed = parsed
            last_faults = bfaults
            if not bfaults:
                bible = parsed
                emit(
                    f"  bible clean: {len(bible.get('characters') or {})} characters, "
                    f"{len(bible.get('locations') or {})} locations, "
                    f"{len(bible.get('objects') or {})} objects"
                )
                break
            emit(f"  bible round {rnd}: {len(bfaults)} issue(s) — {'; '.join(bfaults[:3])}")
            feedback = "\n".join(f"- {f}" for f in bfaults)
        if bible is None:
            if last_parsed is not None:
                (p / "production_bible_failed.json").write_text(
                    json.dumps({"faults": last_faults, "bible": last_parsed}, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                if pause_after_bible:
                    return DirectorResult(
                        ok=False,
                        shotlist={},
                        bible=last_parsed,
                        scorecard={"paused_after": "bible", "fault_count": len(last_faults)},
                        faults=last_faults,
                        log=messages,
                    )
                raise RuntimeError(
                    f"Flow Director Pass 1 failed validation ({len(last_faults)} fault(s)): "
                    + "; ".join(last_faults[:4])
                )
            raise RuntimeError("Flow Director Pass 1 failed: could not parse Production Bible JSON.")
        save_bible(p, bible)
        if pause_after_bible:
            return DirectorResult(
                ok=True,
                shotlist={},
                bible=bible,
                scorecard={"paused_after": "bible"},
                faults=[],
                log=messages,
            )
    else:
        emit(
            f"Director Pass 1: reusing validated {BIBLE_FILE} "
            f"({len(bible.get('characters') or {})} CH, {len(bible.get('locations') or {})} BG)."
        )

    # --- Pass 2: Chunked SRT-Exact Directing Breakdown ---
    chunks = chunk_cues(cues, max_cues=max_chunk_cues)
    emit(f"Director Pass 2: breaking down {len(cues)} cues across {len(chunks)} chunk(s)...")
    all_chunk_shots: list[list[dict]] = []
    running_scene = 1
    prev_summary = ""
    # Accumulated scene occupancy per (scene, location): survives solo close-ups at chunk ends.
    scene_participants: dict[tuple[int, str], dict[str, str]] = {}
    for idx, ch in enumerate(chunks, 1):
        prompt_text = breakdown_prompt(
            ch, bible, policy,
            chunk_idx=idx, total_chunks=len(chunks),
            previous_summary=prev_summary,
            running_scene=running_scene,
        )
        reply = ask(f"chunk_{idx:02d}", prompt_text)
        _dump(f"chunk_{idx:02d}", reply)
        shots = parse_breakdown(reply, default_scene=running_scene, policy=policy)
        if not shots:
            emit(f"  chunk {idx}/{len(chunks)}: unreadable JSON, retrying once...")
            reply = ask(f"chunk_{idx:02d}_retry", prompt_text + "\nReturn valid JSON {\"shots\": [...]} only.")
            _dump(f"chunk_{idx:02d}_retry", reply)
            shots = parse_breakdown(reply, default_scene=running_scene, policy=policy)
        if not shots:
            raise RuntimeError(f"Flow Director Pass 2 failed: chunk {idx} returned no valid shots.")
        all_chunk_shots.append(shots)
        for sh in shots:
            sk = (int(sh.get("scene") or 1), str(sh.get("location") or ""))
            if not sk[1]:
                continue
            cast_map = scene_participants.setdefault(sk, {})
            for cid in (sh.get("scene_cast") or []):
                cast_map.setdefault(cid, "unspecified")
            for cid in (sh.get("entries") or []):
                cast_map.setdefault(cid, "unspecified")
            for b in (sh.get("blocking") or []):
                if isinstance(b, dict) and b.get("id"):
                    cast_map[b["id"]] = b.get("side") or cast_map.get(b["id"], "unspecified")
            for cid in (sh.get("exits") or []):
                cast_map.pop(cid, None)
        last = shots[-1]
        running_scene = last["scene"]
        last_sk = (int(last.get("scene") or 1), str(last.get("location") or ""))
        cast_map = scene_participants.get(last_sk, {})
        active_participants = ", ".join(
            f"{cid} ({side})" for cid, side in cast_map.items()
        )
        last_visible = ", ".join(
            f"{b['id']} ({b.get('side') or 'unspecified'})"
            for b in (last.get("blocking") or [])
            if isinstance(b, dict) and b.get("id")
        )
        prev_summary = (
            f"Last shot ended at cues {last['cues']} in scene {last['scene']} "
            f"at {last.get('location')} ({last.get('camera_setup')}): {last.get('action')}"
            + (
                f"\nACTIVE SCENE PARTICIPANTS (remain in scene_cast until an explicit exit; "
                f"may be in blocking OR offscreen per camera angle): {active_participants}"
                if active_participants else ""
            )
            + (f"\nLAST SHOT VISIBLE: {last_visible}" if last_visible else "")
        )
        emit(f"  chunk {idx}/{len(chunks)}: {len(shots)} shots planned")

    merged = merge_chunks(all_chunk_shots)
    (p / BREAKDOWN_FILE).write_text(
        json.dumps({"shots": merged}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    # --- Pass 3 & Pass 4: Compile + 18 Gates + targeted micro-repair ---
    shotlist = compile_shotlist(merged, bible, policy, cues=cues)
    faults = check_shotlist(shotlist, cues, policy, bible=bible)
    for rnd in range(1, max_repair_rounds + 1):
        if not faults:
            break
        emit(f"Director Pass 4 (round {rnd}): {len(faults)} fault(s) — requesting micro-repair...")
        flagged_assets = {}
        for s_comp, s_raw in zip(shotlist["shots"], merged):
            asset = s_comp["asset"]
            if any(asset in f for f in faults):
                flagged_assets[asset] = s_raw
        if not flagged_assets:
            break
        rp = repair_prompt(faults, flagged_assets, cues, policy)
        r_reply = ask(f"repair_{rnd}", rp)
        repaired = parse_breakdown(r_reply, policy=policy)
        if repaired:
            by_cues = {s["cues"]: s for s in repaired}
            merged = [by_cues.get(s["cues"], s) for s in merged]
            shotlist = compile_shotlist(merged, bible, policy, cues=cues)
            faults = check_shotlist(shotlist, cues, policy, bible=bible)

    sc = scorecard(shotlist, cues, policy, bible=bible)
    emit(
        f"Director complete: {sc['shots']} shots, style+prompt max {sc['max_total_chars']}/{sc['flow_limit']}, "
        f"max hold {sc['max_hold_s']}s, ZI/ZO {sc['zi_count']}/{sc['zo_count']}, "
        f"opening 60s: {sc['opening_shots']} shots, {sc['fault_count']} fault(s)."
    )
    return DirectorResult(
        ok=(len(faults) == 0),
        shotlist=shotlist,
        bible=bible,
        scorecard=sc,
        faults=faults,
        log=messages,
    )
