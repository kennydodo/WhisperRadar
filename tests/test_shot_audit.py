import unittest

from whisperradar import shot_audit


class ShotAuditTests(unittest.TestCase):
    def test_clean_shotlist_passes_with_zero_findings(self):
        sl = {
            "refs": {
                "CH_JOE_30-40": "refs/CH_JOE_30-40.jpeg",
                "OBJ_YELLOW_PAD": "refs/OBJ_YELLOW_PAD.png",
                "BG_OFFICE": None,
            },
            "refPrompts": {"BG_OFFICE": "Empty office interior."},
            "shots": [{"cues": "1-2", "asset": "S01_01_SCN_ZI.png"}],
            "images": [{
                "file": "S01_01_SCN_ZI.png",
                "refs": ["CH_JOE_30-40", "OBJ_YELLOW_PAD", "BG_OFFICE"],
                "prompt": "Inside the office (BG_OFFICE) interior, 40-year-old Joe (CH_JOE_30-40) writes on a yellow pad (OBJ_YELLOW_PAD).",
            }],
        }
        res = shot_audit.audit_shotlist(sl)
        self.assertEqual(res["flagged_count"], 0)
        self.assertEqual(res["findings"], [])

    def test_flags_ch_obj_bg_and_position_mismatches(self):
        sl = {
            "refs": {
                "CH_JOE": "refs/CH_JOE.jpeg",
                "CH_JOE_50S": "refs/CH_JOE_50S.jpeg",
                "CH_DEVIN": "refs/CH_DEVIN.png",
                "OBJ_PEWTER_COROLLA": "refs/OBJ_PEWTER_COROLLA.png",
                "BG_CAR": None,
            },
            "refPrompts": {"BG_CAR": "Empty car interior."},
            "shots": [{"cues": "1-3", "asset": "S01_01_SCN_ZI.png"}],
            "images": [{
                "file": "S01_01_SCN_ZI.png",
                "refs": ["CH_JOE", "BG_CAR"],
                "prompt": "Exterior shot: 55-year-old Joe (CH_JOE) and Devin beside a pewter corolla, Devin on the left and Joe on the right, using BG_CAR.",
            }],
        }
        beats = {
            "beats": [{
                "location": "parking lot",
                "positions": "Joe left, Devin right",
                "prompt": sl["images"][0]["prompt"],
            }]
        }
        res = shot_audit.audit_shotlist(sl, beats=beats)
        kinds = {f["kind"] for f in res["findings"]}
        msgs = "\n".join(f["message"] for f in res["findings"])
        self.assertIn("CH", kinds)
        self.assertIn("OBJ", kinds)
        self.assertIn("BG", kinds)
        self.assertIn("POS", kinds)
        self.assertIn("CH_JOE_50S", msgs)
        self.assertIn("Devin".lower(), msgs.lower())
        self.assertIn("pewter corolla", msgs)
        self.assertIn("interior reference", msgs)

    def test_ignores_negated_character_and_tagged_compound_object_and_multi_bg(self):
        sl = {
            "refs": {
                "CH_JOE": "refs/CH_JOE.png",
                "CH_NOELLE": "refs/CH_NOELLE.png",
                "CH_EZRA": "refs/CH_EZRA.png",
                "CH_EZRA_YOUNG": "refs/CH_EZRA_YOUNG.png",
                "CH_RENATA": "refs/CH_RENATA.png",
                "OBJ_PHONE": "refs/OBJ_PHONE.png",
                "OBJ_CALCULATOR": "refs/OBJ_CALCULATOR.png",
                "OBJ_WHITEBOARD": "refs/OBJ_WHITEBOARD.png",
                "BG_STEPS": None,
                "BG_DRIVEWAY": None,
                "BG_KITCHEN": None,
            },
            "refPrompts": {
                "BG_STEPS": "Back steps exterior.",
                "BG_DRIVEWAY": "Driveway exterior.",
                "BG_KITCHEN": "Kitchen with integrated whiteboard.",
            },
            "shots": [{"cues": "1-2", "asset": "S01_01_SCN_ZI.png"}],
            "images": [{
                "file": "S01_01_SCN_ZI.png",
                "refs": ["CH_NOELLE", "CH_EZRA", "OBJ_PHONE", "BG_STEPS", "BG_DRIVEWAY", "BG_KITCHEN"],
                "prompt": (
                    "Noelle (CH_NOELLE) and teenage Ezra (CH_EZRA) work with no invented visit from Joe "
                    "(Joe is not present; Renata remains in the adjoining kitchen), reading Amos's reply "
                    "on a phone calculator (OBJ_PHONE) beside the refrigerator whiteboard (the small existing board "
                    "integrated in BG_KITCHEN) after the earlier whiteboard celebration, between BG_STEPS and BG_DRIVEWAY."
                ),
            }],
        }
        res = shot_audit.audit_shotlist(sl)
        self.assertEqual(res["findings"], [])


if __name__ == "__main__":
    unittest.main()
