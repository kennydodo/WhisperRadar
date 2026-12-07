# Simple mode for the channel settings (plan, not implemented)

Noted 2026-12-07. Implementation is planned for 2026-12-08. Nothing in this file has been built.

## Goal

- Keep every existing setting, but hide most of them behind a **simple mode** switch on the Channels page.
- With simple mode on, the channel form shows as few settings as possible.
- Build a **compact brief** that works well with the storyboard writer and the shotlist stage (same wording and rules, no stale or contradicting lines).

## Decisions so far

- No setting is removed. The others stay in the code, the database and export/import; they are only hidden in simple mode.
- The Planning brief section on the Channels page is numbered 1 to 5. In simple mode only these stay visible:
  - **1. Motion** (which camera moves the planner may use; `brief_motion`).
  - **4. Reveals, text & sound** (reveal shots, text drawn by the renderer, phone / laptop screens, sound effect; `brief_reveal`, `brief_text_overlays`, `brief_device_overlay`, `brief_sfx`).
- Hidden in simple mode:
  - **2. Pacing** (min / max hold, shots allowed below minimum hold, single-cue limit, tolerances).
  - **3. Shot types & host** (scene and close-up limits).
  - **5. Presentation** (presentation starter and the presentation text box).
  - **Auto Run** section (run window, candidate window, producer LLM).
  - **Quality gates** section (script rating and overlap, shotlist alignment, judges).
- Hidden settings keep their stored values and keep applying. Simple mode changes only what the form shows.
- Not mentioned yet: the **Channel type & explainer** section. Decide whether it is hidden too.

## Open questions for tomorrow

1. Where does the simple-mode switch live: per channel, or one global setting?
2. Channel type & explainer: hidden in simple mode or not?
3. Overlays: Cash Instict POV has them off for Production 198. Normally a channel should have the device overlay and text overlays on (both are in section 4, which stays visible). Decide the default for new channels. The shotlist-review skill's overlay rules should apply only when the channel overlay settings are on.
4. Section 2 (pacing) is hidden but still drives planning. Cash Instict POV keeps its current values (12s cap, `zooms_only`, split shots %).
5. Compact brief: check `brief_template_compact.md` against the storyboard writer and shotlist prompts for wording that contradicts them (hold rule, split rule, one moment per shot, refs).

## Where the settings live (from the code)

- Form: `whisperradar/templates/channels.html` (Planning brief section, about lines 474-794).
- Columns and allowed channel fields: `whisperradar/db.py` (about lines 306-312 and 1410-1420).
- Validation for export/import: `whisperradar/channel_io.py` (about lines 34-35).
- Profile built from the channel row: `whisperradar/settings.py` (about lines 930-940), `whisperradar/briefs.py` (`resolve_profile`).
- Consumers: `briefs.py`, `storyboard.py`, `beats.py`, `studio.py`, `webstages.py`, `external_prompts.py`.
- Tests to extend: `tests/test_brief_compact.py`, `tests/test_focused_briefs.py`, `tests/test_device_overlay.py`, `tests/test_text_overlays.py`.

## Rules for the implementation day

- Follow `CLAUDE.md` and `AGENTS.md`: do not modify the inputs of a current render, and do not stop or restart one without explicit authorization.
- Back up each file on the device before writing it, then commit and re-stage to compare.
- Run the full suite and compare with the baseline (46 failing, 664 passing at last count).
- Do not change Production 198 files as part of this.
