"""The optional judge pass on the finished prompts (storyboard -> prompts): after the code
checks pass, a second chat reviews who does what, ownership and continuity. An unusable
verdict, or an unreachable judge, holds the candidate: shotlist.json is not changed and a
retry reuses the saved prompts instead of asking the writer for all of them again."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import test_storyboard as tsb  # noqa: E402

OK = [{"n": 1, "prompt": "Joe walks into a restaurant."},
      {"n": 2, "prompt": "Joe carries a tray past the restaurant counter."},
      {"n": 3, "prompt": "Joe packs a leather bag in the workshop."}]


def verdict(passed, faults=()):
    return "```json\n" + json.dumps({"pass": passed, "faults": list(faults)}) + "\n```"


class PromptJudgeTests(unittest.TestCase):
    def setUp(self):
        self.h = tsb.RunTests("setup")           # the storyboard tests' fake transport helpers
        self.addCleanup(self.h.doCleanups)

    def start(self, replies):
        ws, pdir, asked, saved, t = self.h.setup(replies)
        self.h.approved(pdir)
        return ws, pdir, asked, saved, t

    def run_it(self, ws, t, judge="judge"):
        return ws.run_storyboard_prompts(None, 1, t, "zai", log=lambda m: None, prompt_judge=judge)

    def test_no_judge_is_the_old_behaviour(self):
        ws, pdir, asked, saved, t = self.start([self.h.prompts(OK)])
        self.run_it(ws, t, judge=None)
        self.assertEqual(len(asked), 1)
        self.assertEqual(len(saved), 1)

    def test_an_approving_review_saves_the_shotlist(self):
        ws, pdir, asked, saved, t = self.start([self.h.prompts(OK), verdict(True)])
        self.run_it(ws, t)
        self.assertEqual(len(asked), 2)
        self.assertIn("independent reviewer", asked[1])
        self.assertIn("WHO DOES WHAT", asked[1])
        self.assertIn("CHANNEL TEST RULES", asked[1])
        self.assertIn("Joe carries a tray", asked[1])
        self.assertEqual(len(saved), 1)
        self.assertFalse((pdir / ws.PROMPT_CANDIDATE_FILE).exists())

    def test_a_rejection_goes_back_to_the_writer_then_is_reviewed_again(self):
        bad = verdict(False, [{"n": 2, "problem": "Joe hands the tray to the waiter, reversed.",
                               "fix": "the waiter hands it to Joe"}])
        fix = self.h.prompts([{"n": 2, "prompt": "Joe takes the tray from the waiter at the restaurant counter."}])
        ws, pdir, asked, saved, t = self.start([self.h.prompts(OK), bad, fix, verdict(True)])
        self.run_it(ws, t)
        self.assertEqual(len(asked), 4)
        self.assertIn("Fix ONLY these rows", asked[2])
        self.assertIn("reversed", asked[2])
        self.assertIn("Joe takes the tray", saved[0]["images"][1]["prompt"])

    def test_an_unusable_verdict_holds_the_candidate_and_changes_nothing(self):
        ws, pdir, asked, saved, t = self.start([self.h.prompts(OK), "no idea", "still no idea"])
        with self.assertRaises(ws.StageFailed) as cm:
            self.run_it(ws, t)
        self.assertIn("no usable verdict", str(cm.exception))
        self.assertEqual(saved, [])
        self.assertFalse((pdir / "shotlist.json").exists())
        self.assertTrue((pdir / ws.PROMPT_CANDIDATE_FILE).is_file())

    def test_a_verdict_that_contradicts_itself_is_unusable(self):
        for bad in (verdict(True, [{"n": 1, "problem": "x"}]), verdict(False, [])):
            ws, pdir, asked, saved, t = self.start([self.h.prompts(OK), bad, bad])
            with self.assertRaises(ws.StageFailed):
                self.run_it(ws, t)
            self.assertEqual(saved, [])

    def test_retry_reuses_the_candidate_and_only_repeats_the_review(self):
        ws, pdir, asked, saved, t = self.start([self.h.prompts(OK), "no idea", "no idea"])
        with self.assertRaises(ws.StageFailed):
            self.run_it(ws, t)
        t2_replies = [verdict(True)]
        ws2, _p, asked2, saved2, t2 = self.h.setup(t2_replies)
        # same production folder: point the second run at the first run's folder
        ws2.ep._context()["pdir"] = pdir
        self.run_it(ws2, t2)
        self.assertEqual(len(asked2), 1)                  # the review only, no writer
        self.assertIn("independent reviewer", asked2[0])
        self.assertEqual(len(saved2), 1)
        self.assertEqual(len(saved2[0]["images"]), 3)
        self.assertFalse((pdir / ws.PROMPT_CANDIDATE_FILE).exists())

    def test_a_candidate_for_a_changed_storyboard_is_ignored(self):
        ws, pdir, asked, saved, t = self.start([self.h.prompts(OK), "x", "x"])
        with self.assertRaises(ws.StageFailed):
            self.run_it(ws, t)
        from whisperradar import storyboard as sb
        rows = [dict(r) for r in tsb.THREE]
        rows[0]["action"] = "Joe sprints into a different restaurant."
        sb.save(pdir, rows, [(1, 2), (3, 4), (5, 6)], "Flat doodles", approved=True)
        ws2, _p, asked2, saved2, t2 = self.h.setup([self.h.prompts(OK), verdict(True)])
        ws2.ep._context()["pdir"] = pdir
        self.run_it(ws2, t2)
        self.assertEqual(len(asked2), 2)                  # the writer was asked again

    def test_an_unreachable_judge_keeps_the_candidate(self):
        ws, pdir, asked, saved, t = self.start([self.h.prompts(OK)])

        class Down:
            calls = 0

            def ask(self, site, text, files, new_chat=True, ready=None):
                Down.calls += 1
                if Down.calls == 1:
                    return t_first
                raise RuntimeError("judge chat closed")
        t_first = self.h.prompts(OK)
        with self.assertRaises(RuntimeError):
            self.run_it(ws, Down())
        self.assertEqual(saved, [])
        self.assertTrue((pdir / ws.PROMPT_CANDIDATE_FILE).is_file())


class WiringTests(unittest.TestCase):
    def test_the_form_and_route_carry_the_option(self):
        page = (ROOT / "whisperradar" / "templates" / "studio_detail.html").read_text(encoding="utf-8")
        form = page.split('/webchat/storyboard-prompts"')[1].split("</form>")[0]
        self.assertIn('name="prompt_judge"', form)
        app = (ROOT / "whisperradar" / "webapp.py").read_text(encoding="utf-8")
        self.assertIn('options["prompt_judge"] = request.form.get("prompt_judge") == "on"', app)
        self.assertIn('request.form.get("prompt_judge") == "on"))\n                and writer == judge', app)


if __name__ == "__main__":
    unittest.main()
