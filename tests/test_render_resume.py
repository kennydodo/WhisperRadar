"""A render that stopped or crashed keeps what it finished and carries on from there."""
import inspect
import os
import threading
import time

import pytest

from whisperradar.video import render_project, render_service as rs
from whisperradar.video.ffmpeg_runner import ProcessResult, RenderCancelled
from whisperradar.video.render_plan import RenderPlan, SegmentCommand


class FakeRunner:
    """Stands in for ffmpeg: writes the last argument as the output file."""

    def __init__(self, crash_after=None, cancel_after=None, cancel_event=None):
        self.calls = []
        self.crash_after, self.cancel_after, self.cancel_event = crash_after, cancel_after, cancel_event

    def run(self, args, on_stdout_line=None, on_stderr_line=None, cancel_event=None):
        out = args[-1]
        n = len([c for c in self.calls if "seg_" in c or "join_" in c])
        if self.crash_after is not None and "seg_" in out and n >= self.crash_after:
            # ffmpeg is killed half way: a half-written file is left behind
            with open(out, "wb") as fh:
                fh.write(b"half")
            raise RuntimeError("the PC lost power")
        self.calls.append(os.path.basename(out).replace(".part", ""))
        with open(out, "wb") as fh:
            fh.write(b"video:" + " ".join(args).encode())
        if self.cancel_after is not None and n + 1 >= self.cancel_after:
            self.cancel_event.set()
        return ProcessResult(0, "", "")


def make_plan(folder, n=10, image_stamp=None):
    folder = str(folder)
    os.makedirs(folder, exist_ok=True)
    segs = []
    for i in range(1, n + 1):
        out = os.path.join(folder, f"seg_{i:04d}.mp4")
        img = os.path.join(folder, f"img{i}.png")
        if not os.path.exists(img):
            open(img, "wb").write(b"png")
        if image_stamp and i in image_stamp:
            os.utime(img, ns=(image_stamp[i], image_stamp[i]))
        segs.append(SegmentCommand(i, out, ["-y", "-i", img, "-t", "1", out], 25))
    concat = os.path.join(folder, "concat.txt")
    rough = os.path.join(folder, "rough.mp4")
    final = os.path.join(folder, "final.mp4")
    return RenderPlan(segs, concat, "list", ["-y", "-f", "concat", rough], rough,
                      ["-y", "-i", rough, final], final, 25 * n)


def render(plan, runner, reuse=True, **kw):
    return rs.PreviewRenderService(runner).render(plan, 1, reuse_unchanged_segments=reuse, **kw)


def seg_calls(runner):
    return [c for c in runner.calls if c.startswith(("seg_", "join_"))]


def test_a_crash_keeps_finished_segments_and_the_next_run_carries_on(tmp_path):
    plan = make_plan(tmp_path)
    with pytest.raises(RuntimeError):
        render(plan, FakeRunner(crash_after=4))
    # the manifest on disk already lists the 4 finished segments
    assert len(rs._load_manifest(os.path.join(tmp_path, rs.MANIFEST_FILE_NAME))) == 4
    again = FakeRunner()
    result = render(make_plan(tmp_path), again)
    assert result.success and result.reused_segments == 4 and result.total_segments == 10
    assert seg_calls(again) == [f"seg_{i:04d}.mp4" for i in range(5, 11)]


def test_a_half_written_segment_is_never_taken_for_finished(tmp_path):
    plan = make_plan(tmp_path)
    with pytest.raises(RuntimeError):
        render(plan, FakeRunner(crash_after=2))
    assert not os.path.exists(plan.segments[2].output_path)          # the half file was a .part
    # a stray half file with no manifest entry is rendered again, and .part leftovers go
    open(plan.segments[3].output_path, "wb").write(b"half")
    open(os.path.join(tmp_path, "seg_0009.part.mp4"), "wb").write(b"half")
    again = FakeRunner()
    assert render(make_plan(tmp_path), again).success
    assert "seg_0004.mp4" in seg_calls(again)
    assert not os.path.exists(os.path.join(tmp_path, "seg_0009.part.mp4"))


def test_only_a_segment_whose_image_changed_is_rendered_again(tmp_path):
    assert render(make_plan(tmp_path), FakeRunner()).success
    again = FakeRunner()
    plan = make_plan(tmp_path, image_stamp={3: time.time_ns() + 10**10})  # image 3 was replaced
    result = render(plan, again)
    assert seg_calls(again) == ["seg_0003.mp4"] and result.reused_segments == 9


def test_a_complete_render_is_kept_and_only_concat_and_mux_run_again(tmp_path):
    assert render(make_plan(tmp_path), FakeRunner()).success
    again = FakeRunner()
    assert render(make_plan(tmp_path), again).success
    assert seg_calls(again) == [] and again.calls[-2:] == ["rough.mp4", "final.mp4"]


def test_deleting_the_folder_renders_everything_again(tmp_path):
    assert render(make_plan(tmp_path / "out"), FakeRunner()).success
    import shutil
    shutil.rmtree(tmp_path / "out")
    again = FakeRunner()
    assert render(make_plan(tmp_path / "out"), again).success
    assert len(seg_calls(again)) == 10


def test_without_reuse_everything_is_rendered_again(tmp_path):
    assert render(make_plan(tmp_path), FakeRunner()).success
    again = FakeRunner()
    assert render(make_plan(tmp_path), again, reuse=False).success
    assert len(seg_calls(again)) == 10


def test_cancel_keeps_the_finished_segments(tmp_path):
    ev = threading.Event()
    with pytest.raises(RenderCancelled):
        render(make_plan(tmp_path), FakeRunner(cancel_after=3, cancel_event=ev), cancel_event=ev)
    assert len(rs._load_manifest(os.path.join(tmp_path, rs.MANIFEST_FILE_NAME))) >= 3
    again = FakeRunner()
    assert render(make_plan(tmp_path), again).success
    assert len(seg_calls(again)) <= 7


def test_a_failed_segment_is_not_kept(tmp_path):
    class Failing(FakeRunner):
        def run(self, args, *a, **k):
            if args[-1].endswith("seg_0002.part.mp4"):
                return ProcessResult(1, "", "boom")
            return super().run(args, *a, **k)
    result = render(make_plan(tmp_path), Failing())
    assert not result.success and "seg_0002.mp4" not in rs._load_manifest(
        os.path.join(tmp_path, rs.MANIFEST_FILE_NAME))
    assert not os.path.exists(os.path.join(tmp_path, "seg_0002.part.mp4"))


def test_the_final_and_preview_renders_resume_by_default():
    assert inspect.signature(render_project.render_final).parameters[
        "reuse_unchanged_segments"].default is True
