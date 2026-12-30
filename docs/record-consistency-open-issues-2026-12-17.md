# Record consistency: what is done and what is still open (2026-12-17)

Shots, reference lists and scene descriptions must come from one approved row. The classic
pipeline (storyboard rows -> prompts) now checks that; plan v2 does not yet.

## Done in the classic pipeline (uncommitted on master when written)
- Place, prop and reference checks with whole-word, specific matching (counter/countersunk,
  calculator/keyboard/door keys, pharmacy/kitchen).
- Person versions: explicit `ref_versions` metadata, one version resolved per row, none guessed
  from names.
- Row field `states` (an object's temporary state, device orientation); one orientation per
  device, checked against the prompt and the channel style.
- Finished prompt against the approved row (`record_faults`): the age given to a person vs the
  attached version, another place of the production, another person's name on an owned object,
  an object in two opposite states or not the row's state. Sitting sides (`positions`) are not
  touched by these.
- Prompt review pass extended (versions, state/orientation, one instruction) without adding a
  model call; the storyboard reviewer compares planner fields with the narration.
- A changed record is not re-approved by the refresh route (`compiled_fields`).
- Correction replies in the prompt stage change only the rows they were asked about.
- Plan v2 adopt runs the checks against the approved classic storyboard.

## Open
1. **Pass-1 whole-storyboard correction path is untouched.** `storyboard.fix_prompt` asks the
   writer for the COMPLETE corrected storyboard and the reply replaces the rows. Nothing in
   code rejects changes to rows that had no fault, or to filenames, cue ranges and motion
   codes. Needed: compare the reply with the previous rows and refuse changes outside the
   rows the faults name.
2. **Plan v2 is not covered.** `plan2/` has uncommitted edits by someone else; its own checks
   (`check_prompt`, `tag_names` regex tagging, stages timeline) do not use `states`,
   `ref_versions` or the record checks. `plan2/run.py` internals are not traced end to end.
3. **Older whole-shotlist fix path** (`studio.shotlist_fix_prompt` / `apply_shotlist_fix`)
   appends images that do not match by file name; it is not known which channels still use it.
4. `name_refs` still tags at the first matching word.
5. Storyboards written before `compiled_fields` keep the old refresh behaviour until prompts
   are written again.
6. The planner cannot fill `versions` (it does not know reference ids); a person sets them on
   the Review page. Orientation and state checks are phrase checks and miss unusual wording.
7. Image review (what the generated picture actually shows) is separate and not covered.
