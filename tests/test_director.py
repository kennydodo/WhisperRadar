"""Offline unit tests for the unified Stage 5 Flow Director engine."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from whisperradar.director import (
    FLOW_MAX_CHARS,
    STYLE_TARGET_MAX,
    ChannelPolicy,
    balance_motions,
    bible_prompt,
    chunk_cues,
    compile_shotlist,
    compile_style_lock,
    find_duplicate_refs,
    generate_location_crops,
    kind_ref_prompt,
    parse_bible,
    parse_breakdown,
    run_director,
    scorecard,
    validate_bible,
    check_shotlist,
)
from whisperradar.director.policy import from_eff
from whisperradar.director.visual_audit import queue_regeneration


def _make_cues(count: int, dur_s: float = 4.0) -> list[dict]:
    cues = []
    t = 0.0
    for i in range(1, count + 1):
        s_ms = int(round(t * 1000))
        e_ms = int(round((t + dur_s) * 1000))
        t += dur_s
        sh, rem = divmod(s_ms, 3600000)
        sm, rem = divmod(rem, 60000)
        ss, sf = divmod(rem, 1000)
        eh, rem = divmod(e_ms, 3600000)
        em, rem = divmod(rem, 60000)
        es, ef = divmod(rem, 1000)
        cues.append({
            "index": i,
            "start": f"{sh:02d}:{sm:02d}:{ss:02d},{sf:03d}",
            "end": f"{eh:02d}:{em:02d}:{es:02d},{ef:03d}",
            "text": f"Sentence {i} happens quietly at the table.",
        })
    return cues


def _sample_bible() -> dict:
    return {
        "characters": {
            "CH_HERO": {
                "name": "David",
                "role": "protagonist",
                "era": "present",
                "age_group": "40s",
                "build": "lean, average height",
                "face_shape": "narrow angular jaw, stubble",
                "hair": "short cropped dark brown hair",
                "skin_tone": "warm light olive",
                "age_markers": "faint forehead creases",
                "default_wardrobe": "slate-blue crew-neck t-shirt with chest pocket, khaki chinos",
                "default_side": "right",
                "default_hands": {"phone": "right", "envelope": "left"},
                "base_character": None,
            },
            "CH_NEIGHBOR": {
                "name": "Gary",
                "role": "neighbor",
                "era": "present",
                "age_group": "50s",
                "build": "stocky broad-shouldered",
                "face_shape": "round full face, thick mustache",
                "hair": "balding gray fringe",
                "skin_tone": "ruddy fair",
                "age_markers": "deep laugh lines",
                "default_wardrobe": "olive flannel overshirt over white tee, dark jeans",
                "default_side": "left",
                "default_hands": {},
                "base_character": None,
            },
            "CH_HERO_YOUNG": {
                "name": "Young David",
                "role": "protagonist flashback",
                "era": "past",
                "age_group": "20s",
                "build": "slender youthful",
                "face_shape": "narrow angular jaw, clean-shaven",
                "hair": "full thick dark brown hair",
                "skin_tone": "warm light olive",
                "age_markers": "smooth youthful skin",
                "default_wardrobe": "plain gray hoodie, jeans",
                "default_side": "right",
                "default_hands": {},
                "base_character": "CH_HERO",
            },
        },
        "locations": {
            "BG_KITCHEN": {
                "name": "Hero kitchen",
                "kind": "interior",
                "furniture_lock": "fridge far left, window mid-left, oak table center-right",
                "negative_furniture": "no kitchen island, no extra tables, no extra counters",
                "default_sides": {"CH_HERO": "right", "CH_NEIGHBOR": "left"},
                "lighting": "cool morning daylight from left window",
                "derived_from": None,
                "derived_change": "",
                "crop_zones": {
                    "left": [0.0, 0.08, 0.45, 0.72],
                    "center": [0.22, 0.14, 0.56, 0.72],
                    "right": [0.50, 0.10, 0.48, 0.72],
                },
            },
            "BG_HOUSE": {
                "name": "Hero house exterior",
                "kind": "exterior_street",
                "furniture_lock": "two-story colonial house set back behind green lawn and sidewalk",
                "negative_furniture": "",
                "default_sides": {"CH_HERO": "right"},
                "lighting": "overcast afternoon daylight",
                "derived_from": None,
                "derived_change": "",
                "crop_zones": {},
            },
            "BG_HOUSE_EXPANDED": {
                "name": "Hero house with guest wing",
                "kind": "exterior_street",
                "furniture_lock": "same colonial house with new guest wing added on right side",
                "negative_furniture": "",
                "default_sides": {"CH_HERO": "right"},
                "lighting": "overcast afternoon daylight",
                "derived_from": "BG_HOUSE",
                "derived_change": "single-story guest wing on the right side matching siding and roof",
                "crop_zones": {},
            },
        },
        "objects": {
            "OBJ_ENVELOPE": {
                "name": "White envelope",
                "description": "plain sealed white letter envelope, completely blank",
                "owner": "CH_HERO",
            }
        },
    }


class TestPolicyAndStyle(unittest.TestCase):
    def test_compresses_4407_char_style_under_target(self):
        long_style = " ".join(
            f"Clean crisp editorial 2D illustration rule {i} with consistent flat shading and warm muted tones."
            for i in range(60)
        )
        self.assertGreater(len(long_style), 4000)
        compressed = compile_style_lock(long_style, max_chars=STYLE_TARGET_MAX)
        self.assertLessEqual(len(compressed), STYLE_TARGET_MAX)
        self.assertGreater(len(compressed), 500)

    def test_channel_policy_respects_presets_and_vertical(self):
        p_static = from_eff({"brief_motion": "static", "frame": "16:9"}, raw_style="Flat ink style.")
        self.assertEqual(p_static.allowed_motions, ("ST",))
        self.assertTrue(p_static.is_static_only)

        p_shorts = from_eff({"frame": "9:16"}, raw_style="Bold flat style.")
        self.assertTrue(p_shorts.vertical)
        self.assertNotIn("PL", p_shorts.allowed_motions)
        self.assertNotIn("PR", p_shorts.allowed_motions)
        self.assertEqual(p_shorts.max_hold, 4.0)

        p_renderer = from_eff({"brief_text_overlays": 1}, raw_style="Clean vector style.")
        self.assertEqual(p_renderer.figure_mode, "renderer_overlay")

        p_anim = from_eff({"animate_enabled": 1, "animate_seconds": 45}, raw_style="Editorial.")
        self.assertTrue(p_anim.animate_enabled)
        self.assertEqual(p_anim.animate_seconds, 45)

    def test_device_overlay_requests_figure_overlay_in_breakdown_and_policy(self):
        from whisperradar.director import breakdown_prompt
        p_dev = from_eff({"brief_device_overlay": 1}, raw_style="Flat style.")
        self.assertEqual(p_dev.figure_mode, "device_overlay")
        self.assertIn("figure_overlay", p_dev.prompt_rules_block())
        bp = breakdown_prompt(_make_cues(2), _sample_bible(), p_dev)
        self.assertIn("device_overlay", bp)
        self.assertIn("figure_overlay", bp)


class TestBibleValidation(unittest.TestCase):
    def test_valid_bible_passes(self):
        faults = validate_bible(_sample_bible(), narration="He put the bill in his shirt pocket.")
        self.assertEqual(faults, [])

    def test_detects_pocket_wardrobe_mismatch(self):
        b = _sample_bible()
        b["characters"]["CH_HERO"]["default_wardrobe"] = "plain blue tee, jeans"
        faults = validate_bible(b, narration="He slipped the bill into his shirt pocket.")
        self.assertTrue(any("pocket" in f.lower() for f in faults))

    def test_detects_clone_silhouette_templates(self):
        b = _sample_bible()
        b["characters"]["CH_CLONE"] = dict(b["characters"]["CH_HERO"], name="Bob", base_character=None)
        faults = validate_bible(b)
        self.assertTrue(any("similar" in f.lower() for f in faults))


class TestCompilerAndGates(unittest.TestCase):
    def test_balances_lopsided_zi_zo_ratios(self):
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style="Editorial illustration.")
        cues = _make_cues(20, dur_s=3.0)
        shots = [{"cues": str(i), "scene": 1, "type": "SCN", "motion": "ZI"} for i in range(1, 21)]
        balanced = balance_motions(shots, policy, cues=cues)
        zi = sum(1 for s in balanced if s["motion"] == "ZI")
        zo = sum(1 for s in balanced if s["motion"] == "ZO")
        self.assertEqual(zi, 10)
        self.assertEqual(zo, 10)

    def test_routes_crop_variants_and_stays_under_2420_chars(self):
        style = "Clean editorial 2D ink and flat color illustration. " * 22
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style=style)
        bible = _sample_bible()
        cues = _make_cues(6, dur_s=4.0)
        shots = [
            {
                "cues": "1", "scene": 1, "type": "SCN", "motion": "ZI",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [
                    {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "tense", "hands": "holding envelope"},
                    {"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "calm", "hands": "resting on table"},
                ],
                "props": ["OBJ_ENVELOPE"],
                "action": "Gary slides the blank envelope toward David across the oak table",
                "figure_overlay": "$18,700",
            },
            {
                "cues": "2", "scene": 1, "type": "CU", "motion": "ZO",
                "camera_setup": "CU_REACTION", "location": "BG_KITCHEN", "zone": "right",
                "blocking": [
                    {"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "surprised", "hands": ""},
                ],
                "props": [],
                "action": "David looks down at the table in quiet surprise",
                "figure_overlay": None,
            },
            {
                "cues": "3-4", "scene": 1, "type": "SCN", "motion": "ZI",
                "camera_setup": "TWO_SHOT_MEDIUM", "location": "BG_HOUSE", "zone": "center",
                "blocking": [
                    {"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "steady", "hands": ""},
                ],
                "props": [],
                "action": "David stands on the concrete sidewalk looking back at his house",
                "figure_overlay": None,
            },
            {
                "cues": "5-6", "scene": 1, "type": "SCN", "motion": "ZO",
                "camera_setup": "OTS_LEFT_TO_RIGHT", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [
                    {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "awkward", "hands": ""},
                    {"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "composed", "hands": ""},
                ],
                "props": [],
                "action": "David responds steadily across the table",
                "figure_overlay": None,
            },
        ]
        sl = compile_shotlist(shots, bible, policy, cues=cues)
        # Verify crop variants were routed
        self.assertIn("BG_KITCHEN_CU_RIGHT", sl["images"][1]["refs"])
        self.assertIn("BG_KITCHEN_MED_CENTER", sl["images"][3]["refs"])
        # Verify exterior physical-sense guard and transparent overlay
        self.assertIn("never in the asphalt road", sl["images"][2]["prompt"].lower())
        self.assertIn("$18,700", sl["images"][0]["prompt"])
        self.assertIn("transparent background", sl["images"][0]["prompt"].lower())
        # Verify EVERY image fits inside 2,420 chars combined
        for im in sl["images"]:
            total = len(sl["style"]) + 1 + len(im["prompt"])
            self.assertLessEqual(total, FLOW_MAX_CHARS)
        # Verify gates pass cleanly (with non-strict opening for 6-cue test)
        faults = check_shotlist(sl, cues, policy, bible=bible, strict_opening=False)
        self.assertEqual(faults, [])

    def test_gates_catch_era_mixing_wardrobe_conflict_and_road_standing(self):
        policy = from_eff({}, raw_style="Flat style.")
        bible = _sample_bible()
        cues = _make_cues(1, dur_s=4.0)
        bad_sl = {
            "style": "Flat style.",
            "refs": {"CH_HERO": None, "CH_HERO_YOUNG": None},
            "shots": [{"cues": "1", "asset": "S01_01_SCN_ZI.png", "scene": "S01", "motion": "ZI"}],
            "images": [{
                "file": "S01_01_SCN_ZI.png",
                "refs": ["CH_HERO", "CH_HERO_YOUNG"],
                "prompt": "Centered shot on the right side. David (CH_HERO) wearing a chunky sweater stands in the middle of the road beside Young David (CH_HERO_YOUNG).",
            }],
        }
        faults = check_shotlist(bad_sl, cues, policy, bible=bible, strict_opening=False)
        joined = " | ".join(faults).lower()
        self.assertIn("contradictory", joined)
        self.assertIn("past/young", joined)
        self.assertIn("sweater", joined)
        self.assertIn("road", joined)

    def test_gate_catches_side_pileup_in_group_shot(self):
        policy = from_eff({}, raw_style="Flat style.")
        bible = _sample_bible()
        cues = _make_cues(1, dur_s=4.0)
        sl = {
            "style": "Flat style.",
            "refs": {"CH_HERO": None, "CH_NEIGHBOR": None},
            "shots": [{"cues": "1", "asset": "S01_01_SCN_ZI.png", "scene": "S01", "motion": "ZI"}],
            "images": [{
                "file": "S01_01_SCN_ZI.png",
                "refs": ["CH_HERO", "CH_NEIGHBOR"],
                "prompt": "Wide shot, eye-level. David (CH_HERO) on left side, standing; Gary (CH_NEIGHBOR) on left side, seated.",
            }],
        }
        faults = check_shotlist(sl, cues, policy, bible=bible, strict_opening=False)
        self.assertTrue(any("side pile-up" in f.lower() for f in faults))

    def test_gate_flags_missing_spoken_dollar_figure(self):
        policy = from_eff({"brief_device_overlay": 1}, raw_style="Flat style.")
        bible = _sample_bible()
        cues = [{"index": 1, "start": "00:00:00,000", "end": "00:00:04,000", "text": "He handed over $18,700."}]
        sl = {
            "style": "Flat style.",
            "refs": {"CH_HERO": None},
            "shots": [{"cues": "1", "asset": "S01_01_SCN_ZI.png", "scene": "S01", "motion": "ZI"}],
            "images": [{
                "file": "S01_01_SCN_ZI.png",
                "refs": ["CH_HERO"],
                "prompt": "Wide shot, eye-level. David (CH_HERO) on right side, seated, holding blank envelope.",
            }],
        }
        faults = check_shotlist(sl, cues, policy, bible=bible, strict_opening=False)
        self.assertTrue(any("$18,700" in f for f in faults))

    def test_compiler_includes_compact_wardrobe_anchor(self):
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style="Flat style.")
        bible = _sample_bible()
        cues = _make_cues(1, dur_s=4.0)
        sl = compile_shotlist([{
            "cues": "1", "scene": 1, "type": "SCN", "motion": "ZI",
            "camera_setup": "MCU_SINGLE", "location": "BG_KITCHEN", "zone": "right",
            "blocking": [{"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "calm", "hands": ""}],
            "props": [], "action": "David looks calmly across the table",
        }], bible, policy, cues=cues)
        self.assertIn("wearing slate-blue crew-neck t-shirt with chest pocket", sl["images"][0]["prompt"])

    def test_exterior_ref_prompt_has_no_beige_void_and_derived_edits_base(self):
        bible = _sample_bible()
        ext_p = kind_ref_prompt("BG", "BG_HOUSE", bible["locations"]["BG_HOUSE"])
        self.assertIn("FULL-BLEED EXTERIOR", ext_p)
        self.assertIn("NO blank, beige", ext_p)
        self.assertIn("Houses sit set back", ext_p)
        # Non-residential exterior (warehouse loading dock) must NOT get house-setback wording
        dock_p = kind_ref_prompt("BG", "BG_LOADING_DOCK", {
            "name": "Warehouse loading dock",
            "kind": "exterior_street",
            "furniture_lock": "corrugated warehouse wall with roll-up dock bays and parked box trucks",
        })
        self.assertNotIn("Houses sit set back", dock_p)
        # Raw CH_ IDs are stripped from negative_furniture in interior ref prompts
        int_p = kind_ref_prompt("BG", "BG_BOARDROOM", {
            "name": "Boardroom",
            "kind": "interior",
            "furniture_lock": "long walnut table center",
            "negative_furniture": "no seated desk for CH_JOE, no extra side tables",
        })
        self.assertNotIn("CH_JOE", int_p)
        self.assertIn("no seated desk, no extra side tables", int_p)
        der_p = kind_ref_prompt("BG", "BG_HOUSE_EXPANDED", bible["locations"]["BG_HOUSE_EXPANDED"])
        self.assertIn("Edit of reference (BG_HOUSE)", der_p)


class TestRefsPipelineAndAudit(unittest.TestCase):
    def test_ffmpeg_crop_and_duplicate_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            refs_dir = Path(tmp) / "refs"
            refs_dir.mkdir()
            base = refs_dir / "BG_KITCHEN.png"
            dup = refs_dir / "CH_DUP.png"
            # Generate a 640x360 testsrc image via ffmpeg (no Pillow needed)
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", "testsrc=duration=1:size=640x360:rate=1",
                 "-frames:v", "1", str(base)],
                capture_output=True,
            )
            self.assertEqual(r.returncode, 0)
            dup.write_bytes(base.read_bytes())

            dupes = find_duplicate_refs(refs_dir)
            self.assertEqual(len(dupes), 1)
            self.assertEqual(dupes[0]["kind"], "exact")

            sl = {"images": [{"file": "S01_01_CU_ZI.png", "refs": ["BG_KITCHEN_CU_RIGHT"]}]}
            crops = generate_location_crops(refs_dir, sl, bible=_sample_bible())
            self.assertEqual(crops["created"], ["BG_KITCHEN_CU_RIGHT"])
            self.assertTrue((refs_dir / "BG_KITCHEN_CU_RIGHT.png").is_file())

    def test_visual_audit_requeue_moves_flagged_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            img_dir = pdir / "images"
            img_dir.mkdir()
            bad = img_dir / "S01_01_SCN_ZI.png"
            good = img_dir / "S01_02_SCN_ZO.png"
            bad.write_bytes(b"bad")
            good.write_bytes(b"good")
            res = queue_regeneration(pdir, ["S01_01_SCN_ZI.png"])
            self.assertEqual(res["moved"], ["S01_01_SCN_ZI.png"])
            self.assertFalse(bad.exists())
            self.assertTrue(good.exists())


class TestRunnerEndToEnd(unittest.TestCase):
    def test_run_director_with_fake_transport(self):
        bible = _sample_bible()
        cues = _make_cues(4, dur_s=4.0)
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style="Flat editorial style.")

        def fake_ask(step: str, prompt: str) -> str:
            if step.startswith("bible"):
                return "```json\n" + json.dumps(bible) + "\n```"
            return "```json\n" + json.dumps({
                "shots": [
                    {
                        "cues": "1-2", "scene": 1, "type": "SCN", "motion": "ZI",
                        "camera_setup": "TWO_SHOT_MEDIUM", "location": "BG_KITCHEN", "zone": "center",
                        "blocking": [
                            {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "calm", "hands": ""},
                            {"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "focused", "hands": ""},
                        ],
                        "props": ["OBJ_ENVELOPE"],
                        "action": "Gary hands the blank envelope to David",
                        "figure_overlay": "$850",
                    },
                    {
                        "cues": "3-4", "scene": 1, "type": "CU", "motion": "ZO",
                        "camera_setup": "CU_REACTION", "location": "BG_KITCHEN", "zone": "right",
                        "blocking": [
                            {"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "thoughtful", "hands": ""},
                        ],
                        "props": [],
                        "action": "David considers the blank envelope carefully",
                        "figure_overlay": None,
                    },
                ]
            }) + "\n```"

        with tempfile.TemporaryDirectory() as tmp:
            res = run_director(tmp, cues, policy, fake_ask)
            self.assertEqual(res.scorecard["shots"], 2)
            self.assertTrue(res.scorecard["budget_ok"])
            self.assertTrue((Path(tmp) / "production_bible.json").is_file())
            self.assertTrue((Path(tmp) / "director_breakdown.json").is_file())

    def test_crop_only_shot_registers_and_schedules_base_bg(self):
        from whisperradar import studio
        bible = _sample_bible()
        cues = _make_cues(1, dur_s=4.0)
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style="Flat style.")
        sl = compile_shotlist([{
            "cues": "1", "scene": 1, "type": "SCN", "motion": "ZI",
            "camera_setup": "TWO_SHOT_MEDIUM", "location": "BG_KITCHEN", "zone": "right",
            "blocking": [{"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "calm", "hands": ""}],
            "props": [], "action": "David reads at the table",
        }], bible, policy, cues=cues)
        self.assertIn("BG_KITCHEN_MED_RIGHT", sl["refs"])
        self.assertIn("BG_KITCHEN", sl["refs"])
        self.assertIn("BG_KITCHEN", sl["refPrompts"])
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            (pdir / "shotlist.json").write_text(json.dumps(sl), encoding="utf-8")
            todo = studio.refs_to_generate(pdir)
            self.assertIn("BG_KITCHEN", todo)
            self.assertNotIn("BG_KITCHEN_MED_RIGHT", todo)

    def test_budget_trim_never_drops_narrated_action(self):
        long_style = "Clean editorial 2D illustration. " * 37  # ~1184 chars -> clipped to 1150
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style=long_style)
        bible = _sample_bible()
        bible["characters"]["CH_HERO"]["default_wardrobe"] = "slate-blue crew-neck t-shirt with chest pocket"
        cues = _make_cues(1, dur_s=4.0)
        shot = {
            "cues": "1", "scene": 1, "type": "SCN", "motion": "ZI",
            "camera_setup": "TWO_SHOT_MEDIUM", "location": "BG_KITCHEN", "zone": "center",
            "blocking": [
                {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "very long detailed anxious expression " * 8, "hands": "holding multiple blank sheets " * 8},
                {"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "very long detailed focused expression " * 8, "hands": "gripping handle firmly " * 8},
            ],
            "props": ["OBJ_ENVELOPE"],
            "action": "David pours the boiling kettle into the ceramic mug",
        }
        sl = compile_shotlist([shot], bible, policy, cues=cues)
        prompt = sl["images"][0]["prompt"]
        self.assertLessEqual(len(sl["style"]) + 1 + len(prompt), FLOW_MAX_CHARS)
        self.assertIn("pours the boiling kettle", prompt)
        # Verify gate flags any prompt that actually dropped the action
        bad_sl = json.loads(json.dumps(sl))
        bad_sl["images"][0]["prompt"] = "Wide shot, eye-level. David (CH_HERO) on right side, standing."
        faults = check_shotlist(bad_sl, cues, policy, bible=bible, strict_opening=False)
        self.assertTrue(any("narrated action missing" in f.lower() for f in faults))

    def test_invalid_bible_is_not_saved_as_accepted(self):
        cues = _make_cues(2, dur_s=4.0)
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style="Flat style.")
        bad_bible = {"characters": {"CH_HERO": {"name": "David"}}, "locations": {}, "objects": {}}

        def fake_ask(step: str, prompt: str) -> str:
            return "```text\n" + json.dumps(bad_bible) + "\n```"

        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            res = run_director(pdir, cues, policy, fake_ask, pause_after_bible=True)
            self.assertFalse(res.ok)
            self.assertTrue(res.faults)
            self.assertFalse((pdir / "production_bible.json").exists())
            self.assertTrue((pdir / "production_bible_failed.json").is_file())

    def test_depth_blocking_and_tight_crowd_gate(self):
        bible = _sample_bible()
        cues = _make_cues(2, dur_s=4.0)
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style="Flat style.")
        ots_shot = {
            "cues": "1", "scene": 1, "type": "SCN", "motion": "ZO",
            "camera_setup": "OTS_RIGHT_TO_LEFT", "location": "BG_KITCHEN", "zone": "left",
            "blocking": [
                {"id": "CH_NEIGHBOR", "side": "left", "depth": "background", "posture": "standing", "expression": "smiling", "hands": ""},
                {"id": "CH_HERO", "side": "right", "depth": "foreground", "posture": "standing", "expression": "deadpan", "hands": ""},
            ],
            "props": [], "action": "Gary speaks across the room while David watches from foreground right",
        }
        mcu_shot = {
            "cues": "2", "scene": 1, "type": "CU", "motion": "ZI",
            "camera_setup": "MCU_SINGLE", "location": "BG_KITCHEN", "zone": "right",
            "blocking": [
                {"id": "CH_HERO", "side": "right", "depth": "foreground", "posture": "standing", "expression": "deadpan", "hands": ""},
            ],
            "props": [], "action": "David watches silently against the back wall",
        }
        sl = compile_shotlist([ots_shot, mcu_shot], bible, policy, cues=cues)
        p0 = sl["images"][0]["prompt"]
        self.assertIn("in foreground (appears once only, over-the-shoulder foreground, not in background)", p0)
        self.assertIn("foreground back/shoulder and collar clearly wearing", p0)
        self.assertIn("in background", p0)
        # Inject a foreground/midground crowd clause into the MCU shot and verify Gate 8b catches it
        bad_sl = json.loads(json.dumps(sl))
        bad_sl["images"][1]["prompt"] += " Foreground and midground: eight adult employees seated at the cafeteria tables."
        faults = check_shotlist(bad_sl, cues, policy, bible=bible, strict_opening=False)
        self.assertTrue(any("tight shot framing contradicts foreground/midground crowd" in f for f in faults))

    def test_scene_crowd_and_screen_locks_and_anti_clone(self):
        bible = _sample_bible()
        cues = _make_cues(3, dur_s=4.0)
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style="Flat style.")
        shots = [
            {
                "cues": "1", "scene": 1, "type": "SCN", "motion": "ZO",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "calm", "hands": ""}],
                "props": [], "action": "David presents the chart",
                "crowd": "seated employees facing the front",
                "screen_lock": "Ohio and Indiana map with red route lines",
            },
            {
                "cues": "2", "scene": 1, "type": "SCN", "motion": "ZI",
                "camera_setup": "TWO_SHOT_MEDIUM", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "calm", "hands": ""}],
                "props": [], "action": "David gestures to the slide",
                # Intentionally omitted crowd and screen_lock to verify scene propagation
            },
            {
                "cues": "3", "scene": 1, "type": "CU", "motion": "ZI",
                "camera_setup": "CU_REACTION", "location": "BG_KITCHEN", "zone": "right",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "calm", "hands": ""}],
                "props": [], "action": "David listens quietly against the back wall",
            },
        ]
        sl = compile_shotlist(shots, bible, policy, cues=cues)
        p_wide = sl["images"][0]["prompt"]
        p_med = sl["images"][1]["prompt"]
        p_cu = sl["images"][2]["prompt"]
        # Wide shot gets both crowd lock + anti-clone guard + screen lock
        self.assertIn("Background crowd: seated employees facing the front.", p_wide)
        self.assertIn("no extra shares", p_wide)
        self.assertIn("Shared screen/display (keep identical): Ohio and Indiana map", p_wide)
        # Medium shot does NOT auto-inject crowd when crowd_visible is unset; only wide/OTS do
        self.assertIn("Shared screen/display (keep identical): Ohio and Indiana map", p_med)
        self.assertNotIn("background crowd:", p_med.lower())
        # Tight close-up gets NEITHER crowd nor screen lock
        self.assertNotIn("background crowd:", p_cu.lower())
        self.assertNotIn("Shared screen/display", p_cu)
        # Gate 7b catches explicit empty vs present crowd conflict inside the same scene/location
        conflict_sl = json.loads(json.dumps(sl))
        conflict_sl["shots"][1]["crowd"] = "none"
        faults = check_shotlist(conflict_sl, cues, policy, bible=bible, strict_opening=False)
        self.assertTrue(any("crowd state 'empty' conflicts" in f for f in faults))
        # Gate 7c catches prompt-level crowd pop-in/pop-out across wide/OTS room shots
        pop_sl = json.loads(json.dumps(sl))
        pop_sl["shots"].append({
            "cues": "3", "asset": "S01_04_SCN_ZO.png", "scene": "S01", "motion": "ZO",
            "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "action": "David presents",
        })
        pop_sl["images"].append({
            "file": "S01_04_SCN_ZO.png",
            "prompt": "Wide establishing shot, eye-level. David (CH_HERO) on right side.",
            "refs": ["CH_HERO", "BG_KITCHEN"],
        })
        faults_pop = check_shotlist(pop_sl, cues, policy, bible=bible, strict_opening=False)
        self.assertTrue(any("inconsistent background crowd across room shots" in f for f in faults_pop))

    def test_normalize_shot_preserves_depth_and_scene_locks(self):
        from whisperradar.director.breakdown import normalize_shot
        raw = {
            "cues": "1-2", "scene": 1, "type": "SCN", "motion": "ZO",
            "camera_setup": "OTS_RIGHT_TO_LEFT", "location": "BG_KITCHEN",
            "blocking": [{"id": "CH_HERO", "side": "right", "depth": "foreground", "posture": "standing", "expression": "calm", "hands": ""}],
            "action": "David watches",
            "crowd": "seated employees",
            "screen_lock": "route map slide",
        }
        norm = normalize_shot(raw)
        self.assertEqual(norm["blocking"][0]["depth"], "foreground")
        self.assertEqual(norm["crowd"], "seated employees")
        self.assertEqual(norm["screen_lock"], "route map slide")

    def test_screen_lock_updates_forward_and_reconciles_blank_screen_clause(self):
        bible = _sample_bible()
        bible["locations"]["BG_KITCHEN"]["furniture_lock"] = (
            "large blank matte-white projection screen center-left, low podium far left"
        )
        cues = _make_cues(3, dur_s=4.0)
        policy = from_eff({"brief_motion": "zooms_only", "figure_mode": "device_overlay"}, raw_style="Flat style.")
        shots = [
            {
                "cues": "1", "scene": 1, "type": "SCN", "motion": "ZO",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "calm", "hands": ""}],
                "props": [], "action": "David shows the route map",
                "screen_lock": "Ohio route map",
            },
            {
                "cues": "2", "scene": 1, "type": "SCN", "motion": "ZI",
                "camera_setup": "TWO_SHOT_MEDIUM", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "calm", "hands": ""}],
                "props": [], "action": "David advances to the bar chart",
                "screen_lock": "Packaging savings bar chart",
            },
            {
                "cues": "3", "scene": 1, "type": "SCN", "motion": "ZO",
                "camera_setup": "TWO_SHOT_MEDIUM", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "calm", "hands": ""}],
                "props": [], "action": "David explains the totals",
                # Omitted screen_lock must stay on Packaging savings bar chart, NOT revert to Ohio route map
            },
        ]
        sl = compile_shotlist(shots, bible, policy, cues=cues)
        self.assertEqual(sl["shots"][0]["screen_lock"], "Ohio route map")
        self.assertEqual(sl["shots"][1]["screen_lock"], "Packaging savings bar chart")
        self.assertEqual(sl["shots"][2]["screen_lock"], "Packaging savings bar chart")
        # Physical screen description & position preserved without contradicting "blank"
        self.assertIn("large matte-white projection screen center-left", sl["images"][0]["prompt"])
        self.assertNotIn("blank matte-white projection screen", sl["images"][0]["prompt"].lower())
        for im in sl["images"]:
            self.assertNotIn("screens remain blank", im["prompt"].lower())

    def test_scene_cast_continuity_density_and_crowd_visible(self):
        bible = _sample_bible()
        bible["characters"]["CH_CARL"] = {
            "name": "Carl", "era": "present", "default_wardrobe": "navy polo shirt",
        }
        cues = _make_cues(5, dur_s=4.0)
        rich_policy = from_eff({"brief_motion": "zooms_only"}, density="rich", raw_style="Flat style.")
        minimal_policy = from_eff({"brief_motion": "zooms_only"}, density="minimal", raw_style="Flat style.")

        # Wide group -> solo reaction -> presenter-only (offscreen Carl) -> exit Carl -> wide remaining
        shots = [
            {
                "cues": "1", "scene": 1, "type": "SCN", "motion": "ZO",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [
                    {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "calm", "hands": ""},
                    {"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "calm", "hands": ""},
                    {"id": "CH_CARL", "side": "far-right", "posture": "seated", "expression": "calm", "hands": ""},
                ],
                "scene_cast": ["CH_NEIGHBOR", "CH_HERO", "CH_CARL"],
                "crowd": "seated staff facing front",
                "props": [], "action": "Group reviews the blank folder",
            },
            {
                "cues": "2", "scene": 1, "type": "CU", "motion": "ZI",
                "camera_setup": "CU_REACTION", "location": "BG_KITCHEN", "zone": "right",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "still", "hands": ""}],
                "offscreen": ["CH_NEIGHBOR", "CH_CARL"],
                "crowd_visible": False,
                "props": [], "action": "David listens quietly",
            },
            {
                "cues": "3", "scene": 1, "type": "SCN", "motion": "ZI",
                "camera_setup": "TWO_SHOT_MEDIUM", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [
                    {"id": "CH_NEIGHBOR", "side": "left", "posture": "standing", "expression": "calm", "hands": ""},
                    {"id": "CH_CARL", "side": "right", "posture": "standing", "expression": "calm", "hands": ""},
                ],
                "offscreen": ["CH_HERO"],
                "crowd_visible": False,
                "props": [], "action": "Gary and Carl talk against the back wall",
            },
            {
                "cues": "4", "scene": 1, "type": "SCN", "motion": "ZO",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [
                    {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "calm", "hands": ""},
                    {"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "calm", "hands": ""},
                ],
                "exits": ["CH_CARL"],
                "props": [], "action": "Gary and David remain after Carl steps out",
            },
        ]
        sl = compile_shotlist(shots, bible, rich_policy, cues=cues)
        # Presenter-only shot must NOT attach offscreen CH_HERO ref or inject offscreen crowd
        self.assertNotIn("CH_HERO", sl["images"][2]["refs"])
        self.assertNotIn("background crowd", sl["images"][2]["prompt"].lower())
        faults = check_shotlist(sl, cues, rich_policy, bible=bible, strict_opening=False)
        self.assertFalse(any("drops scene participant" in f for f in faults), faults)
        self.assertFalse(any("inconsistent background crowd" in f for f in faults), faults)

        # Wide shot silently dropping CH_NEIGHBOR and CH_CARL without offscreen/exits MUST fail Gate 7d
        drop_sl = json.loads(json.dumps(sl))
        drop_sl["shots"][3]["blocking"] = [{"id": "CH_HERO"}]
        drop_sl["shots"][3].pop("exits", None)
        drop_sl["images"][3]["refs"] = ["CH_HERO", "BG_KITCHEN"]
        drop_faults = check_shotlist(drop_sl, cues, rich_policy, bible=bible, strict_opening=False)
        self.assertTrue(any("drops scene participant" in f and "CH_CARL" in f for f in drop_faults), drop_faults)

        # Gate 7e: offscreen/blocking overlap, offscreen ref attached, and visible missing from refs/prompt
        meta_sl = json.loads(json.dumps(sl))
        meta_sl["shots"][2]["offscreen"] = ["CH_HERO", "CH_CARL"]  # CH_CARL is also in blocking!
        meta_sl["images"][2]["refs"].append("CH_HERO")  # offscreen CH_HERO ref attached!
        meta_faults = check_shotlist(meta_sl, cues, rich_policy, bible=bible, strict_opening=False)
        self.assertTrue(any("both blocking and offscreen" in f and "CH_CARL" in f for f in meta_faults), meta_faults)
        self.assertTrue(any("offscreen character(s) CH_CARL, CH_HERO must not have refs attached" in f for f in meta_faults), meta_faults)

        ghost_sl = json.loads(json.dumps(sl))
        ghost_sl["images"][2]["refs"] = [r for r in ghost_sl["images"][2]["refs"] if r != "CH_CARL"]
        ghost_sl["images"][2]["prompt"] = ghost_sl["images"][2]["prompt"].replace("CH_CARL", "someone")
        ghost_faults = check_shotlist(ghost_sl, cues, rich_policy, bible=bible, strict_opening=False)
        self.assertTrue(any("missing attached ref" in f and "CH_CARL" in f for f in ghost_faults), ghost_faults)
        self.assertTrue(any("not named in prompt" in f and "CH_CARL" in f for f in ghost_faults), ghost_faults)

        # Density cap: 3 foreground chars under minimal policy (max_chars=2) MUST fail Gate 8c
        over_sl = compile_shotlist([{
            "cues": "1", "scene": 1, "type": "SCN", "motion": "ZI",
            "camera_setup": "MCU_SINGLE", "location": "BG_KITCHEN", "zone": "center",
            "blocking": [
                {"id": "CH_NEIGHBOR", "side": "left", "depth": "foreground", "posture": "standing", "expression": "", "hands": ""},
                {"id": "CH_HERO", "side": "center", "depth": "foreground", "posture": "standing", "expression": "", "hands": ""},
                {"id": "CH_CARL", "side": "right", "depth": "foreground", "posture": "standing", "expression": "", "hands": ""},
            ],
            "props": [], "action": "Three people crowd a medium close-up",
        }], bible, minimal_policy, cues=cues)
        min_faults = check_shotlist(over_sl, cues, minimal_policy, bible=bible, strict_opening=False)
        self.assertTrue(any("exceeds visual_density 'minimal' limit of 2" in f for f in min_faults), min_faults)

    def test_chunk_handoff_preserves_scene_participants_after_solo_closeup(self):
        bible = _sample_bible()
        cues = _make_cues(60, dur_s=3.0)
        policy = from_eff({"brief_motion": "zooms_only"}, raw_style="Flat style.")
        seen_prompts: dict[str, str] = {}

        def fake_ask(step: str, prompt: str) -> str:
            seen_prompts[step] = prompt
            if step.startswith("bible"):
                return "```text\n" + json.dumps(bible) + "\n```"
            if step == "chunk_01":
                return "```text\n" + json.dumps({"shots": [
                    {
                        "cues": "1-20", "scene": 1, "type": "SCN", "motion": "ZO",
                        "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN",
                        "blocking": [
                            {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "", "hands": ""},
                            {"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "", "hands": ""},
                        ],
                        "scene_cast": ["CH_NEIGHBOR", "CH_HERO"],
                        "props": [], "action": "Gary and David sit at the table",
                    },
                    {
                        "cues": "21-48", "scene": 1, "type": "CU", "motion": "ZI",
                        "camera_setup": "CU_REACTION", "location": "BG_KITCHEN",
                        "blocking": [{"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "", "hands": ""}],
                        "offscreen": ["CH_NEIGHBOR"],
                        "props": [], "action": "David thinks quietly",
                    },
                ]}) + "\n```"
            return "```text\n" + json.dumps({"shots": [
                {
                    "cues": "49-60", "scene": 1, "type": "SCN", "motion": "ZO",
                    "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN",
                    "blocking": [
                        {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "", "hands": ""},
                        {"id": "CH_HERO", "side": "right", "posture": "seated", "expression": "", "hands": ""},
                    ],
                    "props": [], "action": "Gary and David continue talking",
                },
            ]}) + "\n```"

        with tempfile.TemporaryDirectory() as tmp:
            run_director(tmp, cues, policy, fake_ask, max_repair_rounds=0)
        p2 = seen_prompts["chunk_02"]
        self.assertIn("ACTIVE SCENE PARTICIPANTS", p2)
        self.assertIn("CH_NEIGHBOR", p2)
        self.assertIn("CH_HERO", p2)
        self.assertIn("LAST SHOT VISIBLE: CH_HERO", p2)

    def test_extras_policy_crowd_size_continuity_and_full_anti_clone(self):
        bible = _sample_bible()
        bible["characters"]["CH_HERO"]["hair"] = "short brown hair"
        bible["characters"]["CH_NEIGHBOR"]["hair"] = "dark receding hair"
        bible["characters"]["CH_JOANNE"] = {
            "name": "Joanne", "era": "present",
            "hair": "silver bob", "default_wardrobe": "burgundy blazer over cream blouse",
        }
        cues = _make_cues(2, dur_s=4.0)
        rich_policy = from_eff({"brief_motion": "zooms_only"}, density="rich", raw_style="Flat style.")
        minimal_policy = from_eff({"brief_motion": "zooms_only"}, density="minimal", raw_style="Flat style.")

        # 1. Anti-clone covers ALL 3 characters (including Joanne's silver bob & burgundy blazer)
        sl3 = compile_shotlist([
            {
                "cues": "1", "scene": 1, "type": "SCN", "motion": "ZO",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [
                    {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "", "hands": ""},
                    {"id": "CH_HERO", "side": "center", "posture": "seated", "expression": "", "hands": ""},
                    {"id": "CH_JOANNE", "side": "right", "posture": "seated", "expression": "", "hands": ""},
                ],
                "crowd": "three employees seated facing front",
                "props": [], "action": "Group meets at the table",
            },
            {
                "cues": "2", "scene": 1, "type": "SCN", "motion": "ZI",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [
                    {"id": "CH_NEIGHBOR", "side": "left", "posture": "seated", "expression": "", "hands": ""},
                    {"id": "CH_HERO", "side": "center", "posture": "seated", "expression": "", "hands": ""},
                    {"id": "CH_JOANNE", "side": "right", "posture": "seated", "expression": "", "hands": ""},
                ],
                "crowd": "20 employees seated facing front",
                "props": [], "action": "Group continues meeting",
            },
        ], bible, rich_policy, cues=cues)
        p0 = sl3["images"][0]["prompt"].lower()
        self.assertIn("silver bob", p0)
        self.assertIn("burgundy blazer", p0)

        # 2. Crowd size jump from 3 -> 20 without arrival/departure MUST fail Gate 7b
        jump_faults = check_shotlist(sl3, cues, rich_policy, bible=bible, strict_opening=False)
        self.assertTrue(
            any("crowd size changed from 3" in f and "to 20" in f for f in jump_faults),
            jump_faults,
        )

        # 3. Minimal policy (extras=False) MUST reject 20 background employees (Gate 8d)
        min_faults = check_shotlist(sl3, cues, minimal_policy, bible=bible, strict_opening=False)
        self.assertTrue(
            any("background extras/crowd not allowed" in f for f in min_faults),
            min_faults,
        )

        # 4. Named actors described as "Two colleagues talk quietly" must NOT trigger extras fault
        two_sl = compile_shotlist([
            {
                "cues": "1", "scene": 1, "type": "SCN", "motion": "ZI",
                "camera_setup": "TWO_SHOT_MEDIUM", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [
                    {"id": "CH_NEIGHBOR", "side": "left", "posture": "standing", "expression": "", "hands": ""},
                    {"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "", "hands": ""},
                ],
                "props": [], "action": "Two colleagues talk quietly beside the counter",
            },
        ], bible, minimal_policy, cues=cues)
        two_faults = check_shotlist(two_sl, cues, minimal_policy, bible=bible, strict_opening=False)
        self.assertFalse(any("background extras/crowd not allowed" in f for f in two_faults), two_faults)

        # 5. Legitimate crowd arrival via crowd_change MUST survive normalize_shot + compile_shotlist + Gate 7b
        from whisperradar.director.breakdown import normalize_shot
        s1 = normalize_shot({
            "cues": "1", "scene": 1, "type": "SCN", "motion": "ZO",
            "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
            "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "", "hands": ""}],
            "crowd": "three employees seated facing front",
            "action": "David waits as the room fills",
        })
        s2 = normalize_shot({
            "cues": "2", "scene": 1, "type": "SCN", "motion": "ZI",
            "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
            "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "", "hands": ""}],
            "crowd": "20 employees seated facing front",
            "crowd_change": "employees arrive for the town hall",
            "action": "David begins speaking to the full room",
        })
        self.assertEqual(s2["crowd_change"], "employees arrive for the town hall")
        arr_sl = compile_shotlist([s1, s2], bible, rich_policy, cues=cues)
        self.assertEqual(arr_sl["shots"][1]["crowd_change"], "employees arrive for the town hall")
        arr_faults = check_shotlist(arr_sl, cues, rich_policy, bible=bible, strict_opening=False)
        self.assertFalse(any("crowd size changed" in f for f in arr_faults), arr_faults)

        # 6. Explained state transitions: empty -> present AND present -> empty (Gate 7b & 7c reset)
        t_cues = _make_cues(3, dur_s=4.0)
        trans_sl = compile_shotlist([
            {
                "cues": "1", "scene": 1, "type": "SCN", "motion": "ZO",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "", "hands": ""}],
                "crowd": "none",
                "action": "David stands in the empty room before the meeting",
            },
            {
                "cues": "2", "scene": 1, "type": "SCN", "motion": "ZI",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "", "hands": ""}],
                "crowd": "eight employees seated facing front",
                "crowd_change": "employees arrive and take their seats",
                "action": "David greets the seated audience",
            },
            {
                "cues": "3", "scene": 1, "type": "SCN", "motion": "ZO",
                "camera_setup": "WIDE_MASTER", "location": "BG_KITCHEN", "zone": "center",
                "blocking": [{"id": "CH_HERO", "side": "right", "posture": "standing", "expression": "", "hands": ""}],
                "crowd": "none",
                "crowd_change": "audience files out after the meeting",
                "action": "David stands alone again after everyone leaves",
            },
        ], bible, rich_policy, cues=t_cues)
        trans_faults = check_shotlist(trans_sl, t_cues, rich_policy, bible=bible, strict_opening=False)
        self.assertFalse(any("crowd state" in f or "inconsistent background crowd" in f for f in trans_faults), trans_faults)


if __name__ == "__main__":
    unittest.main()
