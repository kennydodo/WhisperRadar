# Script pipeline (saved from Opus 5.5 suggestion, for the scripting phase)

Good scripts come from a multi-step writing process, not one big prompt. Asking an AI for "write a 30-minute script" in one go gives generic, repetitive text. The app should work like a writers' room: research, outline, draft, critique, rewrite, polish.

## 1. The script pipeline

| Step | What happens | Output |
|---|---|---|
| 1. Brief | Topic, audience, goal, tone, length, your opinion or angle | brief.json |
| 2. Research | The AI lists facts, studies, examples, stories, counterarguments and common myths. You tick the ones to use. Optionally paste your own notes or sources. | research.json |
| 3. Angle and hook | 5 angles x 3 hooks each, scored by the AI. You pick one. | Chosen angle and hook |
| 4. Beat outline | Chapters, then beats inside each chapter (point, example, story, transition, open loop). Each chapter gets a word budget. | outline.json |
| 5. Draft | One chapter at a time, written from the beats | chapter_XX_draft.md |
| 6. Critique | A different AI scores the draft against a checklist (section 3) and lists specific problems | critique.json |
| 7. Rewrite | The writer AI fixes only the listed problems | chapter_XX_v2.md |
| 8. Spoken polish | Rewritten for the ear: short sentences, natural rhythm, no hard-to-say phrases | chapter_XX_final.md |
| 9. Voice-ready pass | Numbers, abbreviations and symbols written out ("2026" -> "twenty twenty-six"), with pause marks | TTS-ready text |
| 10. Your edit and lock | You edit inline, then lock the script for audio | Locked script |

## 2. Keeping a long script coherent

A "story memory" is sent with every chapter request:

- One-paragraph summary of each finished chapter
- Facts, examples and stories already used, so nothing repeats
- Open loops: opened in which chapter, and closed where
- Recurring characters, names and metaphors
- Remaining word budget

## 3. Quality checklist (scored 1-10 by the critic AI)

- Hook: does the first 15 seconds create curiosity or tension?
- Clarity: one idea per sentence, simple words
- Specificity: concrete examples rather than vague claims
- Story: at least one mini story or scenario per chapter
- Retention: re-hooks every 60-90 seconds and open loops
- Flow: each line leads naturally to the next
- Originality: no cliches or filler
- Payoff: clear takeaway at the end of each chapter
- Accuracy: claims marked "needs source" if unverified
- Visualizability: can each sentence be shown on screen?

Any chapter scoring below 8 goes back to the rewrite step automatically (at most 2 rounds).

## 4. Automatic checks (no AI needed)

- Banned phrases list (editable), e.g. "in today's fast-paced world", "delve", "let's dive in", "unlock your potential", "game-changer"
- Readability: average sentence length and grade level (target grade 6-8)
- Repetition: words or phrases used too often across chapters
- Length: word count against the target at your measured voice speed
- Speakability: flags very long sentences and tongue-twisters

## 5. Making it sound like you

- Voice profile: paste 2-3 scripts you like (your own writing, or your notes on a style) and the app extracts your tone, sentence length, humor level and favorite phrases. This profile goes into every prompt. Don't paste other creators' transcripts to copy them.
- Style presets: each preset carries its own tone rules (e.g. "calm documentary" vs "energetic explainer").
- Edit learning: when you edit a script, the app saves the before/after pairs as examples for future prompts.

## 6. Using several AIs well

- Writer (e.g. Claude) drafts.
- Critic (e.g. GPT or Gemini) reviews. A different model catches problems the writer misses.
- Hook battle: two models write hooks and you choose the winner.
- Cheap model handles mechanical steps (voice-ready pass, summaries).

## 7. Screens for scripting

- Research board (tick facts and stories to use)
- Outline editor (drag beats, set word budgets)
- Chapter editor: draft on one side, critique scores and issues on the other
- "Compare versions" view (v1 against v2)
- One-click "rewrite this paragraph" with an instruction ("make it punchier", "add an example")
- Read aloud a paragraph through ai33pro before locking

## 8. Improving over time (optional)

After publishing, log the YouTube retention drop points in the app. It links them to the script sections, so you learn which hooks and structures hold attention, and feeds that into future prompts.
