"""A row whose record changed after its prompt was written is not re-approved by the refresh:
the phrase checks cannot tell that the prompt was written for the old record."""
import json
import unittest

from tests import test_safe_corrections as t
from whisperradar import storyboard as sb


class Base(t.SafeCorrectionTests):
    pass


# the inherited tests run in their own module; here only the new ones
for _n in [n for n in dir(Base) if n.startswith("test_")]:
    setattr(Base, _n, None)


class ChangedRecordTests(Base):
    def seed_with_snapshot(self, edit=None, edit_value=None):
        """Prompt written for the record as it is; then `edit` changes one field of the row."""
        r = t.srow()
        fields = sb.field_hashes(r)
        edited = dict(r)
        if edit:
            edited[edit] = edit_value
        sb.save(self.pdir, [edited], [(1, 2)], "style", approved=True,
                compiled={"S01_01": sb.row_hash(r)}, **t.MAPS,
                compiled_refs={"S01_01": ["CH_JOE", "OBJ_BIN"]},
                compiled_fields={"S01_01": fields})
        self.shot = {"shots": [], "images": [{"file": "S01_01", "prompt": t.GOOD,
                                              "refs": ["CH_JOE", "OBJ_BIN"]}]}
        (self.pdir / "shotlist.json").write_text(json.dumps(self.shot), encoding="utf-8")

    def refresh(self):
        v = self.version(sb.path(self.pdir))
        self.client.post(f"/studio/{self.pid}/storyboard/refresh", data={"base_version": v})
        return sb.load(self.pdir)

    def test_a_changed_action_is_held_even_when_the_prompt_passes_the_checks(self):
        self.seed_with_snapshot("action", "walks away from the bin")
        self.assertEqual(sb.out_of_date(sb.load(self.pdir)), ["S01_01"])
        got = sb.refresh_reviewed(sb.load(self.pdir), self.shot)
        self.assertEqual(got["refresh"], [])
        self.assertIn("action changed", got["held"]["S01_01"][0])
        self.refresh()
        self.assertEqual(sb.out_of_date(sb.load(self.pdir)), ["S01_01"])
        self.assertFalse(self.backups("storyboard_before_refresh_*.json"))

    def test_a_changed_state_is_held(self):
        self.seed_with_snapshot("states", "bin: tipped over")
        got = sb.refresh_reviewed(sb.load(self.pdir), self.shot)
        self.assertIn("states", got["held"]["S01_01"][0])

    def test_a_note_only_change_can_still_be_refreshed(self):
        self.seed_with_snapshot("framing", "over Joe's shoulder")
        self.assertEqual(sb.out_of_date(sb.load(self.pdir)), ["S01_01"])
        got = sb.refresh_reviewed(sb.load(self.pdir), self.shot)
        self.assertEqual(got["refresh"], ["S01_01"])
        self.assertEqual(sb.field_hashes(sb.load(self.pdir)["rows"][0]),
                         got["compiled_fields"]["S01_01"])

    def test_without_a_snapshot_the_old_behaviour_stays(self):
        self.seed(prompt=t.GOOD, stale=True)
        self.assertNotIn("compiled_fields", sb.load(self.pdir))
        got = sb.refresh_reviewed(sb.load(self.pdir), self.shot)
        self.assertEqual(got["refresh"], ["S01_01"])

    def test_the_snapshot_survives_a_row_edit_and_names_the_change(self):
        self.seed_with_snapshot()
        before = sb.load(self.pdir)["compiled_fields"]
        row = dict(sb.load(self.pdir)["rows"][0], action="something else")
        sb.save(self.pdir, [row], [(1, 2)], "style", approved=True,
                compiled=sb.load(self.pdir)["compiled"])
        self.assertEqual(sb.load(self.pdir)["compiled_fields"], before)
        self.assertEqual(sb.changed_fields(row, before["S01_01"]), ["action"])

    def test_a_written_prompt_records_its_snapshot(self):
        r = t.srow()
        h = sb.field_hashes(r)
        self.assertTrue(set(h) >= {"who", "where", "status", "action"})
        self.assertEqual(sb.changed_fields(r, h), [])


if __name__ == "__main__":
    unittest.main()


class PromptStageRecordsSnapshotTests(unittest.TestCase):
    def test_a_finished_prompt_run_stores_the_fields_it_was_written_for(self):
        from tests import test_prompt_judge as tpj
        from whisperradar import storyboard as sbmod
        h = tpj.tsb.RunTests("setup")
        self.addCleanup(h.doCleanups)
        ws, pdir, asked, saved, tr = h.setup([h.prompts(tpj.OK)])
        h.approved(pdir)
        ws.run_storyboard_prompts(None, 1, tr, "zai", log=lambda m: None, prompt_judge=None)
        data = sbmod.load(pdir)
        snap = data.get("compiled_fields") or {}
        self.assertEqual(set(snap), {r["asset"] for r in data["rows"]})
        for r in data["rows"]:
            self.assertEqual(snap[r["asset"]], sbmod.field_hashes(r))
