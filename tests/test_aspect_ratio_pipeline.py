"""Aspect-ratio pipeline: motion code -> requested aspect, per path.

Covers the 2026-09 aspect work in WhisperRadar without any network or spend:

  Renderly API   run_imagegen runs ImgToVideo.Cli export-batch first, so
                 ImageGen --renderly requests the per-file "aspect" (21:9 for
                 PL/PR/PV; PU/PD deliberately stay 16:9 - the paid path never
                 spends a generation on a shape Flow gives away for free).
                 The API is only a fallback now that Flow renders 21:9.
  FlowBatch      prepare_flowbatch_job writes per-item aspectRatio (PL/PR/PV =
                 21:9, PU/PD = 1:1); every other motion keeps the job default
                 16:9.
  Quota fallback run_imagegen's exit 3 becomes RenderlyQuotaExhausted, and
                 autorun._run_images finishes the rest through FlowBatch.

The expected values below mirror the source tables exactly:
  ImgToVideo.Cli/Program.cs      `canvas` / `aspect`
  whisperradar/studio.py         FLOWBATCH_ASPECT_BY_MOTION

Run: python -m unittest discover -s tests
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import wr_tmp  # noqa: E402

from whisperradar.config import load_config  # noqa: E402
from whisperradar import autorun, db, services, studio  # noqa: E402

# Every motion code the shotlist can emit (the suffix of "<name>_<MOTION>.png").
MOTIONS = ["ST", "ZI", "ZO", "PL", "PR", "PU", "PD", "PV"]

# ImgToVideo.Cli export-batch writes these into out\image-batch.json["images"].
RENDERLY_API_ASPECT = {
    "ST": "16:9", "ZI": "16:9", "ZO": "16:9",
    "PL": "21:9", "PR": "21:9",
    "PU": "16:9", "PD": "16:9",   # by design on the paid API path
    "PV": "21:9",
}
# whisperradar/studio.py FLOWBATCH_ASPECT_BY_MOTION (job default 16:9 otherwise).
# Flow now offers 21:9, so the wide PL/PR/PV pans render on Flow at 21:9;
# PU/PD keep 1:1.
FLOWBATCH_ASPECT = {"PL": "21:9", "PR": "21:9", "PV": "21:9",
                    "PU": "1:1", "PD": "1:1"}
FLOWBATCH_DEFAULT = "16:9"


def _cfg(db_path) -> object:
    cfg = load_config(ROOT / "config.yaml")
    cfg.db_path = Path(db_path)
    return cfg


def _shotlist(motions) -> dict:
    return {
        "style": "TEST style - flat lighting, no text",
        "images": [
            {"file": f"A{i:02d}_{m}.png",
             "prompt": f"TEST frame {i} ({m}) for the aspect-ratio pipeline"}
            for i, m in enumerate(motions, 1)
        ],
    }


def _motion_of(file_name: str) -> str:
    return Path(file_name).stem.rsplit("_", 1)[-1]


class FlowbatchAspectTests(unittest.TestCase):
    """prepare_flowbatch_job: PL/PR/PV ask for 21:9, PU/PD for 1:1, the rest
    inherit the 16:9 job default."""

    def test_the_motion_table_matches_the_wide_pans_and_tilts(self):
        self.assertEqual(studio.FLOWBATCH_ASPECT_BY_MOTION, FLOWBATCH_ASPECT)

    def test_wide_pans_get_21_9_tilts_1_1_and_others_have_no_override(self):
        with wr_tmp.tempdir() as d:
            pid_dir = Path(d)
            data = _shotlist(MOTIONS)
            (pid_dir / "shotlist.json").write_text(
                json.dumps(data), encoding="utf-8")
            cfg = _cfg(Path(d) / "wr.db")
            cfg.flowbatch_project_url = None

            job_path, expected = studio.prepare_flowbatch_job(cfg, pid_dir, 999999)
            job = json.loads(job_path.read_text(encoding="utf-8"))
            by_file = {i["file"]: i for i in job["images"]}

            self.assertEqual(expected, [i["file"] for i in data["images"]])
            self.assertEqual(job["defaults"]["aspectRatio"], FLOWBATCH_DEFAULT)
            for item in data["images"]:
                motion = _motion_of(item["file"])
                entry = by_file[item["file"]]
                # PV's mapped value is now 21:9; like PL/PR it no longer
                # matches the job default, so it must be present.
                if motion in FLOWBATCH_ASPECT:
                    self.assertEqual(
                        entry.get("aspectRatio", FLOWBATCH_DEFAULT),
                        FLOWBATCH_ASPECT[motion], motion)
                else:
                    self.assertNotIn("aspectRatio", entry, motion)


class RenderlyExportBatchTests(unittest.TestCase):
    """run_imagegen must (re)write out\\image-batch.json before ImageGen runs,
    and turn exit 3 into RenderlyQuotaExhausted carrying the partial count."""

    def _fixture(self, d, imagegen_rc, produced=()):
        repo = Path(d) / "ImgToVideo"
        (repo / "src" / "ImgToVideo.ImageGen").mkdir(parents=True)
        (repo / "src" / "ImgToVideo.Cli").mkdir(parents=True)
        pid_dir = Path(d) / "studio"
        (pid_dir / "images").mkdir(parents=True)

        cfg = _cfg(Path(d) / "wr.db")
        cfg.imgtovideo_repo = str(repo)
        cfg.renderly_url = "http://127.0.0.1:8022"
        # this test covers the CLI branch; the in-process python engine
        # (studio.video_engine: python) exports the batch without a subprocess
        cfg.studio_video_engine = "csharp"

        calls = []

        class _Proc:
            def __init__(self, rc):
                self.returncode = rc
                self.stdout = ""
                self.stderr = ""

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "export-batch" in cmd:
                return _Proc(0)  # export-batch always succeeds here
            for name in produced:
                (pid_dir / "images" / name).write_bytes(b"png")
            return _Proc(imagegen_rc)

        return cfg, pid_dir, calls, fake_run

    def test_export_batch_runs_before_imagegen(self):
        with wr_tmp.tempdir() as d:
            cfg, pid_dir, calls, fake_run = self._fixture(
                d, 0, produced=("A01_ST.png", "A02_PL.png"))
            with mock.patch.object(studio.subprocess, "run", fake_run), \
                 mock.patch.object(studio, "_run_tracked",
                                   lambda cmd, label, timeout=None, **kw:
                                   fake_run(cmd, **kw)):
                count = studio.run_imagegen(cfg, pid_dir, channel=123, upscale=0)

            self.assertEqual(count, 2)
            self.assertEqual(len(calls), 2)
            self.assertIn("export-batch", calls[0])
            self.assertIn("ImgToVideo.Cli", " ".join(calls[0]))
            self.assertIn("ImgToVideo.ImageGen", " ".join(calls[1]))
            self.assertIn("--renderly", calls[1])
            self.assertIn("--channel", calls[1])

    def test_exit_3_raises_quota_exhausted_with_the_partial_count(self):
        with wr_tmp.tempdir() as d:
            cfg, pid_dir, _, fake_run = self._fixture(
                d, 3, produced=("A01_ST.png", "A02_PL.png"))
            with mock.patch.object(studio.subprocess, "run", fake_run), \
                 mock.patch.object(studio, "_run_tracked",
                                   lambda cmd, label, timeout=None, **kw:
                                   fake_run(cmd, **kw)):
                with self.assertRaises(studio.RenderlyQuotaExhausted) as ctx:
                    studio.run_imagegen(cfg, pid_dir, channel=123, upscale=0)
            self.assertEqual(ctx.exception.generated, 2)

    def test_other_nonzero_exits_are_plain_runtime_errors(self):
        with wr_tmp.tempdir() as d:
            cfg, pid_dir, _, fake_run = self._fixture(d, 1)
            with mock.patch.object(studio.subprocess, "run", fake_run), \
                 mock.patch.object(studio, "_run_tracked",
                                   lambda cmd, label, timeout=None, **kw:
                                   fake_run(cmd, **kw)):
                with self.assertRaises(RuntimeError) as ctx:
                    studio.run_imagegen(cfg, pid_dir, channel=123, upscale=0)
            self.assertNotIsInstance(ctx.exception, studio.RenderlyQuotaExhausted)

    def test_a_quota_error_is_still_a_runtime_error(self):
        # autorun's generic resume handler catches RuntimeError, so the
        # subclass must not escape it by accident.
        self.assertTrue(issubclass(studio.RenderlyQuotaExhausted, RuntimeError))


class RenderlySplitTests(unittest.TestCase):
    """autorun._run_images, engine=renderly/mode=api: FlowBatch now renders the
    whole shotlist FIRST (Flow offers 21:9, so PL/PR/PV go through Flow too).
    The paid API is only the fallback for shots FlowBatch could not produce;
    anything the API also misses gets a final FlowBatch pass."""

    WIDE = ("PL", "PR", "PV")

    def _run(self, motions, fake_api, fake_flow, label, preexisting=()):
        """Run _run_images with fakes that really write files, so the
        "what is still missing" decisions behave as in production. Returns
        (step detail, call order)."""
        calls = []
        with wr_tmp.tempdir() as d:
            cfg = _cfg(Path(d) / "wr.db")
            pid_dir = Path(d) / "studio"
            (pid_dir / "images").mkdir(parents=True)
            data = _shotlist(motions)
            (pid_dir / "shotlist.json").write_text(
                json.dumps(data), encoding="utf-8")
            for name in preexisting:
                (pid_dir / "images" / name).write_bytes(b"x")

            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            pid = db.create_production(conn, label)
            conn.commit()
            conn.close()

            def fake_connect(c):
                c2 = db.connect(c.db_path)
                db.init_db(c2)
                return c2

            def write(pdir, wanted):
                n = 0
                for item in data["images"]:
                    f = item["file"]
                    if (not (pdir / "images" / f).exists()
                            and wanted(_motion_of(f))):
                        (pdir / "images" / f).write_bytes(b"x")
                        n += 1
                return n

            def api(cfg_, pdir, channel=None, upscale=None, motion_filter=None):
                calls.append(("api", tuple(motion_filter or ())))
                return fake_api(pdir, write)

            def flow(cfg_, pdir, pid_, **kwargs):
                skip = tuple(kwargs.get("skip_motion") or ())
                calls.append(("flow", skip))
                return fake_flow(pdir, write, skip)

            with mock.patch.object(studio, "prepare_project_folder",
                                   lambda c, p: pid_dir), \
                    mock.patch.object(autorun, "_effective",
                                      lambda c, p: {"engine": "renderly"}), \
                    mock.patch.object(autorun, "_connect", fake_connect), \
                    mock.patch.object(services.MANAGER, "ensure",
                                      lambda *a, **k: []), \
                    mock.patch.object(services.MANAGER, "release",
                                      lambda *a, **k: []), \
                    mock.patch.object(studio, "renderly_channel_list",
                                      lambda c: ([], None, set())), \
                    mock.patch.object(studio, "run_imagegen", api), \
                    mock.patch.object(studio, "run_imagegen_flowbatch", flow):
                try:
                    autorun._run_images(cfg, pid, mode="api",
                                        engine="renderly",
                                        log=lambda m: None)
                finally:
                    conn = db.connect(cfg.db_path)
                    db.init_db(conn)
                    steps = db.latest_steps(conn, pid)
                    conn.close()
            detail = steps["images"]["detail"] if "images" in steps else ""
            return detail, calls

    @staticmethod
    def _flow_all(pdir, write, skip):
        return write(pdir, lambda m: m not in skip)

    @staticmethod
    def _flow_without_wide(pdir, write, skip):
        return write(pdir, lambda m: m not in ("PL", "PR", "PV"))

    @staticmethod
    def _flow_misses_wide_on_first_pass():
        """Flow renders the non-wide shots on its first pass and everything on
        any later pass - the realistic 'FlowBatch left the wide shots for the
        fallback, then finishes them' shape."""
        state = {"passes": 0}

        def flow(pdir, write, skip):
            state["passes"] += 1
            if state["passes"] == 1:
                return write(pdir, lambda m: m not in ("PL", "PR", "PV"))
            return write(pdir, lambda m: True)

        return flow

    @staticmethod
    def _api_wide(pdir, write):
        return write(pdir, lambda m: m in ("PL", "PR", "PV"))

    def test_flow_renders_every_shot_so_the_api_is_not_used(self):
        detail, calls = self._run(
            MOTIONS,
            lambda pdir, write: self.fail("the API must not run when Flow succeeds"),
            self._flow_all, "TEST order - normal")
        self.assertEqual(calls, [("flow", ())])
        self.assertIn("8 image(s)", detail)
        self.assertIn("FlowBatch", detail)
        self.assertNotIn("quota-limited", detail)
        self.assertNotIn("fallback", detail)

    def test_api_is_the_fallback_for_what_flow_missed(self):
        detail, calls = self._run(MOTIONS, self._api_wide,
                                  self._flow_misses_wide_on_first_pass(),
                                  "TEST order - flow missed wide")
        self.assertEqual(calls, [("flow", ()), ("api", ())])
        self.assertIn("8 image(s)", detail)
        self.assertIn("fallback", detail)
        self.assertNotIn("quota-limited", detail)

    def test_quota_wall_on_the_fallback_is_finished_by_flow_afterwards(self):
        def api(pdir, write):
            # got one PL through, then the wall
            (pdir / "images" / "A04_PL.png").write_bytes(b"x")
            raise studio.RenderlyQuotaExhausted(1, "quota exceeded")

        detail, calls = self._run(MOTIONS, api,
                                  self._flow_misses_wide_on_first_pass(),
                                  "TEST order - quota")
        self.assertEqual(calls, [("flow", ()), ("api", ()), ("flow", ())])
        self.assertIn("8 image(s)", detail)
        self.assertIn("quota-limited", detail)

    def test_api_that_silently_misses_shots_is_topped_up_by_flow(self):
        def api(pdir, write):
            (pdir / "images" / "A04_PL.png").write_bytes(b"x")
            return 1          # PR/PV never made it

        detail, calls = self._run(MOTIONS, api,
                                  self._flow_misses_wide_on_first_pass(),
                                  "TEST order - partial api")
        self.assertEqual([c[0] for c in calls], ["flow", "api", "flow"])
        self.assertIn("8 image(s)", detail)
        self.assertIn("missed", detail)

    def test_a_plain_api_failure_does_not_fall_back(self):
        def api(pdir, write):
            raise RuntimeError("ImageGen failed (exit 1): boom")

        with self.assertRaises(RuntimeError):
            self._run(MOTIONS, api, self._flow_without_wide,
                      "TEST order - api failure")

    def test_the_api_is_never_called_when_flow_fails(self):
        def flow(pdir, write, skip):
            raise RuntimeError("FlowBatch failed (exit 1): boom")

        def api(pdir, write):
            self.fail("the API must not run while the FlowBatch pass failed")

        with self.assertRaises(RuntimeError):
            self._run(MOTIONS, api, flow, "TEST order - flow failure")

    def test_a_resume_runs_flow_for_the_wide_shots_too(self):
        done = [f"A{i:02d}_{m}.png" for i, m in enumerate(MOTIONS, 1)
                if m not in self.WIDE]
        detail, calls = self._run(MOTIONS, self._api_wide, self._flow_all,
                                  "TEST order - resume", preexisting=done)
        self.assertEqual(calls, [("flow", ())])

    def test_no_wide_in_the_plan_means_flow_only(self):
        detail, calls = self._run(
            ["ST", "ZI", "ZO"],
            lambda pdir, write: self.fail("no API needed"),
            self._flow_all, "TEST order - no wide")
        self.assertEqual(calls, [("flow", ())])
        self.assertIn("FlowBatch", detail)


class EngineResolutionTests(unittest.TestCase):
    """effective_engine / services_for / _default_render_mode after the Flow
    Driver was retired: 'flow' mode always means FlowBatch."""

    def test_effective_engine_truth_table(self):
        for engine, mode, want in (
                ("flowbatch", "api", "flowbatch"),
                ("flowbatch", "flow", "flowbatch"),
                ("flowbatch", None, "flowbatch"),
                ("renderly", "flow", "flowbatch"),
                ("renderly", "api", "renderly"),
                ("renderly", "auto", "renderly"),
                ("renderly", None, "renderly"),
                (None, "api", "renderly"),
                (None, "flow", "flowbatch")):
            self.assertEqual(studio.effective_engine(engine, mode), want,
                             (engine, mode))

    def test_services_for_table(self):
        self.assertEqual(services.services_for("flowbatch", "api"), [])
        self.assertEqual(services.services_for("flowbatch", "flow"), [])
        self.assertEqual(services.services_for("renderly", "flow"), [])
        self.assertEqual(services.services_for("renderly", "api"),
                         ["renderly"])

    def test_auto_render_mode_means_the_api(self):
        with wr_tmp.tempdir() as d:
            cfg = _cfg(Path(d) / "wr.db")
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            pid = db.create_production(conn, "TEST auto mode")
            db.set_setting(conn, "default_render_mode", "auto")
            conn.commit()
            conn.close()
            prod = autorun._get_prod(cfg, pid)
            with mock.patch.object(autorun, "_connect",
                                   lambda c: db.init_db(
                                       db.connect(c.db_path)) or
                                   db.connect(c.db_path)):
                self.assertEqual(autorun._default_render_mode(cfg, prod),
                                 "api")


class AspectMatrixDocumentation(unittest.TestCase):
    """The reachability matrix the live tests assert against; kept here so a
    change to the tables fails a fast unit test before anyone spends money."""

    def test_renderly_api_matrix(self):
        self.assertEqual(RENDERLY_API_ASPECT,
                         {"ST": "16:9", "ZI": "16:9", "ZO": "16:9",
                          "PL": "21:9", "PR": "21:9",
                          "PU": "16:9", "PD": "16:9", "PV": "21:9"})

    def test_flowbatch_matrix(self):
        self.assertEqual(FLOWBATCH_ASPECT,
                         {"PL": "21:9", "PR": "21:9", "PV": "21:9",
                          "PU": "1:1", "PD": "1:1"})

    def test_every_motion_is_covered(self):
        for motion in MOTIONS:
            self.assertIn(motion, RENDERLY_API_ASPECT)


if __name__ == "__main__":
    unittest.main()
