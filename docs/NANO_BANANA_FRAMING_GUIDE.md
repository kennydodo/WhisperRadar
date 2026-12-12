# Nano Banana Framing, Camera Variety & Reference Image Guide

*Reference findings compiled on 2026-12-11 from benchmarking two high-performing POV finance videos (`E:\TEST\SAMPLE VIDEOS`), diagnosing Prod 178 (`POV: You Earn Half Your Coworker's Pay`), and reviewing Google's Gemini / Nano Banana prompting documentation.*

---

## 1. The Problem Diagnosed (Prod 178 `S01`)

Even when `breakdown.py` capped `MAX_WIDE_SHARE = 0.25` (only 3 of 11 shots in `S01` were labeled `"wide"`), **8 of 9 rendered images came out as the exact same wide establishing shot** (including `S01_07_CU_ZI.png`, which was labeled `"tight"` / `Close-up`).

### Root Causes
1. **Wide `BG_` reference attached to every shot.** Passing `BG_ALDER_PARKING_LOT` (a wide empty lot) with `Refs: room from room ref` caused Nano Banana 2.1 to treat the `BG_` image as a **composition/layout lock** and paste characters/cars onto that exact same wide establishing angle.
2. **Full-room `Layout:` and wide camera lines repeated on medium & tight shots.** Repeating `Camera looking across the frosted lot toward the building entrance. Layout: rows of painted parking spaces across frosted asphalt facing a glass office entrance and warehouse loading bays.` overpowered the two-word `"Close-up"` or `"Medium shot"` prefix.
3. **Location placed before Subject + Action.** Putting `Close-up, Alder Parking Lot (BG_ALDER_PARKING_LOT).` first made the environment dominate the visual hierarchy.
4. **`Keep ... seats, furniture and anyone established in frame` forced zoom-out.** Asking Nano Banana to preserve seats, furniture, and room layout on a close-up forced the camera to pull back so everything could fit in frame.
5. **Empty opening wide-shot stacks.** Starting `S01` with two consecutive `no people` wide shots (`S01_01` and `S01_02`) produced two nearly identical empty parking lots.

---

## 2. What the 2 Benchmark Videos Do Differently

### Video 1: *POV: You Built Enough Wealth in Your 30s to Never Need a Job in Your 40s* (Hardware store / HVAC / truck)
- **Hero fills 60–80% of frame height in almost every shot.** Even Frame 1 outside Fort Wayne Hardware puts the hero large in the foreground — **zero empty establishing shots**.
- **Constant distance & angle shifts:** full-body aisle -> waist-up checkout counter -> inside truck cab (waist-up behind wheel, windshield/dashboard filling frame) -> waist-up seated at kitchen table with bills/laptop -> tight chest-up holding a roll of blue tape -> tight chest/face close-up in attic holding thermometer -> tight close-up sweating in safety goggles.
- **Background serves the subject:** On close-ups and medium shots, the background is tightly cropped behind the subject; the full store/room layout is never repeated.

### Video 2: *POV: Your Boss Cut Your Hours at 60 | So You Made One Unexpected Move* (15+ consecutive shots in one office)
- **Zero repeated camera angles**, even when 15 consecutive shots happen in the exact same office:
  1. Symmetrical front desk shot
  2. Side two-shot across the desk
  3. Tight medium close-up on the boss pushing papers + calendar across the desk
  4. Chest-up close-up of the boss in front of the org chart
  5. Over-the-shoulder shot looking down at hands opening a folder
  6. **Pure prop/object inserts** (towering stack of folders + clock; extreme close-up of open performance review folder — no people, no wide room)
  7. Visual metaphors & inserts (stack of hats on head, framed memories on wall, high-angle map over desk)

---

## 3. How Nano Banana Interprets Prompts & Reference Images (Google Docs)

1. **Element priority order:**
   `Subject + Action + Explicit Camera/Framing -> Style/Medium -> Lighting/Color -> Setting/Background (tail)`
   Putting the subject and camera crop **first** and background/environment details **last** prevents the setting from hijacking framing.
2. **Reference images lock composition unless explicitly reframed (or omitted):**
   - If a wide `BG_` reference is attached with `"room from room ref"`, Nano Banana copies its camera angle and distance.
   - For **`tight` (Close-up) shots**, **omit the wide `BG_` reference** completely (attach only `CH_` and/or `OBJ_` refs) and describe the cropped background + lighting in text.
   - For **`medium` shots** that keep a `BG_` ref for color/material consistency, explicitly instruct Nano Banana:
     `"Use room ref only for colors, materials and lighting; reframe closer at a new camera angle — do not copy the wide establishing view."`
3. **Concrete photographic crop & scale terms beat generic labels:**
   - **Tight (`CU`):** `"Tight chest-up close-up filling the frame, cropped simplified background"` (characters) or `"Tight close-up insert filling the frame on [object/hands], cropped background"` (objects/no people).
   - **Medium (`SCN`):** `"Waist-up medium shot, subjects filling most of the frame height"` / `"Over-the-shoulder medium shot"` / `"Side two-shot from the waist up"`.
   - **Wide (`SCN`):** Reserve full-room `BG_` + `Layout:` strictly for true `wide` establishing shots.
4. **Tailor the keep clause to framing:**
   - On `wide` shots: keep named people, seats, furniture, and established layout.
   - On `medium` shots: keep character faces, clothing, and foreground props — do not force full-room furniture layout.
   - On `tight` shots: keep only the in-frame character's face/clothing and held prop — **never** ask to keep seats, furniture, or room layout.

---

## 4. Rules Applied in `whisperradar/plan2/`

| Area | File(s) | Rule |
|---|---|---|
| Tight shots (`framing == "tight"`) | `export.py` | Drop `BG_` ref from `refs`; strip `Layout:` and wide camera sentences; lead with `"Tight chest-up close-up..."` or `"Tight close-up insert filling the frame..."`; slim keep clause (no seats/furniture). |
| Medium shots (`framing == "medium"`) | `export.py`, `writer.py` | Lead with `"Waist-up medium shot, subjects filling most of the frame height"` (or explicit angle); omit full-room `Layout:`; when `BG_` ref is attached, instruct Nano Banana to use it for palette/materials/lighting only and **reframe closer, not copying the wide angle**. |
| Wide shots (`framing == "wide"`) | `export.py`, `breakdown.py` | Keep `BG_` ref and `Layout:` for true wide establishing shots only. |
| Camera angle variety | `breakdown.py`, `writer.py` | Consecutive shots in the same location must vary distance and angle (e.g., wide establish -> waist-up two-shot -> chest-up reaction -> over-the-shoulder -> tight prop/hand insert); never repeat the same wide angle back-to-back. |
| Opening shots | `breakdown.py` | Do not open a scene with consecutive empty (`who: []`) wide shots; bring the hero, action, or key prop into frame immediately. |


---

## 5. Additional Post-Render Findings (Prod 178 & Prod 197 — 2026-12-11)

- **Ghost duplicate furniture & diagonal placement (`S21_01_SCN_ZO`):** When a `BG_` ref contains a prominent table/desk (e.g., the diagonal dining table in `BG_GREG_DINING_ROOM`) and a medium shot says `"reframe closer, not wide"`, Nano Banana can draw a flat foreground table for the characters while keeping the `BG_` ref's empty table behind them. **Fix applied in `export.py`:** `PLACE_ROLE_MEDIUM` now instructs `"room ref for walls, windows, lighting and furniture placement (reframe closer at the room's own furniture; never duplicate a table or desk behind the subjects)"`.
- **Wardrobe drift on tight shots (`S03_02_CU_ZI`):** Outdoor/autumn cues caused Nano Banana to add a dark overshirt/jacket over Joe's cream t-shirt. **Fix applied in `export.py`:** `KEEP_TIGHT` now reinforces `"in exact clothing from character ref"`.
- **Character detail parity:** `CH_JOE`'s reference image uses simpler cartoon eyes/shading than supporting refs (`CH_DEVON`, `CH_GREG`); aligning reference detail levels makes two-shots look cohesive.
- **Wide-shot subject scale:** Even on `wide` shots with a character (`S07_01`, `S08_04`), keeping the character in the foreground/midground prevents "tiny speck" compositions.
