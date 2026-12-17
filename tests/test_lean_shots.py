import json
import unittest

from whisperradar import beats as beatsmod, briefs, lean_shots


def _ts(ms: int) -> str:
    s, rem = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"


def _cues(texts_and_ms):
    return [
        {"index": i, "start": _ts(s), "end": _ts(e), "text": t}
        for i, (t, s, e) in enumerate(texts_and_ms, 1)
    ]


class LeanShotsTests(unittest.TestCase):
    def test_timestamped_narration_formats_seconds_without_cue_numbers(self):
        cues = _cues([
            ("It is 10:14 on Tuesday.", 0, 3000),
            ("You hold blue tape.", 3000, 6200),
        ])
        out = lean_shots.timestamped_narration(cues)
        self.assertIn("[0.0s-3.0s] It is 10:14 on Tuesday.", out)
        self.assertIn("[3.0s-6.2s] You hold blue tape.", out)

    def test_prompt_uses_profile_limits_and_skips_manifest_brief(self):
        cues = _cues([("Hello world.", 0, 2500)])
        p = lean_shots.prompt(
            cues,
            style="2D cartoon clean line art",
            bible="",
            allowed=["ST", "ZI", "ZO"],
            cap_s=6.0,
            min_hold=2.0,
            presentation="POV protagonist in orange shirt",
            allow_refs=False,
        )
        self.assertIn("ENTIRE video", p)
        self.assertIn("2-6s", p)
        self.assertIn('Do NOT include "ai_motion"', p)
        self.assertNotIn("METAPHOR", p)
        self.assertIn("no surreal or literalized metaphors", p)
        self.assertIn("Never repeat the same `framing` twice in a row", p)
        self.assertIn("Left / Right screen direction", p)
        self.assertIn("omit for hard cuts (default)", p)
        self.assertIn("POV protagonist in orange shirt", p)
        self.assertNotIn("BIBLE GATE", p)
        self.assertNotIn("SECTION 11D", p)

    def test_framing_faults_catches_consecutive_identical_framing_in_same_room(self):
        beats = [
            {"location": "Boss Office", "framing": "MEDIUM"},
            {"location": "boss office", "framing": "medium"},
            {"location": "Boss Office", "framing": "CLOSE_UP"},
            {"location": "Parking Lot", "framing": "CLOSE_UP"},
        ]
        faults = lean_shots.framing_faults(beats)
        self.assertEqual(len(faults), 1)
        self.assertIn("beat 1 and beat 2", faults[0])
        self.assertIn("MEDIUM", faults[0])

    def test_screen_direction_faults_catches_lr_swap_in_same_location(self):
        beats = [
            {"location": "office", "positions": "Protagonist left, Boss right"},
            {"location": "office", "positions": "Protagonist on the left, Boss on the right"},
            {"location": "office", "positions": "Boss left, Protagonist right"},
        ]
        faults = lean_shots.screen_direction_faults(beats)
        self.assertEqual(len(faults), 2)
        self.assertIn("beat 3", faults[0])
        self.assertIn("screen-direction flip", faults[0])

    def test_parse_and_check_end_to_end_builds_valid_shotlist(self):
        cues = _cues([
            ("At 8:42am your boss cut your hours.", 0, 3500),
            ("You sat across from Graham Whittaker.", 3500, 7200),
            ("He pushed a revised schedule across the desk.", 7200, 10500),
        ])
        reply = "```json\n" + json.dumps({
            "style": "2D POV cartoon",
            "beats": [
                {
                    "starts_with": "At 8:42am your boss cut your hours.",
                    "scene": 1,
                    "location": "office",
                    "framing": "MEDIUM",
                    "positions": "Protagonist left",
                    "type": "SCN",
                    "motion": "ZI",
                    "prompt": "Protagonist sitting at office desk under wall clock.",
                },
                {
                    "starts_with": "You sat across from Graham Whittaker.",
                    "scene": 1,
                    "location": "office",
                    "framing": "TWO_SHOT",
                    "positions": "Protagonist left, Boss right",
                    "type": "SCN",
                    "motion": "ZO",
                    "prompt": "Wide two-shot across desk with protagonist left and boss right.",
                },
                {
                    "starts_with": "He pushed a revised schedule across the desk.",
                    "scene": 1,
                    "location": "office",
                    "framing": "OVER_DESK",
                    "positions": "Protagonist left, Boss right",
                    "type": "CU",
                    "motion": "ST",
                    "transition": "CROSSFADE",
                    "prompt": "Over-desk view of protagonist on the left and boss on the right pushing revised schedule paper.",
                },
            ],
        }) + "\n```"

        got = lean_shots.parse(reply, ["ST", "ZI", "ZO"])
        self.assertIsNotNone(got)
        starts, ranges, faults = lean_shots.check(
            got["beats"], cues, ["ST", "ZI", "ZO"], 6.0, 0.2, profile=briefs.FAST_PACED
        )
        self.assertEqual(faults, [])
        self.assertEqual(ranges, [(1, 1), (2, 2), (3, 3)])
        shotlist, _ = beatsmod.build_shotlist(got["beats"], ranges, got["style"], {}, cues)
        self.assertEqual(len(shotlist["shots"]), 3)
        self.assertEqual(shotlist["shots"][2]["transition"], "CROSSFADE")
        self.assertNotIn("transition", shotlist["shots"][0])

    def test_join_continuation_merges_bare_array_chunk_and_closes_json(self):
        chunk1 = (
            '{"style": "2D cartoon", "refs": {"CH_JOE": "refs/CH_JOE.png", "BG_OFFICE": null}, '
            '"refPrompts": {"BG_OFFICE": "Empty office room."}, "beats": ['
            '{"starts_with": "First line of narration", "scene": 1, "location": "office", '
            '"framing": "MEDIUM", "type": "SCN", "motion": "ZI", "prompt": "One."}, '
            '{"starts_with": "Second line of narration", "scene": 1, "location": "office"'
        )
        chunk2 = (
            '[\n'
            '  {"starts_with": "Second line of narration", "scene": 1, "location": "office", '
            '"framing": "CLOSE_UP", "type": "CU", "motion": "ZO", "prompt": "Two."},\n'
            '  {"starts_with": "Third line of narration", "scene": 1, "location": "office", '
            '"framing": "WIDE_2SHOT", "type": "SCN", "motion": "ZI", "prompt": "Three."}\n'
            ']'
        )
        merged = lean_shots.join_continuation(chunk1, chunk2)
        got = lean_shots.parse(merged, ["ST", "ZI", "ZO"])
        self.assertIsNotNone(got)
        self.assertEqual(got["style"], "2D cartoon")
        self.assertEqual(got["refs"], {"CH_JOE": "refs/CH_JOE.png", "BG_OFFICE": None})
        self.assertEqual(got["refPrompts"], {"BG_OFFICE": "Empty office room."})
        self.assertEqual(len(got["beats"]), 3)
        self.assertEqual(got["beats"][1]["framing"], "CLOSE_UP")
        self.assertEqual(got["beats"][2]["starts_with"], "Third line of narration")

    def test_parse_strips_ai_motion_when_disabled(self):
        reply = json.dumps({
            "style": "2D cartoon",
            "beats": [{
                "starts_with": "First line of narration",
                "scene": 1,
                "location": "office",
                "framing": "MEDIUM",
                "type": "SCN",
                "motion": "ZI",
                "ai_motion": "Slow push in.",
                "prompt": "One.",
            }],
        })
        got_off = lean_shots.parse(reply, ["ZI"], allow_ai_motion=False)
        self.assertNotIn("ai_motion", got_off["beats"][0])
        got_on = lean_shots.parse(reply, ["ZI"], allow_ai_motion=True)
        self.assertEqual(got_on["beats"][0]["ai_motion"], "Slow push in.")

    def test_invented_ref_prompts_preserved_in_shotlist(self):
        cues = _cues([("Joe walks into the warehouse.", 0, 3000)])
        reply = json.dumps({
            "style": "2D cartoon",
            "refs": {"CH_JOE": None},
            "refPrompts": {"CH_JOE": "Joe in dark hoodie, plain neutral background."},
            "beats": [{
                "starts_with": "Joe walks into the warehouse.",
                "scene": 1,
                "location": "warehouse",
                "framing": "MEDIUM",
                "type": "SCN",
                "motion": "ZI",
                "refs": ["CH_JOE"],
                "prompt": "Joe (CH_JOE) walks into the warehouse.",
            }],
        })
        got = lean_shots.parse(reply, ["ZI"])
        meta = beatsmod.metadata(got)
        _, ranges, faults = lean_shots.check(
            got["beats"], cues, ["ZI"], 6.0, 0.2, plan_meta=meta
        )
        self.assertEqual(faults, [])
        shotlist, _ = beatsmod.build_shotlist(got["beats"], ranges, got["style"], meta, cues)
        self.assertIn("CH_JOE", shotlist["refs"])
        self.assertIsNone(shotlist["refs"]["CH_JOE"])
        self.assertIn("CH_JOE", shotlist["refPrompts"])
        self.assertEqual(shotlist["images"][0]["refs"], ["CH_JOE"])

    def test_type_restrictions_respected_in_prompt_and_check(self):
        from dataclasses import replace
        cues = _cues([("Joe checks his bank app.", 0, 3000)])
        restricted = replace(briefs.STANDARD, types={"max": {"INF": 0}, "graphics_max": 0})
        p = lean_shots.prompt(
            cues, style="2D", bible="", allowed=["ZI"], cap_s=6.0,
            types_spec=restricted.types,
        )
        self.assertIn("INF (infographic / diagram) is NEVER used", p)
        self.assertNotIn("GRAPHIC", p)

        beats = [{
            "starts_with": "Joe checks his bank app.",
            "scene": 1,
            "location": "office",
            "framing": "MEDIUM",
            "type": "INF",
            "motion": "ZI",
            "prompt": "Infographic chart.",
        }]
        _, _, faults = lean_shots.check(beats, cues, ["ZI"], 6.0, 0.2, profile=restricted)
        self.assertTrue(any("INF" in f for f in faults))

    def test_parse_fix_preserves_new_framing_and_location(self):
        beats = [
            {"starts_with": "Line one.", "scene": 1, "location": "lobby", "framing": "CLOSE_UP",
             "type": "CU", "motion": "ZI", "prompt": "One."},
            {"starts_with": "Line two.", "scene": 1, "location": "lobby", "framing": "CLOSE_UP",
             "type": "CU", "motion": "ZI", "prompt": "Two."},
        ]
        reply = json.dumps({
            "replace": [{
                "beat": 2,
                "original_starts_with": "Line two.",
                "with": [{
                    "starts_with": "Line two.",
                    "scene": 1,
                    "location": "lobby",
                    "framing": "TWO_SHOT",
                    "positions": "Joe left, Devin right",
                    "type": "SCN",
                    "motion": "ZO",
                    "prompt": "Wide two shot in lobby.",
                }],
            }]
        })
        fix = lean_shots.parse_fix(reply, ["ZI", "ZO"], allow_ai_motion=False)
        self.assertIsNotNone(fix)
        updated = beatsmod.apply_fix(beats, fix)
        self.assertEqual(updated[1]["framing"], "TWO_SHOT")
        self.assertEqual(updated[1]["positions"], "Joe left, Devin right")
        self.assertEqual(lean_shots.framing_faults(updated), [])


    def test_framing_aliases_normalize_two_shot_and_wide_people(self):
        self.assertEqual(lean_shots.normalize_framing("WIDE_2SHOT"), "TWO_SHOT")
        self.assertEqual(lean_shots.normalize_framing("ENV_WIDE"), "WIDE_ENV")
        self.assertEqual(lean_shots.normalize_framing("wide people"), "WIDE_PEOPLE")
        self.assertEqual(lean_shots.normalize_framing("GROUP_WIDE"), "WIDE_PEOPLE")

    def test_ref_and_position_faults_catches_missing_ref_prompt_and_unattached_char(self):
        cues = _cues([("Joe and Devin talk in the lobby.", 0, 3000)])
        meta = {"refs": {"CH_JOE": "refs/CH_JOE.png", "CH_DEVIN": "refs/CH_DEVIN.png"}, "refPrompts": {}}
        beats = [{
            "starts_with": "Joe and Devin talk in the lobby.",
            "scene": 1,
            "location": "lobby",
            "framing": "TWO_SHOT",
            "positions": "Joe left, Devin right",
            "type": "SCN",
            "motion": "ZI",
            "refs": ["CH_JOE", "BG_LOBBY"],
            "prompt": "Joe and Devin talk in the lobby.",
        }]
        _, _, faults = lean_shots.check(beats, cues, ["ZI"], 6.0, 0.2, plan_meta=meta)
        joined = "\n".join(faults)
        self.assertIn("BG_LOBBY", joined)
        self.assertIn("CH_JOE", joined)
        self.assertIn("devin", joined.lower())
        self.assertIn("left` and `right", joined)


    def test_screen_direction_faults_allows_different_seating_in_new_scene(self):
        beats = [
            {"scene": 1, "location": "office", "positions": "Joe left, Devin right"},
            {"scene": 2, "location": "parking lot", "positions": "Joe left"},
            {"scene": 3, "location": "office", "positions": "Devin left, Joe right"},
        ]
        self.assertEqual(lean_shots.screen_direction_faults(beats), [])

    def test_screen_direction_faults_catches_swap_across_scene_id_in_same_room(self):
        beats = [
            {"scene": 1, "location": "office", "positions": "Joe left, Devin right"},
            {"scene": 2, "location": "office", "positions": "Devin left, Joe right"},
        ]
        faults = lean_shots.screen_direction_faults(beats)
        self.assertEqual(len(faults), 2)
        self.assertIn("beat 2", faults[0])

    def test_ref_and_position_faults_catches_swapped_sides_in_prompt_and_interior_mismatch(self):
        cues = _cues([("Joe and Renata talk outside the car.", 0, 3000)])
        meta = {
            "refs": {
                "CH_JOE": "refs/CH_JOE.png",
                "CH_RENATA": "refs/CH_RENATA.png",
                "BG_CAR": None,
            },
            "refPrompts": {"BG_CAR": "Empty car interior, cloth seats, plain lighting."},
        }
        beats = [{
            "starts_with": "Joe and Renata talk outside the car.",
            "scene": 1,
            "location": "street",
            "framing": "TWO_SHOT",
            "positions": "Joe left, Renata right",
            "type": "SCN",
            "motion": "ZI",
            "refs": ["CH_JOE", "CH_RENATA", "BG_CAR"],
            "prompt": "Exterior street shot: Renata (CH_RENATA) on the left and Joe (CH_JOE) on the right beside BG_CAR.",
        }]
        _, _, faults = lean_shots.check(beats, cues, ["ZI"], 6.0, 0.2, plan_meta=meta)
        joined = "\n".join(faults)
        self.assertIn("puts 'joe' on the left, but `prompt` puts 'joe' on the right", joined)
        self.assertIn("interior reference", joined)

    def test_parse_merges_cutoff_and_restarted_json_block_in_single_reply(self):
        reply = (
            '```json\n'
            '{"style": "2D cartoon", "refs": {"CH_JOE": "refs/CH_JOE.png"}, "beats": [\n'
            '  {"starts_with": "It is 8 05 on a Saturday", "scene": 1, "location": "steps", '
            '"framing": "WIDE_ENV", "type": "SCN", "motion": "ZO", "prompt": "Opening."},\n'
            '  {"starts_with": "Orrin listens with his eyes", "scene": 13, "location'
            '```json\n'
            '{"style": "2D cartoon", "beats": [\n'
            '  {"starts_with": "Orrin listens with his eyes", "scene": 13, "location": "porch", '
            '"framing": "MEDIUM", "type": "SCN", "motion": "ZI", "prompt": "Orrin."}\n'
            ']}\n```'
        )
        got = lean_shots.parse(reply, ["ZI", "ZO"])
        self.assertIsNotNone(got)
        self.assertEqual(len(got["beats"]), 2)
        self.assertEqual(got["beats"][0]["starts_with"], "It is 8 05 on a Saturday")
        self.assertEqual(got["refs"], {"CH_JOE": "refs/CH_JOE.png"})


if __name__ == "__main__":
    unittest.main()
