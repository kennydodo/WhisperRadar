"""One person, several age or period versions: a row attaches the ONE version its status or its
`versions` field names, never every version, and never one guessed from a reference name."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from whisperradar import storyboard as sb

CHARS = {"Joe": ["CH_JOE_TEEN", "CH_JOE_ADULT"], "Hazel": ["CH_HAZEL"]}
RV = {"CH_JOE_TEEN": {"when": "past", "age": "15"}, "CH_JOE_ADULT": {"when": "present", "age": "40"}}


def row(**kw):
    base = {"starts_with": "x y z", "scene": 1, "type": "SCN", "motion": "ZI", "who": ["Joe"],
            "where": "kitchen", "objects": [], "status": "actual", "action": "stands"}
    base.update(kw)
    return base


def refs(r, chars=CHARS, rv=RV):
    return sb.expected_refs(r, chars, {}, None, rv)


class ResolveTests(unittest.TestCase):
    def test_status_picks_the_version(self):
        self.assertEqual(refs(row(status="remembered")), ["CH_JOE_TEEN"])
        self.assertEqual(refs(row(status="actual")), ["CH_JOE_ADULT"])

    def test_the_row_can_name_its_version(self):
        r = row(status="actual", versions="Joe: CH_JOE_ADULT")
        self.assertEqual(refs(r), ["CH_JOE_ADULT"])

    def test_a_name_that_looks_like_an_age_is_never_read(self):
        # no metadata: both are attached exactly as before, nothing is guessed from "TEEN"
        self.assertEqual(refs(row(status="remembered"), rv={}), ["CH_JOE_TEEN", "CH_JOE_ADULT"])
        self.assertEqual(refs(row(status="remembered"), rv=None), ["CH_JOE_TEEN", "CH_JOE_ADULT"])

    def test_a_reference_without_metadata_is_always_attached(self):
        chars = {"Joe": ["CH_JOE_TEEN", "CH_JOE_ADULT", "CH_JOE_GROUP"]}
        self.assertEqual(refs(row(status="remembered"), chars=chars),
                         ["CH_JOE_GROUP", "CH_JOE_TEEN"])

    def test_a_person_without_versions_is_unchanged(self):
        self.assertEqual(refs(row(who=["Hazel"], status="remembered")), ["CH_HAZEL"])

    def test_parents_keep_both_references(self):
        chars = {"Sam's parents": ["CH_SAM_FATHER", "CH_SAM_MOTHER"]}
        self.assertEqual(refs(row(who=["Sam's parents"]), chars=chars),
                         ["CH_SAM_FATHER", "CH_SAM_MOTHER"])


class ProblemTests(unittest.TestCase):
    def problem(self, **kw):
        return sb.person_refs(row(**kw), "Joe", CHARS["Joe"], RV)

    def test_two_present_versions_need_a_choice_and_attach_none(self):
        rv = {"CH_JOE_TEEN": {"when": "present"}, "CH_JOE_ADULT": {"when": "present"}}
        got, problem = sb.person_refs(row(), "Joe", CHARS["Joe"], rv)
        self.assertEqual(got, [])
        self.assertIn("2 versions of Joe fit", problem)

    def test_a_planned_row_says_nothing_about_age_so_it_needs_a_choice(self):
        got, problem = self.problem(status="planned")
        self.assertEqual(got, [])
        self.assertIn("fit this row", problem)
        got, problem = self.problem(status="planned", versions="Joe: CH_JOE_ADULT")
        self.assertEqual((got, problem), (["CH_JOE_ADULT"], ""))

    def test_no_version_for_the_time(self):
        rv = {"CH_JOE_ADULT": {"when": "present"}, "CH_JOE_TEEN": {"when": "present"}}
        got, problem = sb.person_refs(row(status="remembered"), "Joe", CHARS["Joe"], rv)
        self.assertEqual(got, [])
        self.assertIn("no version of Joe is marked past", problem)

    def test_a_flashback_row_cannot_name_the_present_version(self):
        got, problem = self.problem(status="remembered", versions="Joe: CH_JOE_ADULT")
        self.assertEqual(got, [])
        self.assertIn("remembered", problem)
        self.assertIn("CH_JOE_ADULT", problem)

    def test_naming_somebody_elses_reference_is_refused(self):
        got, problem = self.problem(versions="Joe: CH_HAZEL")
        self.assertEqual(got, [])
        self.assertIn("not one of", problem)

    def test_version_faults_name_the_row(self):
        rows = [row(status="remembered"), row(status="planned")]
        f = sb.version_faults(rows, ["S01_01", "S01_02"], CHARS, RV)
        self.assertEqual(len(f), 1)
        self.assertTrue(f[0].startswith("S01_02:"), f)
        self.assertEqual(sb.version_faults(rows, ["a", "b"], CHARS, None), [])


class ParseTests(unittest.TestCase):
    def test_parse_versions(self):
        self.assertEqual(sb.parse_versions("Joe: CH_JOE_TEEN; Hazel = ch_hazel_old."),
                         {"joe": "CH_JOE_TEEN", "hazel": "CH_HAZEL_OLD"})
        self.assertEqual(sb.parse_versions("Joe is young"), {})

    def test_clean_ref_versions(self):
        self.assertEqual(sb.clean_ref_versions({"CH_A": {"when": "PAST", "age": " 15 "},
                                                "CH_B": {"when": "later"}, "CH_C": "x"}),
                         {"CH_A": {"when": "past", "age": "15"}, "CH_B": {"when": "any"}})


class ApprovalTests(unittest.TestCase):
    def test_the_versions_field_is_part_of_the_approved_row(self):
        a = row(versions="Joe: CH_JOE_TEEN")
        self.assertNotEqual(sb.row_hash(a), sb.row_hash(row()))
        self.assertNotEqual(sb.row_hash(a), sb.row_hash(row(versions="Joe: CH_JOE_ADULT")))

    def test_changed_metadata_marks_the_row_out_of_date(self):
        r = dict(row(status="remembered"), asset="S01_01")
        base = {"approved": True, "rows": [r], "characters": CHARS, "locations": {}, "objects": {},
                "compiled": {"S01_01": sb.row_hash(r)}, "compiled_refs": {"S01_01": ["CH_JOE_TEEN"]},
                "ref_versions": RV}
        self.assertEqual(sb.out_of_date(base), [])
        changed = dict(base, ref_versions={"CH_JOE_TEEN": {"when": "present"},
                                           "CH_JOE_ADULT": {"when": "past"}})
        self.assertEqual(sb.out_of_date(changed), ["S01_01"])

    def test_save_keeps_the_metadata_and_omits_it_when_there_is_none(self):
        with tempfile.TemporaryDirectory() as t:
            sb.save(t, [row()], [(1, 2)], "s", ref_versions=RV)
            self.assertEqual(sb.load(t)["ref_versions"], RV)
            sb.save(t, [row()], [(1, 2)], "s")                 # None keeps what the file has
            self.assertEqual(sb.load(t)["ref_versions"], RV)
        with tempfile.TemporaryDirectory() as t:
            sb.save(t, [row()], [(1, 2)], "s")
            self.assertNotIn("ref_versions", sb.load(t))


class ShotlistTests(unittest.TestCase):
    def sbd(self, r):
        return {"approved": True, "rows": [dict(r, asset="S01_01")], "characters": CHARS,
                "locations": {}, "objects": {}, "ref_versions": RV}

    def data(self, refs_, prompt):
        return {"images": [{"file": "S01_01", "prompt": prompt, "refs": refs_}]}

    def test_a_flashback_image_that_also_carries_the_present_joe_is_refused(self):
        r = row(status="remembered", where="kitchen")
        f = sb.shotlist_context_faults(
            self.sbd(r), self.data(["CH_JOE_TEEN", "CH_JOE_ADULT"],
                                   "Joe (CH_JOE_TEEN) in the kitchen, Joe (CH_JOE_ADULT)."))
        self.assertTrue(any("CH_JOE_ADULT" in x and "approved maps" in x for x in f), f)

    def test_the_matching_version_passes(self):
        r = row(status="remembered", where="kitchen")
        self.assertEqual(sb.shotlist_context_faults(
            self.sbd(r), self.data(["CH_JOE_TEEN"], "Joe (CH_JOE_TEEN) in the kitchen.")), [])

    def test_an_unresolvable_row_is_reported(self):
        r = row(status="planned", where="kitchen")
        f = sb.shotlist_context_faults(
            self.sbd(r), self.data(["CH_JOE_TEEN"], "Joe (CH_JOE_TEEN) in the kitchen."))
        self.assertTrue(any("versions of Joe fit" in x for x in f), f)


class ApproveRouteTests(unittest.TestCase):
    """The storyboard page cannot approve a row whose person has no single version."""

    def setUp(self):
        from tests import wr_tmp  # noqa: F401
        from tests.test_storyboard import ALLOWED, make_cues
        from whisperradar import briefs, db, studio
        from whisperradar import webstages as ws
        from whisperradar.config import load_config
        from whisperradar.webapp import create_app, _file_version
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(__file__).resolve().parents[1]
        self.cfg = load_config(root / "config.yaml")
        self.cfg.db_path = Path(self.tmp.name) / "wr.db"
        self.cfg.studio_dir = Path(self.tmp.name) / "studio"
        conn = db.connect(self.cfg.db_path)
        db.init_db(conn)
        self.pid = db.create_production(conn, "V Title", "general", None, None)
        db.update_production(conn, self.pid, stage="shots")
        conn.commit()
        conn.close()
        self.pdir = studio.prod_dir(self.cfg, self.pid)
        self.pdir.mkdir(parents=True, exist_ok=True)
        prof = briefs.resolve_profile("custom", custom=json.dumps({"allowed": ALLOWED}))
        plan = {"cues": make_cues(4.0), "profile": prof}
        p = mock.patch.object(ws, "_storyboard_inputs",
                              return_value=({}, plan, prof, 12.0, 0, ALLOWED))
        p.start()
        self.addCleanup(p.stop)
        self.client = create_app(self.cfg).test_client()
        self.version = _file_version

    def post(self, status, action):
        from tests.test_storyboard import THREE
        rows = [dict(r, who=["Joe"], status=status) for r in THREE]
        sb.save(self.pdir, rows, [(1, 2), (3, 4), (5, 6)], "style", characters=CHARS,
                ref_versions=RV)
        form = {}
        for n, r in enumerate(rows, 1):
            for k in sb.EDITABLE:
                form[f"{k}_{n}"] = (", ".join(r.get(k) or []) if k in ("who", "objects")
                                    else str(r.get(k, "")))
        form["base_version"] = self.version(sb.path(self.pdir))
        return self.client.post(f"/studio/{self.pid}/storyboard/{action}", data=form)

    def test_an_unresolvable_row_cannot_be_approved(self):
        self.post("planned", "approve")
        self.assertFalse(sb.load(self.pdir)["approved"])
        self.assertTrue(any("versions of Joe fit" in x for x in sb.load(self.pdir)["faults"]))

    def test_a_resolvable_row_is_approved(self):
        self.post("remembered", "approve")
        self.assertTrue(sb.load(self.pdir)["approved"], sb.load(self.pdir)["faults"])


class FormTests(unittest.TestCase):
    def test_format_and_parse_round_trip(self):
        text = sb.format_ref_versions(["CH_JOE_TEEN", "CH_JOE_ADULT", "CH_X"], RV)
        self.assertEqual(text, "CH_JOE_TEEN: past, 15; CH_JOE_ADULT: present, 40")
        self.assertEqual(sb.parse_ref_versions(text), RV)

    def test_parse_accepts_a_missing_age_and_ignores_junk(self):
        self.assertEqual(sb.parse_ref_versions("CH_A: past; nonsense; CH_B = any 12"),
                         {"CH_A": {"when": "past"}, "CH_B": {"when": "any", "age": "12"}})
        self.assertEqual(sb.parse_ref_versions(""), {})

    def test_a_form_without_the_cell_changes_nothing(self):
        self.assertIsNone(sb.apply_ref_versions({"char_name_1": "Joe"}))
        self.assertEqual(sb.apply_ref_versions({"ver_1": "CH_JOE_TEEN: past, 15", "ver_2": ""}),
                         {"CH_JOE_TEEN": {"when": "past", "age": "15"}})
        self.assertEqual(sb.apply_ref_versions({"ver_1": ""}), {})


class PageTests(ApproveRouteTests):
    """The Review page shows and saves the metadata and the row's versions."""

    def page(self):
        return self.client.get(f"/studio/{self.pid}/storyboard/edit").data.decode("utf-8")

    def test_the_page_shows_the_cells(self):
        from tests.test_storyboard import THREE
        sb.save(self.pdir, [dict(r, who=["Joe"], versions="Joe: CH_JOE_TEEN") for r in THREE],
                [(1, 2), (3, 4), (5, 6)], "style", characters=CHARS, ref_versions=RV)
        html = self.page()
        self.assertIn("name='versions_1'", html)
        self.assertIn("Joe: CH_JOE_TEEN", html)
        self.assertIn("name='ver_1'", html)
        self.assertIn("CH_JOE_TEEN: past, 15; CH_JOE_ADULT: present, 40", html)

    def post_with(self, ver, **row_over):
        from tests.test_storyboard import THREE
        rows = [dict(r, who=["Joe"], status="remembered", **row_over) for r in THREE]
        sb.save(self.pdir, rows, [(1, 2), (3, 4), (5, 6)], "style", characters=CHARS)
        form = {}
        for n, r in enumerate(rows, 1):
            for k in sb.EDITABLE:
                form[f"{k}_{n}"] = (", ".join(r.get(k) or []) if k in ("who", "objects")
                                    else str(r.get(k, "")))
        form["char_name_1"] = "Joe"
        form["char_refs_1"] = "CH_JOE_TEEN, CH_JOE_ADULT"
        form["ver_1"] = ver
        form["base_version"] = self.version(sb.path(self.pdir))
        return self.client.post(f"/studio/{self.pid}/storyboard/approve", data=form)

    def test_saving_the_cell_stores_the_metadata_and_approves(self):
        self.post_with("CH_JOE_TEEN: past, 15; CH_JOE_ADULT: present, 40")
        d = sb.load(self.pdir)
        self.assertEqual(d["ref_versions"], RV)
        self.assertTrue(d["approved"], d["faults"])

    def test_two_versions_marked_alike_cannot_be_approved(self):
        self.post_with("CH_JOE_TEEN: any; CH_JOE_ADULT: any")
        d = sb.load(self.pdir)
        self.assertFalse(d["approved"])
        self.assertTrue(any("versions of Joe fit" in x for x in d["faults"]), d["faults"])

    def test_a_row_can_settle_it(self):
        self.post_with("CH_JOE_TEEN: any; CH_JOE_ADULT: any", versions="Joe: CH_JOE_TEEN")
        self.assertTrue(sb.load(self.pdir)["approved"], sb.load(self.pdir)["faults"])

    def test_clearing_the_cell_removes_the_metadata(self):
        self.post_with("CH_JOE_TEEN: past, 15")
        self.assertIn("ref_versions", sb.load(self.pdir))
        self.post_with("")
        self.assertNotIn("ref_versions", sb.load(self.pdir))


from tests import test_storyboard as _tsb  # noqa: E402


class JudgeVersionsTests(_tsb.StoryboardJudgePromptTests):
    """The storyboard reviewer is told which reference is the past or present version."""

    def reply(self, **kw):
        rows = [dict(r, who=["Joe"], status="remembered", **kw) for r in _tsb.THREE]
        sb.save(self.pdir, rows, [(1, 2), (3, 4), (5, 6)], "style", characters=CHARS, **(
            {"ref_versions": RV} if self.with_versions else {}))
        r = self.post()
        self.assertEqual(r.status_code, 200, r.data)
        d = r.get_json()
        return d["prompt"], d["prompt"] + "".join(f["text"] for f in d["files"])

    with_versions = True

    def test_the_reviewer_gets_versions_and_the_rule(self):
        p, files = self.reply(versions="Joe: CH_JOE_TEEN")
        self.assertIn("PERSON VERSIONS", p)
        self.assertIn('"when": "past"', files)           # the metadata reaches the reviewer
        self.assertIn('"age": "15"', files)
        self.assertIn("Joe: CH_JOE_TEEN", files)         # and the row's own choice

    def test_without_versions_the_prompt_is_unchanged(self):
        self.with_versions = False
        p, files = self.reply()
        self.assertNotIn("PERSON VERSIONS", p)
        self.assertNotIn('"when"', files)


for _n in [n for n in dir(_tsb.StoryboardJudgePromptTests) if n.startswith("test_")]:
    setattr(JudgeVersionsTests, _n, None)


if __name__ == "__main__":
    unittest.main()
