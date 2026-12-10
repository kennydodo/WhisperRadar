# plan2 step 3 - references and positioning (SPEC, for approval)

Status: implemented in `whisperradar/plan2/` (sections 12-16 describe what runs; sections 3-8 are the original design, superseded by 13). Branch: `rewrite/shotlist-no-manifest`.
Goal: every shot gets the RIGHT reference for each character, place and object, and every
shot of a place states WHO is in WHICH slot, the same way, every time. Generic: no story,
name, age, outfit or place is hard-coded; all of it is data for the production.

Not in scope: manifest brief (never used), frame review, UI, beat grouping (step 4/5).

## 1. Inputs
- `refs\` folder of the production (supplied images; `CH_` / `BG_` / `OBJ_` naming).
- `refcatalog.py` (existing): `images_in`, `kind_of`, `catalog`, `notes`, aliases, `always`.
  Reused as is. It is the library of what exists and what each image shows.
- `plan_v2/sentences.json` (step 2, done): sentence ids with timing.
- `bible.md` / `style.md`: prose, read by the planner (steps 4-5), never parsed by code.

## 2. Files written (all under `plan_v2/`, never over existing production files)
| file | what | who writes |
|---|---|---|
| `registry.json` | every ref: id, kind, file, description, family, always | code, from `refs\` + refcatalog |
| `stages.json` | OPTIONAL. per family with several variants: which is active from which sentence | planner drafts, you approve |
| `sets.json` | per place: slots, views, layout lock | planner drafts, you approve |
| `casting.json` | per scene: who is in which slot, props and where they are | scene plan (step 4), you approve |

## 3. Registry (code only)
- One entry per file in `refs\`. `kind` from the prefix (`CH_`, `BG_`, `OBJ_`); any other
  prefix = kind `other`, flagged, never an error.
- **Family**: refs that share a base name are variants of one thing (`CH_X`, `CH_X_A`, `CH_X_B`;
  `BG_Y_ROOM`, `BG_Y_ROOM_EMPTY`). A family with one ref is the normal case. The code does not know what a variant means;
  it only groups by name. Meaning comes from `stages.json`.
- Missing file, duplicate stem, or an id used elsewhere but not on disk = a fault listed in the
  report, not a crash.
- Works with no characters at all (presenter-only channels): `always: true` refs are the default cast.

## 4. Variants and state timeline (OPTIONAL)
Most productions have one look per character, place and object. Then there is no
`stages.json` at all and every family resolves to its single ref. Nothing below is needed.

Only when a family has several variants (any reason: age, outfit, injury, season, a place
before/after a change) a timeline says which one is active:
```
stages.json: { "CH_X": [ {"from": 1,  "variant": "CH_X_A", "label": "early look"},
                         {"from": 90, "variant": "CH_X",   "label": "later look"} ] }
```
- `from` is a sentence id. The active variant at sentence n is the last entry with `from <= n`.
  Sticky: it changes only at an explicit entry.
- A scene-scoped override covers flashbacks: `{"scene": "S12", "variant": "CH_X_A"}`
  applies inside that scene only, then the timeline resumes.
- The reason for a variant is never interpreted by code, and age or state words are not written
  into prompts as free text; the picture comes from the variant ref. The label is for humans.
- If a family has several variants and NO timeline, the registry reports it and asks for one
  (a warning, never a guess). A variant used only in one scene can be set in that scene's casting.
- The planner proposes entries from the script's own cues when variants exist; you approve.

## 5. Sets: places, slots, views
```
sets.json: { "BG_Y_CAR": {
   "parent": null,
   "layout_lock": "Keep the interior exactly as the reference shows; no extra seats.",
   "slots": [ {"id":"driver","label":"driver seat"}, {"id":"passenger","label":"front passenger seat"},
              {"id":"back_mid","label":"middle of the back seat"} ],
   "views": [ {"id":"dash_back","label":"from the dashboard looking back",
               "left_to_right": ["passenger","driver"]} ] } }
```
- A **slot** is a named seat, surface or fixed spot. Each place defines its own; the code has
  no list of "seat words".
- A **view** is a named camera position. `left_to_right` says which slots appear left-to-right
  in that view, so image left/right is DERIVED from the view and never written by hand.
  (Fixes a person written "on the left" in one shot and "on the right" in the next.)
- `parent` nests rooms in a place (house -> kitchen). A generic room word attaches to the
  parent the script names; if ambiguous it is flagged, not guessed.
- `layout_lock` is attached by code to EVERY shot of the place, close-ups included.
- Places with no slots (open spaces, abstract scenes) are allowed; position checks skip them.

## 6. Casting per scene
```
casting.json: { "S07": { "place": "BG_Y_KITCHEN", "view": "island_wide",
     "occupants": {"stool_1": "CH_A", "stool_2": "CH_B"},
     "props": [ {"ref": "OBJ_LAPTOP", "at": "island"} ],
     "moves": [ {"at_sentence": 140, "who": "CH_A", "to": "doorway"} ] } }
```
- Family id in `occupants`; the variant comes from the timeline at that sentence, if the family has one.
- Anyone changing slot needs an explicit `moves` entry at a sentence. No entry = they stay.
- Props are available in a place and used only when the scene lists them (no auto-attach).

## 7. What a shot gets (code builds it)
- `refs`: the resolved variant ids for everyone and every prop in the shot, plus the place ref.
- A placement line from the slots and view, e.g.
  "CH_A in the driver seat (right side of frame); CH_B in the front passenger seat (left)."
- The place's `layout_lock`.
- The planner writes only the action phrase; it cannot override placement or refs.

## 8. Checks (code, each with a clear message and the shot/sentence involved)
1. A slot has two occupants, or one person is in two slots.
2. An occupant moved between shots with no `moves` entry.
3. A family has several variants and the timeline gives none for this sentence (skipped when a family has a single ref).
4. A ref id in a shot is not in the registry or not on disk.
5. A shot in a place is missing the `layout_lock` or the placement line.
6. A shot uses a view the place does not define, or a slot not in the place.
7. More refs on a shot than the limit. The tool accepts up to 14; the setting `max_refs_per_shot`
   (default 6, you can raise it) is what the check uses, since shots rarely need many.
8. A prop is used in a scene that does not list it.
Checks 1-3 and 5 are errors; the rest warnings. Output: `plan_v2/ref_report.md`.

## 9. Tests
- Unit tests on synthetic data (no story names).
- Fixture 197 (has variants): 50 registry entries; several families with 2-4 variants and a timeline;
  places with slots (kitchen, car).
- Fixture 93 (no variants): 5 refs, presenter `always`, no stages, no sets, no casting: must run
  clean with the variant and position checks skipped.

## 10. How the planner runs (decided)
The planner is not tied to any model. The Studio has a dropdown to choose the route: WhisperRadar's
webchat with the selected LLM, or a prompt you copy into any other chat (Claude, Gemini, ...) and
paste the reply back. Every route gets the SAME prompt and the SAME parser.
- **Order of work.** The first planner step is the BREAKDOWN of the script into scenes and shot
  units. It reads the script text together with timing from step 2 (each sentence's start, end and
  duration, derived from the SRT). The SRT's own words are never shown. Timing lets it respect the
  channel's hold limits while it breaks the script down. Stages, sets and casting come after it.
- **Self-contained prompts.** Each step has a prompt builder (like `external_prompts.py`) holding
  everything the chat needs: sentences with ids and timing, the registry (ids plus what each ref
  shows), style and bible text, earlier approved results, and the exact JSON shape to return.
- **Both sides check.** The prompt ends with a short self-check list the model must go through
  before replying (every id exists, every sentence covered once, no slot has two people, ...).
  The code then runs the real validator on whatever comes back. Webchat additionally runs a model
  self-review pass; for copy-paste the checklist in the prompt is the equivalent.
- **Tolerant parser, strict validator.** The reply may have code fences or chat text around the
  JSON; the parser extracts it (as `parse_shotlist_output` does), then the validator checks ids,
  sentence coverage, slots and refs.
- **Fix only what is faulty.** A fault names the exact ids (scene, shot, slot, ref). The fix prompt
  contains only those items plus the minimum context, and asks for ONLY those items back. The
  code merges the corrected items into the saved plan and leaves every other item untouched.
- **Size.** Long scripts are planned in chunks (a range of scenes at a time, with the previous
  chunk's approved result as context), since chats limit reply length.
- **Nothing is trusted until it is saved and validated.** A reply that fails validation is never
  written over an approved file.
- **Images are optional input.** Refs are described in words; attaching images is up to you.

## 11. Open questions for you
1. (DECIDED) The planner drafts `stages.json`, `sets.json` and `casting.json` through webchat or
   an external chat (section 10); you approve them.
2. (DECIDED) The image tool takes up to 14 refs; we use a configurable cap, default 6 (check 7).
3. Keep the old `layout` / `positions` / `continuity` fields? Proposal: not used by the new path;
   the export fills them from the new data only if downstream needs them.
4. Master image + crop shots (same layout by construction): in v1 or later? Proposal: later.

## 12. Breakdown (the first planner step; implemented in `plan2/breakdown.py`)
- Input to the chat: the sentences of one chunk (about 60) as `[number] (seconds) text`, the
  registry (ids plus descriptions), style, bible, creator direction, hold limits. No SRT words.
- Reply: `{"scenes":[{"place","summary","status","shots":[{"from","to","action","who","objects"}]}]}`.
  Ids are NOT written by the model: the code numbers scenes `S01..` and shots `S01_01..`.
  A shot is whole sentences only (from..to). `place` is a `BG_` family id or null.
- Code checks: sentence coverage with no gap or overlap, hold limits (a multi-sentence shot over
  the max is an error, a single long sentence is a warning), ids exist and have the right kind,
  an action is present, low-confidence timing warned. Ids are kept exactly as the registry has them
  (there is no family normalisation); the model names the variant that is active in the shot.
- Fix: the fix prompt contains only the faulty shots or scenes (and the sentences they cover).
  The reply `{"fixes":[{"replaces":[ids],"shots":[...]},{"scene":id,...}]}` is merged only if a
  replacement covers exactly the same sentence range; everything else stays untouched.
- Chunks are planned one after another; each later chunk gets a short summary of the earlier ones.
- Result: `plan_v2/breakdown.json` (`approved` stays false until you approve it).

## 13. Simplification (supersedes sections 5, 6 and the separate planner steps for them)
Placement and framing are part of the ONE breakdown reply (section 12). There is no separate
`sets.json` or `casting.json` step and no separate approval for them.
- The reply carries `sets` for places not yet defined: `layout` (one sentence of fixed furniture),
  `slots` (named seats and fixed spots) and `views` (camera angles, each with `left_to_right`).
  Later chunks receive the places already defined and reuse them.
- Every shot carries `framing` (wide | medium | tight), optional `view`, `positions`
  (slot -> person), `moved` (who changed slot) and `who`/`objects`.
- Image left/right is derived by code from the view (`describe_placement`), never written by the model.
- Code checks (errors): a place with people but no set; a slot that does not exist; a person in
  the shot without a slot, or with a slot but not in `who`; a person in two slots; a person
  changing slot without being listed in `moved` (resets per scene); an unknown view; a framing
  other than wide/medium/tight.
- Code checks (warnings): more than 25% of a plan's shots wide (plans of 8 or more shots); tight with
  more than two people; more than five identical framings in a row. A new place needs no wide opening.
- Framing guide given to the planner: WIDE is rare (about one shot in five at most) and only for layout, seating or
  movement the narration needs; MEDIUM is the normal choice for one to three people talking or doing
  something, waist up with objects between them; TIGHT is one subject (a face, hands, an object)
  for a turning point, a strong line, a reaction or a detail the narration points at.
- Still optional: the variant timeline (`stages.json`) for families with several variants.

## 14. New places, seating and the fix loop (added after the 197 test run)
- **Names carry ids.** Before the prompt is built, code puts the registry id after every name
  ("Joe [CH_JOE]"); longest name wins, possessives resolve ("Joe's sedan" -> its object id), a
  first-name alias is tagged only when capitalised. The planner copies ids, it does not guess them.
- **New places.** A scene needs a place when people are shown (error otherwise). The planner may
  propose a place that has no ref yet: an id matching `BG_[A-Z0-9_]+`, not colliding with a registry
  id, with `layout`, `slots`, `views` and `new_ref` (one sentence, at most 450 characters, describing
  the empty place). Export turns it into a ref to generate (`refPrompts[id]`) and a note.
- **Strict set parsing.** `slots` and `views` must be objects; positions in a place with no slots
  are an error. Nothing is silently dropped.
- **Seating variety.** More than 6 shots in a row where at least half the people are in seat slots
  is an error (aim for 4); more than 40% seated overall is a warning. Places without a standing slot
  are exempt. The prompt tells the planner to stand people, vary places and use outside shots.
- **Fix loop.** The fix prompt holds only the faulty items. Reply `{"fixes":[{"replaces":[ids],"shots":[...]},
  {"scene":id,"place":...},{"sets":{...}}]}`. A replacement must cover the same sentence range. When
  a replaced block changes a person's slot for the shots after it, code lists them in `moved` and
  prints a note.

## 15. Export (`plan2/export.py`)
- Cues tile 1..N exactly (a shared cue goes to the sentence that speaks more of it). Asset name
  `{shotid}_{SCN|CU}_{ZI|ZO}.png`; motion tight -> ZI, wide -> ZO, medium alternates, run at most 3.
- Refs: people, then place, then objects, capped at `max_refs` (default 6); objects follow the refs.
  Registry refs map to files; new places get `refPrompts` and no file.
- Draft prompt: framing, place and action always; then positions, camera and (first shot of a scene)
  layout while they fit the budget = Flow limit 2420 - style length - 6.
- Notes (never block): refs dropped by the cap, scenes without place, new places to generate, and
  shots whose action has an amount but no device (skipped when a written prompt exists).

## 16. Prompt-writer pass (`plan2/writer.py`, commands `wprompt`, `wcheck`, `wfix`)
- Groups of whole scenes (about 30 shots). Same loop, same prompt for every route: the prompt holds the
  channel policy, each shot's refs, narration, the figures the narration says and a draft prompt.
  Reply `{"prompts":[{"id","prompt"}]}`; code validates; the fix prompt carries only faulty shots.
- Policy (text in the prompt AND checked by code): no readable text (no quotes, "reading", "labeled");
  a figure (amount, percentage, comma/decimal number, date) only on a visible device screen and only if
  the shot's own narration says it (digits or words match); every shot ref named `Name (ID)` and no
  other id; length within the budget. House numbers and ages are not figures.
- `export` uses the written prompts when `written/group_NN.json` exists, else the draft.
- Policy wording is a compact, channel-neutral copy of briefs.py Sections 7D, 8 and 11A; a channel
  with its own policy would replace `writer.POLICY`.
