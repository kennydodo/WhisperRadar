"""Local web dashboard for WhisperRadar.

Start with:  python wr.py serve          (http://127.0.0.1:8000)
"""

import io
import ipaddress
import glob
import json
import logging
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import zipfile
from collections import deque
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

from flask import (
    Flask,
    abort,
    g,
    has_request_context,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    send_file,
    session,
)

from . import external_prompts, flow_accounts, flow_models, prodfiles, prodtransfer
from . import textfiles
from . import refcatalog
from . import storyboard_view
from . import storyboard as storyboard_mod
from . import frames
from . import motion
from . import source_prep
from . import source_analysis
from . import demand as demand_mod
from . import niche_chips
from . import niche as niche_mod
from . import similar as similar_mod
from . import growth as growth_mod
from . import trending as trending_mod
from . import timing as timing_mod
from . import packaging
from . import gpt_packaging
from . import codex_worker
from . import insights, results as results_mod, thumbnails
from . import topics as topics_mod
from . import youtube_api
from . import webchat, webstages, human_review
from . import (ai33, autorun, briefs, channel_io, db, pipeline, producer, prosody, remote,
               scheduler, services, settings, studio)
from .cli import _slugify, format_duration
from . import watch
from .watch import CHANNEL_ID_RE, resolve_channel


def _back(request, msg: str | None = None, error: str | None = None,
          base: str = "/"):
    """Redirect back to the dashboard (or `base`) preserving the current view.

    Filter and paging values come from hidden fields the POST forms carry, so
    acting on a row (queue, retry, delete, ...) returns to the same page and
    sort instead of jumping to page 1. `base` lets a form living on another
    page (e.g. Watched Channels) return there instead of the dashboard.
    """
    parts = []
    for key in ("status", "genre", "channel", "sort", "q", "per_page", "page"):
        for val in (request.form.getlist(key) if key == "channel"
                    else [request.form.get(key)]):
            if val:
                parts.append(f"{key}={quote(val)}")
    if msg:
        parts.append(f"msg={quote(msg)}")
    if error:
        parts.append(f"error={quote(error)}")
    return redirect(base + ("?" + "&".join(parts) if parts else ""))


def _instructions_ctx(prod) -> dict:
    return dict(instructions={k: db.stage_extra(prod, k)
                              for k in ("plan", "plan_judge", "script", "script_judge")})


def _file_version(path) -> str:
    """A token for the current content of a file ("" when it is not there): a page that
    edits the file sends it back, and a save from a page older than the file is refused."""
    try:
        st = Path(path).stat()
    except OSError:
        return ""
    return f"{st.st_mtime_ns}-{st.st_size}"


def _studio_url(pid, msg: str | None = None, error: str | None = None):
    """Redirect back to the production page preserving the ?stage= being viewed.

    The stage comes from the referrer, so every studio action returns to the
    stage panel the user was working on instead of jumping to the current one.
    """
    parts = []
    m = re.search(r"[?&]stage=(\w+)", request.referrer or "")
    if m and m.group(1) in db.STAGES:
        parts.append(f"stage={m.group(1)}")
    if msg:
        parts.append(f"msg={quote(msg)}")
    if error:
        parts.append(f"error={quote(error)}")
    return redirect(f"/studio/{pid}" + ("?" + "&".join(parts) if parts else ""))


def _version_names(pdir: Path, kind: str,
                   stage: str | None = None) -> list[str]:
    """Named versions saved for a production (script / direction), newest first.

    Direction versions are per stage (versions/direction/<stage>/<name>.md);
    legacy flat files in versions/direction/ still show up.
    """
    base = pdir / "versions" / kind
    dirs = [base / stage] if stage else [base]
    if kind == "direction" and stage:
        dirs.append(base)  # legacy flat files from before per-stage directions
    names: list[str] = []
    for d in dirs:
        if not d.exists():
            continue
        for p in sorted(d.glob("*.md"), key=lambda p: p.stat().st_mtime,
                        reverse=True):
            if p.is_file() and p.stem not in names:
                names.append(p.stem)
    return names


def _version_path(pdir: Path, kind: str, stage: str, name: str) -> Path:
    """Resolve a version file path; direction versions live per stage."""
    sub = base = pdir / "versions" / kind
    if kind == "direction":
        sub = base / stage
    for d in (sub, base):
        f = d / f"{name}.md"
        if f.exists():
            return f
    return sub / f"{name}.md"


# The job whose worker thread is running right now: code inside a worker reads
# the studio job (sjob) without a request, so the thread remembers which one.
_job_tls = threading.local()


class _TeeLog(deque):
    """Job log that also lands on disk: the in-memory deque dies with the
    server process - which is exactly when a stopped batch's real reason
    used to vanish."""

    def __init__(self, path: Path | None = None, maxlen: int | None = 400):
        super().__init__(maxlen=maxlen)
        self._path = path

    def append(self, item):
        super().append(item)
        if not self._path:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(item) + "\n")
        except OSError:
            pass


QUIET_DAYS = 60       # a watched channel with no upload this long is "quiet"


def _watched_stats(conn) -> dict:
    """Per watched channel: video count, transcribed count, last upload, best
    outlier multiplier, and whether it has gone quiet. One pass over videos."""
    import datetime as _dt
    from . import outliers
    out: dict = {}
    now = _dt.datetime.now(_dt.timezone.utc)
    for r in conn.execute(
            "SELECT channel_id, COUNT(*) AS n,"
            " SUM(CASE WHEN status = 'transcribed' THEN 1 ELSE 0 END) AS t,"
            " MAX(published_at) AS last FROM videos GROUP BY channel_id"):
        last = outliers.parse_date(r["last"])
        days = (now - last).days if last else None
        out[r["channel_id"]] = {
            "videos": r["n"], "transcribed": r["t"] or 0,
            "last": last.date().isoformat() if last else "",
            "days": days, "best": None,
            "quiet": days is not None and days > QUIET_DAYS}
    try:
        rows = conn.execute(
            "SELECT v.video_id, v.channel_id, c.name AS channel_name,"
            " c.genre AS genre, v.title, v.url, v.published_at,"
            " v.view_count, v.duration, v.status FROM videos v"
            " JOIN channels c ON c.channel_id = v.channel_id"
            " WHERE v.view_count IS NOT NULL").fetchall()
        for item in outliers.build(rows):
            st = out.get(item["channel_id"])
            m = item.get("multiplier")
            if st is not None and m is not None and (
                    st["best"] is None or m > st["best"]):
                st["best"] = round(m, 1)
    except Exception:  # noqa: BLE001 - the list must still render
        pass
    return out


def _studio_log_path(cfg) -> Path:
    return Path(cfg.db_path).parent / "logs" / "studio.log"


class _Job:
    """Tracks a pipeline job running in a background thread."""

    def __init__(self, channel_id: int = 0, label: str = "",
                 log_path: Path | None = None):
        self.channel_id = channel_id   # own channel this slot belongs to (0 = none)
        self.label = label             # shown in "also running" notes
        self.running = False
        self.kind = ""
        self.error = None
        self.log: deque = _TeeLog(log_path)
        self._lock = threading.Lock()
        self.seq = 0               # increments per job start (poll reloads)
        self.pid = None            # production the current/last auto-run belongs to
        # auto-run (pipeline mode) state
        self.stage = None          # stage currently being executed
        self.pipeline = False      # True while an auto-run is active
        self.cancel = False        # stop requested - honored between stages
        self.pause_reason = None   # why the last auto-run paused
        self.resume = False        # last auto-run did not finish: offer Resume
        self.summary = None        # completion note from the last auto-run
        self.autorun_plan = None   # the plan the current/last auto-run used

    def _real(self) -> "_Job":
        return self                    # same interface as the sjob handle

    def start(self, fn, kind: str) -> bool:
        with self._lock:
            if self.running:
                return False
            self.running = True
            self.kind = kind
            self.error = None
            self.seq += 1
            # the production this job was started for (the /studio/<pid>/...
            # route), so a page reloads only for ITS OWN job finishing
            self.pid = ((request.view_args or {}).get("pid")
                        if has_request_context() else None) or None
            self.stage = None
            self.pipeline = False
            self.cancel = False
            self.pause_reason = None
            self.resume = False
            self.summary = None
            self.autorun_plan = None
        self.log.clear()
        self.log.append(f"=== {kind}: started ===")

        def worker():
            _job_tls.job = self
            db.start_step_clock()
            try:
                fn()
                self.log.append(f"=== {kind}: finished ===")
            except Exception as exc:
                self.error = str(exc)
                self.log.append(f"=== {kind}: FAILED: {exc} ===")
            finally:
                self.running = False
                _job_tls.job = None

        threading.Thread(target=worker, daemon=True).start()
        return True


def _stage(func, cfg):
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        func(cfg, conn)
    finally:
        conn.close()


def _remember_stage_provider(cfg, pid: int, stage: str, chosen: str | None) -> None:
    """Persist the LLM picked in a stage's dropdown so later runs (and the page
    after a reload) keep it. Choosing the Default LLM CLEARS the override, so
    the stage resumes following the global default. An unknown/unready name is
    never stored - that is what used to resurrect deleted providers."""
    if not chosen:
        return
    try:
        if not studio.provider_ready(cfg, chosen):
            return
    except Exception:  # noqa: BLE001 - never block the run on validation
        return
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        default = autorun._default_provider(cfg, pid)
        db.set_stage_provider(conn, pid, stage,
                              None if chosen == default else chosen)
    finally:
        conn.close()


def _download_one(cfg, video_id: str):
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        db.set_video(conn, video_id, status="new", auto=1, error=None)
        pipeline.process_downloads(cfg, conn, video_ids=[video_id])
    finally:
        conn.close()


def _transcribe_one(cfg, video_id: str):
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        row = db.get_video(conn, video_id)
        if row and row["audio_path"]:
            db.set_video(conn, video_id, status="downloaded", error=None)
            pipeline.process_transcripts(cfg, conn, video_ids=[video_id])
    finally:
        conn.close()


def _make_transcript(cfg, video_id: str):
    """Everything a video needs to get its transcript: download the audio
    (unless it is already there), then transcribe it."""
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        row = db.get_video(conn, video_id)
        if not row or row["status"] == "transcribed":
            return
        if row["status"] != "downloaded":
            if row["audio_path"]:
                db.set_video(conn, video_id, status="downloaded", error=None)
            else:
                db.set_video(conn, video_id, status="new", auto=1, error=None)
                pipeline.process_downloads(cfg, conn, video_ids=[video_id])
        row = db.get_video(conn, video_id)
        if row and row["status"] == "downloaded":
            pipeline.process_transcripts(cfg, conn, video_ids=[video_id])
        row = db.get_video(conn, video_id)
        if row and row["status"] != "transcribed":
            raise RuntimeError(row["error"] or "the transcript was not made")
    finally:
        conn.close()


def _queue_single_links(cfg, links: list[str],
                        target: str = db.UNSORTED_ID) -> int:
    """Single Videos page: put pasted links in the queue right away (no
    network), so more can be added while a transcript is being made. A new
    link is filed in the group `target` (Unsorted or one of the user's); a
    video WhisperRadar already knows keeps its channel. Returns how many were
    queued (already-transcribed ones are just listed)."""
    queued = 0
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        db.ensure_unsorted_channel(conn)
        for link in links:
            video_id = watch.parse_video_id(link)
            if not video_id:
                continue
            row = db.get_video(conn, video_id)
            if row is None:
                db.upsert_video(conn, target or db.UNSORTED_ID, {
                    "video_id": video_id, "title": video_id,
                    "url": f"https://www.youtube.com/watch?v={video_id}"},
                    auto=0)
                db.set_video(conn, video_id, single=1, status="new",
                             error=None, single_lookup="1")
                queued += 1
                continue
            db.set_video(conn, video_id, single=1)
            if row["status"] in ("new", "downloaded"):
                queued += 1
            elif row["status"] in ("error", "skipped"):
                db.set_video(conn, video_id, status="new", error=None)
                queued += 1
    finally:
        conn.close()
    return queued


def _process_single_queue(cfg):
    """Work through queued pasted links one by one until none are left
    (links added meanwhile are picked up too): read the details of new ones,
    then make the transcript. A failure marks that video and moves on."""
    logger = logging.getLogger("whisperradar")
    failed = 0
    while True:
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.next_single_queued(conn)
            if row is None:
                break
            video_id = row["video_id"]
            try:
                if row["single_lookup"]:
                    logger.info("single video: reading %s", video_id)
                    info = watch.fetch_video_info(
                        row["url"], getattr(cfg, "cookies_from_browser", None))
                    db.update_video_info(conn, video_id, info)
                    db.set_video(conn, video_id, single_lookup=None)
            except Exception as exc:  # noqa: BLE001 - next link
                logger.error("single video %s: %s", video_id, exc)
                db.set_video(conn, video_id, status="error",
                             error=f"could not read the video: {exc}")
                failed += 1
                continue
        finally:
            conn.close()
        try:
            _make_transcript(cfg, video_id)
        except Exception as exc:  # noqa: BLE001 - status already 'error'
            logger.error("single video %s: %s", video_id, exc)
            failed += 1
            conn = db.connect(cfg.db_path)
            try:   # never pick the same row again in this run
                row = db.get_video(conn, video_id)
                if row and row["status"] in ("new", "downloaded"):
                    db.set_video(conn, video_id, status="error",
                                 error=str(exc))
            finally:
                conn.close()
    if failed:
        raise RuntimeError(f"{failed} video(s) failed - see the list")


def _download_many(cfg, video_ids: list[str]):
    """Bulk counterpart of `_download_one`, for the dashboard's multi-select
    actions - one job, one `process_downloads` call for the whole batch."""
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        for video_id in video_ids:
            db.set_video(conn, video_id, status="new", auto=1, error=None)
        pipeline.process_downloads(cfg, conn, video_ids=video_ids)
    finally:
        conn.close()


def _transcribe_many(cfg, video_ids: list[str]):
    """Bulk counterpart of `_transcribe_one` - only videos with audio already
    downloaded are included; the rest are silently skipped (same as the
    single-video action, which requires `audio_path` too)."""
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        ready = []
        for video_id in video_ids:
            row = db.get_video(conn, video_id)
            if row and row["audio_path"]:
                db.set_video(conn, video_id, status="downloaded", error=None)
                ready.append(video_id)
        if ready:
            pipeline.process_transcripts(cfg, conn, video_ids=ready)
    finally:
        conn.close()


# video_id -> why the last delivery regeneration failed (cleared when one
# succeeds). The transcript page shows it so a failed run is never mistaken for
# a fresh script.
DELIVERY_FAILURES: dict[str, dict] = {}


def _delivery_failure_message(report: dict) -> str:
    failed = report["failed"]
    total = len(failed) + len(report["done"])
    parts = []
    for f in failed:
        state = ("the previous delivery script is still shown, not updated"
                 if f.get("previous_kept") else "no delivery script exists yet")
        parts.append(f"{f['title']} ({str(f['error'])[:200]}) - {state}")
    return (f"Delivery scripts: {len(report['done'])} of {total} regenerated. "
            f"Failed: " + "; ".join(parts))


def _regenerate_delivery_many(cfg, video_ids: list[str]):
    """Regenerate delivery-annotated scripts for one or more videos.

    Raises when any video failed, so the job is reported as failed and names the
    videos (and whether their previous script is still displayed) instead of
    ending with "finished".
    """
    conn = db.connect(cfg.db_path)
    db.init_db(conn)
    try:
        report = pipeline.regenerate_delivery_report(cfg, conn, video_ids)
    finally:
        conn.close()
    for vid in report["done"]:
        DELIVERY_FAILURES.pop(vid, None)
    for f in report["failed"]:
        DELIVERY_FAILURES[f["video_id"]] = dict(f)
    if report["failed"]:
        raise RuntimeError(_delivery_failure_message(report))


PAGE_SIZE = 50
PAGE_SIZES = (25, 50, 100, 200)
PER_PAGE_COOKIE = "wr_per_page"
RESEARCH_SCOPE_COOKIE = "wr_research_scope"
VIDEO_CARDS = 24                      # cards per page on Research > Videos
# Research > Videos "Length" filter: key -> (min seconds, max seconds)
LENGTHS = {"short": (None, 61), "lt5": (62, 300), "5to20": (301, 1200),
           "gt20": (1201, None)}


def _safe_int(value, default: int, lo: int | None = None,
              hi: int | None = None) -> int:
    """int() that never raises; used for query/cookie params so a malformed
    ?page=abc (or a hand-edited URL) cannot 500 the dashboard."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    if lo is not None:
        number = max(lo, number)
    if hi is not None:
        number = min(hi, number)
    return number


def _page_size(value, default: int) -> int:
    """A page-size value clamped to the offered sizes."""
    return value if value in PAGE_SIZES else default


# Generated artifacts per stage, deleted by the start-over reset. Named
# version libraries, refs, the bible and notes are inputs - kept.
RESET_FILES = {
    "style": ["writing_style.md"],
    "script": ["script.md"],
    "audio": ["audio.mp3", "audio.wav", "audio.m4a", "audio.flac",
              "audio.ogg"],
    "srt": ["subtitles.srt"],
    "shots": ["shotlist.json", "shotlist.json.bak", "batch_sheet.txt",
              "prompts.txt", "plan.json", "plan_review.json",
              "plan_candidate.json", "plan_candidate_review.json",
              "explainer.json", "scene_plan_run.json", "scene_plan_chats.json"],
    "images": [],
    "motion": [],
    "merge": ["final.mp4"],
}


def _page_list(current: int, total: int) -> list:
    """Page numbers to display; None renders as an ellipsis."""
    if total <= 9:
        return list(range(1, total + 1))
    wanted = {1, total, current - 1, current, current + 1}
    out: list = []
    for p in range(1, total + 1):
        if p in wanted:
            out.append(p)
        elif out and out[-1] is not None:
            out.append(None)
    return out


def format_views(value) -> str:
    """Compact view count for the dashboard: 1234567 -> '1.2M'."""
    try:
        count = int(value)
    except (TypeError, ValueError):
        return ""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M".replace(".0M", "M")
    if count >= 1_000:
        return f"{count / 1_000:.1f}K".replace(".0K", "K")
    return str(count)


def create_app(cfg) -> Flask:
    app = Flask(__name__)
    flow_login_status = {}

    @app.context_processor
    def _flow_account_context():
        return {"frame_labels": frames.LABELS,
                "flow_accounts_enabled": flow_accounts.enabled(cfg),
                "flow_account_ids": flow_accounts.ACCOUNTS,
                "flow_login_status": dict(flow_login_status),
                "production_flow_account": lambda prod: flow_accounts.selection(
                    cfg, Path(prod["work_dir"]) if prod["work_dir"] else cfg.studio_dir / str(prod["id"]), prod["id"])}

    @app.post("/flow-accounts/<account>/login")
    def flow_account_login(account):
        if not flow_accounts.enabled(cfg):
            abort(400, "Enable multiple Flow accounts in image settings first")
        try:
            flow_accounts.valid(account)
            repo = studio.flowbatch_dir(cfg)
            if not studio.flowbatch_ready(cfg):
                raise ValueError("FlowBatch is not installed")
            flow_accounts.require_supported_engine(cfg)
            lock = flow_accounts.lease(cfg, account, wait=False)
            lock.__enter__()
        except (ValueError, RuntimeError) as exc:
            return redirect("/settings?tab=Production+%26+images&error=" + quote(str(exc)))
        flow_login_status[account] = "Opening sign-in window"

        def login():
            try:
                logfile = flow_accounts.root(cfg) / account / "login.log"
                with logfile.open("w", encoding="utf-8") as output:
                    result = subprocess.run(["node", "src/cli.js", "login",
                        *flow_accounts.account_flags(cfg, account)], cwd=str(repo),
                        stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
                flow_login_status[account] = ("Sign-in complete" if result.returncode == 0
                                               else "Sign-in failed; see " + str(logfile))
            except Exception as exc:
                flow_login_status[account] = "Sign-in failed: " + str(exc)
            finally:
                lock.__exit__(None, None, None)
        try:
            threading.Thread(target=login, daemon=True).start()
        except Exception:
            lock.__exit__(None, None, None)
            raise
        return redirect("/settings?tab=Production+%26+images&msg=" + quote(
            f"Flow Account {account}: sign in in the browser window. Refresh this page for status."))

    @app.post("/studio/<int:pid>/flow-account")
    def production_flow_account_save(pid):
        conn = db.connect(cfg.db_path)
        try:
            if db.get_production(conn, pid) is None:
                abort(404)
        finally:
            conn.close()
        try:
            flow_accounts.choose(cfg, studio.prod_dir(cfg, pid), pid,
                                 request.form.get("flow_account", ""))
        except (ValueError, RuntimeError) as exc:
            return redirect(f"/studio/{pid}?error=" + quote(str(exc)))
        return redirect(f"/studio/{pid}?msg=Flow+account+saved")
    from . import channel_discovery
    channel_discovery.register(app, cfg)
    remote.install(app, cfg)    # password gate for anything not local (phone access)
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024 * 1024  # 1 GB uploads
    app.config["TEMPLATES_AUTO_RELOAD"] = True  # local app: pick up edits live
    app.jinja_env.filters["dur"] = format_duration
    try:                        # chat sites added in Settings > Web chat LLMs
        _wc_conn = db.connect(cfg.db_path)
        db.init_db(_wc_conn)
        try:
            webchat.load_custom_sites(_wc_conn)
        finally:
            _wc_conn.close()
    except Exception:  # noqa: BLE001 - the built-in sites still work
        pass
    app.jinja_env.globals["webchat_custom_sites"] = webchat.custom_sites_ui
    app.jinja_env.globals["flow_prompt_limit"] = studio.FLOWBATCH_MAX_PROMPT_CHARS
    from . import shorts_plan
    app.jinja_env.globals["shorts_waiting"] = \
        lambda pid: shorts_plan.waiting_count(cfg, pid)
    app.jinja_env.filters["views"] = format_views
    app.jinja_env.filters["fromjson"] = (
        lambda v: briefs.normalize_custom(v) or {})
    app.jinja_env.filters["typesjson"] = (
        lambda v: briefs.normalize_types(v) or {})
    ai33.warm_cache(cfg)  # background prefetch so the voice picker is instant

    @app.before_request
    def _block_cross_origin_posts():
        """CSRF guard for a token-free local app: browsers always attach an
        Origin header to cross-site form POSTs, so a drive-by webpage cannot
        trigger jobs, deletes or channel changes against 127.0.0.1. Requests
        without Origin/Referer (local scripts, curl) still work. The Host
        header must also name the address the browser actually connected to,
        which defeats DNS rebinding (attacker hostname resolving to the
        local machine)."""
        if request.method != "POST":
            return None

        def same_site(url: str) -> bool:
            try:
                p = urlparse(url)
            except ValueError:
                return False
            return p.scheme in ("http", "https") and p.netloc == request.host

        def host_matches_connection() -> bool:
            """DNS-rebinding defense: the Host header must be a local
            address, an IP literal (LAN access), or this machine's own
            hostname - never an attacker-chosen domain resolving to the
            local machine."""
            raw = request.host or ""
            host = (raw[1:raw.index("]")] if raw.startswith("[")
                    else raw.split(":")[0]).lower()
            if host in ("127.0.0.1", "localhost", "::1"):
                return True
            try:
                ipaddress.ip_address(host)
                return True
            except ValueError:
                # this PC's own name, or its Tailscale MagicDNS name
                # (<pc>.<tailnet>.ts.net) - still behind the password gate
                mine = socket.gethostname().lower()
                return (host == mine
                        or (host.endswith(".ts.net")
                            and host.split(".")[0] == mine))

        if not host_matches_connection():
            return "Blocked: host header mismatch", 403
        origin = request.headers.get("Origin") or ""
        referer = request.headers.get("Referer") or ""
        if origin and not same_site(origin):
            return "Blocked: cross-origin request", 403
        if not origin and referer and not same_site(referer):
            return "Blocked: cross-origin request", 403
        return None

    job = _Job(log_path=_studio_log_path(cfg))

    # Studio jobs (LLM generation, SRT alignment, auto-run, rendering...) run
    # in ONE slot PER OWN CHANNEL: a channel does one thing at a time, but a
    # run in channel A never blocks work in channel B. `sjob` is a handle that
    # resolves to the right slot: the worker's own slot inside a job thread,
    # else the slot of the request's production's channel, else of the channel
    # selected in the studio (cookie), else the "no channel" slot (0).
    channel_jobs: dict[int, _Job] = {}
    channel_jobs_lock = threading.Lock()
    CHANNEL_COOKIE = "wr_channel"

    def _job_for_channel(cid: int) -> _Job:
        with channel_jobs_lock:
            slot = channel_jobs.get(cid)
            if slot is None:
                slot = channel_jobs[cid] = _Job(cid,
                                                log_path=_studio_log_path(cfg))
            return slot

    def _active_channel_id() -> int:
        """The own channel selected in the studio (0 = none selected)."""
        try:
            return max(0, int(request.cookies.get(CHANNEL_COOKIE) or 0))
        except (ValueError, RuntimeError):
            return 0

    def _selected_channel() -> int | None:
        """The studio's selected channel: an own channel id, 0 for the
        'no channel' bucket, None when nothing is selected yet."""
        raw = request.cookies.get(CHANNEL_COOKIE)
        if raw is None or raw == "":
            return None
        try:
            return max(0, int(raw))
        except ValueError:
            return None

    def _remember_channel(resp, cid: int):
        resp.set_cookie(CHANNEL_COOKIE, str(int(cid or 0)),
                        max_age=60 * 60 * 24 * 365, samesite="Lax")
        return resp

    def _current_job() -> _Job:
        tls_job = getattr(_job_tls, "job", None)
        if tls_job is not None:
            return tls_job
        if has_request_context():
            cached = getattr(g, "_wr_job", None)
            if cached is not None:
                return cached
            cid = 0
            pid = ((request.view_args or {}).get("pid")
                   or request.args.get("pid", type=int))
            if pid:
                conn = db.connect(cfg.db_path)
                try:
                    row = db.get_production(conn, pid)
                    cid = int(row["own_channel_id"] or 0) if row else 0
                finally:
                    conn.close()
            else:
                cid = _active_channel_id()
            slot = _job_for_channel(cid)
            g._wr_job = slot
            return slot
        return _job_for_channel(0)

    class _JobHandle:
        """Forwards every attribute to the current slot (see above)."""

        def __getattr__(self, name):
            return getattr(_current_job(), name)

        def __setattr__(self, name, value):
            setattr(_current_job(), name, value)

        def _real(self) -> _Job:
            return _current_job()

    sjob = _JobHandle()
    # the scheduled "produce from channels" run spans channels, so it keeps a
    # slot of its own
    scheduler_job = _Job(-1, "scheduled auto-run",
                         log_path=_studio_log_path(cfg))

    # Research and watched-channel work (topics grouping, "style & bible")
    # has a slot of its own: it must not wait for - or block - a production's
    # job in the studio, nor the dashboard's job.
    research_job = _Job(-2, "research", log_path=_studio_log_path(cfg))

    # The dashboard's "Make it" (download + transcribe ONE video) has a slot of
    # its own too: it neither waits for the dashboard's Run all / download job
    # nor blocks it.
    make_job = _Job(-3, "make transcript", log_path=_studio_log_path(cfg))
    # Single Videos queue: its own slot, so pasting links never waits for (or
    # blocks) the dashboard's jobs; TRANSCRIBE_LOCK still runs one Whisper
    # at a time.
    single_job = _Job(-4, "single videos", log_path=_studio_log_path(cfg))

    def _other_running_jobs() -> list[dict]:
        """Jobs running in channels other than the current one, for the
        'also running' note."""
        here = _current_job()
        with channel_jobs_lock:
            slots = list(channel_jobs.values())
        slots.append(scheduler_job)
        slots.append(research_job)
        return [{"channel_id": j.channel_id, "kind": j.kind, "pid": j.pid,
                 "scheduled": j.channel_id == -1}
                for j in slots if j is not here and j.running]

    # Manual batch: queue productions that auto-run one after another, each
    # stopping after merge (review stays a human decision). Optionally shut the
    # PC down a few minutes after the LAST one finishes, so an unattended run
    # can power the machine off.
    BATCH_SHUTDOWN_SECONDS = 300
    batches: dict[int, dict] = {}

    def _batch_for(cid: int) -> dict:
        with channel_jobs_lock:
            if cid not in batches:
                batches[cid] = {"queue": [], "lock": threading.Lock(),
                                "shutdown_at": None}
            return batches[cid]

    class _BatchHandle:
        """The batch queue of the current channel (same indexing as a dict)."""

        def __getitem__(self, key):
            return _batch_for(_current_job().channel_id)[key]

        def __setitem__(self, key, value):
            _batch_for(_current_job().channel_id)[key] = value

    batch = _BatchHandle()

    def _batch_shutdown_cmd() -> list[str]:
        if os.name == "nt":
            return ["shutdown", "/s", "/t", str(BATCH_SHUTDOWN_SECONDS)]
        return ["shutdown", "-h", f"+{max(1, BATCH_SHUTDOWN_SECONDS // 60)}"]

    def _batch_cancel_shutdown_cmd() -> list[str]:
        return ["shutdown", "/a"] if os.name == "nt" else ["shutdown", "-c"]

    def _batch_spawn(cmd: list[str]) -> None:
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except Exception as exc:  # noqa: BLE001 - never crash the batch
            sjob.log.append(f"[batch] could not run {' '.join(cmd)}: {exc}")

    def _run_batch(pids: list[int], shutdown: bool) -> None:
        """Auto-run each queued production to merge, one after another."""
        done = []
        for pid in pids:
            if sjob.cancel:
                sjob.log.append("[batch] stopped by user - remaining job(s) "
                                "left in the queue")
                break
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            try:
                prod = db.get_production(conn, pid)
                title = prod["title"] if prod else f"#{pid}"
            finally:
                conn.close()
            sjob.pid = pid
            sjob.log.append(f"[batch] production {pid} ({title}): auto-run")
            result = autorun.run_pipeline(cfg, pid, job=sjob._real(),
                                          log=sjob.log.append)
            done.append((pid, result))
            sjob.log.append(f"[batch] production {pid}: {result}")
        ok = sum(1 for _, r in done if r == "ok")
        sjob.log.append(f"[batch] finished: {len(done)} job(s) run, {ok} "
                        f"reached merge - review stays manual")
        if shutdown and not sjob.cancel and _other_running_jobs():
            sjob.log.append("[batch] not shutting down: another channel is "
                            "still running a job")
        elif shutdown and not sjob.cancel:
            _batch_spawn(_batch_shutdown_cmd())
            batch["shutdown_at"] = time.time() + BATCH_SHUTDOWN_SECONDS
            cancel = ("shutdown /a" if os.name == "nt" else "shutdown -c")
            sjob.log.append(
                f"[batch] shutting down in {BATCH_SHUTDOWN_SECONDS // 60} "
                f"minute(s) - cancel it with: {cancel}")

    class _DequeHandler(logging.Handler):
        def emit(self, record):
            job.log.append(record.getMessage())

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, _DequeHandler) for h in root.handlers):
        root.addHandler(_DequeHandler(level=logging.INFO))

    def _start_producer(channels: int, log_fn) -> None:
        """Start an Auto Run in the studio job slot (used by the scheduler)."""
        if scheduler_job.running:
            log_fn("producer: a scheduled run is already going - skipping")
            return

        def worker():
            result = producer.run(cfg, log=scheduler_job.log.append,
                                  job=scheduler_job)
            scheduler_job.log.append(
                f"=== scheduled produce: {len(result['created'])} created, "
                f"{len(result['skipped'])} skipped, result={result['result']} ===")

        scheduler_job.start(worker,
                            f"scheduled auto-run ({channels} channel(s))")

    # A SECOND server on the same data (start_dashboard_2.cmd, `serve --secondary`) must not
    # run the Auto Run ticker or re-resume waiting productions: each server only knows its own
    # in-memory "a job is running" flag, so both would start the same work. The first server
    # does those; the second one only serves the pages and the buttons you press.
    secondary = os.environ.get("WR_SECONDARY") == "1"
    sched = scheduler.Scheduler(cfg, scheduler_job, _start_producer)
    if secondary:
        logging.getLogger("whisperradar").info(
            "secondary server: scheduler and start-up resume are off")
    else:
        sched.start()

    def _autostart_services() -> None:
        """Optionally bring the engine's services up with the dashboard, so
        there is no .bat to remember.

        The setting is read here, on the caller's thread, and the connection
        is closed before create_app returns: a background thread holding a
        database connection open raced the caller (a test's temp folder
        cannot be removed on Windows while any connection is open)."""
        conn = db.connect(cfg.db_path)
        try:
            db.init_db(conn)
            if not settings.load(conn).get("services_autostart"):
                return
        finally:
            conn.close()

        def bring_up() -> None:
            try:
                services.MANAGER.ensure(cfg, ["renderly"],
                                        log_fn=lambda m: logging.getLogger(
                                            "whisperradar").info(
                                            "autostart: %s", m))
            except Exception as exc:  # noqa: BLE001 - never block the dashboard
                logging.getLogger("whisperradar").warning(
                    "service autostart failed: %s", exc)

        threading.Thread(target=bring_up, name="wr-autostart",
                         daemon=True).start()

    try:
        _autostart_services()
    except Exception as exc:  # noqa: BLE001 - never block the dashboard
        logging.getLogger("whisperradar").warning(
            "service autostart failed: %s", exc)

    @app.get("/")
    def index():
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        db.sync_channels(conn, cfg.channels)
        # paused channels are pruned from the dashboard: their videos stay in
        # the DB but neither the list nor the dropdown/genre chips show them
        channels = db.list_channels(conn, active_only=True)
        status = request.args.get("status") or None
        backlog = status == "backlog"
        if backlog:
            status = None
        genre = request.args.get("genre") or None
        # the channel filter takes several channels (?channel=a&channel=b)
        channel = [c.strip() for c in request.args.getlist("channel")
                   if c and c.strip()]
        sort = request.args.get("sort") or None
        q = (request.args.get("q") or "").strip() or None
        # page size: an explicit ?per_page= wins and is remembered in a cookie
        per_page_arg = request.args.get("per_page")
        remember_size = per_page_arg is not None
        if remember_size:
            per_page = _page_size(_safe_int(per_page_arg, PAGE_SIZE),
                                  PAGE_SIZE)
        else:
            per_page = _page_size(
                _safe_int(request.cookies.get(PER_PAGE_COOKIE), PAGE_SIZE),
                PAGE_SIZE)
        page = _safe_int(request.args.get("page"), 1, lo=1)

        def fetch(page_no: int):
            return db.get_videos_page(
                conn, status=status, genre=genre, backlog=backlog,
                channel=channel, q=q, sort=sort,
                limit=per_page, offset=(page_no - 1) * per_page,
                active_only=True)

        videos, total = fetch(page)
        pages = max(1, (total + per_page - 1) // per_page)
        if page > pages:  # out-of-range page: clamp to the last page
            page = pages
            videos, total = fetch(page)
        genres = sorted({ch["genre"] for ch in channels})
        conn.close()
        raw_status = request.args.get("status")

        def qs(**overrides) -> str:
            """Query string preserving current filters; overrides replace them."""
            vals = {"status": raw_status, "genre": genre, "channel": channel,
                    "sort": sort, "q": q,
                    "per_page": per_page if per_page != PAGE_SIZE else None}
            page_override = overrides.pop("page", None)
            vals.update(overrides)
            parts = []
            for k, v in vals.items():
                for x in (v if isinstance(v, (list, tuple)) else [v]):
                    if x:
                        parts.append(f"{k}={quote(str(x))}")
            if page_override:
                parts.append(f"page={page_override}")
            return "&".join(parts)

        delivery_ids = {
            v["video_id"]
            for v in videos
            if v["transcript_path"]
            and prosody.delivery_path_for(v["transcript_path"]).exists()
        }
        resp = make_response(render_template(
            "dashboard.html",
            channels=channels,
            videos=videos,
            delivery_ids=delivery_ids,
            genres=genres,
            status=raw_status,
            genre=genre,
            channel=channel,
            sort=sort,
            q=q,
            per_page=per_page,
            per_page_options=PAGE_SIZES,
            page=page,
            pages=pages,
            total=total,
            page_list=_page_list(page, pages),
            qs=qs,
            msg=request.args.get("msg"),
            error=request.args.get("error"),
            job=job,
            make=make_job,
            make_text="\n".join(list(make_job.log))[-1500:],
            log_text="\n".join(list(job.log))[-4000:],
        ))
        if remember_size:
            resp.set_cookie(PER_PAGE_COOKIE, str(per_page),
                            max_age=60 * 60 * 24 * 365, samesite="Lax")
        return resp

    @app.get("/research")
    def research():
        """What to make: videos that beat their own channel's norm (see
        outliers.py). Built from the stored view counts of the watched
        channels - refresh them from the Watched Channels page."""
        from . import outliers
        args = request.args
        if args.get("tab") in ("topics", "channels", "keywords", "analyze",
                               "trending", "niches", "exploding", "videos",
                               "foryou", "outliers", "comments",
                               "mychannel", "insights"):
            tab = args.get("tab")
        elif any(args.get(k) for k in ("q", "mult", "age", "sort", "channel",
                                       "genre", "shorts", "per", "page",
                                       "dir")):
            tab = "outliers"          # older links to the table keep working
        else:
            tab = "foryou"

        def _num(name, default, cast=float):
            try:
                return cast(args.get(name, default))
            except (TypeError, ValueError):
                return default

        min_mult = max(1.0, _num("mult", 3.0))
        age_raw = (args.get("age") or "").strip()
        max_age = float(age_raw) if age_raw.isdigit() else None
        sort = args.get("sort") if args.get("sort") in outliers.SORTS \
            else "multiplier"
        # the channel filter takes several channels (?channel=a&channel=b);
        # none picked = all watched channels
        channel_ids = []
        for raw_c in args.getlist("channel"):
            c_id = (raw_c or "").strip()
            if c_id and c_id not in channel_ids:
                channel_ids.append(c_id)
        genre = (args.get("genre") or "").strip()
        hide_shorts = args.get("shorts") != "show"
        q = (args.get("q") or "").strip()
        per = _num("per", 50, int)
        per = per if per in (25, 50, 100, 200) else 50
        if tab == "videos":
            per = VIDEO_CARDS
        page = max(1, _num("page", 1, int))
        # Videos tab filters (the other tabs leave them at "any")
        min_views = max(0, _num("minviews", 0, int))
        min_vph = max(0.0, _num("minvph", 0.0))
        len_key = args.get("len") if args.get("len") in LENGTHS else ""
        min_len, max_len = LENGTHS[len_key] if len_key else (None, None)
        reverse = args.get("dir") == "flip"
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        # every channel's videos are loaded; a paused channel only shows when
        # you pick it in the channel filter
        rows = conn.execute(
            "SELECT v.video_id, v.channel_id, c.name AS channel_name,"
            " c.genre AS genre, v.title, v.url, v.published_at,"
            " v.view_count, v.duration, v.status FROM videos v"
            " JOIN channels c ON c.channel_id = v.channel_id"
            " WHERE (c.active = 1 OR c.channel_id IN (%s))"
            " AND v.view_count IS NOT NULL"
            % ",".join("?" * max(1, len(channel_ids))),
            tuple(channel_ids) or ("",)).fetchall()
        channels = sorted(db.list_channels(conn),
                          key=lambda c: (not c["active"],
                                         (c["name"] or "").lower()))
        own = [o for o in db.list_own_channels(conn) if o["active"]]
        total_videos = conn.execute(
            "SELECT COUNT(*) FROM videos v JOIN channels c ON"
            " c.channel_id = v.channel_id WHERE c.active = 1").fetchone()[0]
        undated = conn.execute(
            "SELECT COUNT(*) FROM videos v JOIN channels c ON"
            " c.channel_id = v.channel_id WHERE c.active = 1 AND"
            " v.view_count IS NOT NULL AND v.published_at IS NULL"
            ).fetchone()[0]
        snaps = db.list_snapshots(conn)
        all_snaps = db.list_channel_snapshots(conn)
        chan_snaps = {cid: growth_mod.velocity(sn)
                      for cid, sn in all_snaps.items()}
        growth_win = {cid: growth_mod.windows(sn)
                      for cid, sn in all_snaps.items()}
        last_snap = max((sn[-1]["taken_at"] for sn in all_snaps.values()
                         if sn), default=None)
        conn.close()
        items = outliers.build(rows, snapshots=snaps)
        # Research is scoped to one of YOUR channels: its genre decides which
        # watched channels feed For You, Videos, Keywords and the table. "all"
        # (or a channel whose genre is still "general") scopes nothing.
        from . import research_scope
        scope_id = research_scope.current_id()
        scope_own = next((o for o in own if o["id"] == scope_id), None)
        scope_genre = ((scope_own["genre"] or "").strip()
                       if scope_own else "")
        if scope_genre.lower() == "general":
            scope_genre = ""
        if scope_genre and not channel_ids and not genre:
            items = [i for i in items
                     if (i["genre"] or "").lower() == scope_genre.lower()]
        scope = {"own": scope_own, "genre": scope_genre,
                 "unset": bool(scope_own) and not scope_genre,
                 "videos": len(items),
                 "channels": sum(1 for c in channels if c["active"] and (
                     not scope_genre
                     or (c["genre"] or "").lower() == scope_genre.lower()))}
        with_momentum = sum(1 for i in items if i["momentum"] is not None)
        shown, matched = outliers.filter_sort(
            items, min_multiplier=min_mult, max_age_days=max_age,
            channel_id=channel_ids, genre=genre, hide_shorts=hide_shorts,
            q=q, sort=sort, limit=per, offset=(page - 1) * per,
            reverse=reverse, min_views=min_views, min_vph=min_vph,
            min_len=min_len, max_len=max_len)
        pages = max(1, -(-matched // per))
        if page > pages:
            page = pages
            shown, matched = outliers.filter_sort(
                items, min_multiplier=min_mult, max_age_days=max_age,
                channel_id=channel_ids, genre=genre, hide_shorts=hide_shorts,
                q=q, sort=sort, limit=per, offset=(page - 1) * per,
                reverse=reverse, min_views=min_views, min_vph=min_vph,
                min_len=min_len, max_len=max_len)
        genres = sorted({c["genre"] for c in channels if c["genre"]})
        topics_data = topics_mod.load_topics(topics_mod.for_request(cfg))
        analysis_data = (_analysis(items, args.get("v")) if tab == "analyze"
                         else None)
        # videos already taken by a production in any channel and any state
        wanted = [r["video_id"] for r in shown]
        for tp in (topics_data.get("topics") or []):
            wanted += [v.get("video_id") for v in (tp.get("videos") or [])]
        if analysis_data and analysis_data.get("found"):
            wanted.append(analysis_data["item"]["video_id"])
        conn = db.connect(cfg.db_path)
        try:
            taken = db.source_uses(conn, wanted)
        finally:
            conn.close()

        own_ids = {o["id"] for o in own}
        selected_own = (scope_own["id"] if scope_own
                        else _selected_channel())

        def vurl(**over):
            """Link into the Videos tab keeping its filters."""
            vals = {"tab": "videos", "mult": f"{min_mult:g}",
                    "minviews": min_views or "", "minvph": min_vph or "",
                    "len": len_key, "age": age_raw,
                    "sort": sort if sort != "multiplier" else "",
                    "channel": channel_ids[0] if channel_ids else "",
                    "q": q, "shorts": "" if hide_shorts else "show",
                    "page": page if page > 1 else ""}
            vals.update(over)
            return "/research?" + "&".join(
                f"{k}={quote(str(v))}" for k, v in vals.items()
                if v not in ("", None))

        def rqs(**over):
            vals = {"mult": f"{min_mult:g}", "age": age_raw, "sort": sort,
                    "channel": channel_ids, "genre": genre, "q": q,
                    "shorts": "hide" if hide_shorts else "show",
                    "per": per, "page": page,
                    "dir": "flip" if reverse else ""}
            vals.update(over)
            parts = []
            for k, v in vals.items():
                if isinstance(v, (list, tuple)):      # a repeated parameter
                    parts += [f"{k}={quote(str(x))}" for x in v if x]
                elif v not in ("", None):
                    parts.append(f"{k}={quote(str(v))}")
            return "&".join(parts)

        def arrow(key):
            from markupsafe import Markup
            if sort != key:
                return ""
            return Markup(" &#9650;" if reverse else " &#9660;")

        def sort_link(key):
            """Header click: same column flips the direction, a new column
            starts in its natural direction."""
            flip = "" if (sort != key or reverse) else "flip"
            return "/research?" + rqs(sort=key, dir=flip, page=1)
        resp = make_response(render_template(
            "research.html", scope=scope, tab=tab, rows=shown, matched=matched,
            scored=len(items), with_views=len(rows), total_videos=total_videos,
            undated=undated, channels=channels, genres=genres, own=own,
            page=page, pages=pages, per=per, rqs=rqs, sort_link=sort_link,
            arrow=arrow, chips=niche_chips.for_genre(genre),
            reverse=reverse, vurl=vurl, video_cards=VIDEO_CARDS,
            vf={"mult": f"{min_mult:g}", "minviews": min_views,
                "minvph": f"{min_vph:g}" if min_vph else "0",
                "len": len_key, "age": age_raw, "sort": sort,
                "channel": channel_ids[0] if channel_ids else "", "q": q,
                "shorts": "hide" if hide_shorts else "show"},
            foryou=(_foryou(items) if tab == "foryou" else None),
            selected_own=selected_own, fmt_views=outliers.fmt_views,
            fmt_age=outliers.fmt_age, with_momentum=with_momentum,
            trend_feed=(trending_mod.load(cfg) if tab == "trending"
                        else None),
            niche_cards=(niche_mod.cards(items) if tab == "niches" else []),
            growth_map=chan_snaps, growth_win=growth_win,
            last_snap=last_snap,
            similar=(similar_mod.all_similar(items)
                     if tab == "channels" else {}),
            kw=(insights.keywords(items) if tab == "keywords" else []),
            post_times=(timing_mod.best(items) if tab == "keywords"
                        else None),
            demand=(demand_mod.score(
                args.get("demand").strip(),
                demand_mod.suggestions(args.get("demand").strip()), items)
                if tab == "keywords" and (args.get("demand") or "").strip()
                else None),
            ranked=(insights.rank_channels(items) if tab == "channels"
                    else []),
            analysis=analysis_data, taken=taken,
            topics=topics_data, job=research_job,
            api={"source": youtube_api.key_source(cfg),
                 "used": youtube_api.quota_used(cfg),
                 "left": youtube_api.quota_left(cfg),
                 "limit": youtube_api.DAILY_LIMIT},
            discovered=_discovered_unwatched(channels),
            f={"mult": f"{min_mult:g}", "age": age_raw, "sort": sort,
               "per": per,
               "channel": channel_ids[0] if len(channel_ids) == 1 else "",
               "channels": channel_ids, "genre": genre, "q": q,
               "shorts": "hide" if hide_shorts else "show"},
            msg=request.args.get("msg"), error=request.args.get("error")))
        if args.get("scope") is not None:
            resp.set_cookie(RESEARCH_SCOPE_COOKIE, args.get("scope")[:12],
                            max_age=60 * 60 * 24 * 365, samesite="Lax")
        return resp

    def _foryou(items):
        """The Research home: a few of the best things from each source."""
        from . import exploding
        fresh = [i for i in items if i["multiplier"] >= 3
                 and i["age_days"] is not None and i["age_days"] <= 90]
        videos = sorted((i for i in fresh if not i["is_short"]),
                        key=lambda i: -i["multiplier"])[:10]
        shorts = sorted((i for i in fresh if i["is_short"]),
                        key=lambda i: -i["multiplier"])[:10]
        conn = db.connect(cfg.db_path)
        try:
            db.init_db(conn)
            watched = {c["channel_id"] for c in db.list_channels(conn)}
        finally:
            conn.close()
        breakouts = exploding.ranked(exploding.load(exploding.for_request(cfg)),
                                     sort="score",
                                     watched=watched)[:12]
        return {"videos": videos, "shorts": shorts,
                "keywords": insights.keywords(items)[:6],
                "breakouts": breakouts,
                "outlier_count": len(fresh)}

    def _analysis(items, raw):
        raw = (raw or "").strip()
        if not raw:
            return {"asked": False}
        vid = results_mod.parse_video_id(raw) or raw
        item = next((i for i in items if i["video_id"] == vid), None)
        if not item:
            return {"asked": True, "found": False, "id": vid}
        return {"asked": True, "found": True, "item": item,
                "notes": insights.explain(item, items,
                                          insights.keywords(items))}

    def _discover_path():
        return Path(cfg.db_path).parent / "research_discover.json"

    def _load_discovered():
        try:
            return json.loads(_discover_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"query": "", "channels": []}

    def _discovered_unwatched(channels):
        """The persisted discover results minus any channel already being
        watched, so a row you just clicked "Watch" on disappears instead of
        still offering it."""
        disc = _load_discovered()
        watched = {c["channel_id"] for c in channels}
        disc["channels"] = [c for c in disc.get("channels", [])
                            if c.get("channel_id") not in watched]
        return disc

    def _research_back(tab, **kw):
        key, val = next(iter(kw.items()))
        return redirect(f"/research?tab={tab}&{key}=" + quote(val))

    @app.post("/research/youtube-key")
    def research_youtube_key():
        """Store (or remove) the YouTube API key on THIS computer only."""
        if request.form.get("remove"):
            youtube_api.clear_key(cfg)
            return _research_back("channels", msg="API key removed from "
                                                  "this computer")
        try:
            youtube_api.save_key(cfg, request.form.get("key") or "")
        except youtube_api.ApiError as exc:
            return _research_back("channels", error=str(exc))
        return _research_back("channels", msg="API key saved on this "
                                              "computer only")

    @app.post("/research/fill-dates")
    def research_fill_dates():
        """Fill publish dates / durations of stored videos from the API."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            res = youtube_api.fill_missing(cfg, conn)
        except youtube_api.ApiError as exc:
            return _research_back("outliers", error=str(exc))
        finally:
            conn.close()
        return _research_back("outliers", msg=(
            f"{res['dated']} of {res['looked_up']} videos dated "
            f"({res['units']} API units used)"))

    @app.post("/research/trending")
    def research_trending():
        """What is being watched now for a phrase (about 101 API units);
        the result is kept for the Trending tab."""
        query = (request.form.get("q") or "").strip()
        if not query:
            return _research_back("trending", error="Enter a phrase")
        try:
            days = int(request.form.get("days") or 7)
        except ValueError:
            days = 7
        try:
            videos = youtube_api.trending(youtube_api.Client(cfg), query,
                                          days)
        except youtube_api.ApiError as exc:
            return _research_back("trending", error=str(exc))
        trending_mod.save(cfg, query, days, videos)
        return _research_back("trending", msg=f"{len(videos)} videos found "
                                              "(about 101 API units used)")

    @app.post("/research/channel-stats")
    def research_channel_stats():
        """Snapshot every active channel's subscriber/view totals (1 unit
        per 50 channels, at most one snapshot per channel per day)."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            ids = [c["channel_id"] for c in db.list_channels(conn)
                   if c["active"]]
        finally:
            conn.close()
        from . import exploding
        data = exploding.load(exploding.for_request(cfg))
        skip = set(data.get("dismissed", []))
        ids += [cid for cid in data.get("channels", {})
                if cid not in ids and cid not in skip]
        back = request.form.get("back")
        back = back if back in ("foryou", "channels") else "channels"
        if not ids:
            return _research_back(back, error="No watched channels")
        try:
            stats = youtube_api.channel_stats(youtube_api.Client(cfg), ids)
        except youtube_api.ApiError as exc:
            return _research_back(back, error=str(exc))
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            stored = db.record_channel_snapshots(
                conn, [{"channel_id": cid, **s} for cid, s in stats.items()])
        finally:
            conn.close()
        return _research_back(back, msg=(
            f"{stored} of {len(ids)} channel(s) snapshotted "
            "(1 unit per 50 channels; once a day each)"))

    @app.get("/swipes")
    def swipes_page():
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            rows = db.list_swipes(conn, limit=200,
                                  kind=(request.args.get("kind") or "").strip())
        finally:
            conn.close()
        return render_template(
            "swipes.html", swipes=rows, kinds=db.SWIPE_KINDS,
            kind=(request.args.get("kind") or "").strip(),
            msg=request.args.get("msg"), error=request.args.get("error"))

    @app.post("/swipes")
    def swipes_add():
        kind = (request.form.get("kind") or "thumbnail").strip().lower()
        if kind not in db.SWIPE_KINDS:
            kind = "thumbnail"
        fields = {f: (request.form.get(f) or "").strip()[:300]
                  for f in ("title", "note", "video_id", "channel_name",
                            "genre", "thumb_url")}
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.add_swipe(conn, kind=kind, **fields)
        finally:
            conn.close()
        back = (request.form.get("back") or "/swipes").strip()
        if not back.startswith("/"):
            back = "/swipes"
        sep = "&" if "?" in back else "?"
        return redirect(back + sep + "msg=" + quote(
            "Saved to the swipe file"))

    @app.post("/swipes/<int:sid>/delete")
    def swipes_delete(sid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.delete_swipe(conn, sid)
        finally:
            conn.close()
        return redirect("/swipes?msg=" + quote("Removed"))

    @app.post("/research/discover")
    def research_discover():
        """Find channels not watched yet for a topic (100 API units)."""
        query = (request.form.get("q") or "").strip()
        if not query:
            return _research_back("channels", error="Enter a topic to search")
        try:
            max_subs = int(request.form.get("max_subs") or 0) or None
        except ValueError:
            max_subs = None
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            watched = {c["channel_id"] for c in db.list_channels(conn)}
            found = youtube_api.discover_channels(
                youtube_api.Client(cfg), query, watched, max_subs=max_subs)
        except youtube_api.ApiError as exc:
            return _research_back("channels", error=str(exc))
        finally:
            conn.close()
        _discover_path().write_text(json.dumps(
            {"query": query, "channels": found}, ensure_ascii=False),
            encoding="utf-8")
        return _research_back("channels", msg=f"{len(found)} new channel(s) "
                                              "found")

    @app.post("/research/topics/generate")
    def research_topics_generate():
        from . import webchat
        if research_job.running:
            return redirect("/research?tab=topics&error=A+job+is+already+running")
        writer = (request.form.get("writer") or "zai").strip()
        if writer not in webchat.SITES:
            return redirect("/research?tab=topics&error=Unknown+chat+site")
        tcfg = topics_mod.for_request(cfg)      # this channel's own topics
        genre = (request.form.get("genre") or "").strip()
        if request.form.get("genre") is None and tcfg.topics_scope:
            # no choice sent: use the picked channel's genre, not "all genres"
            conn = db.connect(cfg.db_path)
            try:
                db.init_db(conn)
                row = db.get_own_channel(conn, tcfg.topics_scope)
            finally:
                conn.close()
            g = ((row["genre"] if row else "") or "").strip()
            genre = "" if g.lower() == "general" else g
        try:
            mult = max(2.0, float(request.form.get("mult") or 3))
        except ValueError:
            mult = 3.0
        options = _chat_options(request.form)
        log = research_job.log.append
        job = research_job

        def worker():
            topics_mod.topics_job(tcfg, writer, genre, mult, log,
                                  lambda: job.cancel, options)

        research_job.start(worker, f"topics in web chat ({writer})")
        return redirect("/research?tab=topics&msg=Grouping+started+-+a+"
                        "browser+window+will+open")

    @app.get("/watched")
    def watched_channels():
        """The competitor/source channels WhisperRadar monitors for new
        uploads - split out of the dashboard (2026-09-27) so a long watch
        list doesn't push the videos list below the fold.

        ?state=paused shows the pruned (paused) channels instead of the
        active ones; both views keep the same edit/remove actions."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        db.sync_channels(conn, cfg.channels)
        all_channels = db.list_channels(conn)
        stats = _watched_stats(conn)
        conn.close()
        state = "paused" if request.args.get("state") == "paused" else "active"
        channels = [c for c in all_channels
                    if (c["active"] if state == "active" else not c["active"])]
        genre_counts = {}
        for c in channels:
            genre_counts[c["genre"] or "general"] = genre_counts.get(
                c["genre"] or "general", 0) + 1
        quiet_count = sum(1 for c in channels
                          if (stats.get(c["channel_id"]) or {}).get("quiet"))
        return render_template(
            "watched.html",
            channels=channels, stats=stats, quiet_days=QUIET_DAYS,
            quiet_count=quiet_count,
            genres=sorted({c["genre"] or "general" for c in all_channels},
                          key=str.lower),
            genre_counts=dict(sorted(genre_counts.items(),
                                     key=lambda kv: kv[0].lower())),
            active_count=sum(1 for c in all_channels if c["active"]),
            paused_count=sum(1 for c in all_channels if not c["active"]),
            state=state,
            msg=request.args.get("msg"),
            error=request.args.get("error"),
        )

    @app.post("/watched/genre/rename")
    def watched_genre_rename():
        """Rename a genre for every channel that has it; renaming to a genre
        that already exists merges the two. Files follow the channels."""
        old = (request.form.get("old") or "").strip()
        new = (request.form.get("new") or "").strip()
        if not old or not new:
            return redirect("/watched?error=" + quote("Pick a genre and type "
                                                      "its new name"))
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            rows = [c for c in db.list_channels(conn)
                    if (c["genre"] or "general") == old]
            for row in rows:
                db.update_channel(conn, row["channel_id"], genre=new)
                pipeline.move_channel_files(cfg, conn, row, new)
        finally:
            conn.close()
        return redirect("/watched?msg=" + quote(
            f"{len(rows)} channel(s) moved from '{old}' to '{new}'"))

    @app.post("/channels/state")
    def channels_state():
        """One-click pause/activate from the watched list (the edit row's
        dropdown does the same via /channels/edit)."""
        channel_id = request.form.get("channel_id") or ""
        active = 1 if request.form.get("active") == "1" else 0
        state = "paused" if request.form.get("state") == "paused" else "active"
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_channel(conn, channel_id):
                return redirect("/watched?error=Unknown+channel")
            db.update_channel(conn, channel_id, active=active)
        finally:
            conn.close()
        view = "?state=paused" if state == "paused" else ""
        msg = quote("Channel activated" if active else "Channel paused")
        return redirect(f"/watched{view}&msg={msg}" if view else f"/watched?msg={msg}")

    @app.post("/channels/edit")
    def channels_edit():
        channel_id = request.form.get("channel_id") or ""
        name = (request.form.get("name") or "").strip()
        genre = (request.form.get("genre") or "").strip() or "general"
        kind = request.form.get("kind") or "primary"
        active = 1 if request.form.get("active") == "1" else 0
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.get_channel(conn, channel_id)
            if not row:
                return redirect("/watched?error=Unknown+channel")
            db.update_channel(conn, channel_id, name=name or row["name"],
                              kind=kind, genre=genre, active=active)
            if row["genre"] != genre:
                pipeline.move_channel_files(cfg, conn, row, genre)
        finally:
            conn.close()
        return _back(request, msg="Channel updated", base="/watched")

    @app.post("/channels/bulk")
    def channels_bulk():
        """Apply one change to every ticked channel on the watched list:
        pause / activate / set genre / set kind / remove."""
        ids = [i for i in request.form.getlist("ids") if i]
        action = request.form.get("bulk_action") or ""
        value = (request.form.get("bulk_value") or "").strip()
        view = "?state=paused" if request.form.get("state") == "paused" else ""
        sep = "&" if view else "?"

        def back(text, key="msg"):
            return redirect(f"/watched{view}{sep}{key}={quote(text)}")

        if not ids:
            return back("Tick at least one channel first", "error")
        if action not in ("pause", "activate", "genre", "kind", "remove",
                          "backfill", "views"):
            return back("Choose an action first", "error")
        if action == "genre" and not value:
            return back("Enter a genre to apply", "error")
        if action == "kind" and value not in ("primary", "similar"):
            return back("Choose primary or similar", "error")

        if action in ("backfill", "views"):
            # Long jobs: one background job works through the ticked channels
            # one after another (the job slot runs a single job at a time).
            log = logging.getLogger("whisperradar")
            chosen = list(dict.fromkeys(ids))
            label = "history backfill" if action == "backfill" else "view counts"

            def worker():
                conn = db.connect(cfg.db_path)
                db.init_db(conn)
                try:
                    total = 0
                    for n, channel_id in enumerate(chosen, 1):
                        ch = db.get_channel(conn, channel_id)
                        if not ch:
                            continue
                        log.info("%s %d/%d: %s", label, n, len(chosen), ch["name"])
                        try:
                            if action == "backfill":
                                total += pipeline.import_history(cfg, conn, ch)
                            else:
                                total += pipeline.refresh_view_counts(cfg, conn, ch)
                        except Exception as exc:  # one bad channel must not stop the rest
                            log.warning("%s failed for %s: %s", label, ch["name"], exc)
                    if action == "backfill":
                        log.info("backfill finished: %d new backlog video(s)", total)
                    else:
                        log.info("view counts refreshed: %d row(s)", total)
                finally:
                    conn.close()

            if not job.start(worker, label):
                return back("A job is already running", "error")
            noun = "channel" if len(chosen) == 1 else "channels"
            what = "Importing history for" if action == "backfill" else "Refreshing view counts for"
            return back(f"{what} {len(chosen)} {noun} - watch the log")

        done = 0
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            for channel_id in dict.fromkeys(ids):
                row = db.get_channel(conn, channel_id)
                if not row:
                    continue
                if action == "remove":
                    db.remove_channel(conn, channel_id)
                elif action == "pause":
                    db.update_channel(conn, channel_id, active=0)
                elif action == "activate":
                    db.update_channel(conn, channel_id, active=1)
                elif action == "kind":
                    db.update_channel(conn, channel_id, kind=value)
                elif action == "genre":
                    db.update_channel(conn, channel_id, genre=value)
                    if row["genre"] != value:
                        pipeline.move_channel_files(cfg, conn, row, value)
                done += 1
        finally:
            conn.close()
        verb = {"pause": "paused", "activate": "activated", "remove": "removed",
                "genre": f"moved to genre \"{value}\"",
                "kind": f"set to {value}"}[action]
        noun = "channel" if done == 1 else "channels"
        return back(f"{done} {noun} {verb}")

    @app.get("/status")
    def status():
        return {
            "running": job.running,
            "kind": job.kind,
            "log": list(job.log)[-80:],
            "make_running": make_job.running,
            "make_kind": make_job.kind,
            "make_log": list(make_job.log)[-40:],
        }

    @app.post("/videos/make")
    def videos_make():
        """"Make it": download the audio and transcribe ONE video in the
        dashboard's own `make_job` slot, independent of the dashboard job."""
        video_id = request.form.get("video_id") or ""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.get_video(conn, video_id)
        finally:
            conn.close()
        if not row:
            return _back(request, error="Unknown video")
        base = "/single" if request.form.get("back") == "single" else "/"
        if row["status"] == "transcribed":
            return _back(request, msg="Already has a transcript", base=base)
        title = (row["title"] or video_id)[:70]
        if not make_job.start(lambda: _make_transcript(cfg, video_id),
                              f"make transcript: {title}"):
            return _back(request, error="A transcript is already being made "
                                        "- wait for it to finish", base=base)
        return _back(request, msg=f"Making the transcript of {title}",
                     base=base)

    def _kick_single_queue() -> None:
        """Start the queue worker when there is queued work and it is idle."""
        if single_job.running:
            return
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            waiting = db.next_single_queued(conn) is not None
        finally:
            conn.close()
        if waiting:
            single_job.start(lambda: _process_single_queue(cfg),
                             "single videos")

    def _single_back(msg=None, error=None, group=None):
        parts = []
        if group:
            parts.append("group=" + quote(group))
        if msg:
            parts.append("msg=" + quote(msg))
        if error:
            parts.append("error=" + quote(error))
        return redirect("/single" + ("?" + "&".join(parts) if parts else ""))

    @app.get("/single")
    def single_videos():
        """Single Videos: paste video links and get transcripts without
        watching the whole channel. Links queue up (add more any time) and
        are filed in a group (Unsorted or one of yours)."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.ensure_unsorted_channel(conn)
            videos = db.list_single_videos(conn)
            groups = db.list_groups(conn)
            # a pasted video that was already in a watched channel keeps it;
            # its name is shown, but watched channels are not offered
            names = {c["channel_id"]: c["name"]
                     for c in db.list_channels(conn)}
        finally:
            conn.close()
        _kick_single_queue()   # resumes a queue left over from a restart
        group = request.args.get("group") or ""
        counts = {}
        for v in videos:
            counts[v["channel_id"]] = counts.get(v["channel_id"], 0) + 1
        shown = [v for v in videos if not group or v["channel_id"] == group]
        busy = any(v["status"] in ("new", "downloaded", "downloading",
                                   "transcribing") for v in videos)
        return render_template(
            "single.html", videos=shown, total=len(videos), groups=groups,
            names=names, counts=counts, group=group,
            unsorted_id=db.UNSORTED_ID, busy=busy or single_job.running,
            current=single_job.kind if single_job.running else "",
            log_tail=list(single_job.log)[-6:] if single_job.running else [],
            msg=request.args.get("msg"), error=request.args.get("error"))

    def _known_target(target: str) -> bool:
        """Single videos are filed in groups only, never watched channels."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.ensure_unsorted_channel(conn)
            return target in {g["channel_id"] for g in db.list_groups(conn)}
        finally:
            conn.close()

    @app.post("/single/add")
    def single_add():
        raw = request.form.get("links") or ""
        target = (request.form.get("channel") or db.UNSORTED_ID).strip()
        group = request.form.get("group") or ""
        links, bad = [], []
        for line in re.split(r"[\s,]+", raw):
            if not line:
                continue
            (links if watch.parse_video_id(line) else bad).append(line)
        if bad:
            return _single_back(error="Not a YouTube video link: "
                                + ", ".join(bad[:3]), group=group)
        if not links:
            return _single_back(error="Paste a video link", group=group)
        if not _known_target(target):
            return _single_back(error="Unknown group", group=group)
        links = list(dict.fromkeys(links))   # same link twice = once
        queued = _queue_single_links(cfg, links, target)
        _kick_single_queue()
        n = len(links)
        msg = (f"Queued {queued} video{'s' if queued != 1 else ''}"
               if queued else "Already transcribed")
        if queued and queued < n:
            msg += f" ({n - queued} already transcribed)"
        return _single_back(msg=msg, group=group)

    @app.post("/single/retry")
    def single_retry():
        video_id = request.form.get("video_id") or ""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.get_video(conn, video_id)
            if row and row["status"] in ("error", "skipped"):
                db.set_video(conn, video_id, single=1, status="new",
                             error=None)
        finally:
            conn.close()
        _kick_single_queue()
        return _single_back(msg="Queued again",
                            group=request.form.get("group"))

    @app.post("/single/move")
    def single_move():
        """File a single video in another group; its audio/transcript follow
        it into that group's genre folder."""
        video_id = request.form.get("video_id") or ""
        target = request.form.get("channel") or ""
        group = request.form.get("group") or ""
        if not _known_target(target):
            return _single_back(error="Unknown group", group=group)
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.get_video(conn, video_id)
            if not row:
                return _single_back(error="Unknown video", group=group)
            dest = db.get_channel(conn, target)
            if row["channel_id"] != target:
                db.set_video_channel(conn, video_id, target)
                if row["status"] not in ("downloading", "transcribing"):
                    pipeline.move_video_files(cfg, conn, row,
                                              dest["genre"] or "general")
        finally:
            conn.close()
        return _single_back(msg=f"Moved to {dest['name']}", group=group)

    @app.post("/single/group/add")
    def single_group_add():
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            group_id = db.add_group(conn, request.form.get("name") or "",
                                    request.form.get("genre") or "")
            name = db.get_channel(conn, group_id)["name"]
        except ValueError as exc:
            return _single_back(error=str(exc))
        finally:
            conn.close()
        return _single_back(msg=f"Group '{name}' created", group=group_id)

    @app.post("/single/group/delete")
    def single_group_delete():
        """Delete one of the user's groups; its videos go back to Unsorted
        (deleting the channel row would otherwise delete them too)."""
        group_id = request.form.get("group_id") or ""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.get_channel(conn, group_id)
            if (not row or row["channel_id"] != group_id
                    or row["kind"] != db.GROUP_KIND
                    or group_id == db.UNSORTED_ID):
                return _single_back(error="Unknown group")
            db.ensure_unsorted_channel(conn)
            vids = conn.execute("SELECT * FROM videos WHERE channel_id = ?",
                                (group_id,)).fetchall()
            for v in vids:
                db.set_video_channel(conn, v["video_id"], db.UNSORTED_ID)
                if v["status"] not in ("downloading", "transcribing"):
                    pipeline.move_video_files(cfg, conn, v, "general")
            db.delete_group(conn, group_id)
        finally:
            conn.close()
        return _single_back(msg=f"Group '{row['name']}' deleted - "
                                f"{len(vids)} video(s) moved to Unsorted")

    @app.post("/channels/add")
    def channels_add():
        raw = (request.form.get("url") or "").strip()
        name = (request.form.get("name") or "").strip()
        kind = request.form.get("kind") or "primary"
        genre = (request.form.get("genre") or "").strip() or "general"
        if not raw:
            return redirect("/watched?error=Enter+a+channel+URL")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if CHANNEL_ID_RE.match(raw):
                channel_id, resolved_name = raw, ""
            else:
                channel_id, resolved_name = resolve_channel(raw)
            db.add_channel(
                conn,
                name=name or resolved_name or f"channel-{channel_id[:8]}",
                channel_id=channel_id,
                kind=kind,
                genre=genre,
            )
            return _add_channel_back("Channel added")
        except Exception as exc:
            return _add_channel_back(
                None, error=f"Could not resolve channel: {exc}")
        finally:
            conn.close()

    @app.get("/watched/export")
    def watched_export():
        """The watched-channel list as a JSON download (to load on another
        machine with /watched/import). Only the list moves, not the videos."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        rows = [{"name": c["name"], "channel_id": c["channel_id"],
                 "kind": c["kind"], "genre": c["genre"],
                 "active": int(c["active"])} for c in db.list_channels(conn)]
        conn.close()
        buf = io.BytesIO(json.dumps(rows, indent=1,
                                    ensure_ascii=False).encode("utf-8"))
        return send_file(buf, mimetype="application/json", as_attachment=True,
                         download_name="watched_channels.json")

    @app.post("/watched/import")
    def watched_import():
        """Add the channels of a watched_channels.json; ones already watched
        (same channel id) are left exactly as they are."""
        f = request.files.get("watched_file")
        try:
            rows = json.loads(f.read().decode("utf-8-sig")) if f else None
            if not isinstance(rows, list):
                raise ValueError("expected a list of channels")
        except Exception as exc:  # noqa: BLE001
            return redirect("/watched?error=" + quote(
                f"Could not read that file: {exc}"))
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        added = 0
        for r in rows:
            if not isinstance(r, dict) or not r.get("channel_id"):
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO channels (name, channel_id, kind, "
                "genre, active) VALUES (?,?,?,?,?)",
                (str(r.get("name") or r["channel_id"]), str(r["channel_id"]),
                 str(r.get("kind") or "primary"),
                 str(r.get("genre") or "general"), int(r.get("active", 1))))
            added += cur.rowcount
        conn.commit()
        conn.close()
        return redirect("/watched?msg=" + quote(
            f"Imported {added} new channel(s); {len(rows) - added} "
            f"were already here or skipped"))

    def _add_channel_back(msg=None, error=None):
        """Return to wherever the add form lives. The Watched page and the
        Research discovered list both post here; the form's hidden `return`
        field says where to go back to, so watching a discovered channel
        stays on Research instead of jumping to /watched."""
        ret = (request.form.get("return") or "").strip()
        if ret.startswith("/") and not ret.startswith("//"):
            sep = "&" if "?" in ret else "?"
            note = "msg" if msg else "error"
            return redirect(ret + sep + note + "=" + quote(msg or error or ""))
        return _back(request, msg=msg, error=error, base="/watched")

    @app.post("/channels/backfill")
    def channels_backfill():
        """Import a channel's full upload history into the backlog (the RSS
        feed only lists the latest 15). Runs in the job slot - yt-dlp can take
        a while on a big channel."""
        key = (request.form.get("key") or "").strip()
        limit_raw = (request.form.get("limit") or "").strip()
        try:
            limit = int(limit_raw) if limit_raw else None
        except ValueError:
            limit = None
        log = logging.getLogger("whisperradar")

        def worker():
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            try:
                if key and key != "all":
                    row = db.get_channel(conn, key)
                    rows = [row] if row else []
                else:
                    rows = db.list_channels(conn, active_only=True)
                if not rows:
                    log.warning("backfill: no matching channel")
                    return
                total = 0
                for ch in rows:
                    total += pipeline.import_history(cfg, conn, ch, limit=limit)
                log.info("backfill finished: %d new backlog video(s)", total)
            finally:
                conn.close()

        if not job.start(worker, "history backfill"):
            return _back(request, error="A job is already running",
                         base="/watched")
        return _back(request, msg="Importing channel history - watch the log",
                     base="/watched")

    @app.post("/channels/views")
    def channels_views():
        """Refresh a channel's stored view counts (they are not in the RSS
        feed) so the "most viewed" filter has data."""
        key = (request.form.get("key") or "").strip()
        log = logging.getLogger("whisperradar")

        def worker():
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            try:
                if key and key != "all":
                    row = db.get_channel(conn, key)
                    rows = [row] if row else []
                else:
                    rows = db.list_channels(conn, active_only=True)
                if not rows:
                    log.warning("views: no matching channel")
                    return
                total = 0
                for ch in rows:
                    total += pipeline.refresh_view_counts(cfg, conn, ch)
                log.info("view counts refreshed: %d row(s)", total)
            finally:
                conn.close()

        if not job.start(worker, "view counts"):
            return _back(request, error="A job is already running",
                         base="/watched")
        return _back(request, msg="Refreshing view counts - watch the log",
                     base="/watched")

    @app.post("/channels/remove")
    def channels_remove():
        key = (request.form.get("key") or "").strip()
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.remove_channel(conn, key)
        finally:
            conn.close()
        return redirect("/watched?msg=Channel+removed")

    # ---------------------------------------------------------- settings ---
    # Global Auto Run criteria. Own channels live on /my-channels; monitored
    # source channels stay on / (Dashboard).

    def _global_display_values() -> dict:
        """Global value of every apply-to-all field, as the strings the channel
        form's <option value>s use, so an "inherit" choice can say what it
        inherits."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            values = settings.load(conn)
        finally:
            conn.close()
        out = {}
        for key in db.APPLY_ALL_FIELDS:
            v = values.get(key)
            out[key] = ("" if v is None else "1" if v is True
                        else "0" if v is False else str(v))
        return out

    def _webchat_sites_saved():
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            raw = json.loads(db.get_setting(conn, "webchat_sites") or "[]")
        except ValueError:
            raw = []
        finally:
            conn.close()
        return webchat.sanitize_sites(raw)[0]

    def _open_sign_in(keys):
        """Open each site's sign-in window (the very browser a run uses) in
        the background; it is held while you sign in and closed with it."""
        import threading
        root = Path(cfg.db_path).parent / "webchat"

        def run():
            for key in keys:
                try:
                    webchat.open_sign_in_window(key, root)
                except Exception:  # noqa: BLE001 - shown by the Sign in button
                    logging.getLogger("whisperradar").warning(
                        "could not open the sign-in browser for %s", key,
                        exc_info=True)

        threading.Thread(target=run, daemon=True).start()

    @app.post("/settings/style-variant")
    def settings_style_variant_save():
        v = (request.form.get("style_variant") or "").strip()
        if v not in studio.STYLE_VARIANTS:
            return redirect("/settings?tab=LLM&error=" + quote(
                "Unknown writing style - nothing was saved"))
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.set_setting(conn, "style_variant", v)
        finally:
            conn.close()
        return redirect("/settings?tab=LLM&msg=" + quote(
            "Writing style set to " + studio.STYLE_VARIANT_LABELS[v]
            + ". It applies to the next style guide / script you generate."))

    @app.post("/settings/webchat-sites")
    def settings_webchat_sites_save():
        """Save the chat sites you added (not the API LLMs). A site that is
        new opens its sign-in browser straight away."""
        raw = (request.form.get("webchat_json") or "").strip()
        try:
            data = json.loads(raw) if raw else []
        except ValueError:
            return redirect("/settings?tab=Web+chat+LLMs&error=" + quote(
                "Web chat LLMs must be valid JSON"))
        before = {d["key"] for d in _webchat_sites_saved()}
        clean, problems = webchat.sanitize_sites(data)
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.set_setting(conn, "webchat_sites", json.dumps(clean))
            webchat.load_custom_sites(conn)
        finally:
            conn.close()
        new = [d for d in clean if d["key"] not in before]
        if new:
            _open_sign_in([d["key"] for d in new])
        msg = f"Saved {len(clean)} web chat LLM(s)"
        if new:
            msg += (" - a browser window is opening for "
                    + ", ".join(d["name"] for d in new)
                    + ": sign in there and close it when you are done")
        if problems:
            return redirect("/settings?tab=Web+chat+LLMs&error=" + quote(
                msg + " - skipped: " + "; ".join(problems)[:300]))
        return redirect("/settings?tab=Web+chat+LLMs&msg=" + quote(msg))

    @app.post("/settings/webchat-sites/<key>/login")
    def settings_webchat_site_login(key):
        if key not in webchat.SITES:
            return redirect("/settings?tab=Web+chat+LLMs&error=Unknown+site")
        _open_sign_in([key])
        return redirect("/settings?tab=Web+chat+LLMs&msg=" + quote(
            f"A browser window is opening for {webchat.SITES[key].name}: "
            "sign in there and close it when you are done"))

    def _detect_slider_and_save(key, chat, log):
        """No model menu: some paid sites (ChatGPT) choose the model with an
        effort slider. Read its stops and keep them as the site's levels."""
        try:
            res = chat.detect_slider(key)
        except Exception as exc:  # noqa: BLE001
            log(f"could not read an effort slider: {exc}"[:200])
            return
        stops = [str(x) for x in res.get("stops") or []]
        if len(stops) < 2 or len(set(stops)) < 2:
            log("no effort slider found either"
                + (f" ({res.get('why')})" if res.get("why") else ""))
            return
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            saved = json.loads(db.get_setting(conn, "webchat_sites") or "[]")
            for d in saved:
                if d.get("key") == key:
                    d["level_label"] = "Thinking effort"
                    d["levels"] = [{"label": t, "slider": i}
                                   for i, t in enumerate(stops)]
            db.set_setting(conn, "webchat_sites", json.dumps(saved))
            webchat.load_custom_sites(conn)
        finally:
            conn.close()
        log(f"found an effort slider with {len(stops)} stop(s): "
            + ", ".join(stops)
            + (f" (now: {res.get('current')})" if res.get("current") else ""))

    def _detect_models_and_save(key, chat, log):
        """Read the model menu of a site and keep it in the site's saved
        definition. Returns the model labels found (empty = none found)."""
        try:
            res = chat.detect_models(key)
        except Exception as exc:  # noqa: BLE001 - reported, never fatal
            log(f"could not read the model menu: {exc}"[:200])
            return []
        items = [str(x) for x in res.get("items") or [] if str(x).strip()]
        if not items:
            log("no model menu found on that page - the site's own model "
                "will be used")
            _detect_slider_and_save(key, chat, log)
            return []
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            saved = json.loads(db.get_setting(conn, "webchat_sites") or "[]")
            for d in saved:
                if d.get("key") == key:
                    d["models"] = [{"label": t, "item": t,
                                    "open": res.get("open") or "",
                                    "current": res.get("current") or ""}
                                   for t in items]
            db.set_setting(conn, "webchat_sites", json.dumps(saved))
            webchat.load_custom_sites(conn)
        finally:
            conn.close()
        log(f"found {len(items)} model(s): " + ", ".join(items)[:300]
            + (f" (now: {res.get('current')})" if res.get("current") else ""))
        return items

    @app.post("/settings/webchat-sites/<key>/models")
    def settings_webchat_site_models(key):
        """Open the site and read its model list automatically."""
        if key not in webchat.SITES or key in webchat.BUILTIN_KEYS:
            return redirect("/settings?tab=Web+chat+LLMs&error=Unknown+site")
        if sjob.running:
            return redirect("/settings?tab=Web+chat+LLMs&error=" + quote(
                "A job is already running"))
        name = webchat.SITES[key].name

        def worker():
            sjob.log.append(f"opening {name} to read its models - sign in "
                            f"first if it asks")
            with webstages.web_transport(cfg, sjob.log.append) as transport:
                _detect_models_and_save(key, transport.chat, sjob.log.append)

        sjob.start(worker, f"finding models ({name})")
        return redirect("/settings?tab=Web+chat+LLMs&msg=" + quote(
            f"Reading the models of {name} - reload this page in a moment"))

    @app.post("/settings/webchat-sites/<key>/diagnose")
    def settings_webchat_site_diagnose(key):
        """Save a report (and screenshots) of what the signed-in page looks
        like to the automation: box, buttons, send button, model pickers."""
        tab = "/settings?tab=Web+chat+LLMs"
        if key not in webchat.SITES:
            return redirect(tab + "&error=Unknown+site")
        if sjob.running:
            return redirect(tab + "&error=" + quote("A job is already running"))
        name = webchat.SITES[key].name
        out = Path(cfg.db_path).parent / "webchat" / "diag" / key

        def worker():
            sjob.log.append(f"diagnosing {name} - a browser window opens")
            with webstages.web_transport(cfg, sjob.log.append) as transport:
                text = transport.chat.diagnose(key)
            for line in text.splitlines():
                sjob.log.append(line)
            sjob.log.append(f"report and screenshots saved in {out}")

        sjob.start(worker, f"diagnose ({name})")
        return redirect(tab + "&msg=" + quote(
            f"Diagnosing {name} - the report is saved in {out}"))

    @app.post("/settings/webchat-sites/<key>/test")
    def settings_webchat_site_test(key):
        """Open the site, ask it for one word, and read its models if they are
        not known yet; the job log says which step worked."""
        if key not in webchat.SITES:
            return redirect("/settings?tab=Web+chat+LLMs&error=Unknown+site")
        if sjob.running:
            return redirect("/settings?tab=Web+chat+LLMs&error=" + quote(
                "A job is already running"))
        options = _chat_options(request.form)
        _job = sjob._real()
        site = webchat.SITES[key]
        known = bool(webchat.custom_sites_ui() and any(
            u["key"] == key and u.get("models")
            for u in webchat.custom_sites_ui()))

        def worker():
            with webstages.web_transport(cfg, sjob.log.append,
                                         options) as transport:
                transport.set_stop(lambda: _job.cancel)
                reply = transport.ask(key, "Reply with the single word OK.")
                sjob.log.append(f"{site.name} answered: "
                                f"{' '.join(str(reply).split())[:200]}")
                if not known and key not in webchat.BUILTIN_KEYS:
                    _detect_models_and_save(key, transport.chat,
                                            sjob.log.append)

        sjob.start(worker, f"web chat test ({site.name})")
        return redirect("/settings?tab=Web+chat+LLMs&msg=" + quote(
            "Test started - a browser window opens (sign in first if it "
            "asks)"))

    @app.get("/settings")
    def settings_page():
        from . import cli_llm, tts_settings
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            values = settings.load(conn)
            override_counts = {k: len(db.channels_overriding(conn, k))
                               for k in db.APPLY_ALL_FIELDS}
            try:
                autorun_options = json.loads(
                    db.get_setting(conn, "autorun_webchat_options")
                    or db.get_setting(conn, "webchat_last_options")
                    or "{}")
            except ValueError:
                autorun_options = {}
        finally:
            conn.close()
        return render_template(
            "settings.html", cli_llms=cli_llm.view(cfg), values=values, spec=settings.SPEC,
            groups=settings.grouped_spec(),
            apply_all_keys=db.APPLY_ALL_FIELDS,
            override_counts=override_counts,
            providers=[p["name"] for p in studio.providers(cfg)],
            providers_nested=studio.providers_nested(cfg),
            style_variant=studio.style_variant(cfg),
            style_variants=[(k, studio.STYLE_VARIANT_LABELS[k])
                            for k in studio.STYLE_VARIANTS],
            webchat_sites=_webchat_sites_saved(),
            autorun_options=autorun_options,
            site_choices=[(k, getattr(v, "name", k))
                          for k, v in webchat.SITES.items()],
            scheduler=sched.status(),
            services=services.MANAGER.status_cached(cfg),
            flowbatch_ready=studio.flowbatch_ready(cfg),
            tts_provider_specs=tts_settings.PROVIDER_SPECS,
            tts_provider_labels=tts_settings.PROVIDER_LABELS,
            msg=request.args.get("msg"), error=request.args.get("error"))

    @app.post("/settings/cli-llm/save")
    def settings_cli_llm_save():
        from . import cli_llm, tts_settings
        try:
            cli_llm.save(cfg, request.form)
        except ValueError as exc:
            return redirect("/settings?tab=LLM&sub=codex&error=" + quote(str(exc)))
        return redirect("/settings?tab=LLM&sub=codex&msg=CLI+settings+saved")

    @app.post("/settings/cli-llm/<provider>/check")
    def settings_cli_llm_check(provider):
        from . import cli_llm, tts_settings
        if provider not in cli_llm.NAMES:
            abort(404)
        result = cli_llm.check(cfg, provider)
        conn = db.connect(cfg.db_path)
        try:
            try:
                checks = json.loads(db.get_setting(conn, "cli_llm_checks") or "{}")
            except (ValueError, TypeError):
                checks = {}
            checks[provider] = result
            db.set_setting(conn, "cli_llm_checks", json.dumps(checks))
        finally:
            conn.close()
        return redirect("/settings?tab=LLM&sub=codex&msg=" + quote(cli_llm.NAMES[provider] + ": " + result["message"]))

    @app.post("/services/<name>/<action>")
    def services_control(name, action):
        """Start/stop one external tool from the dashboard, so no .bat file is
        needed. Stop only ever touches a service WhisperRadar started."""
        if name != "renderly":
            return redirect("/settings?error=Unknown+service")
        log = logging.getLogger("whisperradar")
        notes: list[str] = []
        if action == "start":
            services.MANAGER.start(cfg, name, log_fn=notes.append)
            msg = f"{name}: " + (notes[-1] if notes else "started")
        elif action == "stop":
            ok = services.MANAGER.stop(cfg, name, log_fn=notes.append,
                                       force=bool(request.form.get("force")))
            msg = f"{name}: " + (notes[-1] if notes
                                 else ("stopped" if ok else "not stopped"))
        else:
            return redirect("/settings?error=Unknown+action")
        log.info("services: %s", msg)
        return redirect("/settings?msg=" + quote(msg))

    @app.post("/settings/save")
    def settings_save():
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            # every checkbox posts a hidden "0" first, so an unticked box
            # arrives as "0"; the LAST value of a key is the real one
            form = {k: request.form.getlist(k)[-1] for k in request.form}
            _, warnings = settings.save(conn, form)
            if "autorun_writer" in form:
                # the writer's / judge's own settings sit beside them
                db.set_setting(conn, "autorun_webchat_options", json.dumps(
                    _chat_options(request.form, remember=False)))
            # "apply to all channels": make every channel inherit the value
            applied = []
            wanted = request.form.getlist("apply_all")
            if wanted and not settings.load(conn)["show_apply_all"]:
                warnings.append("apply to all channels is switched off "
                                "(Settings > Service handling)")
                wanted = []
            for key in settings.with_partners(wanted):
                if key not in db.APPLY_ALL_FIELDS:
                    warnings.append(f"{key}: cannot be applied to all channels")
                    continue
                names = db.reset_channel_overrides(conn, key)
                label = settings.SPEC_BY_KEY[key]["label"]
                shown = settings.load(conn)[key]
                if names:
                    applied.append(
                        f"{label}: all channels now follow the global value"
                        f" ({shown}) - {len(names)} reset: "
                        + ", ".join(names))
                else:
                    applied.append(
                        f"{label}: no channel had its own value - every "
                        f"channel already follows the global value ({shown})")
        finally:
            conn.close()
        msg = "Settings saved"
        if applied:
            msg += " - " + "; ".join(applied)
        if warnings:
            msg += " - " + "; ".join(warnings)
        return redirect("/settings?msg=" + quote(msg))

    @app.post("/settings/providers")
    def settings_providers_save():
        """Save the nested gateway/model list the Providers editor posts.

        One entry per gateway + key, each with several models; studio.providers()
        flattens it to the flat {name, base_url, model} entries the pipeline uses,
        so several models share a key."""
        raw = (request.form.get("providers_json") or "").strip()
        try:
            data = json.loads(raw) if raw else []
        except ValueError:
            return redirect("/settings?error=Providers+must+be+valid+JSON")
        if not isinstance(data, list):
            return redirect("/settings?error=Providers+must+be+a+list")
        clean = []
        for prov in data:
            if not isinstance(prov, dict):
                continue
            name = str(prov.get("name") or "").strip()
            base_url = str(prov.get("base_url") or "").strip()
            if not name or not base_url:
                continue
            models = []
            for model in (prov.get("models") or []):
                if isinstance(model, str):
                    model = {"id": model}
                if not isinstance(model, dict):
                    continue
                mid = str(model.get("id") or "").strip()
                if not mid:
                    continue
                models.append({"id": mid,
                               "name": str(model.get("name") or mid).strip()})
            if not models:
                continue
            clean.append({
                "name": name,
                "base_url": base_url,
                "api_key": str(prov.get("api_key") or "").strip(),
                "env_key": str(prov.get("env_key") or "WR_LLM_API_KEY").strip(),
                "models": models,
            })
        if not clean:
            # an empty list would leave the pipeline with NO providers (there
            # is no config.yaml fallback) - refuse instead of saving
            return redirect("/settings?error="
                            + quote("No valid gateway in the list (each needs "
                                    "a name, base URL and a model) - nothing "
                                    "was saved"))
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            try:
                old_names = {p.get("name") for p in json.loads(
                    db.get_setting(conn, "llm_providers") or "[]")}
            except ValueError:
                old_names = set()
            removed = sorted(n for n in old_names
                             if n and n not in {p["name"] for p in clean})
            db.set_setting(conn, "llm_providers", json.dumps(clean))
            if removed:
                # a deleted provider must not survive in the places that
                # pointed at it (Default LLM, judge picks, channel producer
                # LLM, production pins) - they would keep raising errors
                # about a provider that no longer exists
                marks = ",".join("?" for _ in removed)
                conn.execute(
                    "UPDATE settings SET value = '' WHERE key IN "
                    "('llm_default', 'script_judge_provider', "
                    "'shotlist_judge_provider', 'llm_fallback_provider') "
                    f"AND value IN ({marks})", tuple(removed))
                conn.execute(
                    "UPDATE own_channels SET producer_llm_provider = NULL "
                    f"WHERE producer_llm_provider IN ({marks})",
                    tuple(removed))
                conn.execute(
                    "UPDATE productions SET llm_provider = NULL "
                    f"WHERE llm_provider IN ({marks})", tuple(removed))
            conn.commit()
        finally:
            conn.close()
        label = ", ".join(p["name"] for p in clean) or "none"
        logging.getLogger("whisperradar").info("providers saved: %s", label)
        return redirect("/settings?msg=" + quote(f"Providers saved ({label})"))

    @app.post("/settings/providers/reset")
    def settings_providers_reset():
        """A full fresh start for the LLM setup: remove every configured
        provider AND every reference to them - the gateway list, the Default
        LLM, both judge picks, the pinned fallback LLM, the channels'
        producer LLM and any production pins. Stale references to a deleted
        provider otherwise keep surfacing (preselected dropdowns,
        judge/fallback picks) even after the provider itself is gone."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            conn.execute("DELETE FROM settings WHERE key IN "
                         "('llm_providers', 'llm_default', "
                         "'script_judge_provider', 'shotlist_judge_provider', "
                         "'llm_fallback_provider')")
            conn.execute("UPDATE own_channels "
                         "SET producer_llm_provider = NULL")
            conn.execute("UPDATE productions SET llm_provider = NULL")
            conn.commit()
        finally:
            conn.close()
        logging.getLogger("whisperradar").info(
            "LLM providers reset - all providers and references removed")
        return redirect("/settings?msg=" + quote(
            "LLM providers reset - add your gateway, then pick a Default LLM"))

    # ------------------------------------------------------- my channels ---
    # The channels the user publishes on - mirrored into Renderly lazily.

    def _own_channel_id():
        try:
            return int(request.form.get("id") or 0)
        except ValueError:
            return 0

    @app.get("/my-channels")
    def my_channels_page():
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            all_own = db.list_own_channels(conn)
            simple_mode = bool(settings.load(conn).get("simple_mode"))
            own_state = "paused" if request.args.get("state") == "paused" else "active"
            own_channels = [c for c in all_own
                            if (c["active"] if own_state == "active" else not c["active"])]
            # one shared lookup for every row: never one Renderly request per
            # channel, and never a blocking one
            channels, chan_error, known = studio.renderly_channel_list(cfg)
            links = {ch["id"]: studio.renderly_channel_status(
                cfg, ch, channels, chan_error, known)
                for ch in own_channels}
            # genres that actually exist on monitored channels, so a channel
            # can be pointed at real sources instead of guessing the spelling.
            # Paused channels do not count: Auto Run skips them, so a genre
            # only they carry would silently yield no candidates.
            genres = [r["genre"] for r in conn.execute(
                "SELECT DISTINCT genre FROM channels"
                " WHERE genre IS NOT NULL AND genre <> '' AND active = 1"
                " ORDER BY genre COLLATE NOCASE")]
            source_genres = {g.lower() for g in genres}
            _loaded = settings.load(conn)
            global_render_resolution = _loaded["render_resolution"]
            global_apply_all = bool(_loaded["show_apply_all"])
            # paused watched channels are pruned from the tick list too;
            # already-stored picks of them survive via hidden inputs
            watched_channels = db.list_channels(conn, active_only=True)
            watched_by_oc = {c["id"]: db.own_channel_watched(c)
                             for c in own_channels}
            from . import explainer_channel, tts_settings
            explainer_ctx = explainer_channel.context(conn, own_channels)
        finally:
            conn.close()
        return render_template(
            "channels.html", own_channels=own_channels, links=links,
            simple_mode=simple_mode,
            **explainer_ctx,
            style_variants=[(k, studio.STYLE_VARIANT_LABELS[k])
                            for k in studio.STYLE_VARIANTS],
            densities=[(k, studio.DENSITY_LABELS[k])
                       for k in studio.DENSITIES],
            own_state=own_state,
            own_active_count=sum(1 for c in all_own if c["active"]),
            own_paused_count=sum(1 for c in all_own if not c["active"]),
            watched_channels=watched_channels, watched_by_oc=watched_by_oc,
            renderly_url=cfg.renderly_url, genres=genres,
            source_genres=source_genres,
            providers=[p["name"] for p in studio.providers(cfg)],
            render_targets=studio.RENDER_TARGETS,
            render_target_labels=studio.RENDER_TARGET_LABELS,
            render_resolutions=studio.RENDER_RESOLUTIONS,
            render_resolution_labels=studio.RENDER_RESOLUTION_LABELS,
            global_render_resolution=global_render_resolution,
            apply_all_fields=(sorted(db.APPLY_ALL_FIELDS)
                              if global_apply_all else []),
            global_values=_global_display_values(),
            upscale_labels=settings.UPSCALE_LABELS,
            native_tiers=settings.FLOW_NATIVE_TIERS,
            native_tier_labels=settings.FLOW_NATIVE_TIER_LABELS,
            animate_models=motion.MODELS,
            animate_min=motion.MIN_SECONDS, animate_max=motion.MAX_SECONDS,
            animate_default=motion.DEFAULT_SECONDS,
            brief_presets=briefs.MOTION_PRESETS,
            brief_custom_label=briefs.CUSTOM_LABEL,
            brief_motion_codes=briefs.MOTION_CODE_INFO,
            brief_starters=briefs.PRESENTATION_STARTERS,
            brief_type_codes=briefs.TYPE_CODES,
            flow_model_std=flow_models.model_names(cfg)[0],
            flow_model_v3=flow_models.model_names(cfg)[1],
            tts_provider_specs=tts_settings.PROVIDER_SPECS,
            tts_provider_labels=tts_settings.PROVIDER_LABELS,
            global_default_voice=cfg.studio_ai33_voice or "",
            msg=request.args.get("msg"), error=request.args.get("error"))

    @app.get("/my-channels/export")
    def my_channels_export():
        """Download channel settings as JSON: the channels picked with
        repeated ?id= or, with none, all of them."""
        keys = [k.strip() for k in request.args.getlist("id") if k.strip()]
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            doc = channel_io.export_channels(conn, keys or None)
        finally:
            conn.close()
        if not doc["channels"]:
            return redirect("/my-channels?error=" + quote(
                "Unknown channel" if keys else "No channels to export"))
        if len(doc["channels"]) == 1:
            slug = _slugify(doc["channels"][0]["name"]) or "channel"
        else:
            slug = (f"channels-{len(doc['channels'])}-"
                    + time.strftime("%Y%m%d"))
        resp = make_response(json.dumps(doc, indent=2, ensure_ascii=False))
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        resp.headers["Content-Disposition"] = (
            f'attachment; filename="whisperradar-{slug}.json"')
        return resp

    @app.post("/my-channels/import")
    def my_channels_import():
        """Load channel settings from an exported JSON file. A channel is
        matched by name; existing ones are kept unless 'overwrite' is ticked."""
        f = request.files.get("channels_file")
        if f is None or not f.filename:
            return redirect("/my-channels?error=" + quote("Choose a JSON file"))
        try:
            payload = json.loads(f.read().decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            return redirect("/my-channels?error=" + quote(
                "That file is not valid JSON"))
        overwrite = request.form.get("overwrite") in ("1", "on", "true")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            res = channel_io.import_channels(conn, cfg, payload, overwrite)
        finally:
            conn.close()
        if res["error"]:
            return redirect("/my-channels?error=" + quote(res["error"]))
        parts = []
        for label, key in (("created", "created"), ("updated", "updated"),
                           ("kept as they were", "skipped")):
            if res[key]:
                parts.append(f"{label}: {', '.join(res[key])}")
        msg = "Import done - " + ("; ".join(parts) or "nothing to import")
        if res["notes"]:
            msg += " | " + " | ".join(res["notes"][:6])
            if len(res["notes"]) > 6:
                msg += f" | +{len(res['notes']) - 6} more"
        return redirect("/my-channels?msg=" + quote(msg))

    @app.post("/my-channels/add")
    def my_channels_add():
        name = (request.form.get("name") or "").strip()
        if not name:
            return redirect("/my-channels?error="
                            + quote("Channel name is required"))
        writing_style = textfiles.normalize_newlines(
            request.form.get("writing_style") or "").strip()
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if db.get_own_channel(conn, name):
                return redirect("/my-channels?error=" + quote(
                    f"A channel named '{name}' already exists"))
            try:
                oc_id = db.create_own_channel(
                    conn, name, writing_style=writing_style,
                    description=(request.form.get("description") or "").strip(),
                    genre=(request.form.get("genre") or "").strip() or "general",
                    youtube_handle=(request.form.get("youtube_handle") or "").strip(),
                    code=(request.form.get("code") or "").strip(),
                )
            except ValueError as exc:
                return redirect("/my-channels?error=" + quote(str(exc)))
            created = db.get_own_channel(conn, oc_id)
            result = studio.sync_renderly_channel(cfg, conn, created)
        finally:
            conn.close()
        if result.get("ok"):
            where = ("created in Renderly" if result.get("created")
                     else "linked to the existing Renderly channel")
            msg = f"Channel '{name}' saved - {where} (id {result['id']})"
        else:
            msg = (f"Channel '{name}' saved - Renderly link pending: "
                   f"{result.get('error')}")
        return redirect("/my-channels?msg=" + quote(msg))

    def _brief_fields(form):
        """The planning-brief settings posted in `form` -> (fields, error).
        Only keys present in the form are read, so the same parsing serves
        the whole channel form and the planning-brief section's own save."""
        fields = {}
        if "brief_motion" in form:
            raw = (form.get("brief_motion") or "").strip().lower()
            fields["brief_motion"] = (
                raw if (raw in briefs.MOTION_PRESETS
                        and raw != briefs.STANDARD.key)
                or raw == briefs.CUSTOM_KEY
                else None)   # empty/standard = default
            if raw == briefs.CUSTOM_KEY:
                tolerance_text = (form.get("custom_share_tolerance") or "").strip()
                try:
                    tolerance = float(tolerance_text) / 100 if tolerance_text else None
                except ValueError:
                    return fields, "Motion mix tolerance must be a number - nothing was saved"
                if tolerance is not None and not 0 <= tolerance <= 1:
                    return fields, "Motion mix tolerance must be between 0 and 100 - nothing was saved"
                spec = briefs.normalize_custom({
                    "allowed": form.getlist("custom_allowed"),
                    "st_max_share": form.get("custom_st_share"),
                    "st_max_hold": form.get("custom_st_hold"),
                    "code_max_share": form.get("custom_code_share"),
                    "pan_max_share": form.get("custom_pan_share"),
                    "tilt_max_share": form.get("custom_tilt_share"),
                    "rules": form.get("custom_rules"),
                    "mix_mode": form.get("custom_mix_mode"),
                    "share_tolerance": tolerance,
                    "tol_max": form.get("custom_tol_max"),
                    "tol_split": form.get("custom_tol_split"),
                    "tol_st": form.get("custom_tol_st"),
                    "tol_static": form.get("custom_tol_static"),
                })
                problem = briefs.custom_error(spec)
                if problem:
                    return fields, (f"Custom motion: {problem} - "
                                    "nothing was saved")
                # kept when the channel switches back to a preset, so the
                # custom settings are still there next time
                fields["brief_custom"] = json.dumps(spec)
        if "planning_policy_form" in form:
            prior = fields.get("brief_custom")
            if prior is None:
                prior = form.get("planning_policy_existing") or "{}"
            try:
                policy = json.loads(prior) if isinstance(prior, str) else dict(prior or {})
            except (ValueError, TypeError):
                policy = {}
            for key in ("short_hold_share", "single_cue_share",
                        "short_hold_tolerance", "single_cue_tolerance"):
                raw = (form.get(key) or "").strip()
                try:
                    value = float(raw) / 100 if raw else None
                except ValueError:
                    return fields, "Pacing percentages must be numbers - nothing was saved"
                if value is not None and not 0 <= value <= 1:
                    return fields, "Pacing percentages must be between 0 and 100 - nothing was saved"
                policy[key] = value
            fields["brief_custom"] = json.dumps(policy)
        hold = {}
        for key in ("brief_min_hold", "brief_max_hold"):
            if key in form:
                raw = (form.get(key) or "").strip()
                try:   # empty = the preset's / the global value
                    hold[key] = (max(1.0, min(300.0, float(raw)))
                                 if raw else None)
                except ValueError:
                    hold[key] = None
        if hold.get("brief_min_hold") and hold.get("brief_max_hold") \
                and hold["brief_min_hold"] >= hold["brief_max_hold"]:
            return fields, ("Planning brief: the minimum hold must be "
                            "shorter than the maximum hold - nothing was saved")
        fields.update(hold)
        if "types_form" in form:   # the shot-type block was on the form
            raw = {"max": {}, "host": {},
                   "host_ref": (form.get("type_host_ref") or "").strip()}
            gv = (form.get("type_max_graphics") or "").strip()
            if gv:
                raw["graphics_max"] = gv
            for code in briefs.TYPE_CODES:
                mv = (form.get(f"type_max_{code}") or "").strip()
                hv = (form.get(f"type_host_{code}") or "").strip()
                if mv:
                    raw["max"][code] = mv
                if hv:
                    raw["host"][code] = hv
            spec = briefs.normalize_types(raw)
            fields["brief_types"] = json.dumps(spec) if spec else None
        if "brief_reveal" in form:
            level = (form.get("brief_reveal") or "").strip().lower()
            fields["brief_reveal"] = (
                2 if level == "2" else
                1 if level in ("1", "on", "true") else None)
        if "brief_text_overlays" in form:
            fields["brief_text_overlays"] = (
                1 if (form.get("brief_text_overlays") or "").strip().lower()
                in ("1", "on", "true") else None)
        if "brief_device_overlay" in form:
            fields["brief_device_overlay"] = (
                1 if (form.get("brief_device_overlay") or "").strip().lower()
                in ("1", "on", "true") else None)
        if "brief_sfx" in form:
            name = (form.get("brief_sfx") or "").strip()
            fields["brief_sfx"] = (
                name if studio.SFX_NAME_RE.match(name) and name != "pop"
                else None)
        if "brief_presentation" in form:   # multi-line: keep newlines
            fields["brief_presentation"] = (
                (form.get("brief_presentation") or "").strip() or None)
        return fields, None

    @app.post("/my-channels/brief")
    def my_channels_brief():
        """Save only the planning-brief settings (motion preset or custom
        spec, hold range, presentation) - nothing else on the channel form is
        read, so a half-edited name or gate elsewhere is left alone."""
        oc_id = _own_channel_id()
        if not oc_id:
            return redirect("/my-channels?error=Unknown+channel")
        fields, error = _brief_fields(request.form)
        if error:
            return redirect("/my-channels?error=" + quote(error)
                            + f"#edit-{oc_id}-brief")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_own_channel(conn, oc_id):
                return redirect("/my-channels?error=Unknown+channel")
            if fields:
                db.update_own_channel(conn, oc_id, **fields)
        finally:
            conn.close()
        return redirect("/my-channels?msg=" + quote("Planning brief saved")
                        + f"#edit-{oc_id}-brief")

    @app.post("/my-channels/edit")
    def my_channels_edit():
        oc_id = _own_channel_id()
        if not oc_id:
            return redirect("/my-channels?error=Unknown+channel")
        fields = {}
        for key in ("name", "description", "genre", "youtube_handle"):
            if key in request.form:
                fields[key] = (request.form.get(key) or "").strip()
        if (request.form.get("code") or "").strip():
            fields["code"] = request.form["code"]
        if "genre" in fields and not fields["genre"]:
            fields["genre"] = "general"
        if "watched_present" in request.form:
            conn = db.connect(cfg.db_path)
            try:
                known = {c["channel_id"] for c in db.list_channels(conn)}
            finally:
                conn.close()
            picked = [w for w in request.form.getlist("watched") if w in known]
            fields["watched_channels"] = json.dumps(picked) if picked else None
        if "active" in request.form:
            fields["active"] = 1 if request.form.get("active") in ("1", "on",
                                                                  "true") else 0
        # per-channel production defaults; empty means "inherit the global"
        if "flow_account" in request.form and flow_accounts.enabled(cfg):
            raw = request.form.get("flow_account", "")
            if raw and raw not in flow_accounts.ACCOUNTS:
                abort(400, "Invalid Flow account")
            fields["flow_account"] = raw or None
        for key in ("default_voice", "bible_dir", "refs_dir",
                    "flow_project_url"):
            if key in request.form:
                fields[key] = (request.form.get(key) or "").strip() or None
        for key in ("style", "bible"):   # multi-line text: keep newlines
            if key in request.form:
                fields[key] = (request.form.get(key) or "").strip() or None
        if "style_variant" in request.form:
            raw = (request.form.get("style_variant") or "").strip()
            fields["style_variant"] = (raw if raw in studio.STYLE_VARIANTS
                                       else None)   # empty = inherit
        if "visual_density" in request.form:
            raw = (request.form.get("visual_density") or "").strip()
            fields["visual_density"] = (raw if raw in studio.DENSITIES
                                        else None)   # empty = rich
        if "banana3" in request.form:
            raw = (request.form.get("banana3") or "").strip()
            fields["banana3"] = 1 if raw == "1" else (0 if raw == "0" else None)
        for key in ("default_engine", "default_render_mode", "topic_pick"):
            if key in request.form:
                fields[key] = (request.form.get(key) or "").strip() or None
        if "tts_settings" in request.form:
            from . import tts_settings
            fields["tts_settings"] = tts_settings.dumps(
                tts_settings.parse_json(request.form.get("tts_settings"))) or None
        if "producer_llm_provider" in request.form:
            # only a configured provider is meaningful; anything else inherits
            raw = (request.form.get("producer_llm_provider") or "").strip()
            known = {p["name"] for p in studio.providers(cfg)}
            fields["producer_llm_provider"] = raw if raw in known else None
        for key in ("run_window_start", "run_window_end"):
            if key in request.form:
                raw = (request.form.get(key) or "").strip()
                fields[key] = raw if re.match(r"^([01]?\d|2[0-3]):[0-5]\d$",
                                              raw) else None
        if "candidate_window_days" in request.form:
            raw = (request.form.get("candidate_window_days") or "").strip()
            try:
                fields["candidate_window_days"] = (max(0, min(3650, int(raw)))
                                                   if raw else None)
            except ValueError:
                fields["candidate_window_days"] = None
        # script quality gate overrides
        for key, lo, hi in (("script_min_rating", 1.0, 10.0),
                            ("scene_plan_min_rating", 0.0, 10.0),
                            ("script_max_overlap", 0.0, 1.0),
                            ("narration_speed", 0.5, 2.0)):
            if key in request.form:
                raw = (request.form.get(key) or "").strip()
                try:
                    fields[key] = max(lo, min(hi, float(raw))) if raw else None
                except ValueError:
                    fields[key] = None
        if "script_max_attempts" in request.form:
            raw = (request.form.get("script_max_attempts") or "").strip()
            try:
                fields["script_max_attempts"] = (max(1, min(10, int(raw)))
                                                 if raw else None)
            except ValueError:
                fields["script_max_attempts"] = None
        if "script_judge_provider" in request.form:
            raw = (request.form.get("script_judge_provider") or "").strip()
            known = {p["name"] for p in studio.providers(cfg)}
            fields["script_judge_provider"] = raw if raw in known else None
        if "render_target" in request.form:
            raw = (request.form.get("render_target") or "").strip().lower()
            fields["render_target"] = (raw if raw in studio.RENDER_TARGETS
                                       else None)   # empty = inherit
        if "frame" in request.form:
            fields["frame"] = frames.normalize(request.form.get("frame"))
        if "render_resolution" in request.form:
            raw = (request.form.get("render_resolution") or "").strip().lower()
            fields["render_resolution"] = (raw if raw in studio.RENDER_RESOLUTIONS
                                           else None)   # empty = inherit
        if "flow_native_upscale" in request.form:
            raw = (request.form.get("flow_native_upscale") or "").strip().lower()
            fields["flow_native_upscale"] = (
                raw if raw in settings.FLOW_NATIVE_TIERS else None)  # ""=inherit
        brief_fields, brief_error = _brief_fields(request.form)
        if brief_error:
            return redirect("/my-channels?error=" + quote(brief_error))
        fields.update(brief_fields)
        if "generate_references" in request.form:
            raw = (request.form.get("generate_references") or "").strip()
            fields["generate_references"] = (None if raw == ""
                                             else 1 if raw in ("1", "on", "true")
                                             else 0)
        # animated opening (motion.py): per channel, off unless switched on
        if "animate_enabled" in request.form:
            raw = (request.form.get("animate_enabled") or "").strip()
            fields["animate_enabled"] = 1 if raw in ("1", "on", "true") else 0
        if "animate_seconds" in request.form:
            raw = (request.form.get("animate_seconds") or "").strip()
            fields["animate_seconds"] = motion.clamp_seconds(raw) if raw else None
        if "animate_model" in request.form:
            raw = (request.form.get("animate_model") or "").strip()
            fields["animate_model"] = raw if raw in motion.MODELS else None
        # shotlist gate overrides
        if "shotlist_min_alignment" in request.form:
            raw = (request.form.get("shotlist_min_alignment") or "").strip()
            try:
                fields["shotlist_min_alignment"] = (max(0.0, min(1.0, float(raw)))
                                                    if raw else None)
            except ValueError:
                fields["shotlist_min_alignment"] = None
        if "shotlist_max_attempts" in request.form:
            raw = (request.form.get("shotlist_max_attempts") or "").strip()
            try:
                fields["shotlist_max_attempts"] = (max(1, min(8, int(raw)))
                                                   if raw else None)
            except ValueError:
                fields["shotlist_max_attempts"] = None
        if "shotlist_judge_provider" in request.form:
            raw = (request.form.get("shotlist_judge_provider") or "").strip()
            known = {p["name"] for p in studio.providers(cfg)}
            fields["shotlist_judge_provider"] = raw if raw in known else None
        if "default_upscale" in request.form:
            raw = (request.form.get("default_upscale") or "").strip()
            try:
                fields["default_upscale"] = (max(0, min(4, int(raw)))
                                             if raw else None)
            except ValueError:
                fields["default_upscale"] = None
        # Render resolution + upscale tier are one decision; the resolution wins
        pair_warning = ""
        if "render_resolution" in fields or "default_upscale" in fields:
            res, up, pair_warning = settings.reconcile_resolution_upscale(
                fields.get("render_resolution"), fields.get("default_upscale"),
                "render_resolution" in fields, "default_upscale" in fields)
            if "render_resolution" in fields:
                fields["default_upscale"] = up
            elif res:
                fields["render_resolution"] = res
                fields["default_upscale"] = up
            elif "default_upscale" in fields:
                fields["default_upscale"] = up
        if "per_day" in request.form:
            raw = (request.form.get("per_day") or "").strip()
            try:
                fields["per_day"] = max(0, min(50, int(raw))) if raw else None
            except ValueError:
                fields["per_day"] = None
        if "autorun_enabled" in request.form:
            raw = (request.form.get("autorun_enabled") or "").strip()
            fields["autorun_enabled"] = (None if raw == ""
                                         else 1 if raw in ("1", "on", "true")
                                         else 0)
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_own_channel(conn, oc_id):
                return redirect("/my-channels?error=Unknown+channel")
            try:
                db.update_own_channel(conn, oc_id, **fields)
            except ValueError as exc:
                return redirect("/my-channels?error=" + quote(str(exc)))
            if "explainer_present" in request.form:
                from . import explainer_channel, tts_settings
                bad = explainer_channel.save(conn, oc_id, request.form)
                if bad:
                    return redirect("/my-channels?error=" + quote(bad))
            # "apply to all channels": copy this channel's saved value
            applied, rejected = [], []
            wanted = request.form.getlist("apply_all")
            if wanted and not settings.load(conn)["show_apply_all"]:
                rejected.append("(apply to all channels is switched off in "
                                "Settings > Service handling)")
                wanted = []
            for key in settings.with_partners(wanted):
                if key not in db.APPLY_ALL_FIELDS:
                    rejected.append(key)
                    continue
                names = db.copy_channel_value_to_all(conn, oc_id, key)
                what = key.replace("_", " ")
                if names:
                    applied.append(f"{what} copied to {len(names)} other "
                                   f"channel(s): " + ", ".join(names))
                else:
                    applied.append(f"{what}: every other channel already "
                                   f"had this value")
        finally:
            conn.close()
        msg = "Channel updated"
        if pair_warning:
            msg += " - " + pair_warning
        if applied:
            msg += " - " + "; ".join(applied)
        if rejected:
            msg += " - not applicable to all channels: " + ", ".join(rejected)
        return redirect("/my-channels?msg=" + quote(msg))

    @app.post("/my-channels/sync")
    def my_channels_sync():
        oc_id = _own_channel_id()
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            ch = db.get_own_channel(conn, oc_id)
            if not ch:
                return redirect("/my-channels?error=Unknown+channel")
            result = studio.sync_renderly_channel(cfg, conn, ch)
        finally:
            conn.close()
        if result.get("ok"):
            action = "created" if result.get("created") else "linked"
            msg = f"Renderly channel {action} (id {result['id']})"
        else:
            msg = f"Renderly sync failed: {result.get('error')}"
        return redirect("/my-channels?msg=" + quote(msg))

    @app.post("/my-channels/state")
    def my_channels_state():
        """Pause (hide) or re-activate own channels: one row's button, or every
        ticked row (`id` repeated). A paused channel leaves the Active list,
        the Studio picker and Auto Run; its settings and videos stay."""
        ids = []
        for raw in request.form.getlist("id"):
            try:
                ids.append(int(raw))
            except ValueError:
                pass
        active = 1 if request.form.get("active") == "1" else 0
        view = "?state=paused" if request.form.get("state") == "paused" else ""
        sep = "&" if view else "?"
        if not ids:
            return redirect(f"/my-channels{view}{sep}error="
                            + quote("Tick at least one channel first"))
        done = 0
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            for oc_id in dict.fromkeys(ids):
                if db.get_own_channel(conn, oc_id):
                    db.update_own_channel(conn, oc_id, active=active)
                    done += 1
        finally:
            conn.close()
        noun = "channel" if done == 1 else "channels"
        verb = "activated" if active else "paused"
        return redirect(f"/my-channels{view}{sep}msg=" + quote(f"{done} {noun} {verb}"))

    @app.post("/my-channels/remove")
    def my_channels_remove():
        oc_id = _own_channel_id()
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.remove_own_channel(conn, oc_id)
        finally:
            conn.close()
        return redirect("/my-channels?msg=" + quote(
            "Channel removed from WhisperRadar - the Renderly channel was "
            "left untouched"))

    @app.post("/run")
    def run():
        kind = request.form.get("kind") or "run"
        jobs = {
            "run": lambda: pipeline.run_all(cfg),
            "watch": lambda: _stage(pipeline.refresh_feeds, cfg),
            "download": lambda: _stage(pipeline.process_downloads, cfg),
            "transcribe": lambda: _stage(pipeline.process_transcripts, cfg),
        }
        if kind not in jobs:
            return _back(request, error="Unknown job")
        if not job.start(jobs[kind], kind):
            return _back(request, error="A job is already running")
        return _back(request)

    @app.post("/videos/action")
    def videos_action():
        video_id = request.form.get("video_id") or ""
        action = request.form.get("action") or ""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.get_video(conn, video_id)
            if not row:
                return _back(request, error="Unknown video")
            if action == "queue":
                db.set_video(conn, video_id, auto=1, status="new", error=None)
            elif action == "retry":
                if row["audio_path"]:
                    db.set_video(conn, video_id, status="downloaded", error=None)
                else:
                    db.set_video(conn, video_id, status="new", error=None)
            elif action == "download":
                if not job.start(lambda: _download_one(cfg, video_id), "download"):
                    return _back(request, error="A job is already running")
            elif action == "transcribe":
                if not row["audio_path"]:
                    return _back(request, error="Audio not downloaded yet")
                if not job.start(lambda: _transcribe_one(cfg, video_id), "transcribe"):
                    return _back(request, error="A job is already running")
            elif action == "regenerate_delivery":
                title = (row["title"] or video_id)[:70]
                if not make_job.start(
                    lambda: _regenerate_delivery_many(cfg, [video_id]),
                    f"regenerate delivery: {title}",
                ):
                    return _back(request, error="A transcript job is already running - wait for it to finish")
            elif action == "mark_produced":
                db.set_video(conn, video_id, produced=1)
            elif action == "reenable":
                db.set_video(conn, video_id, produced=0)
            else:
                return _back(request, error="Unknown action")
        finally:
            conn.close()
        nxt = request.form.get("next") or ""
        if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
            return redirect(nxt + ("&" if "?" in nxt else "?") + "msg=" + quote("Done"))
        return _back(request, msg="Done")

    @app.post("/videos/delete")
    def videos_delete():
        video_id = request.form.get("video_id") or ""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        row = None
        try:
            row = db.get_video(conn, video_id)
            if row:
                db.delete_video(conn, video_id)
        finally:
            conn.close()
        if row:
            for key in ("audio_path", "transcript_path"):
                path = row[key]
                if path:
                    Path(path).unlink(missing_ok=True)
                    if key == "transcript_path":
                        prosody.delivery_path_for(path).unlink(missing_ok=True)
        base = "/single" if request.form.get("back") == "single" else "/"
        return _back(request, msg="Video deleted", base=base)

    @app.post("/videos/bulk")
    def videos_bulk():
        """Multi-select counterpart of /videos/action and /videos/delete -
        the dashboard's row checkboxes post their video_ids here in one
        request instead of one page reload per video."""
        video_ids = [v for v in request.form.getlist("video_ids") if v]
        action = request.form.get("action") or ""
        if not video_ids:
            return _back(request, error="No videos selected")
        if action in ("download", "transcribe", "regenerate_delivery"):
            fn = (
                (lambda: _download_many(cfg, video_ids)) if action == "download"
                else (lambda: _transcribe_many(cfg, video_ids)) if action == "transcribe"
                else (lambda: _regenerate_delivery_many(cfg, video_ids))
            )
            if not job.start(fn, action):
                return _back(request, error="A job is already running")
            verb = {
                "download": "Downloading",
                "transcribe": "Transcribing",
                "regenerate_delivery": "Regenerating delivery scripts for",
            }[action]
            return _back(request, msg=f"{verb} {len(video_ids)} video(s)")
        if action not in ("queue", "retry", "delete"):
            return _back(request, error="Unknown action")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            n = 0
            for video_id in video_ids:
                row = db.get_video(conn, video_id)
                if not row:
                    continue
                if action == "queue":
                    db.set_video(conn, video_id, auto=1, status="new", error=None)
                elif action == "retry":
                    db.set_video(
                        conn, video_id,
                        status="downloaded" if row["audio_path"] else "new",
                        error=None)
                elif action == "delete":
                    db.delete_video(conn, video_id)
                    for key in ("audio_path", "transcript_path"):
                        p = row[key]
                        if p:
                            Path(p).unlink(missing_ok=True)
                            if key == "transcript_path":
                                prosody.delivery_path_for(p).unlink(missing_ok=True)
                n += 1
        finally:
            conn.close()
        verb = {"queue": "Queued", "retry": "Retrying", "delete": "Deleted"}[action]
        return _back(request, msg=f"{verb} {n} video(s)")
    @app.get("/transcript/<video_id>")
    def transcript(video_id):
        conn = db.connect(cfg.db_path)
        row = db.get_video(conn, video_id)
        conn.close()
        if not row:
            abort(404)
        # A video whose transcripts were deleted (audio kept) still gets its
        # page, with buttons to make them again - not a 404.
        path = Path(row["transcript_path"]) if row["transcript_path"] else None
        has_clean = bool(path and path.exists())
        delivery_path = prosody.delivery_path_for(path) if path else None
        delivery_exists = bool(delivery_path and delivery_path.exists())
        req_mode = (request.args.get("mode") or "").strip().lower()
        if has_clean:
            if req_mode == "clean":
                mode = "clean"
            elif req_mode == "delivery" and delivery_exists:
                mode = "delivery"
            else:
                mode = "delivery" if delivery_exists else "clean"
        else:
            mode = "delivery" if delivery_exists else "none"
        text = ""
        if mode == "delivery":
            text = delivery_path.read_text(encoding="utf-8")
        elif mode == "clean":
            text = path.read_text(encoding="utf-8")
        from . import webchat
        return render_template("transcript.html", row=row, text=text,
                               mode=mode, delivery_exists=delivery_exists,
                               has_clean=has_clean,
                               delivery_running=make_job.running,
                               delivery_failure=(None if make_job.running
                                                 else DELIVERY_FAILURES.get(video_id)),
                               chat_sites=[(k, v.name) for k, v in webchat.SITES.items()],
                               analysis=source_analysis.load(cfg, video_id),
                               analysis_running=research_job.running,
                               msg=request.args.get("msg"),
                               error=request.args.get("error"))

    @app.post("/transcript/<video_id>/regenerate-delivery")
    def transcript_regenerate_delivery(video_id):
        """Generate or regenerate the delivery-annotated script for a video."""
        back = f"/transcript/{video_id}"
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.get_video(conn, video_id)
        finally:
            conn.close()
        if not row:
            abort(404)
        title = (row["title"] or video_id)[:70]
        if not make_job.start(
            lambda: _regenerate_delivery_many(cfg, [video_id]),
            f"regenerate delivery: {title}",
        ):
            return redirect(back + "?error=A+transcript+job+is+already+running+-+wait+for+it+to+finish")
        return redirect(back + "?mode=delivery&msg=Generating+delivery+script+-+refresh+in+a+moment")

    @app.post("/transcript/<video_id>/delete-scripts")
    def transcript_delete_scripts(video_id):
        """Delete a video's transcript files only. The audio and the video
        entry stay, so the transcript can be made again from here.

        which=delivery removes just the delivery script; anything else removes
        the clean transcript too and puts the video back to "downloaded"."""
        back = f"/transcript/{video_id}"
        if make_job.running:
            return redirect(back + "?error=A+job+is+running+-+wait+for+it+to+finish")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.get_video(conn, video_id)
            if not row:
                abort(404)
            clean = (Path(row["transcript_path"]) if row["transcript_path"]
                     else cfg.transcripts_dir / (row["channel_genre"] or "general")
                     / f"{video_id}.txt")
            prosody.delivery_path_for(clean).unlink(missing_ok=True)
            DELIVERY_FAILURES.pop(video_id, None)
            if (request.form.get("which") or "").strip().lower() == "delivery":
                return redirect(back + "?mode=clean&msg=Delivery+script+deleted")
            clean.unlink(missing_ok=True)
            audio_ok = bool(row["audio_path"] and Path(row["audio_path"]).exists())
            db.set_video(conn, video_id,
                         status="downloaded" if audio_ok else "new",
                         transcript_path=None, error=None)
        finally:
            conn.close()
        return redirect(back + "?msg=Transcripts+deleted+-+the+audio+is+kept")

    @app.post("/transcript/<video_id>/retranscribe")
    def transcript_retranscribe(video_id):
        """Make the clean transcript and the delivery script again from the
        saved audio (downloads it first only if the file is gone)."""
        back = f"/transcript/{video_id}"
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            row = db.get_video(conn, video_id)
            if not row:
                abort(404)
            if row["transcript_path"] and Path(row["transcript_path"]).exists():
                return redirect(back + "?error=A+transcript+already+exists+-+delete+it+first")
            if row["audio_path"] and Path(row["audio_path"]).exists():
                db.set_video(conn, video_id, status="downloaded",
                             transcript_path=None, error=None)
            else:
                db.set_video(conn, video_id, status="new", auto=1, audio_path=None,
                             transcript_path=None, error=None)
            title = (row["title"] or video_id)[:70]
        finally:
            conn.close()
        if not make_job.start(lambda: _make_transcript(cfg, video_id),
                              f"re-transcribe: {title}"):
            return redirect(back + "?error=A+transcript+job+is+already+running+-+wait+for+it+to+finish")
        return redirect(back + "?msg=Transcribing+-+this+page+refreshes+when+it+is+done")

    @app.post("/transcript/<video_id>/analyze")
    def transcript_analyze(video_id):
        """Score why this source video works (web chat, no credits)."""
        from . import webchat
        back = f"/transcript/{video_id}"
        if research_job.running:
            return redirect(back + "?error=A+research+job+is+already+running")
        writer = (request.form.get("writer") or "zai").strip()
        if writer not in webchat.SITES:
            return redirect(back + "?error=Unknown+chat+site")
        options = _chat_options(request.form)
        job = research_job

        def worker():
            source_analysis.run(cfg, video_id, writer, job.log.append,
                                lambda: job.cancel, options)

        research_job.start(worker, f"video analysis in web chat ({writer})")
        return redirect(back + "?msg=Analysis+started+-+a+browser+window+will+open")

    @app.get("/file/<video_id>")
    def file_download(video_id):
        conn = db.connect(cfg.db_path)
        row = db.get_video(conn, video_id)
        conn.close()
        if not row or not row["transcript_path"]:
            abort(404)
        path = Path(row["transcript_path"])
        mode = (request.args.get("mode") or "clean").strip().lower()
        if mode == "delivery":
            path = prosody.delivery_path_for(path)
            dl_name = f"{_slugify(row['title'])}.delivery.txt"
        else:
            dl_name = f"{_slugify(row['title'])}.txt"
        if not path.exists():
            abort(404)
        # Opens inline by default; the transcript page's Download link adds ?download=1.
        return send_file(
            path,
            as_attachment=bool(request.args.get("download")),
            download_name=dl_name,
            mimetype="text/plain",
        )

    @app.get("/export_all")
    def export_all():
        genre = request.args.get("genre") or None
        channel = [c for c in request.args.getlist("channel") if c] or None
        mode = (request.args.get("mode") or "clean").strip().lower()
        conn = db.connect(cfg.db_path)
        try:
            rows = db.get_videos(conn, status="transcribed", genre=genre,
                                 channel=channel)
        finally:
            conn.close()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for row in rows:
                path = Path(row["transcript_path"]) if row["transcript_path"] else None
                if not path:
                    continue
                if mode == "delivery":
                    path = prosody.delivery_path_for(path)
                    arcname = f"{_slugify(row['title'])}__{row['video_id']}.delivery.txt"
                else:
                    arcname = f"{_slugify(row['title'])}__{row['video_id']}.txt"
                if path.exists():
                    zf.write(path, arcname)
        buf.seek(0)
        suffix = ""
        if genre:
            suffix += f"_{genre}"
        if channel:
            suffix += f"_{_slugify('-'.join(channel))[:30]}"
        prefix = "whisperradar_delivery_scripts" if mode == "delivery" else "whisperradar_transcripts"
        return send_file(
            buf,
            as_attachment=True,
            download_name=f"{prefix}{suffix}.zip",
            mimetype="application/zip",
        )

    # ------------------------------------------------------------- studio --

    def _source_transcript(prod) -> str:
        if not prod["source_video_id"]:
            return ""
        conn = db.connect(cfg.db_path)
        try:
            row = db.get_video(conn, prod["source_video_id"])
        finally:
            conn.close()
        if row and row["transcript_path"] and Path(row["transcript_path"]).exists():
            return Path(row["transcript_path"]).read_text(encoding="utf-8")
        return ""

    @app.get("/studio")
    def studio_list():
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        own_channels = db.list_own_channels(conn)
        active_channels = [c for c in own_channels if c["active"]]
        own_by_id = {c["id"]: c["name"] for c in own_channels}
        selected = _selected_channel()
        # no own channels yet: nothing to choose between, show everything as
        # before. Otherwise the studio works inside ONE channel at a time.
        gated = bool(active_channels)
        if gated and selected is not None and selected \
                and selected not in {c["id"] for c in active_channels}:
            selected = None          # a removed / deactivated channel
        in_channel = (not gated) or selected is not None
        prods = []
        finished_count = 0
        counts: dict[int, int] = {}
        for p in db.list_productions(conn):
            if p["status"] in ("ready", "youtube_queued", "published", "unlisted"):
                # Approved/published productions move to their own
                # "Finished" page instead of staying mixed into this
                # in-progress list.
                if (not gated) or selected is None \
                        or (p["own_channel_id"] or 0) == selected:
                    finished_count += 1
                continue
            cid = p["own_channel_id"] or 0
            counts[cid] = counts.get(cid, 0) + 1
            if gated and (selected is None or cid != selected):
                continue
            steps = db.latest_steps(conn, p["id"])
            done = sum(1 for s in db.STAGES if s in steps)
            prods.append({"row": p, "done": done, "total": len(db.STAGES),
                          "own_channel": own_by_id.get(p["own_channel_id"])})
        # Every transcribed video is listed; the ones this channel has already
        # built (in production, failed, ready, published) are greyed out with
        # a tag instead of hidden. Per channel: another channel's production
        # of the same video does not block this one.
        sources = db.get_videos(conn, status="transcribed", limit=500)
        # a channel linked to specific watched channels draws sources only
        # from them (none linked = all of them, as before)
        selected_row = (db.get_own_channel(conn, selected)
                        if selected else None)
        watched = db.own_channel_watched(selected_row) if selected_row else []
        if watched:
            sources = [v for v in sources if v["channel_id"] in set(watched)]
        source_tags = db.source_use_tags(conn, selected, sources)
        conn.close()
        title_by_id = {p["row"]["id"]: p["row"]["title"] for p in prods}
        with batch["lock"]:
            queued = [{"id": pid, "title": title_by_id.get(pid, f"#{pid}")}
                      for pid in batch["queue"]]
        shutdown_pending = bool(batch["shutdown_at"]
                                and batch["shutdown_at"] > time.time())
        if batch["shutdown_at"] and not shutdown_pending:
            batch["shutdown_at"] = None  # the countdown already elapsed
        also_running = []
        for o in _other_running_jobs():
            who = ("Scheduled auto-run" if o["scheduled"]
                   else "Research / watched channels"
                   if o["channel_id"] == -2
                   else own_by_id.get(o["channel_id"]) or "No channel")
            also_running.append({"who": who, "kind": o["kind"]})
        response = make_response(render_template(
            "studio.html", prods=prods, sources=sources,
            source_tags=source_tags,
            own_channels=active_channels,
            gated=gated, in_channel=in_channel,
            selected_channel=selected,
            selected_name=(own_by_id.get(selected) if selected
                           else ("No channel" if selected == 0 else None)),
            channel_counts=counts,
            unassigned_count=counts.get(0, 0),
            also_running=also_running,
            job=sjob._real(), msg=request.args.get("msg"),
            error=request.args.get("error"),
            batch_queue=queued,
            batch_running=(sjob.running and sjob.kind == "batch auto-run"),
            batch_shutdown_pending=shutdown_pending,
            finished_count=finished_count))
        if gated and selected is None and request.cookies.get(CHANNEL_COOKIE):
            response.delete_cookie(CHANNEL_COOKIE)
        return response

    @app.post("/studio/channel")
    def studio_select_channel():
        """Select the channel the studio works in (0 = productions with no
        channel)."""
        raw = (request.form.get("own_channel_id") or "").strip()
        try:
            cid = max(0, int(raw or 0))
        except ValueError:
            cid = 0
        if cid:
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            try:
                ok = db.get_own_channel(conn, cid) is not None
            finally:
                conn.close()
            if not ok:
                return redirect("/studio?error=Unknown+channel")
        return _remember_channel(redirect("/studio"), cid)

    @app.post("/studio/channel/leave")
    def studio_leave_channel():
        """Back to the channel picker."""
        response = redirect("/studio")
        response.delete_cookie(CHANNEL_COOKIE)
        return response

    @app.get("/finished")
    def finished_list():
        """Productions that passed review sit here, off the in-progress
        Studio list, sortable by channel or date so a growing backlog of
        approved-but-not-yet-published videos stays browsable. Covers both
        "ready" (approved, waiting to be published), "published" and
        "unlisted"."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        own_channels = db.list_own_channels(conn)
        own_by_id = {c["id"]: c["name"] for c in own_channels}
        codes = db.channel_codes(own_channels)

        sort = request.args.get("sort") or "date"
        if sort not in ("date", "channel", "title"):
            sort = "date"
        direction = request.args.get("dir") or "desc"
        if direction not in ("asc", "desc"):
            direction = "desc"
        # The tab is remembered in a cookie like the channel: Queue, Mark
        # published and the other actions redirect back to a bare /finished,
        # which would otherwise jump to "All". An explicit ?status= (the All
        # tab sends status=all) always wins and updates the cookie.
        status_filter = (request.args.get("status") if "status" in request.args
                         else request.cookies.get("wr_finished_status")) or "all"
        if status_filter not in ("all", "ready", "youtube_queued", "published",
                                 "unlisted"):
            status_filter = "all"

        # every channel by default; ?channel=<id> narrows to one
        # (0 = productions with no channel)
        # The picked channel is remembered in a cookie: Mark published, Retry,
        # Clear error and the other actions redirect back to a bare /finished,
        # which would otherwise fall back to every channel. An explicit
        # ?channel= (empty = "All channels") always wins and updates the cookie.
        remembered = "channel" in request.args
        raw_scope = (request.args.get("channel") if remembered
                     else request.cookies.get("wr_finished_channel"))
        try:
            scope = int(raw_scope) if raw_scope not in (None, "") else None
        except ValueError:
            scope = None
        if scope not in (None, 0) and scope not in own_by_id:
            scope = None                      # that channel is gone
        rows = [p for p in db.list_productions(conn)
                if p["status"] in ("ready", "youtube_queued", "published", "unlisted")
                and (scope is None or (p["own_channel_id"] or 0) == scope)]
        try:
            gpt_jobs = gpt_packaging.latest_for(cfg, [p["id"] for p in rows])
        except (ValueError, OSError, sqlite3.Error):
            gpt_jobs = {}
        all_items, ready_count, queued_count, published_count = [], 0, 0, 0
        unlisted_count = 0
        for p in rows:
            if p["status"] == "ready":
                ready_count += 1
            elif p["status"] == "youtube_queued":
                queued_count += 1
            elif p["status"] == "unlisted":
                unlisted_count += 1
            else:
                published_count += 1
            kit = packaging.load_kit(studio.prod_dir(cfg, p["id"]))
            tdata = thumbnails.load_thumbs(studio.prod_dir(cfg, p["id"]))
            rep = (results_mod.report(conn, p["id"])
                   if p["status"] in ("published", "unlisted") else [])
            all_items.append({
                "results": rep,
                "thumbs": ({"count": len(tdata["concepts"]),
                            "chosen": bool(tdata.get("chosen"))}
                           if tdata["concepts"] else None),
                "row": p,
                "label": db.production_label(p, codes),
                "own_channel": own_by_id.get(p["own_channel_id"]) or "",
                "kit": kit if kit.get("title") else None,
                "gpt_job": gpt_jobs.get(p["id"]),
                "has_first_comment_file": prodfiles.path(studio.prod_dir(cfg, p["id"]), "first_comment.txt").is_file(),
                "has_keywords_file": prodfiles.path(studio.prod_dir(cfg, p["id"]), "keywords.txt").is_file(),
                "has_titles_file": prodfiles.path(studio.prod_dir(cfg, p["id"]), "titles.txt").is_file(),
                "packaging_files": {name: prodfiles.relative(studio.prod_dir(cfg, p["id"]), name)
                                    for name in ("title.txt", "titles.txt", "description.txt", "keywords.txt", "first_comment.txt")},
            })
        due_results = len(results_mod.due(conn))
        conn.close()

        if status_filter == "all":
            items = all_items
        else:
            items = [it for it in all_items if it["row"]["status"] == status_filter]

        key_fns = {
            "date": lambda it: it["row"]["updated_at"] or "",
            "channel": lambda it: (it["own_channel"] or "").lower(),
            "title": lambda it: (it["row"]["title"] or "").lower(),
        }
        items.sort(key=key_fns[sort], reverse=(direction == "desc"))

        def qs(**overrides) -> str:
            vals = {"sort": sort, "dir": direction, "status": status_filter,
                    "channel": "" if scope is None else scope}
            vals.update(overrides)
            return "&".join(f"{k}={quote(str(v))}" for k, v in vals.items()
                            if (v or v == 0) and v != ""
                            and (v != "all" or k == "status"))

        resp = make_response(render_template(
            "finished.html", items=items, sort=sort, dir=direction, qs=qs,
            status_filter=status_filter, ready_count=ready_count,
            published_count=published_count, queued_count=queued_count, due_results=due_results,
            unlisted_count=unlisted_count,
            scope=scope,
            channel_options=[{"id": c["id"], "name": c["name"]}
                             for c in own_channels if c["active"]],
            msg=request.args.get("msg"), error=request.args.get("error")))
        if scope is None:
            resp.delete_cookie("wr_finished_channel")
        else:
            resp.set_cookie("wr_finished_channel", str(scope),
                            max_age=60 * 60 * 24 * 365, samesite="Lax")
        resp.set_cookie("wr_finished_status", status_filter,
                        max_age=60 * 60 * 24 * 365, samesite="Lax")
        return resp

    @app.get("/gpt-pro/queue")
    def gpt_pro_queue_page():
        jobs = gpt_packaging.queue_status(cfg)
        csrf = session.setdefault("gpt_worker_csrf", secrets.token_urlsafe(24))
        return render_template("gpt_queue.html", jobs=jobs, csrf_token=csrf,
            review_count=sum(j["status"] == "awaiting_review" for j in jobs),
            active_count=sum(j["status"] in ("queued", "running") for j in jobs))

    @app.post("/gpt-pro/jobs/<jid>/approve")
    def gpt_pro_approve(jid):
        _gpt_worker_only(require_header=False)
        if request.form.get("csrf") != session.get("gpt_worker_csrf") or not session.get("gpt_worker_csrf"):
            abort(403)
        try:
            executable = codex_worker.discover()
            codex_worker.preflight(executable)
            gpt_packaging.approve(cfg, jid)
            codex_worker.start(cfg, executable)
            return redirect("/gpt-pro/queue")
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            return redirect("/finished?error=" + quote(str(exc)))

    @app.post("/studio/<int:pid>/gpt-pro/generate")
    def studio_gpt_pro_generate(pid):
        try:
            executable = codex_worker.discover()
            codex_worker.preflight(executable)
            job = gpt_packaging.queue(cfg, pid)
            codex_worker.start(cfg, executable)
            return redirect("/finished?msg=" + quote(
                "GPT Pro job " + job["status"] +
                ". The local Codex worker starts immediately; no scheduled task is needed."))
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            return redirect("/finished?error=" + quote(str(exc)))

    @app.post("/studio/<int:pid>/gpt-pro/clear-error")
    def studio_gpt_pro_clear_error(pid):
        """Clear a failed GPT Pro job's error from the Finished page."""
        try:
            n = gpt_packaging.clear_error(cfg, pid)
        except (ValueError, OSError, sqlite3.Error) as exc:
            return redirect("/finished?error=" + quote(str(exc)))
        return redirect("/finished?msg=" + quote(
            "GPT Pro error cleared" if n else "No GPT Pro error to clear"))

    def _gpt_worker_only(require_header=True):
        try:
            local = ipaddress.ip_address(request.remote_addr or "").is_loopback
        except ValueError:
            local = False
        if not local or any(request.headers.get(h) for h in remote.PROXY_HEADERS):
            abort(403)
        if require_header and request.headers.get("X-WhisperRadar-Agent") != "codex-packaging":
            abort(403)

    @app.route("/gpt-pro/worker", methods=["GET", "POST"])
    def gpt_pro_worker():
        _gpt_worker_only(require_header=False)
        csrf = session.get("gpt_worker_csrf")
        if not csrf:
            csrf = session["gpt_worker_csrf"] = secrets.token_urlsafe(24)
        if request.method == "POST" and request.form.get("csrf") != csrf:
            abort(403)
        saved = session.get("gpt_packaging_claim") or {}
        job, result, error = None, None, ""
        try:
            if saved:
                job = gpt_packaging.worker_job(cfg, saved.get("id"), saved.get("token"))
            if request.method == "POST":
                action = request.form.get("action")
                if action == "claim" and not job:
                    job = gpt_packaging.claim(cfg)
                elif action == "propose" and job:
                    gpt_packaging.propose(cfg, job["id"], job["claim_token"],
                        json.loads(request.form.get("proposal") or "{}"))
                    job = None
                elif action == "complete" and job:
                    result = gpt_packaging.complete(cfg, job["id"], job["claim_token"],
                        json.loads(request.form.get("result") or "{}"))
                    job = None
                elif action == "fail" and job:
                    gpt_packaging.fail(cfg, job["id"], job["claim_token"],
                        request.form.get("error") or "Codex could not finish this job")
                    job = None
            if job:
                session["gpt_packaging_claim"] = {"id": job["id"], "token": job["claim_token"]}
            else:
                session.pop("gpt_packaging_claim", None)
        except (ValueError, OSError, sqlite3.Error) as exc:
            error = str(exc)
        return render_template("gpt_worker.html", job=job, result=result, error=error,
            csrf_token=csrf, packaging_brief=gpt_packaging.PACKAGING_BRIEF,
            context_json=json.dumps(job["context"], ensure_ascii=False, indent=2) if job else "")

    @app.post("/gpt-pro/jobs/claim")
    def gpt_pro_claim():
        _gpt_worker_only()
        try:
            return jsonify(job=gpt_packaging.claim(cfg))
        except (ValueError, OSError, sqlite3.Error) as exc:
            return jsonify(error=str(exc)), 400

    @app.post("/gpt-pro/jobs/<jid>/complete")
    def gpt_pro_complete(jid):
        _gpt_worker_only()
        body = request.get_json(silent=True) or {}
        try:
            saved = gpt_packaging.complete(cfg, jid, body.get("claim_token"), body.get("result"))
            return jsonify(result=saved)
        except (ValueError, OSError, sqlite3.Error) as exc:
            return jsonify(error=str(exc)), 400

    @app.post("/gpt-pro/jobs/<jid>/fail")
    def gpt_pro_fail(jid):
        _gpt_worker_only()
        body = request.get_json(silent=True) or {}
        try:
            job = gpt_packaging.fail(cfg, jid, body.get("claim_token"),
                                     body.get("error") or "Codex generation did not finish")
            return jsonify(job=job)
        except (ValueError, OSError, sqlite3.Error) as exc:
            return jsonify(error=str(exc)), 400

    @app.post("/studio/<int:pid>/youtube-queue")
    @app.post("/studio/<int:pid>/youtube-unqueue")
    def studio_youtube_queue(pid):
        queued = request.path.endswith("/youtube-queue")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            changed = db.mark_production_youtube_queued(conn, pid, queued)
            if not changed:
                return redirect("/finished?error=" + quote("Production is not in the required state"))
            note = "Queued on YouTube" if queued else "Moved back to ready to publish"
            db.add_step(conn, pid, "review", "manual", detail=note)
        finally:
            conn.close()
        return redirect("/finished?msg=" + quote(note))

    @app.post("/studio/<int:pid>/publish")
    def studio_publish(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/finished?error=" + quote("Unknown production"))
            if prod["status"] not in ("ready", "youtube_queued"):
                return redirect("/finished?error="
                                + quote("Only a ready or YouTube-queued production can be published"))
            db.mark_production_published(conn, pid, published=True)
            db.add_step(conn, pid, "review", "manual", detail="published")
            link = (request.form.get("youtube_url") or "").strip()
            note = "Marked published"
            if link:
                if results_mod.set_link(cfg, conn, pid, link):
                    note += " - results will be tracked at 24 hours, 7 days and 28 days"
                else:
                    note += " - but that link has no YouTube video id, so results are not tracked"
        finally:
            conn.close()
        return redirect("/finished?msg=" + quote(note))

    @app.post("/studio/<int:pid>/youtube-link")
    def studio_youtube_link(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return redirect("/finished?error=" + quote("Unknown production"))
            vid = results_mod.set_link(cfg, conn, pid,
                                       request.form.get("youtube_url") or "")
        finally:
            conn.close()
        if not vid:
            return redirect("/finished?error=" + quote(
                "That is not a YouTube link or video id"))
        return redirect("/finished?msg=" + quote(
            "Link saved - results will be tracked"))

    results_state = {"running": False, "last": 0.0}

    @app.post("/finished/results/update")
    def finished_results_update():
        """Read the views that are due (24h/7d/28d) in the background.
        Throttled to once per 30 minutes so opening the page is harmless."""
        wants_json = request.headers.get("X-Requested-With") == "fetch"
        if results_state["running"] or (
                time.time() - results_state["last"] < 1800
                and wants_json):
            return {"started": False}, 200
        results_state.update(running=True, last=time.time())

        def work():
            try:
                c = db.connect(cfg.db_path)
                db.init_db(c)
                try:
                    results_mod.update(cfg, c)
                finally:
                    c.close()
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).exception("results update failed")
            finally:
                results_state["running"] = False

        threading.Thread(target=work, daemon=True).start()
        if wants_json:
            return {"started": True}, 200
        return redirect("/finished?msg=" + quote(
            "Reading results in the background - refresh in a minute"))

    @app.post("/studio/<int:pid>/rename")
    def studio_rename(pid):
        title = " ".join((request.form.get("title") or "").split())
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                abort(404)
            if not title:
                return redirect(f"/studio/{pid}?error=" + quote("Title can't be empty"))
            db.update_production(conn, pid, title=title[:300])
        finally:
            conn.close()
        return redirect(f"/studio/{pid}?msg=" + quote("Title renamed"))

    @app.post("/studio/<int:pid>/unpublish")
    def studio_unpublish(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/finished?error=" + quote("Unknown production"))
            if prod["status"] != "published":
                return redirect("/finished?error="
                                + quote("Only a published production can be un-published"))
            db.mark_production_published(conn, pid, published=False)
        finally:
            conn.close()
        return redirect("/finished?msg=" + quote("Moved back to ready"))

    @app.post("/studio/<int:pid>/unlist")
    @app.post("/studio/<int:pid>/relist")
    def studio_unlist(pid):
        unlisted = request.path.endswith("/unlist")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.mark_production_unlisted(conn, pid, unlisted):
                return redirect("/finished?error=" + quote("Production is not in the required state"))
            note = "Marked unlisted" if unlisted else "Moved back to published"
            db.add_step(conn, pid, "review", "manual", detail=note)
        finally:
            conn.close()
        return redirect("/finished?msg=" + quote(note))

    @app.post("/studio/batch/queue")
    def studio_batch_queue():
        pid = _safe_int(request.form.get("pid"), 0, lo=1)
        with batch["lock"]:
            if pid and pid not in batch["queue"]:
                batch["queue"].append(pid)
        return redirect("/studio?msg=" + quote(f"Production {pid} queued"))

    @app.post("/studio/batch/unqueue")
    def studio_batch_unqueue():
        pid = _safe_int(request.form.get("pid"), 0)
        with batch["lock"]:
            batch["queue"] = [p for p in batch["queue"] if p != pid]
        return redirect("/studio?msg=" + quote("Removed from the batch"))

    @app.post("/studio/batch/clear")
    def studio_batch_clear():
        with batch["lock"]:
            batch["queue"].clear()
        return redirect("/studio?msg=" + quote("Batch queue cleared"))

    @app.post("/studio/batch/start")
    def studio_batch_start():
        if sjob.running:
            return redirect("/studio?error=" + quote("A job is already running"))
        with batch["lock"]:
            pids = list(batch["queue"])
            batch["queue"] = []
        if not pids:
            return redirect("/studio?error=" + quote("The batch queue is empty"))
        shutdown = request.form.get("shutdown") == "on"
        batch["shutdown_at"] = None

        def worker():
            _run_batch(pids, shutdown)

        if not sjob.start(worker, "batch auto-run"):
            with batch["lock"]:  # could not start: put the queue back
                batch["queue"] = pids + batch["queue"]
            return redirect("/studio?error=" + quote("A job is already running"))
        note = ", shutting down when done" if shutdown else ""
        return redirect("/studio?msg=" + quote(
            f"Batch started ({len(pids)} job(s)){note}"))

    @app.post("/studio/batch/stop")
    def studio_batch_stop():
        if not sjob.running or sjob.kind != "batch auto-run":
            return redirect("/studio?error=" + quote("No batch is running"))
        sjob.cancel = True
        return redirect("/studio?msg=" + quote(
            "Stopping the batch after the current stage"))

    @app.post("/studio/batch/cancel-shutdown")
    def studio_batch_cancel_shutdown():
        _batch_spawn(_batch_cancel_shutdown_cmd())
        batch["shutdown_at"] = None
        return redirect("/studio?msg=" + quote("Shutdown cancelled"))

    @app.post("/studio/pick-folder")
    def studio_pick_folder():
        """Open the server's native folder chooser and return the real path.

        The browser cannot give a page an absolute filesystem path, so the
        local server opens the OS dialog itself and hands the path back as JSON
        for the form's input. Cancelling returns {"path": null}."""
        initial = (request.form.get("initial") or "").strip()
        try:
            path = studio.pick_folder(initial or None)
        except RuntimeError as exc:
            return jsonify({"path": None, "error": str(exc)})
        return jsonify({"path": path})

    @app.post("/studio/new")
    def studio_new():
        title = (request.form.get("title") or "").strip()
        genre = (request.form.get("genre") or "").strip() or "general"
        source = (request.form.get("source_video_id") or "").strip() or None
        work_dir = (request.form.get("work_dir") or "").strip() or None
        own_channel = (request.form.get("own_channel_id") or "").strip() or None
        new_channel = (request.form.get("channel_name") or "").strip()
        if work_dir:
            work_dir = str(Path(work_dir).expanduser().resolve())
        if not title:
            return redirect("/studio?error=Enter+a+title")
        if work_dir:
            try:
                work_dir = str(studio.validate_work_dir(cfg, work_dir))
            except RuntimeError as exc:
                return redirect(f"/studio?error={quote(str(exc)[:150])}")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            auto_source = False
            if not source:
                # picked from the title but the hidden id did not get set:
                # a transcribed video whose title is exactly this one
                rows = conn.execute(
                    "SELECT video_id FROM videos WHERE status = 'transcribed'"
                    " AND lower(trim(title)) = lower(?)", (title,)).fetchall()
                if len(rows) == 1 and not db.source_in_channel(
                        conn, rows[0]["video_id"],
                        int(own_channel) if own_channel else 0):
                    source = rows[0]["video_id"]
                    auto_source = True
            if source:
                taken = db.source_in_channel(
                    conn, source, int(own_channel) if own_channel else 0)
                if taken:
                    return redirect("/studio?error=" + quote(
                        f"That topic already has a production in this "
                        f"channel: #{taken['id']} {taken['title'][:60]} "
                        f"({db.SOURCE_USE_LABELS.get(taken['status'], taken['status'])})"))
            if not work_dir:
                # the production goes inside its channel's folder
                channel_name = None
                if own_channel:
                    oc0 = db.get_own_channel(conn, own_channel)
                    channel_name = oc0["name"] if oc0 else None
                elif new_channel:
                    channel_name = new_channel
                try:
                    work_dir = studio.auto_work_dir(
                        cfg, conn, title, channel_name)
                except RuntimeError as exc:
                    return redirect(f"/studio?error={quote(str(exc)[:150])}")
            if not own_channel and new_channel:
                # no channel picked: use the one with that name, or make it
                oc = db.get_own_channel(conn, new_channel)
                if not oc:
                    # genre is NOT NULL: leave it out (the column default)
                    # rather than passing None for the generic "general"
                    db.create_own_channel(
                        conn, new_channel,
                        **({"genre": genre} if genre != "general" else {}))
                    oc = db.get_own_channel(conn, new_channel)
                own_channel = str(oc["id"])
            pid = db.create_production(conn, title, genre, source, work_dir)
            row = db.get_video(conn, source) if source else None
            seeded = {"source": "", "bible": False, "style": False, "refs": 0}
            if own_channel:
                oc = db.get_own_channel(conn, own_channel)
                if oc:
                    # the channel's genre is the production's genre unless the
                    # form said otherwise
                    if not (request.form.get("genre") or "").strip():
                        db.update_production(conn, pid, genre=oc["genre"])
                    db.update_production(conn, pid, own_channel_id=oc["id"])
                    frames.stamp_from_channel(conn, pid, oc)
                    prod = db.get_production(conn, pid)
                    seeded = studio.seed_production(cfg, conn, prod)
        finally:
            conn.close()
        studio.prod_dir(cfg, pid)       # the folder exists from the start
        if row and row["transcript_path"] and Path(row["transcript_path"]).exists():
            pdir = studio.prod_dir(cfg, pid)
            shutil.copy(row["transcript_path"], pdir / "source_transcript.txt")
            ana = source_analysis.path_for(cfg, source)
            if ana.exists():
                shutil.copy(ana, pdir / "source_analysis.json")
        elif row:
            # no transcript yet: fetch it in its own background job so the
            # dashboard and the studio stay free; auto-run waits for it
            source_prep.start_background(cfg, source, sjob.log.append)
        msg = ""
        if seeded["bible"] or seeded["style"] or seeded["refs"]:
            bits = []
            if seeded["bible"]:
                bits.append("bible.md")
            if seeded["style"]:
                bits.append("style.md")
            if seeded["refs"]:
                bits.append(f"{seeded['refs']} ref image(s)")
            msg = (f"?msg={quote('Seeded ' + ' + '.join(bits) + ' from ' + seeded['source'])}")
        if auto_source and not msg:
            msg = "?msg=" + quote("Attached the source video with this title")
        return redirect(f"/studio/{pid}{msg}")

    AFTER_SOURCE_FILE = "autorun_after_source.json"

    def _queue_autorun_after_source(pid, vid, provider, cid):
        """Start the auto-run the moment the source transcript is in place.
        The request is saved in the production's folder, so a restart of the
        app does not lose it (see _resume_after_source)."""
        marker = studio.prod_dir(cfg, pid) / AFTER_SOURCE_FILE
        marker.write_text(json.dumps({"provider": provider}), encoding="utf-8")

        def go():
            slot = _job_for_channel(cid)

            def worker():
                _job_tls.job = slot
                try:
                    marker.unlink()
                except OSError:
                    pass
                result = autorun.run_pipeline(cfg, pid, job=slot,
                                              log=slot.log.append,
                                              provider=provider)
                if result.startswith("failed:"):
                    raise RuntimeError(result.split(":", 1)[1])

            for _ in range(360):                      # up to an hour
                if slot.start(worker, "auto-run"):
                    slot.pid = pid
                    return
                time.sleep(10)

        source_prep.when_ready(vid, go)
        if not source_prep.is_active(vid):
            source_prep.start_background(cfg, vid, sjob.log.append)

    def _autorun_after_source(pid, wait):
        """Auto-run on a production whose source transcript is still being
        fetched: make sure the fetch is running, and start the auto-run by
        itself the moment the text is there."""
        provider = (request.form.get("provider") or "").strip() or None
        conn = db.connect(cfg.db_path)
        try:
            prod = db.get_production(conn, pid)
            cid = int(prod["own_channel_id"] or 0)
        finally:
            conn.close()
        _queue_autorun_after_source(pid, wait["video_id"], provider, cid)
        return _run_back(pid, msg="Auto-run will start by itself once the "
                                  "source transcript is ready")

    def _resume_after_source():
        """At start-up: pick up auto-run requests that were waiting for a
        source transcript when the app stopped. The productions are listed
        here, before create_app returns, so no thread holds a database
        connection open behind the caller's back."""
        try:
            conn = db.connect(cfg.db_path)
            try:
                db.init_db(conn)
                prods = [dict(p) for p in db.list_productions(conn)]
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            return
        threading.Thread(target=_resume_waiting, args=(prods,), daemon=True,
                         name="resume-after-source").start()

    def _resume_waiting(prods):
        for prod in prods:
            try:
                # look only: studio.prod_dir() would create the folder of
                # every production whose folder is gone
                folder = (Path(prod["work_dir"]).expanduser()
                          if prod["work_dir"]
                          else cfg.studio_dir / str(prod["id"]))
                marker = folder / AFTER_SOURCE_FILE
                if not marker.exists():
                    continue
                provider = json.loads(
                    marker.read_text(encoding="utf-8")).get("provider")
                wait = source_prep.state(cfg, prod["id"])
                cid = int(prod["own_channel_id"] or 0)
                if wait:
                    _queue_autorun_after_source(prod["id"], wait["video_id"],
                                                provider, cid)
                else:
                    marker.unlink()
                    _queue_autorun_after_source(
                        prod["id"], prod["source_video_id"] or "", provider,
                        cid)
                    source_prep._run_after(prod["source_video_id"] or "")
            except Exception:  # noqa: BLE001 - a bad marker must not stop the app
                continue

    if not secondary:
        _resume_after_source()

    @app.post("/studio/<int:pid>/source/fetch")
    def studio_source_fetch(pid):
        """(Re)start the download + transcription of the production's source video."""
        conn = db.connect(cfg.db_path)
        try:
            prod = db.get_production(conn, pid)
        finally:
            conn.close()
        if not prod or not prod["source_video_id"]:
            return _studio_url(pid, error="This production has no source video")
        started = source_prep.start_background(cfg, prod["source_video_id"],
                                               sjob.log.append)
        return _studio_url(pid, msg=("Getting the source transcript"
                                     if started else "Already getting it"))

    @app.get("/studio/<int:pid>")
    def studio_detail(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                abort(404)
            eff = settings.for_production(conn, prod)
            _glob = settings.load(conn)
            simple_mode = bool(_glob.get("simple_mode"))
            show_legacy_stage5 = bool(_glob.get("show_legacy_stage5", False))
            show_storyboard = bool(_glob.get("show_storyboard", True))
            show_plan2 = bool(_glob.get("show_plan2", True))
            show_lean_shots = bool(_glob.get("show_lean_shots", True))
            show_shotlist = bool(_glob.get("show_shotlist", True))
            own_channels = db.list_own_channels(conn)
            prod_label = db.production_label(prod, db.channel_codes(own_channels))
            steps = db.latest_steps(conn, pid)
            history = db.step_history(conn, pid)
            source_video = (db.get_video(conn, prod["source_video_id"])
                            if prod["source_video_id"] else None)
            attach_sources = ([] if source_video else db.get_videos(
                conn, status="transcribed", limit=500))
        finally:
            conn.close()
        source_wait = autorun.source_wait(cfg, pid, "script")

        stage = request.args.get("stage") or prod["stage"]
        if stage not in db.STAGES:
            stage = prod["stage"]
        pdir = studio.prod_dir(cfg, pid)

        def _read_text(path: Path | None) -> str:
            # a background working-folder move can make files vanish between
            # the exists() check and the read - treat that as empty
            if not path:
                return ""
            try:
                return textfiles.read_text(path)
            except OSError:
                return ""

        script = studio.find_script(pdir)
        script_text = _read_text(script)
        # stage 1 / script stage show the WRITING style guide; the art style
        # (style.md) is managed on the channel and used by the shots stage
        style = studio.find_writing_style(pdir)
        style_text = _read_text(style)
        bible = studio.find_bible(pdir)
        bible_text = _read_text(bible)
        # which value the planner will actually use: the live channel value,
        # or this production's own file when it has overridden
        _c = db.connect(cfg.db_path)
        db.init_db(_c)
        try:
            visual_style_text, style_src, _bt, bible_src = autorun.style_bible(
                cfg, _c, prod, pdir)
        finally:
            _c.close()
        source_tr = studio.find_source_transcript(pdir)
        if not source_tr and prod["source_video_id"]:
            conn = db.connect(cfg.db_path)
            try:
                row = db.get_video(conn, prod["source_video_id"])
            finally:
                conn.close()
            if row and row["transcript_path"] and Path(row["transcript_path"]).exists():
                shutil.copy(row["transcript_path"], pdir / "source_transcript.txt")
                source_tr = studio.find_source_transcript(pdir)
        # source_tr above is a Path (used only for truthiness elsewhere, e.g.
        # gating the Generate Style button) - the "view transcript" panel
        # needs the actual text, same as script_text/style_text/etc below.
        source_tr_text = _read_text(source_tr)
        shotlist = pdir / "shotlist.json"
        shotlist_text = _read_text(shotlist if shotlist.exists() else None)
        audio = studio.find_audio(pdir)
        srt = studio.find_srt(pdir)
        srt_text = _read_text(srt)
        prompts = studio.find_prompts(pdir)
        prompts_text = _read_text(prompts)
        shotlist_count = None
        if shotlist.exists():
            try:
                shotlist_count = len(
                    json.loads(shotlist_text).get("images", []))
            except ValueError:
                pass
        cue_count = len([b for b in srt_text.split("\n\n") if b.strip()])
        from . import elements as _elements
        elements_text = _elements.load_text(pdir)
        from . import planning_audit
        source_warnings = []
        source_srt = studio.find_srt(pdir)
        if source_srt:
            try:
                source_narration = "\n".join(c["text"] for c in studio.parse_srt_cues(
                    source_srt.read_text(encoding="utf-8-sig")))
                source_warnings = planning_audit.source_report(pdir, source_narration)["warnings"]
            except (OSError, ValueError):
                source_warnings = ["Could not compare the script and recorded narration."]
        elements_count = elements_text.count("\n- ") + (1 if elements_text.startswith("- ") else 0)
        images = [i.name for i in studio.find_images(pdir)]
        final = studio.find_final(pdir)
        preview = studio.find_preview(pdir)
        review_video = studio.find_review_video(pdir)

        def _rel_url(path: Path | None) -> str | None:
            return (f"/studio/file/{pid}/{path.relative_to(pdir).as_posix()}"
                    if path else None)

        final_url = _rel_url(final)
        preview_url = _rel_url(preview)
        review_video_url = _rel_url(review_video)
        nle_projects = []
        for target, path in studio.find_nle_projects(pdir):
            nle_projects.append({
                "target": target,
                "label": studio.RENDER_TARGET_LABELS[target],
                "rel": path.relative_to(pdir).as_posix(),
                "url": _rel_url(path) if path.is_file() else None,
                "zip_url": (f"/studio/{pid}/capcut.zip"
                            if target == "capcut" else None),
            })

        providers = studio.providers(cfg)
        default_provider = prod["llm_provider"] or autorun._default_provider(cfg, pid)
        ready_names = {p["name"] for p in providers}
        # Per-stage picks that still exist and are ready; anything else falls
        # back to the Default LLM in provider_select().
        stage_providers = {
            s: (db.stage_provider(prod, s)
                if db.stage_provider(prod, s) in ready_names else None)
            for s in ("style", "script", "shots")
        }
        stage_labels = {
            s: studio.llm_label(cfg, stage_providers.get(s) or default_provider)
            for s in ("style", "script", "shots")
        }
        llm_ready = any(studio.provider_ready(cfg, p["name"]) for p in providers)
        llm_label = studio.llm_label(cfg, default_provider)
        renderly_ready = studio.renderly_ready(cfg.renderly_url)
        hooks = {
            "tts": bool(cfg.studio_tts_command),
            "imagegen": bool(cfg.studio_imagegen_command),
            "merge": bool(cfg.studio_merge_command) or
                     bool(cfg.imgtovideo_repo) or studio._python_video(cfg),
        }
        # references / motion clips the shotlist does not need (or the channel
        # has off): shown grayed out, and auto-run passes over them
        skipped_stages = {}
        explainer_mode = autorun.explainer_production(cfg, pid)
        from . import explainer_scenes as _xs
        scene_review = _xs.load_review(pdir) if explainer_mode else {}
        scene_plan_exists = (pdir / "plan.json").is_file()
        scene_state, candidate_scenes, plan_text = {}, [], ""
        if explainer_mode:
            plan_text = _read_text(pdir / "plan.json" if scene_plan_exists else None)
            scene_state = _xs.lifecycle_for(cfg, pid, bool(sjob.running and "scene plan" in str(sjob.kind or "")))
            cp = scene_state["candidate"].get("plan") or {}
            candidate_scenes = [{"id": x.get("id"), "layout": x.get("layout") or "-", "title": x.get("title") or "",
                                 "cues": x.get("cue_range")} for x in cp.get("scenes", []) if isinstance(x, dict)]
        try:
            for e in autorun.build_plan(cfg, pid):
                if (e["stage"] in ("shots", "refs", "images", "motion")
                        and e["action"] == "skip"
                        and (e["stage"] not in steps or explainer_mode)):
                    skipped_stages[e["stage"]] = e["detail"]
        except Exception:  # noqa: BLE001 - never break the page for a plan error
            skipped_stages = {}
        from . import script_readiness
        readiness = script_readiness.ensure(pdir)
        from . import script_fixes
        fix_preview = script_fixes.load(pdir)
        from . import cli_llm, tts_settings
        fix_providers = {name: bool(cli_llm.resolve(cfg, name)) for name in cli_llm.NAMES}
        fix_default = cli_llm.load(cfg)["default"]
        fix_enabled = cli_llm.load(cfg)["show_fixes"]
        _prod_ch = next((c for c in own_channels if c["id"] == prod["own_channel_id"]), None)
        flow_model_std, flow_model_v3 = flow_models.model_names(cfg)
        flow_model_channel = flow_models.image_model(cfg, channel=_prod_ch)
        flow_model_eff = flow_models.image_model(cfg, prod=prod, channel=_prod_ch)
        # Flow Director policy & live scorecard (Stage 5) + visual audit (Stage 6)
        from .director import (
            policy as _dir_policy,
            gates as _dir_gates,
            bible_pass as _dir_bible,
            visual_audit as _dir_audit,
        )
        _dir_pol = None
        _dir_sc = None
        try:
            _c = db.connect(cfg.db_path)
            try:
                _dir_pol = _dir_policy.from_production(cfg, _c, prod, pdir)
            finally:
                _c.close()
            _sl_path = pdir / "shotlist.json"
            _srt_path = pdir / "subtitles.srt"
            if _dir_pol and _sl_path.is_file() and _srt_path.is_file():
                _sl_data = json.loads(_sl_path.read_text(encoding="utf-8"))
                _cues_data = studio.parse_srt_cues(_srt_path.read_text(encoding="utf-8-sig"))
                _dir_sc = _dir_gates.scorecard(
                    _sl_data, _cues_data, _dir_pol, bible=_dir_bible.load_bible(pdir)
                )
        except Exception:  # noqa: BLE001 - never break studio detail page
            pass
        _dir_bible_exists = bool(_dir_bible.load_bible(pdir))
        _dir_audit_state = _dir_audit.load_audit(pdir)

        page = render_template(
            "studio_detail.html", script_readiness=readiness, fix_preview=fix_preview, fix_enabled=fix_enabled,
            flow_model_std=flow_model_std, flow_model_v3=flow_model_v3,
            flow_model_channel=flow_model_channel, flow_model_eff=flow_model_eff,
            fix_providers=fix_providers, fix_default=fix_default, prod=prod, prod_label=prod_label, steps=steps, history=history,
            skipped_stages=skipped_stages, explainer_mode=explainer_mode,
            scene_review=scene_review, scene_plan_exists=scene_plan_exists,
            scene_state=scene_state, candidate_scenes=candidate_scenes,
            style_variants=[(k, studio.STYLE_VARIANT_LABELS[k])
                            for k in studio.STYLE_VARIANTS],
            style_variant_eff=studio.style_variant(cfg, pid=pid),
            densities=[(k, studio.DENSITY_LABELS[k])
                       for k in studio.DENSITIES],
            density_eff=studio.visual_density(cfg, pid=pid),
            stages=db.STAGES, stage=stage, script_text=script_text,
            style=style, style_text=style_text, source_tr=source_tr,
            style_src=style_src, bible_src=bible_src,
            visual_style_text=visual_style_text,
            source_tr_text=source_tr_text,
            shotlist_text=shotlist_text, audio=audio, srt=srt,
            shotlist_version=_file_version(shotlist),
            coverage_gap=autorun.coverage_gap(pdir),
            has_research_notes=bool(_read_text(pdir / autorun.RESEARCH_NOTES_FILE).strip()),
            srt_text=srt_text, prompts_text=prompts_text, images=images,
            final=final, final_url=final_url,
            preview=preview, preview_url=preview_url,
            review_video=review_video, review_video_url=review_video_url,
            nle_projects=nle_projects,
            refs=studio.shotlist_refs(pdir),
            generate_references=eff["generate_references"],
            motion_info=autorun.motion_summary(cfg, pid, pdir, eff),
            source_wait=source_wait,
            brief_profile=briefs.resolve_profile(
                eff.get("brief_motion"), eff.get("brief_min_hold"),
                eff.get("brief_max_hold"),
                default_max=eff["shotlist_max_hold_seconds"],
                custom=eff.get("brief_custom"),
                types=eff.get("brief_types"),
                reveal=eff.get("brief_reveal"),
                sfx=eff.get("brief_sfx"),
                text_overlays=eff.get("brief_text_overlays"),
                device_overlay=eff.get("brief_device_overlay"),
                vertical=eff.get("frame") == "9:16"),
            brief_presentation=eff.get("brief_presentation") or "",
            render_target=eff["render_target"],
            render_target_label=studio.RENDER_TARGET_LABELS[eff["render_target"]],
            final_size_label=studio.RENDER_RESOLUTION_LABELS.get(
                str(eff.get("render_resolution") or "").lower(), ""),
            source_video=source_video, attach_sources=attach_sources,
            human_review=human_review.load(pdir),
            simple_mode=simple_mode,
            show_legacy_stage5=show_legacy_stage5,
            show_storyboard=show_storyboard,
            show_plan2=show_plan2,
            show_lean_shots=show_lean_shots,
            show_shotlist=show_shotlist,
            director_policy=_dir_pol.summary_dict() if _dir_pol else None,
            director_scorecard=_dir_sc,
            director_bible_exists=_dir_bible_exists,
            visual_audit_checks=_dir_audit.AUDIT_CHECKS,
            visual_audit_state=_dir_audit_state,
            ref_catalog=(refcatalog.overview(pdir) if refcatalog.has_catalog(pdir) else []),
            ref_catalog_off=(not refcatalog.has_catalog(pdir)
                             and bool(refcatalog.images_in(pdir / "refs"))),
            review_sites=[(k, v.name) for k, v in webchat.SITES.items()],
            llm_ready=llm_ready,
            llm_label=llm_label, providers=providers,
            default_provider=default_provider, stage_providers=stage_providers,
            instructions={k: db.stage_extra(prod, k)
                          for k in ("plan", "plan_judge", "script",
                                    "script_judge")},
            stage_labels=stage_labels, hooks=hooks, layout_old=prodfiles.needs_migration(pdir),
            renderly_ready=renderly_ready, work_dir=str(pdir), job=sjob._real(),
            prod_voice=prod["voice"] or eff["voice"],
            voice_from=("this production" if prod["voice"]
                        else f"channel: {eff['own_channel_name']}"
                        if eff["own_channel_name"] and eff["voice"]
                        else ""), ai33_ready=bool(ai33.api_key(cfg)),
            storyboard_state=storyboard_state_for(pdir),
            flow_refs=[p.name for p in sorted((pdir / "refs").glob("*"))
                       if p.is_file()] if (pdir / "refs").exists() else [],
            flow_upscale_default=autorun._upscale_for(eff),
            local_upscale_tier=autorun.manual_upscale_tier(eff),
            native_download=autorun.is_flow_native(eff),
            default_render_mode=eff["render_mode"],
            default_engine=studio.effective_engine(eff["engine"],
                                                   eff["render_mode"]),
            own_channel_name=eff["own_channel_name"],
            channel_ws=studio.channel_writing_style_for(cfg, prod),
            flow_project_url_default=(eff["flow_project_url"] or
                ("" if flow_accounts.enabled(cfg) and flow_accounts.selection(cfg, pdir, pid) != "1"
                 else cfg.flowbatch_project_url) or ""),
            flowbatch_ready=studio.flowbatch_ready(cfg),
            own_channels=own_channels,
            script_versions=_version_names(pdir, "script"),
            stage_direction=db.stage_extra(prod, stage),
            script_words=studio.script_words_override(prod),
            script_default_words=studio.script_target_words(cfg.studio_script_words, 0),
            bible_text=bible_text,
            batch_sheet=(pdir / "shotlist.json").exists(),
            thumb_count=len(thumbnails.load_thumbs(pdir).get("concepts", [])),
            kit_ready=packaging.load_kit(pdir).get("status") == "ready",
            plan_exists=prodfiles.path(pdir, "packaging_plan.json").exists(),
            direction_versions=_version_names(pdir, "direction", stage),
            shotlist_count=shotlist_count, cue_count=cue_count,
            elements_text=elements_text, elements_count=elements_count, source_warnings=source_warnings,
            msg=request.args.get("msg"), error=request.args.get("error"),
            channel_locked=bool(prod["own_channel_id"]),
        )
        # opening a production selects (and locks you into) its channel
        return _remember_channel(make_response(page),
                                 prod["own_channel_id"] or 0)

    @app.post("/studio/<int:pid>/delete")
    def studio_delete(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/studio?error=Unknown+production")
            pdir = studio.prod_dir(cfg, pid)  # resolve BEFORE the row is gone
            # only wipe folders WhisperRadar created or explicitly adopted
            managed = studio.is_managed_dir(cfg, pdir)
            db.delete_production(conn, pid)
        finally:
            conn.close()
        if managed:
            shutil.rmtree(pdir, ignore_errors=True)
            return redirect("/studio?msg=Production+deleted")
        return redirect(
            "/studio?error=" + quote(
                f"Production deleted - files kept at {pdir} "
                "(folder was not created by WhisperRadar)"))

    def _reset_plan(conn, pid: int, pdir: Path) -> list:
        """Start over from the plan: the packaging plan (titles, score,
        verdict) and the publish kit made from it go, and a title the plan
        applied is put back to the original one."""
        from . import plan as planmod
        gone = []
        old = planmod.load_plan(pdir)
        # the title goes back to what the production started with: its source
        # video's title (the current one may be a plan's, even an older plan
        # whose record is gone), else what the plan recorded
        back = planmod.original_title(conn, pid)
        prod = db.get_production(conn, pid)
        if prod and not prod["source_video_id"]:
            back = old.get("source_title") or (
                prod["title"] if not old.get("applied") else back)
        if back and prod and prod["title"] != back:
            db.update_production(conn, pid, title=back)
            gone.append(f"title restored to \"{back[:60]}\"")
        for name in (planmod.PLAN_FILE, "publish_kit.json"):
            f = prodfiles.path(pdir, name)
            if f.exists():
                f.unlink()
                gone.append(name)
        return gone

    def _reset_webchat_debug(pdir: Path, with_script: bool) -> list:
        """Delete the raw web-chat replies (webchat_debug). Starting over from
        the shots stage keeps the script stage's own replies."""
        gone = []
        d = prodfiles.path(pdir, "webchat_debug")
        if not d.is_dir():
            return gone
        for f in list(d.iterdir()):
            if not f.is_file():
                continue
            if not with_script and f.name.startswith("script_"):
                continue
            try:
                f.unlink()
                gone.append(f"webchat_debug/{f.name}")
            except OSError:
                pass
        if with_script:
            try:
                d.rmdir()
            except OSError:
                pass
        return gone

    def _reset_production_overrides(conn, pid: int, pdir: Path,
                                    reset: list) -> list:
        """Drop what the user selected on this production so that only the
        channel's settings apply again: the style variant, the own-style /
        own-bible switches, the voice and render mode of the stages being
        redone, and the style.md / bible.md copies seeded from the channel
        (re-seeded from the channel's current text straight away)."""
        from . import settings
        gone = []
        # only what belongs to the stages being redone: the stages before the
        # chosen one are left exactly as they are
        fields = {}
        if "style" in reset or "script" in reset:
            fields["style_variant"] = None
        if "shots" in reset:
            fields["style_override"] = 0
            fields["bible_override"] = 0
            fields["visual_density"] = None
        if "audio" in reset:
            fields["voice"] = None
        if "images" in reset:
            fields["render_mode"] = None
        if fields:
            db.update_production(conn, pid, **fields)
            gone.append("production overrides ("
                        + ", ".join(sorted(fields)) + ")")
        if "shots" not in reset:
            return gone     # style.md / bible.md feed the shots stage onward
        prod = db.get_production(conn, pid)
        try:
            eff = settings.for_production(conn, prod)
        except Exception:  # noqa: BLE001
            return gone
        # only a copy the channel can replace is deleted: a channel-less
        # production's own style.md / bible.md is its only source
        for name, key in (("style.md", "style"), ("bible.md", "bible")):
            f = pdir / name
            if f.exists() and str(eff.get(key) or "").strip():
                f.unlink()
                gone.append(name)
        try:
            studio.seed_production(cfg, conn, prod)
        except Exception:  # noqa: BLE001
            pass
        return gone

    def _reset_script_scores(conn, pid: int, pdir: Path) -> list:
        gone = []
        notes = pdir / "research_notes.md"
        meta = pdir / "research_notes.json"
        manual = False
        try:
            manual = bool(json.loads(meta.read_text(encoding="utf-8"))
                          .get("manual"))
        except (OSError, ValueError, AttributeError):
            pass
        if not manual:
            for f in (notes, meta):
                if f.exists():
                    f.unlink()
                    gone.append(f.name)
        db.update_production(conn, pid, warning="")
        return gone

    @app.post("/studio/<int:pid>/start-over")
    def studio_start_over(pid):
        """Start over: reset progress from a chosen stage onward - deletes
        that stage's generated artifacts and step history so auto-run (or
        the manual buttons) re-executes it. It also returns the production to the
        channel's settings: its own overrides go and style.md / bible.md are
        re-seeded from the channel. Refs we did not generate, named versions
        and notes are kept."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        from_stage = request.form.get("from") or ""
        # Any already-reached stage is a valid reset point - "review" is
        # excluded (nothing generated there to clear); the caller
        # (studio_detail.html's modal) only ever offers stages the
        # production has actually reached, but this is re-checked here too.
        # "plan" is the packaging plan that comes before every stage: starting
        # over from it clears the plan and then everything else
        if from_stage != "plan" and (from_stage not in db.STAGES
                                     or from_stage == "review"):
            return _studio_url(pid, error="Unknown start-over scope")
        with_audio = request.form.get("with_audio") == "1"
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return redirect("/studio?error=Unknown+production")
            # "audio" is normally kept when resetting from an earlier stage
            # (a new style/script does not invalidate existing narration) -
            # unless the reset target IS "audio" itself (it's the thing being
            # redone) or the user explicitly opted in via with_audio.
            first = "style" if from_stage == "plan" else from_stage
            reset = [s for s in db.STAGES[db.STAGES.index(first):]
                     if s != "audio" or from_stage == "audio" or with_audio]
            with sjob._lock:
                if sjob.running:  # re-check under the lock (check-then-act)
                    return _studio_url(pid, error="A job is already running")
                pdir = studio.prod_dir(cfg, pid)
                removed = []
                if from_stage == "plan":
                    removed += _reset_plan(conn, pid, pdir)
                if "script" in reset or "shots" in reset:
                    # old chats hold the old inputs (style, script, scores):
                    # every LLM starts the next run in a fresh chat
                    cf = prodfiles.path(pdir, "webchat_chats.json")
                    if cf.exists():
                        cf.unlink()
                        removed.append("webchat_chats.json")
                    # ...and so do the raw replies kept for debugging or for
                    # "Reuse the saved plan": a plan made from the old style
                    # must not come back after a start over
                    removed += _reset_webchat_debug(pdir, "script" in reset)
                if "script" in reset:
                    # the generated keyword brief and any "script gate failed"
                    # warning belong to the script stage's scoring
                    removed += _reset_script_scores(conn, pid, pdir)
                for stage in reset:
                    for name in RESET_FILES.get(stage, []):
                        f = pdir / name
                        if f.exists():
                            f.unlink()
                            removed.append(name)
                    if stage == "script":
                        # the script stage's own output lives in versions/script
                        # too: every attempt, the archived previous scripts and
                        # the judge's review. They fill the "Saved versions"
                        # list and (auto-*) make the next run look like a
                        # regenerate. Versions the user saved by name stay.
                        sdir = pdir / "versions" / "script"
                        if sdir.is_dir():
                            for f in list(sdir.glob("attempt-*.md")) + \
                                    list(sdir.glob("auto-*.md")) + \
                                    [sdir / "review.json"]:
                                if f.is_file():
                                    f.unlink()
                                    removed.append(f"versions/script/{f.name}")
                    if stage == "shots":
                        # the saved best-ever plan, its review and the brief it
                        # was planned with are generated output too: left behind,
                        # a fresh run is ranked against (and can be replaced by)
                        # the very plan the user just threw away
                        for name in ("best_ever.json", "review.json",
                                     "brief_used.md"):
                            f = pdir / "versions" / "shotlist" / name
                            if f.exists():
                                f.unlink()
                                removed.append(f"versions/shotlist/{name}")
                    if stage == "refs":
                        # only the refs WE generated (tracked in the manifest):
                        # supplied refs are inputs and must survive a reset
                        manifest = prodfiles.path(pdir, studio.REFS_GENERATED_MANIFEST)
                        names = []
                        try:
                            names = json.loads(
                                manifest.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            names = []
                        for name in names if isinstance(names, list) else []:
                            f = pdir / "refs" / f"{name}.png"
                            if f.is_file():
                                f.unlink()
                                removed.append(f"refs/{name}.png")
                        if manifest.exists():
                            manifest.unlink()
                    if stage == "images":
                        img_dir = pdir / "images"
                        if img_dir.exists():
                            for f in img_dir.iterdir():
                                if f.is_file():
                                    f.unlink(missing_ok=True)
                            removed.append("images/*")
                    if stage == "motion":
                        clip_dir = pdir / "clips"
                        if clip_dir.exists():
                            shutil.rmtree(clip_dir, ignore_errors=True)
                            removed.append("clips/")
                    if stage == "merge":
                        out_dir = pdir / "out"
                        if out_dir.exists():
                            shutil.rmtree(out_dir, ignore_errors=True)
                            removed.append("out/")
                if db.STAGES.index(first) <= db.STAGES.index("shots"):
                    # the Flow project is thrown away with the refs/images:
                    # release the Flow account so a new one can be chosen
                    removed += [f"Flow account lock ({n})" for n in
                                flow_accounts.release(cfg, pdir, pid)]
                db.delete_steps(conn, pid, reset)
                # "start over" means back to the CHANNEL's settings: every
                # per-production choice that overrides one is dropped, and the
                # seeded copies of the channel's style / bible are replaced by
                # fresh ones. (A manual edit of shotlist.json made AFTER the
                # start over stays that production's own.)
                removed += _reset_production_overrides(conn, pid, pdir, reset)
                db.update_production(
                    conn, pid, stage="style" if from_stage == "plan"
                    else from_stage, status="active")
        finally:
            conn.close()
        detail = ", ".join(removed) if removed else "nothing on disk"
        return _studio_url(
            pid, msg=f"Start over from '{from_stage}' - cleared: {detail}")

    @app.post("/studio/<int:pid>/own-channel")
    def studio_own_channel(pid):
        """Assign (or clear) the production's own channel. Its per-channel
        defaults then drive the images/audio stages."""
        raw = (request.form.get("own_channel_id") or "").strip()
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return _studio_url(pid, error="Unknown production")
            if not raw:
                db.update_production(conn, pid, own_channel_id=None)
                return _studio_url(
                    pid, msg="Channel cleared - using the legacy whisperradar "
                             "Renderly channel")
            ch = db.get_own_channel(conn, raw)
            if not ch:
                return _studio_url(pid, error="Unknown channel")
            db.update_production(conn, pid, own_channel_id=ch["id"])
            frames.stamp_from_channel(conn, pid, ch)
        finally:
            conn.close()
        return _studio_url(pid, msg=f"Production assigned to '{ch['name']}'")

    @app.post("/studio/<int:pid>/source")
    def studio_attach_source(pid):
        """Attach (or replace) the original source video of a production.
        The box takes a video id, a YouTube link, or the exact title."""
        raw = (request.form.get("source") or "").strip()
        if not raw:
            return _studio_url(pid, error="Pick or paste a source video")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return _studio_url(pid, error="Unknown production")
            vid = None
            m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", raw)
            cands = [m.group(1)] if m else []
            cands.append(raw)
            for c in cands:
                if db.get_video(conn, c):
                    vid = c
                    break
            if not vid:
                rows = conn.execute(
                    "SELECT video_id FROM videos WHERE lower(trim(title)) = "
                    "lower(?)", (raw,)).fetchall()
                if len(rows) == 1:
                    vid = rows[0]["video_id"]
                elif rows:
                    return _studio_url(
                        pid, error="More than one video has that title - "
                                   "paste its link instead")
            if not vid:
                return _studio_url(pid, error="No video found for that")
            taken = db.source_in_channel(conn, vid, prod["own_channel_id"] or 0)
            if taken and taken["id"] != pid:
                return _studio_url(
                    pid, error=f"That video already has a production in this "
                               f"channel: #{taken['id']} {taken['title'][:60]}")
            db.update_production(conn, pid, source_video_id=vid)
            row = db.get_video(conn, vid)
        finally:
            conn.close()
        if source_prep.sync_transcript(cfg, pid):
            note = "transcript copied"
        else:
            source_prep.start_background(cfg, vid, sjob.log.append)
            note = "fetching its transcript in the background"
        return _studio_url(
            pid, msg=f"Source attached: {row['title'][:60]} ({note})")

    @app.post("/studio/<int:pid>/seed")
    def studio_seed(pid):
        """Copy the channel's bible.md + refs into the production (idempotent)."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return _studio_url(pid, error="Unknown production")
            result = studio.seed_production(cfg, conn, prod)
        finally:
            conn.close()
        if not result["source"]:
            return _studio_url(
                pid, error="No seed source - set a bible/refs folder on My "
                           "Channels, or a per-genre seed folder in Settings")
        bits = []
        if result["bible"]:
            bits.append("bible.md")
        if result.get("style"):
            bits.append("style.md")
        if result["refs"]:
            bits.append(f"{result['refs']} ref image(s)")
        if not bits:
            return _studio_url(pid, msg="Nothing to seed - bible.md, style.md "
                                        "and refs already exist")
        return _studio_url(
            pid, msg=f"Seeded {' + '.join(bits)} from {result['source']}")

    @app.post("/studio/<int:pid>/workdir")
    def studio_workdir(pid):
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        new_dir = (request.form.get("work_dir") or "").strip()
        if new_dir:
            try:
                studio.validate_work_dir(cfg, new_dir)
            except RuntimeError as exc:
                return _studio_url(pid, error=str(exc)[:150])
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/studio?error=Unknown+production")
        finally:
            conn.close()

        def worker():
            dest, moved = studio.move_production_dir(cfg, prod, new_dir or None)
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            try:
                db.update_production(
                    conn, pid, work_dir=str(dest) if new_dir else None)
            finally:
                conn.close()
            sjob.log.append(f"Working folder set to {dest} "
                            f"({moved} item(s) moved)")

        sjob.start(worker, "working-folder move")
        return _studio_url(pid, msg="Working folder move started")

    @app.post("/studio/<int:pid>/notes")
    def studio_notes(pid):
        notes = request.form.get("notes") or ""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.update_production(conn, pid, notes=notes)
        finally:
            conn.close()
        return _studio_url(pid, msg="Notes saved")

    @app.post("/studio/<int:pid>/advance")
    def studio_advance(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/studio?error=Unknown+production")
            if not db.stage_done(conn, pid, prod["stage"]):
                return redirect(f"/studio/{pid}?error=Finish+the+current+stage+first")
            idx = db.STAGES.index(prod["stage"])
            if prod["stage"] == "review":
                db.update_production(conn, pid, status="ready")
                if prod["source_video_id"]:
                    db.set_video(conn, prod["source_video_id"], produced=1)
                msg = "Approved - production is ready"
            else:
                db.update_production(conn, pid, stage=db.STAGES[idx + 1])
                msg = f"Advanced to {db.STAGES[idx + 1]}"
        finally:
            conn.close()
        return redirect(f"/studio/{pid}?msg={quote(msg)}")

    @app.post("/studio/<int:pid>/back")
    def studio_back(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/studio?error=Unknown+production")
            idx = db.STAGES.index(prod["stage"])
            if idx == 0:
                return redirect(f"/studio/{pid}?error=Already+at+the+first+stage")
            updates = {"stage": db.STAGES[idx - 1]}
            if prod["status"] in ("ready", "youtube_queued"):
                updates["status"] = "active"
            db.update_production(conn, pid, **updates)
        finally:
            conn.close()
        return redirect(f"/studio/{pid}?msg=Sent+back+for+rework")

    def _script_overlap(prod, script_text: str) -> float:
        return studio.overlap_ratio(script_text, _source_transcript(prod))

    @app.get("/studio/<int:pid>/script/warnings/fix/status")
    def studio_script_fix_status(pid):
        from . import script_fixes
        conn = db.connect(cfg.db_path)
        try:
            if not db.get_production(conn, pid):
                return jsonify({"status": "missing"}), 404
            job = script_fixes.load(studio.prod_dir(cfg, pid))
            response = jsonify({"status": job["status"] if job else "missing"})
            response.headers["Cache-Control"] = "no-store"
            return response
        finally:
            conn.close()

    @app.post("/studio/<int:pid>/script/warnings/fix")
    def studio_script_warning_fix(pid):
        from . import script_fixes, cli_llm
        conn = db.connect(cfg.db_path)
        try:
            if not db.get_production(conn, pid):
                return redirect("/studio?error=Unknown+production")
            if not cli_llm.load(cfg)["show_fixes"]:
                return _studio_url(pid, error="Script fixes are turned off. Turn them on in Settings > LLM > Codex & Claude Code.")
            script_fixes.start(studio.prod_dir(cfg, pid), request.form.get("script_hash", ""),
                               request.form.get("selection", ""), request.form.get("fix_provider") or cli_llm.load(cfg)["default"], cfg, pid)
        except ValueError as exc:
            return _studio_url(pid, error=str(exc))
        finally:
            conn.close()
        return _studio_url(pid, msg="Generating a fix preview. Refresh to check progress; your script has not changed.")

    @app.post("/studio/<int:pid>/script/warnings/decide")
    def studio_script_fix_decide(pid):
        from . import script_fixes
        conn = db.connect(cfg.db_path)
        try:
            if not db.get_production(conn, pid):
                return redirect("/studio?error=Unknown+production")
            action = request.form.get("action")
            if action not in ("accept", "reject"):
                raise ValueError("Choose Accept or Reject.")
            script_fixes.decide(studio.prod_dir(cfg, pid), request.form.get("job_id", ""), action == "accept")
            if action == "accept":
                db.add_step(conn, pid, "script", "manual", detail="Accepted targeted script fixes; backup saved and script rescanned")
        except ValueError as exc:
            return _studio_url(pid, error=str(exc))
        finally:
            conn.close()
        return _studio_url(pid, msg="Fixes applied and script rescanned. Existing audio/assets were not regenerated." if action == "accept" else "Fix preview rejected; script unchanged.")

    @app.post("/studio/<int:pid>/script/warnings/ignore")
    def studio_script_warnings_ignore(pid):
        from . import script_readiness
        conn = db.connect(cfg.db_path)
        try:
            if not db.get_production(conn, pid):
                return redirect("/studio?error=Unknown+production")
            pdir = studio.prod_dir(cfg, pid)
            if not script_readiness.acknowledge(pdir, request.form.get("script_hash", "")):
                return _studio_url(pid, error="The script changed. Review its current warnings first.")
        finally:
            conn.close()
        return _studio_url(pid, msg="Warnings ignored for this script version. You can generate audio or Resume.")

    @app.post("/studio/<int:pid>/script/save")
    def studio_script_save(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/studio?error=Unknown+production")
            pdir = studio.prod_dir(cfg, pid)
            text = (request.form.get("script") or "").strip()
            f = request.files.get("script_file")
            if f and f.filename:
                text = f.read().decode("utf-8", "ignore").strip()
            if not text:
                return _studio_url(pid, error="Nothing to save")
            text = textfiles.normalize_newlines(text)
            from . import openings
            try:
                text = openings.capture(cfg, pid, text)
            except ValueError as exc:
                return _studio_url(pid, error=str(exc))
            textfiles.write_text(pdir / "script.md", text + "\n")
            from . import script_readiness
            script_readiness.ensure(pdir)
            ratio = _script_overlap(prod, text)
            warn = " | WARNING: high overlap with source" if ratio > 0.2 else ""
            db.add_step(conn, pid, "script", "manual",
                        detail=f"overlap {ratio:.1%}{warn}")
            autorun._advance(cfg, pid, "script")
        finally:
            conn.close()
        return _studio_url(pid, msg="Script saved")

    @app.post("/studio/<int:pid>/style/generate")
    def studio_style_generate(pid):
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        provider = autorun._stage_provider(
            cfg, pid, "style",
            override=(request.form.get("provider") or "").strip() or None)
        _remember_stage_provider(cfg, pid, "style", provider)

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(
                cfg, pid, "style", {"provider": provider}))

        sjob.start(worker, "style analysis")
        return _studio_url(pid, msg="Style analysis started")

    @app.post("/studio/<int:pid>/style/save")
    def studio_style_save(pid):
        pdir = studio.prod_dir(cfg, pid)
        text = (request.form.get("style") or "").strip()
        f = request.files.get("style_file")
        if f and f.filename:
            text = f.read().decode("utf-8", "ignore").strip()
        if not text:
            return _studio_url(pid, error="Nothing to save")
        (pdir / "writing_style.md").write_text(text + "\n", encoding="utf-8")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            # the channel keeps ONE writing style: what is saved here becomes
            # the channel's style for this and every later video. (The art
            # style and the style_override flag are not touched.)
            _prod = db.get_production(conn, pid)
            oc_id = _prod["own_channel_id"] if _prod is not None else None
            if oc_id:
                db.update_own_channel(conn, oc_id, writing_style=text)
            db.add_step(conn, pid, "style", "manual",
                        detail=("saved as the channel's writing style" if oc_id
                                else "this production only (no channel)"))
            autorun._advance(cfg, pid, "style")
        finally:
            conn.close()
        return _studio_url(pid, msg=("Writing style saved on the channel - "
                                     "every video now uses it" if oc_id
                                     else "Writing style guide saved"))

    @app.post("/studio/<int:pid>/script/generate")
    def studio_script_generate(pid):
        if sjob.running:
            return _studio_url(pid, error="A job is already running")

        provider = autorun._stage_provider(
            cfg, pid, "script",
            override=(request.form.get("provider") or "").strip() or None)
        _remember_stage_provider(cfg, pid, "script", provider)
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/studio?error=Unknown+production")
        finally:
            conn.close()

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(
                cfg, pid, "script", {"provider": provider}))

        sjob.start(worker, "script generation")
        return _studio_url(pid, msg="Script generation started")

    def _save_upload(file_storage, dest: Path) -> None:
        file_storage.save(dest)

    @app.post("/studio/<int:pid>/audio/upload")
    def studio_audio_upload(pid):
        f = request.files.get("audio_file")
        if not f or not f.filename:
            return _studio_url(pid, error="No audio file selected")
        ext = Path(f.filename).suffix.lower()
        if ext not in studio.AUDIO_EXTS:
            ext = ".mp3"
        pdir = studio.prod_dir(cfg, pid)
        # never destroy a previous upload: archive all existing audio.* files
        from datetime import datetime

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        prev_dir = pdir / "audio_previous"
        for old in pdir.glob("audio.*"):
            if old.suffix.lower() in studio.AUDIO_EXTS:
                prev_dir.mkdir(exist_ok=True)
                shutil.move(old, prev_dir / f"{stamp}{old.suffix}")
        dest = pdir / f"audio{ext}"
        _save_upload(f, dest)
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.add_step(conn, pid, "audio", "manual", detail=dest.name)
        finally:
            conn.close()
        return _studio_url(pid, msg="Audio uploaded")

    @app.get("/studio/voices.json")
    def studio_voices():
        """Voice catalog for the Studio audio stage - fetched server-side
        with the OpenSpeaker API key, cached ~10 min in the ai33 module.
        ?source=favorites lists the voices starred in the OpenSpeaker app
        plus the account's cloned voices."""
        provider = (request.args.get("provider") or "").strip() or None
        source = (request.args.get("source") or "").strip() or None
        try:
            items = ai33.voices(cfg, provider=provider, source=source)
            return {"ready": True, "voices": items, "source": source}
        except RuntimeError as exc:
            return {"ready": bool(ai33.api_key(cfg)), "voices": [],
                    "source": source, "error": str(exc)}

    @app.post("/studio/<int:pid>/style-variant")
    def studio_style_variant_save(pid):
        raw = (request.form.get("style_variant") or "").strip()
        v = raw if raw in studio.STYLE_VARIANTS else None   # empty = inherit
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return _studio_url(pid, error="Unknown production")
            db.update_production(conn, pid, style_variant=v)
            eff_v = studio.style_variant(conn=conn, pid=pid)
        finally:
            conn.close()
        return _studio_url(pid, msg="Writing style: " + (
            studio.STYLE_VARIANT_LABELS[v] if v else
            "inherit (" + studio.STYLE_VARIANT_LABELS[eff_v] + ")")
            + ". It applies the next time the style guide / script is generated.")

    @app.post("/studio/<int:pid>/visual-density")
    def studio_visual_density_save(pid):
        raw = (request.form.get("visual_density") or "").strip()
        v = raw if raw in studio.DENSITIES else None   # empty = inherit
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return _studio_url(pid, error="Unknown production")
            db.update_production(conn, pid, visual_density=v)
            eff_v = studio.visual_density(conn=conn, pid=pid)
        finally:
            conn.close()
        return _studio_url(pid, msg="Frame density: " + (
            studio.DENSITY_LABELS[v] if v else
            "inherit (" + studio.DENSITY_LABELS[eff_v] + ")")
            + ". It applies the next time the shotlist is planned or "
            "reviewed.")

    @app.post("/studio/<int:pid>/image-model")
    def studio_image_model_save(pid):
        raw = (request.form.get("banana3") or "").strip()
        v = 1 if raw == "1" else (0 if raw == "0" else None)   # empty = inherit channel
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return _studio_url(pid, error="Unknown production")
            db.update_production(conn, pid, banana3=v)
            prod = db.get_production(conn, pid)
            ch = (db.get_own_channel(conn, prod["own_channel_id"])
                  if prod["own_channel_id"] else None)
            eff_m = flow_models.image_model(cfg, prod=prod, channel=ch)
        finally:
            conn.close()
        return _studio_url(pid, msg="Flow image model: " + (
            eff_m if v is not None else f"inherit channel ({eff_m})")
            + ". Applies to both reference and production images.")

    @app.post("/studio/<int:pid>/voice")
    def studio_voice_save(pid):
        voice = (request.form.get("voice") or "").strip()[:300] or None
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return _studio_url(pid, error="Unknown production")
            db.update_production(conn, pid, voice=voice)
        finally:
            conn.close()
        return _studio_url(pid, msg=f"Narration voice: {voice or 'default'}")

    @app.post("/studio/<int:pid>/audio/generate")
    def studio_audio_generate(pid):
        if not cfg.studio_tts_command:
            return _studio_url(pid, error="No tts_command in config.yaml")
        if sjob.running:
            return _studio_url(pid, error="A job is already running")

        from . import script_readiness
        if script_readiness.pending(studio.prod_dir(cfg, pid), cfg):
            return _studio_url(pid, error="Script warnings need review before audio. Edit the script or ignore warnings for this version.")
        voice = (request.form.get("voice") or "").strip()[:300] or None
        if voice:
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            try:
                db.update_production(conn, pid, voice=voice)
            finally:
                conn.close()

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(cfg, pid, "audio"))

        sjob.start(worker, "tts")
        return _studio_url(pid, msg="TTS started")

    @app.post("/studio/<int:pid>/srt/generate")
    def studio_srt_generate(pid):
        if sjob.running:
            return _studio_url(pid, error="A job is already running")

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(cfg, pid, "srt"))

        sjob.start(worker, "srt alignment")
        return _studio_url(pid, msg="SRT alignment started")

    @app.post("/studio/<int:pid>/srt/save")
    def studio_srt_save(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            pdir = studio.prod_dir(cfg, pid)
            text = (request.form.get("srt") or "").strip()
            f = request.files.get("srt_file")
            if f and f.filename:
                text = f.read().decode("utf-8", "ignore").strip()
            if not text:
                return _studio_url(pid, error="Nothing to save")
            (pdir / "subtitles.srt").write_text(text + "\n", encoding="utf-8")
            db.add_step(conn, pid, "srt", "manual")
        finally:
            conn.close()
        shorts_plan.plan_after_subtitles(cfg, pid)
        return _studio_url(pid, msg="Subtitles saved")

    @app.post("/studio/<int:pid>/refs/upload")
    def studio_refs_upload(pid):
        """Upload character/reference images used by the image engines."""
        pdir = studio.prod_dir(cfg, pid)
        rdir = pdir / "refs"
        rdir.mkdir(exist_ok=True)
        files = [f for f in request.files.getlist("ref_files") if f.filename]
        if not files:
            return _studio_url(pid, error="No reference images selected")
        saved = 0
        for f in files:
            ext = Path(f.filename).suffix.lower()
            if ext not in (".png", ".jpg", ".jpeg", ".webp"):
                continue
            name = _slugify(Path(f.filename).stem, 60) + ext
            f.save(rdir / name)
            saved += 1
        if not saved:
            return _studio_url(pid, error="Only .png/.jpg/.jpeg/.webp refs")
        return _studio_url(pid, msg=f"{saved} reference image(s) added")

    @app.post("/studio/<int:pid>/refs/catalog")
    def studio_refs_catalog(pid):
        """Describe this production's reference images and use only the ones the
        story needs (older productions use every image until this is clicked)."""
        pdir = studio.prod_dir(cfg, pid)
        made = refcatalog.build_catalog(pdir)
        refcatalog.active_stems(pdir)
        note = "; ".join(made["warnings"])
        return _studio_url(pid, msg=f"Reference list built: {made['entries']} image(s)"
                           + (f" ({note})" if note else ""))

    @app.post("/studio/<int:pid>/refs/active")
    def studio_refs_active(pid):
        """The 'References for this story' checkboxes: only real changes are saved,
        so a script change can still suggest new ones for the rest."""
        pdir = studio.prod_dir(cfg, pid)
        if not refcatalog.has_catalog(pdir):
            return _studio_url(pid, error="This production has no reference list yet")
        shown = set(request.form.getlist("shown"))
        checked = set(request.form.getlist("on")) & shown
        now = refcatalog.active_stems(pdir)
        now = set(refcatalog.catalog(pdir)) if now is None else now
        add = sorted(checked - now)
        remove = sorted((shown & now) - checked)
        if add or remove:
            refcatalog.set_manual(pdir, add=add, remove=remove)
        return _studio_url(pid, msg=(f"References for this story saved: {len(add)} added, "
                                     f"{len(remove)} removed. Run the storyboard / shotlist again to use them."
                                     if add or remove else "No change"))

    @app.post("/studio/<int:pid>/refs/delete")
    def studio_refs_delete(pid):
        raw = (request.form.get("name") or "").strip()
        rdir = studio.prod_dir(cfg, pid) / "refs"
        # the exact file stem first (seeded refs keep their own names, e.g.
        # CH_REIKO or "Reiko Ref"), then the slugified upload name
        stems = [s for s in (raw, _slugify(raw, 60))
                 if s and "/" not in s and "\\" not in s and ".." not in s]
        for name in stems:
            for f in sorted(rdir.glob(f"{glob.escape(name)}.*")) \
                    if rdir.exists() else []:
                if f.is_file() and f.suffix.lower() in (
                        ".png", ".jpg", ".jpeg", ".webp") \
                        and f.stem == name:
                    f.unlink()
                    return _studio_url(pid, msg="Reference image removed")
        return _studio_url(pid, error="Reference image not found")

    @app.post("/studio/<int:pid>/prompts/save")
    def studio_prompts_save(pid):
        pdir = studio.prod_dir(cfg, pid)
        text = (request.form.get("prompts") or "").strip()
        if not text:
            return _studio_url(pid, error="Nothing to save")
        (pdir / "prompts.txt").write_text(text + "\n", encoding="utf-8")
        return _studio_url(pid, msg="Prompts saved")

    @app.post("/studio/<int:pid>/prompts/extract")
    def studio_prompts_extract(pid):
        """Write prompts.txt straight from the shotlist (no LLM call)."""
        pdir = studio.prod_dir(cfg, pid)
        if not (pdir / "shotlist.json").exists():
            return _studio_url(pid, error="Generate the shotlist first")
        try:
            prompts = studio.shotlist_prompts(pdir)
        except ValueError as exc:
            return _studio_url(pid, error=f"Shotlist is not valid JSON: {exc}")
        if not prompts:
            return _studio_url(pid, error="Shotlist has no prompts to extract")
        (pdir / "prompts.txt").write_text(
            "\n".join(prompts) + "\n", encoding="utf-8")
        return _studio_url(
            pid, msg=f"{len(prompts)} prompt(s) extracted from the shotlist")

    @app.post("/studio/<int:pid>/extra/save")
    def studio_extra_save(pid):
        stage = request.form.get("stage") or ""
        extra = (request.form.get("extra_prompt") or "").strip()
        if stage not in db.STAGES:
            return _studio_url(pid, error="Unknown stage")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            try:
                data = json.loads(prod["stage_extras"] or "{}")
            except (ValueError, TypeError):
                data = {}
            data = data if isinstance(data, dict) else {}
            data[stage] = extra
            db.update_production(conn, pid, stage_extras=json.dumps(data))
        finally:
            conn.close()
        return _studio_url(pid, msg=f"Direction for '{stage}' saved")

    @app.post("/studio/<int:pid>/script-words")
    def studio_script_words_save(pid):
        """The target length of this production's script (empty = automatic)."""
        raw = re.sub(r"[^\d]", "", request.form.get("script_words") or "")
        value = int(raw) if raw else 0
        if value and not 100 <= value <= 20000:
            return _studio_url(pid, error="Target words must be 100-20000")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return _studio_url(pid, error="Unknown production")
            try:
                data = json.loads(prod["stage_extras"] or "{}")
            except (ValueError, TypeError):
                data = {}
            data = data if isinstance(data, dict) else {}
            if value:
                data["script_words"] = str(value)
            else:
                data.pop("script_words", None)
            db.update_production(conn, pid, stage_extras=json.dumps(data))
        finally:
            conn.close()
        return _studio_url(pid, msg=(
            f"Script target set to {value} words" if value
            else "Script target back to automatic"))

    @app.post("/studio/<int:pid>/bible/save")
    def studio_bible_save(pid):
        """Optional character / reference bible fed to the shotlist planner."""
        pdir = studio.prod_dir(cfg, pid)
        text = (request.form.get("bible") or "").strip()
        f = request.files.get("bible_file")
        if f and f.filename:
            text = f.read().decode("utf-8", "ignore").strip()
        if not text:
            return _studio_url(pid, error="Nothing to save")
        (pdir / "bible.md").write_text(text + "\n", encoding="utf-8")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.update_production(conn, pid, bible_override=1)
        finally:
            conn.close()
        return _studio_url(pid, msg="Bible saved (this production now "
                                    "overrides the channel bible)")

    @app.post("/studio/<int:pid>/style-bible/use-channel")
    def studio_style_bible_use_channel(pid):
        """Drop a production's style/bible overrides so it follows the live
        channel value again."""
        which = (request.form.get("which") or "both").strip().lower()
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if which in ("style", "both"):
                db.update_production(conn, pid, style_override=0)
            if which in ("bible", "both"):
                db.update_production(conn, pid, bible_override=0)
            conn.commit()
        finally:
            conn.close()
        return _studio_url(pid, msg="Now using the channel value")

    @app.post("/studio/<int:pid>/versions/save")
    def studio_versions_save(pid):
        """Save the current script / direction under a user-chosen name."""
        kind = request.form.get("kind") or ""
        raw_name = (request.form.get("name") or "").strip()
        name = _slugify(raw_name, 40) if raw_name else ""
        stage = request.form.get("stage") or ""
        if kind == "script":
            text = (request.form.get("content") or
                    request.form.get("script") or "").strip()
        elif kind == "direction":
            text = (request.form.get("content") or
                    request.form.get("extra_prompt") or "").strip()
            if stage not in db.STAGES:
                return _studio_url(pid, error="Unknown stage")
        else:
            text = ""
        if kind not in ("script", "direction") or not name or not text:
            return _studio_url(pid,
                               error="A version needs a name and content")
        dest = _version_path(studio.prod_dir(cfg, pid), kind, stage, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        textfiles.write_text(dest, text + "\n")
        return _studio_url(pid, msg=f"Version '{name}' saved")

    @app.post("/studio/<int:pid>/versions/load")
    def studio_versions_load(pid):
        kind = request.form.get("kind") or ""
        raw_name = (request.form.get("name") or "").strip()
        name = _slugify(raw_name, 40) if raw_name else ""
        stage = request.form.get("stage") or ""
        if kind == "direction" and stage not in db.STAGES:
            return _studio_url(pid, error="Unknown stage")
        f = _version_path(studio.prod_dir(cfg, pid), kind, stage, name)
        if kind not in ("script", "direction") or not name or not f.exists():
            return _studio_url(pid, error="Version not found")
        text = textfiles.read_text(f)
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if kind == "script":
                textfiles.write_text(studio.prod_dir(cfg, pid) / "script.md", text)
                from . import script_readiness
                script_readiness.ensure(studio.prod_dir(cfg, pid))
                db.add_step(conn, pid, "script", "manual",
                            detail=f"loaded version '{name}'")
                autorun._advance(cfg, pid, "script")
            else:
                prod = db.get_production(conn, pid)
                try:
                    data = json.loads(prod["stage_extras"] or "{}")
                except (ValueError, TypeError):
                    data = {}
                data = data if isinstance(data, dict) else {}
                data[stage] = text.strip()
                db.update_production(conn, pid, stage_extras=json.dumps(data))
        finally:
            conn.close()
        return _studio_url(pid, msg=f"Loaded version '{name}'")

    @app.post("/studio/<int:pid>/versions/delete")
    def studio_versions_delete(pid):
        kind = request.form.get("kind") or ""
        raw_name = (request.form.get("name") or "").strip()
        name = _slugify(raw_name, 40) if raw_name else ""
        stage = request.form.get("stage") or ""
        f = _version_path(studio.prod_dir(cfg, pid), kind, stage, name)
        if kind in ("script", "direction") and name and f.exists():
            f.unlink()
            return _studio_url(pid, msg=f"Version '{name}' deleted")
        return _studio_url(pid, error="Version not found")

    def _drop_rejected_script(pid: int, pdir: Path) -> str:
        """Clearing the script versions must also clear what a regenerate
        would otherwise be measured against. The judge's review of the old
        attempts goes, and so does the current script when it is a REJECTED
        result (the run kept its best draft with a warning): left in place,
        the next regenerate rates it as the baseline to beat and asks the
        writer to differ from it - a script the user just threw away. An
        accepted or hand-written script is never touched."""
        (pdir / "versions" / "script" / "review.json").unlink(missing_ok=True)
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            warning = (prod["warning"] or "") if prod else ""
            script = pdir / "script.md"
            if not script.exists() or not warning.startswith(
                    ("script gate failed", "regenerate did not beat")):
                return ""
            script.unlink()
            db.update_production(conn, pid, warning="")
            db.delete_steps(conn, pid, ["script"])
            conn.commit()
        finally:
            conn.close()
        return " and the rejected script"

    @app.post("/studio/<int:pid>/versions/clear")
    def studio_versions_clear(pid):
        """Delete every saved version of one kind (script, or one stage's
        direction) in a single click - the same files the list shows."""
        kind = request.form.get("kind") or ""
        stage = request.form.get("stage") or ""
        if kind not in ("script", "direction"):
            return _studio_url(pid, error="Unknown version type")
        if kind == "direction" and stage not in db.STAGES:
            return _studio_url(pid, error="Unknown stage")
        pdir = studio.prod_dir(cfg, pid)
        names = _version_names(pdir, kind, stage or None)
        for name in names:
            _version_path(pdir, kind, stage, name).unlink(missing_ok=True)
        dropped = ""
        if kind == "script":
            dropped = _drop_rejected_script(pid, pdir)
        if not names and not dropped:
            return _studio_url(pid, error="No saved versions to clear")
        return _studio_url(
            pid, msg=f"Cleared {len(names)} saved version(s){dropped}")

    @app.post("/studio/<int:pid>/scenes/generate")
    def studio_scenes_generate(pid):
        """Explainer productions: writer drafts plan.json, the code checks it,
        the judge reviews it (web chat sites only - there is no API route for scene plans)."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        if not studio.find_srt(studio.prod_dir(cfg, pid)):
            return _studio_url(pid, error="Generate the subtitles first")
        transport = "webchat"
        provider = None
        writer = (request.form.get("writer") or "").strip() or None
        judge = (request.form.get("judge") or "").strip() or None
        from . import webchat as _wc
        for site in (writer, judge):
            if site and site not in _wc.SITES:
                return _studio_url(pid, error="Unknown chat site")
        chat_options = _chat_options(request.form) if request.form.get("zai_model") else None
        start = (request.form.get("start") or "auto").strip()
        if start not in ("auto", "continue", "revise_active", "fresh"):
            return _studio_url(pid, error="Unknown start mode")
        _job = sjob._real()

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(
                cfg, pid, "shots", {
                    "provider": provider, "transport": transport,
                    "writer": writer, "judge": judge, "chat_options": chat_options, "start": start,
                    "log": sjob.log.append,
                    "cancel": (lambda _j=_job: _j.cancel)}))

        sjob.start(worker, "explainer scene plan")
        return _studio_url(pid, msg="Scene plan started - the job log shows each round")

    @app.post("/studio/<int:pid>/scenes/save")
    def studio_scenes_save(pid):
        """Save a hand-edited plan.json from the Plan box. It must be valid JSON with scenes and pass the
        same code checks as a written plan (soft advice is allowed); the previous plan is kept as
        plan_before_edit.json and the edit is recorded in plan_audit.jsonl."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        pdir = studio.prod_dir(cfg, pid)
        raw = request.form.get("plan") or ""
        try:
            plan = json.loads(raw)
        except ValueError as exc:
            return _studio_url(pid, error=f"Not saved - this is not valid JSON ({str(exc)[:100]})")
        if not isinstance(plan, dict) or not isinstance(plan.get("scenes"), list) or not plan["scenes"]:
            return _studio_url(pid, error='Not saved - the plan needs a "scenes" list.')
        srt = studio.find_srt(pdir)
        if not srt:
            return _studio_url(pid, error="Not saved - generate the subtitles first.")
        from . import explainer_storyboard as _sbe, scene_plan_state as _sps
        from .video.explainer import validate as _ev
        cues = studio.parse_srt_cues(Path(srt).read_text(encoding="utf-8-sig"))
        if not cues:
            return _studio_url(pid, error="Not saved - the subtitles are empty.")
        hard, advice = _sbe.faults(plan, cues, studio._srt_seconds(cues[-1]["end"]), _ev.project_look(str(pdir)))
        if hard:
            return _studio_url(pid, error="Not saved - " + "; ".join(hard)[:400])
        _sbe.save(pdir, plan)
        _sps.audit(pdir, "manual_edit", scenes=len(plan["scenes"]), plan_digest=_sps.plan_digest(plan))
        note = (" Note: " + "; ".join(advice)[:300]) if advice else ""
        return _studio_url(pid, msg=f"Plan saved ({len(plan['scenes'])} scenes). "
                           "The previous plan is kept as plan_before_edit.json." + note)

    @app.post("/studio/<int:pid>/scenes/accept")
    def studio_scenes_accept(pid):
        """Manually accept the saved scene-plan draft (recorded as a user override, never as the
        judge's approval)."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        from . import explainer_scenes as _xs
        try:
            _xs.accept_candidate(cfg, pid, request.form.get("ack") == "yes",
                                 (request.form.get("digest") or "").strip() or None)
        except _xs.AcceptError as exc:
            return _studio_url(pid, error=str(exc))
        except RuntimeError as exc:
            return _studio_url(pid, error=str(exc))
        return _studio_url(pid, msg="Draft accepted manually - the plan is labelled 'Manually accepted', "
                                    "not judge-approved. A backup and an audit line were saved.")

    @app.get("/studio/<int:pid>/scenes/candidate.json")
    def studio_scenes_candidate(pid):
        path = studio.prod_dir(cfg, pid) / "plan_candidate.json"
        if not path.is_file():
            abort(404)
        resp = make_response(path.read_text(encoding="utf-8"))
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        return resp

    @app.post("/studio/<int:pid>/explainer/stop")
    def studio_explainer_stop(pid):
        """Stop the running explainer job: the scene plan (after the current chat reply or
        round, plan.json stays as it was) or a video render (the scene being drawn is
        abandoned, finished scene clips are kept for the next render)."""
        kind = str(sjob.kind or "")
        if not sjob.running or not kind.startswith("explainer"):
            return _studio_url(pid, error="No explainer job is running")
        sjob.cancel = True
        if kind.startswith("explainer scene plan"):
            return _studio_url(pid, msg="Stopping the scene plan after the current reply - "
                                        "the saved plan.json is not changed")
        return _studio_url(pid, msg="Stopping the render - scenes already drawn are kept "
                                    "and reused next time")

    @app.post("/studio/<int:pid>/shotlist/generate")
    def studio_shotlist_generate(pid):
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        if autorun.explainer_production(cfg, pid):
            return _studio_url(pid, error="This explainer channel uses a scene plan. Use Write scene plan instead.")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/studio?error=Unknown+production")
            # seed from the channel first: a bible/style filled in AFTER the
            # production was created must still reach it (the old pre-check
            # errored before that seeding could ever run)
            studio.seed_production(cfg, conn, prod)
        finally:
            conn.close()
        # the manifest-authoring brief's bible gate: the LLM refuses to plan
        # without a reference bible, so require it up front
        if not studio.find_bible(studio.prod_dir(cfg, pid)):
            return _studio_url(
                pid,
                error="The planning brief requires a character/reference "
                      "bible - write or upload one below first")
        provider = autorun._stage_provider(
            cfg, pid, "shots",
            override=(request.form.get("provider") or "").strip() or None)
        _remember_stage_provider(cfg, pid, "shots", provider)

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(
                cfg, pid, "shots", {"provider": provider}))

        sjob.start(worker, "shotlist planning")
        return _studio_url(pid, msg="Shotlist planning started")

    @app.post("/studio/<int:pid>/external-prompt")
    def studio_external_prompt(pid):
        """Build a copy-paste prompt for running a stage in an external LLM
        (see external_prompts.py). Returns JSON; never calls an LLM."""
        kind = request.form.get("kind") or ""
        title = request.form.get("title") or ""
        mode = request.form.get("mode") or "auto"
        if mode not in ("auto", "inline", "files"):
            mode = "auto"
        if kind == "save_notes":
            try:
                n = external_prompts.save_notes(
                    cfg, pid, request.form.get("notes") or "")
            except external_prompts.PromptError as exc:
                return jsonify({"error": str(exc)}), 400
            return jsonify({"saved": n, "message":
                            f"Saved {n} words as the research notes"})

        local_note = [""]

        def build(files):
            """(text, local_faults) with `files` None (inline) or a list."""
            if kind == "style":
                return external_prompts.style_extraction_prompt(
                    cfg, pid, title), None
            if kind == "notes":
                return external_prompts.notes_extraction_prompt(
                    cfg, pid, title), None
            if kind in ("script_writer", "script_judge"):
                style = request.form.get("style")
                notes = request.form.get("notes")
                style = style if (style or "").strip() else None
                notes = notes if (notes or "").strip() else None
                try:
                    words = int(request.form.get("words") or 0) or None
                except ValueError:
                    words = None
                if kind == "script_writer":
                    return external_prompts.script_writer_prompt(
                        cfg, pid, title, words, style, notes, files), None
                script = request.form.get("script") or ""
                text = external_prompts.script_judge_prompt(
                    cfg, pid, script, title, style, notes, words, files)
                return text, None

            if kind == "storyboard_judge":
                return external_prompts.storyboard_judge_prompt(cfg, pid, files)
            if kind == "storyboard":
                from . import webstages
                try:
                    return webstages.storyboard_prompt_text(cfg, pid), None
                except KeyError as exc:
                    raise external_prompts.PromptError(
                        f"Could not build the storyboard prompt ({exc})")
            if kind == "shot_planner":
                return external_prompts.shotlist_planner_prompt(
                    cfg, pid, files), None
            if kind == "shot_judge":
                return external_prompts.shotlist_judge_prompt(
                    cfg, pid, request.form.get("shotlist") or "", files)
            raise KeyError(kind)

        try:
            files = [] if mode == "files" else None
            text, local_faults = build(files)
            if mode == "auto" and len(text) > external_prompts.AUTO_FILES_CHARS:
                files = []
                text, local_faults = build(files)
        except KeyError:
            return jsonify({"error": "Unknown prompt kind"}), 400
        except external_prompts.PromptError as exc:
            return jsonify({"error": str(exc)}), 400
        out = {"prompt": text, "chars": len(text),
               "files": [{"name": f["name"], "text": f["text"],
                          "about": f["about"]} for f in (files or [])]}
        if local_faults is not None:
            out["local_faults"] = local_faults
            out["local_note"] = local_note[0]
        return jsonify(out)

    @app.post("/studio/<int:pid>/webchat/<stage>")
    def studio_webchat_run(pid, stage):
        """Run the script or shotlist stage in web chats (webstages.py): a
        writer chat and a judge chat, the judge's feedback going back to the
        writer. Uses the external-LLM prompts; the API loop is not involved."""
        if stage not in ("script", "shots", "elements", "beats", "lean-shots",
                         "storyboard", "storyboard-prompts", "plan2"):
            return _studio_url(pid, error="Unknown web-chat stage")
        redirected_to_storyboard = False
        if stage in ("shots", "beats") and request.form.get("ignore_storyboard") != "on":
            # A storyboard exists: it decides what each shot shows, so the shotlist
            # is written from it (or not at all until it is approved).
            _sb = storyboard_mod.load(studio.prod_dir(cfg, pid))
            if _sb and _sb.get("rows"):
                if not _sb.get("approved"):
                    return _studio_url(pid, error="This production has a storyboard that is "
                                       "not approved yet. Review and approve it first, or "
                                       "tick 'Ignore the storyboard' to run without it.")
                stage = "storyboard-prompts"
                redirected_to_storyboard = True
        if stage == "storyboard-prompts":
            _sb = storyboard_mod.load(studio.prod_dir(cfg, pid))
            if not _sb or not _sb.get("approved"):
                return _studio_url(pid, error="Approve the storyboard first")
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        from . import webchat, webstages
        writer = (request.form.get("writer") or "zai").strip()
        judge = (request.form.get("judge") or "deepseek").strip()
        if writer not in webchat.SITES or judge not in webchat.SITES:
            return _studio_url(pid, error="Unknown chat site")
        if (((stage == "beats" and request.form.get("quality_judge") == "on")
             or (stage == "storyboard-prompts" and request.form.get("prompt_judge") == "on"))
                and writer == judge):
            return _studio_url(pid, error="Choose a different chat site/account for the judge")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return redirect("/studio?error=Unknown+production")
        finally:
            conn.close()
        log = sjob.log.append
        run = {"script": webstages.script_job, "elements": webstages.elements_job,
               "beats": webstages.beats_job, "lean-shots": webstages.lean_shots_job,
               "storyboard": webstages.storyboard_job,
               "storyboard-prompts": webstages.storyboard_prompts_job,
               "plan2": webstages.plan2_job
               }.get(stage, webstages.shotlist_job)

        job = sjob._real()
        log = sjob.log.append
        options = _chat_options(request.form)

        if stage == "beats":
            options["beats_quality_judge"] = request.form.get("quality_judge") == "on"
            options["beats_same_chats"] = request.form.get("same_chats") == "on"
        if stage in ("storyboard", "storyboard-prompts", "plan2", "lean-shots"):
            options["beats_same_chats"] = request.form.get("same_chats") == "on"
        if stage == "storyboard-prompts":
            # an independent review of the finished prompts (who does what, ownership,
            # continuity); an unusable verdict holds the candidate and keeps shotlist.json
            options["prompt_judge"] = request.form.get("prompt_judge") == "on"

        resume = (stage != "script"
                  and request.form.get("resume_plan") == "on")
        same_chats = request.form.get("same_chats") == "on"

        def worker():
            if stage in ("script", "elements", "beats", "lean-shots", "storyboard",
                         "storyboard-prompts", "plan2"):
                run(cfg, pid, writer, judge, log, lambda: job.cancel,
                    options)
            else:
                run(cfg, pid, writer, judge, log, lambda: job.cancel,
                    options, resume, same_chats)

        label = {"script": "script", "elements": "elements", "beats": "beats",
                 "lean-shots": "lean shots (no brief)",
                 "storyboard": "storyboard",
                 "storyboard-prompts": "prompts from the storyboard",
                 "plan2": "plan v2 (shotlist without a manifest)"}.get(stage, "shotlist")
        sjob.start(worker, f"{label} in web chat ({writer} writes, "
                           f"{judge} judges)")
        return _studio_url(pid, msg=f"Web-chat {label} run started - a "
                                    f"browser window will open"
                                    + (" (the shotlist is written from your approved "
                                       "storyboard)" if redirected_to_storyboard else ""))

    @app.post("/studio/<int:pid>/human-review")
    def studio_human_review(pid):
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        writer = (request.form.get("writer") or "claude").strip()
        reviewer = (request.form.get("judge") or "chatgpt").strip()
        if writer not in webchat.SITES or reviewer not in webchat.SITES:
            return _studio_url(pid, error="Choose a configured chat site for both the writer and the judge (Settings > web chats)")
        if writer == reviewer:
            return _studio_url(pid, error="Choose two different chat sites: each role keeps its own conversation")
        try:
            rounds = int(request.form.get("rounds", "3"))
        except ValueError:
            rounds = 0
        if rounds not in (3, 4, 5):
            return _studio_url(pid, error="Choose 3, 4 or 5 revision rounds")
        conn = db.connect(cfg.db_path)
        try:
            prod = db.get_production(conn, pid)
        finally:
            conn.close()
        if not prod:
            return redirect("/studio?error=Unknown+production")
        script = studio.find_script(studio.prod_dir(cfg, pid))
        if not script or not script.read_text(encoding="utf-8").strip():
            return _studio_url(pid, error="Save a script before starting GPT-Claude script review")
        options = _chat_options(request.form, remember=False)
        job = sjob._real()

        def worker():
            human_review.job(cfg, pid, writer, reviewer, rounds,
                             job.log.append, lambda: job.cancel, options)

        if not sjob.start(worker, f"GPT-Claude script review in web chat ({reviewer} reviews, {writer} revises)"):
            return _studio_url(pid, error="A job is already running")
        return _studio_url(pid, msg="GPT-Claude script review started")

    @app.post("/studio/<int:pid>/human-review/restore")
    def studio_human_review_restore(pid):
        if sjob.running:
            return _studio_url(pid, error="Wait for the active job to finish before restoring.")
        try:
            human_review.restore_original(cfg, pid)
        except (ValueError, OSError) as exc:
            return _studio_url(pid, error=str(exc))
        return _studio_url(pid, msg="Original script restored; the reviewed version is kept in the run folder")

    @app.get("/studio/<int:pid>/export")
    def studio_export(pid):
        """One zip with the production's text, plans and settings (no images)."""
        try:
            blob, name = prodtransfer.export_production(
                cfg, pid, audio=bool(request.args.get("audio")),
                refs=bool(request.args.get("refs")))
        except prodtransfer.TransferError as e:
            return _studio_url(pid, error=str(e))
        return send_file(io.BytesIO(blob), mimetype="application/zip",
                         as_attachment=True, download_name=name)

    @app.post("/studio/import")
    def studio_import():
        """Create a new production from an export zip."""
        f = request.files.get("export_file")
        if f is None or not f.filename:
            return redirect("/in-production?error=Choose+an+export+file+first")
        own = (request.form.get("own_channel_id") or "").strip() or None
        title = (request.form.get("title") or "").strip() or None
        try:
            pid = prodtransfer.import_production(cfg, f.read(), own, title)
        except (prodtransfer.TransferError, RuntimeError) as e:
            return redirect("/in-production?" + urlencode({"error": str(e)[:200]}))
        return _studio_url(pid, msg="Imported. Images are not part of an export - "
                                    "the image stages will make them again.")

    @app.post("/studio/<int:pid>/migrate-layout")
    def studio_migrate_layout(pid):
        """Move an old production's loose files into the grouped folders."""
        if sjob.running:
            return _studio_url(pid, error="A job is running - tidy the folder when it has finished")
        pdir = studio.prod_dir(cfg, pid)
        try:
            done = prodfiles.migrate(pdir)
        except OSError as e:
            return _studio_url(pid, error=f"Could not tidy the folder: {e}")
        if not done:
            return _studio_url(pid, msg="The folder is already tidy")
        return _studio_url(pid, msg=f"Folder tidied ({len(done)} change(s)): " + "; ".join(done[:6])
                           + ("; ..." if len(done) > 6 else ""))

    @app.post("/studio/migrate-all")
    def studio_migrate_all():
        """The same tidy-up for every production whose folder is on disk."""
        if sjob.running:
            return redirect("/in-production?error=A+job+is+running+-+try+again+when+it+has+finished")
        conn = db.connect(cfg.db_path)
        try:
            ids = [r["id"] for r in db.list_productions(conn)]
        finally:
            conn.close()
        tidied = failed = 0
        for pid in ids:
            try:
                pdir = studio.prod_dir(cfg, pid)
                if pdir.is_dir() and prodfiles.needs_migration(pdir):
                    prodfiles.migrate(pdir)
                    tidied += 1
            except OSError:
                failed += 1
        text = f"Tidied {tidied} production folder(s)" + (f"; {failed} could not be changed" if failed else "")
        return redirect("/in-production?" + urlencode({"msg": text}))

    @app.post("/studio/<int:pid>/webchat-stop")
    def studio_webchat_stop(pid):
        """Stop a web-chat run after its current round (the loop has no round
        limit: it runs until the judge passes the work, or you stop it)."""
        if not sjob.running or "web chat" not in str(sjob.kind or ""):
            return _studio_url(pid, error="No web-chat run is going")
        sjob.cancel = True
        if any(label in str(sjob.kind or "") for label in ("Human-language review", "GPT-Claude script review")):
            return _studio_url(pid, msg="Stopping GPT-Claude review after the current reply; drafts are kept and the saved script stays unchanged")
        if "shotlist" not in str(sjob.kind or ""):
            return _studio_url(pid, msg="Stopping after the current chat reply - "
                                        "your saved shotlist is not changed")
        return _studio_url(pid, msg="Stopping after the current round - the "
                                    "best result so far will be saved")

    @app.get("/studio/<int:pid>/shotlist/audit")
    def studio_shotlist_audit(pid):
        from . import shot_audit
        pdir = studio.prod_dir(cfg, pid)
        try:
            res = shot_audit.audit_production(pdir)
            return jsonify({"ok": True, **res})
        except FileNotFoundError:
            return jsonify({"ok": False, "error": "No saved shotlist.json yet. Save the shotlist first."}), 404
        except ValueError as e:
            return jsonify({"ok": False, "error": f"Could not parse shotlist.json: {e}"}), 400

    @app.post("/studio/<int:pid>/shotlist/save")
    def studio_shotlist_save(pid):
        pdir = studio.prod_dir(cfg, pid)
        text = textfiles.normalize_newlines(request.form.get("shotlist") or "").strip()
        if not text:
            return _studio_url(pid, error="Nothing to save")
        try:
            data = json.loads(text)
        except ValueError as exc:
            return _studio_url(
                pid, error=f"Invalid JSON: {quote(str(exc)[:120])}")
        current = pdir / "shotlist.json"
        # a page older than the file must not overwrite it
        seen = request.form.get("base_version", "")
        if seen != _file_version(current):
            return _studio_url(
                pid, error="shotlist.json changed after this page was loaded (a stage ran or "
                "it was saved elsewhere). Nothing was saved: reload the page and make the "
                "edit again.")
        # the same checks the app's own prompt writer must pass, against the approved
        # storyboard (a hand edit or an external LLM's shotlist does not skip them)
        found = storyboard_mod.shotlist_context_faults(
            storyboard_mod.load(pdir) or {}, data)
        if found and request.form.get("accept_faults") != "1":
            return _studio_url(
                pid, error=(f"Not saved: {len(found)} problem(s) against the approved "
                            f"storyboard: " + " | ".join(found[:6])
                            + (" ..." if len(found) > 6 else "")
                            + ". Fix them, or tick 'Save even if the checks fail'.")[:1500])
        if current.is_file() and current.read_text(encoding="utf-8", errors="replace") != text + "\n":
            shutil.copyfile(current, pdir / f"shotlist_before_save_{time.strftime('%Y%m%d_%H%M%S')}.json")
        textfiles.write_text(pdir / "shotlist.json", text + "\n")
        # Saved, but not accepted as the finished stage while a narration cue
        # has no shot (a plan cut off at cue 460 of 521 looks complete).
        gap = autorun.coverage_gap(pdir)
        if gap:
            return _studio_url(pid, error="Shotlist saved but NOT accepted: "
                               + gap)
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.add_step(conn, pid, "shots", "manual",
                        detail=f"edited shotlist "
                               f"({len(data.get('images', []))} image(s))")
            autorun._advance(cfg, pid, "shots")
        finally:
            conn.close()
        return _studio_url(pid, msg="Shotlist saved")

    @app.get("/studio/<int:pid>/director/scorecard")
    def studio_director_scorecard(pid):
        """Return the live Flow Director pre-flight scorecard as JSON."""
        from .director import policy as _dp, gates as _dg, bible_pass as _db_p
        pdir = studio.prod_dir(cfg, pid)
        sl_path = pdir / "shotlist.json"
        srt_path = pdir / "subtitles.srt"
        if not sl_path.is_file() or not srt_path.is_file():
            return jsonify({"ok": False, "error": "Needs shotlist.json and subtitles.srt"})
        conn = db.connect(cfg.db_path)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return jsonify({"ok": False, "error": "Production not found"}), 404
            pol = _dp.from_production(cfg, conn, prod, pdir)
        finally:
            conn.close()
        try:
            data = json.loads(sl_path.read_text(encoding="utf-8"))
            cues = studio.parse_srt_cues(srt_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            return jsonify({"ok": False, "error": str(exc)})
        sc = _dg.scorecard(data, cues, pol, bible=_db_p.load_bible(pdir))
        return jsonify({"ok": True, "scorecard": sc, "policy": pol.summary_dict()})

    @app.post("/studio/<int:pid>/director/run")
    def studio_director_run(pid):
        """Run the unified Flow Director pipeline (Pass 1 Bible -> Pass 2 SRT Breakdown -> Compile -> 18 Gates)."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        transport_kind = (request.form.get("transport") or "api").strip().lower()
        provider = (request.form.get("provider") or "").strip() or None
        writer_site = (request.form.get("writer") or "zai").strip()
        pause_after_bible = request.form.get("pause_after_bible") == "1"

        job = sjob._real()
        log = sjob.log.append
        options = _chat_options(request.form)

        def _work():
            from .director import policy as _dp, runner as _dr
            pdir = studio.prod_dir(cfg, pid)
            srt_path = pdir / "subtitles.srt"
            if not srt_path.is_file():
                raise RuntimeError("Generate subtitles first")
            cues = studio.parse_srt_cues(srt_path.read_text(encoding="utf-8-sig"))
            if not cues:
                raise RuntimeError("subtitles.srt contains no cues")
            conn = db.connect(cfg.db_path)
            try:
                prod = db.get_production(conn, pid)
                if not prod:
                    raise RuntimeError("Production not found")
                studio.seed_production(cfg, conn, prod)
                pol = _dp.from_production(cfg, conn, prod, pdir)
                _s, _s2, bible_text, _b2 = autorun.style_bible(cfg, conn, prod, pdir)
            finally:
                conn.close()

            if transport_kind == "webchat":
                with webstages.web_transport(cfg, log, options) as t:
                    t.set_stop(lambda: job.cancel)
                    log(f"settings: {t.options}")

                    def _ask_wc(step_name, prompt_text):
                        return t.ask(writer_site, prompt_text, new_chat=(step_name == "bible_r1"))

                    try:
                        res = _dr.run_director(
                            pdir, cues, pol, _ask_wc,
                            existing_bible_text=bible_text or "",
                            pause_after_bible=pause_after_bible,
                            log=log,
                        )
                    finally:
                        webstages.save_chats(cfg, pid, t)
            else:
                def _ask_api(step_name, prompt_text):
                    return studio.llm_generate(
                        cfg, prompt_text, provider=provider, temperature=0.4
                    )

                res = _dr.run_director(
                    pdir, cues, pol, _ask_api,
                    existing_bible_text=bible_text or "",
                    pause_after_bible=pause_after_bible,
                    log=log,
                )

            if pause_after_bible and res.scorecard.get("paused_after") == "bible":
                if res.ok:
                    log("Paused after Production Bible for review: production_bible.json saved.")
                else:
                    log(f"Production Bible failed validation ({len(res.faults)} fault(s)) — "
                        "saved as production_bible_failed.json (not accepted).")
                return

            if not res.ok:
                # NEVER overwrite the active shotlist with a failed/rejected plan.
                cand = pdir / "shotlist_director_failed.json"
                cand.write_text(
                    json.dumps(res.shotlist, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                (pdir / "director_faults.json").write_text(
                    json.dumps({"faults": res.faults, "scorecard": res.scorecard}, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                conn = db.connect(cfg.db_path)
                db.init_db(conn)
                try:
                    db.add_step(
                        conn, pid, "shots", f"director-{transport_kind}-failed",
                        detail=f"Flow Director rejected ({len(res.faults)} fault(s)) — active shotlist.json kept",
                    )
                finally:
                    conn.close()
                log(f"Flow Director REJECTED ({len(res.faults)} fault(s)): "
                    "saved candidate to shotlist_director_failed.json; active shotlist.json unchanged.")
                return

            # Backup existing shotlist.json before writing the accepted compiled plan
            cur = pdir / "shotlist.json"
            if cur.is_file():
                backup = pdir / f"shotlist_before_director_{time.strftime('%Y%m%d_%H%M%S')}.json"
                shutil.copyfile(cur, backup)
            cur.write_text(
                json.dumps(res.shotlist, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            try:
                db.add_step(
                    conn, pid, "shots", f"director-{transport_kind}",
                    detail=f"Flow Director: {res.scorecard['shots']} shots, "
                           f"max {res.scorecard['max_total_chars']}/{res.scorecard['flow_limit']} chars, ok",
                )
                autorun._advance(cfg, pid, "shots")
            finally:
                conn.close()

        sjob.start(_work, f"Flow Director ({transport_kind})")
        return _studio_url(pid, msg="Flow Director started")

    @app.post("/studio/<int:pid>/director/audit/requeue")
    def studio_director_audit_requeue(pid):
        """Move visually flagged images aside so FlowBatch re-renders only those cards."""
        from .director import visual_audit as _va
        files = [f.strip() for f in request.form.getlist("flag_file") if f.strip()]
        if not files:
            return _studio_url(pid, error="Tick at least one image to regenerate")
        pdir = studio.prod_dir(cfg, pid)
        res = _va.queue_regeneration(pdir, files)
        return _studio_url(
            pid,
            msg=f"Queued {len(res['moved'])} image(s) for regeneration "
                f"(moved to images_rejected/). Run Render images to regenerate them.",
        )

    @app.post("/studio/<int:pid>/plan2/adopt")
    def studio_plan2_adopt(pid):
        """Use the finished plan v2 (plan_v2\\shotlist.json) as this production's shotlist.json.
        Only on your click; the shotlist it replaces is kept; the same checks as a saved edit."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        pdir = studio.prod_dir(cfg, pid)
        src = pdir / "plan_v2" / "shotlist.json"
        if not src.is_file():
            return _studio_url(pid, error="No plan v2 shotlist yet: run Plan v2 first")
        try:
            text = src.read_text(encoding="utf-8")
            data = json.loads(text)
            srt = pdir / "subtitles.srt"
            cues = studio.parse_srt_cues(srt.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            return _studio_url(pid, error=f"Could not read plan v2 or the subtitles: {exc}")
        faults = studio.shotlist_structural_faults(data, len(cues))
        if faults:
            return _studio_url(pid, error=("Plan v2 does not pass the shotlist checks, so shotlist.json "
                                           "was not changed: " + " | ".join(faults[:6]))[:1500])
        # the same checks a saved edit must pass, against the approved storyboard (when there is
        # one): plan v2 does not skip them
        found = storyboard_mod.shotlist_context_faults(storyboard_mod.load(pdir) or {}, data)
        if found and request.form.get("accept_faults") != "1":
            return _studio_url(
                pid, error=(f"Plan v2 was not adopted: {len(found)} problem(s) against the approved "
                            f"storyboard: " + " | ".join(found[:6]) + (" ..." if len(found) > 6 else "")
                            + ". shotlist.json was not changed. Fix them, or tick 'Use it even if "
                            "the checks fail'.")[:1500])
        current = pdir / "shotlist.json"
        stale = []
        try:
            from .plan2 import stale as _plan2_stale
            old = json.loads(current.read_text(encoding="utf-8")) if current.is_file() else None
            stale = _plan2_stale.stale_images(old, data, pdir / "images", pdir / "flow_images")
        except (OSError, ValueError):
            stale = []
        if current.is_file() and current.read_text(encoding="utf-8", errors="replace") != text:
            shutil.copyfile(current, pdir / f"shotlist_before_plan2_{time.strftime('%Y%m%d_%H%M%S')}.json")
        textfiles.write_text(current, text if text.endswith("\n") else text + "\n")
        gap = autorun.coverage_gap(pdir)
        if gap:
            return _studio_url(pid, error="Plan v2 copied to shotlist.json but NOT accepted: " + gap)
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.add_step(conn, pid, "shots", "manual",
                        detail=f"plan v2 adopted ({len(data.get('images', []))} image(s))")
            autorun._advance(cfg, pid, "shots")
        finally:
            conn.close()
        note = ""
        if stale:
            (pdir / "plan_v2" / "stale_images.txt").write_text("\n".join(stale) + "\n", encoding="utf-8")
            note = (f". {len(stale)} existing image(s) belong to shots whose prompt, refs or style changed "
                    f"(listed in plan_v2\\stale_images.txt). The images stage skips files that exist "
                    f"(in images and flow_images), so delete those you want drawn again")
        return _studio_url(pid, msg="Plan v2 is now this production's shotlist (the old one was kept)" + note)

    def _images_params(pid, form):
        """mode/engine/upscale/channel for the images stage, from a form (the
        Render images button) or the production's settings (form = {})."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            eff = settings.for_production(conn, db.get_production(conn, pid))
        finally:
            conn.close()
        mode = form.get("render_mode") or eff["render_mode"]
        if mode not in ("api", "flow"):
            mode = "api"
        engine = (form.get("engine") or eff["engine"] or "renderly")
        if engine not in ("renderly", "flowbatch"):
            engine = "renderly"
        engine = studio.effective_engine(engine, mode)
        # Flow native productions default to 0: the stills download at native
        # size and the Flow-native level runs as one local pass afterwards
        try:
            flow_upscale = max(0, min(4, int(form.get("flow_upscale")
                                             or autorun._upscale_for(eff))))
        except ValueError:
            flow_upscale = autorun._upscale_for(eff)
        flow_project_url = (form.get("flow_project_url") or "").strip()
        renderly_channel = None
        if engine == "renderly":
            renderly_channel = studio.resolve_renderly_channel(
                cfg, eff["own_channel"], create=True)
        return {"mode": mode, "engine": engine,
                "flow_upscale": flow_upscale,
                "flow_project_url": flow_project_url,
                "renderly_channel": renderly_channel}, engine

    @app.post("/studio/<int:pid>/refs/run")
    def studio_refs_run(pid):
        """Manual: run ONLY the references stage. It moves the production on
        to the images stage but never starts it - Render images is its own
        button. (Auto Run is a different route and still chains the stages.)"""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        pdir = studio.prepare_project_folder(cfg, pid)
        if not (pdir / "shotlist.json").exists():
            return _studio_url(pid, error="Generate the shotlist first")
        _job = sjob._real()

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(
                cfg, pid, "refs", {
                    "log": sjob.log.append,
                    "cancel": (lambda _j=_job: _j.cancel)}))

        sjob.start(worker, "reference images")
        return _studio_url(pid, msg="Reference images started - run the "
                                    "images stage yourself when they are "
                                    "ready")

    @app.post("/studio/<int:pid>/motion/run")
    def studio_motion_run(pid):
        """Manual: run ONLY the motion clips stage (Flow image-to-video for the
        animated opening). Clips already made are kept; it moves the production
        on to merge but never starts it."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        pdir = studio.prepare_project_folder(cfg, pid)
        if not (pdir / "shotlist.json").exists():
            return _studio_url(pid, error="Generate the shotlist first")
        _job = sjob._real()

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(
                cfg, pid, "motion", {
                    "log": sjob.log.append,
                    "cancel": (lambda _j=_job: _j.cancel)}))

        sjob.start(worker, "motion clips")
        return _studio_url(pid, msg="Motion clips started - a browser window "
                                    "opens; clips already made are kept")

    @app.post("/studio/<int:pid>/images/render")
    def studio_images_render(pid):
        if sjob.running:
            return _studio_url(pid, error="A job is already running")

        pdir = studio.prepare_project_folder(cfg, pid)
        if not (pdir / "shotlist.json").exists():
            return _studio_url(pid, error="Generate the shotlist first")
        gap = autorun.coverage_gap(pdir)
        if gap:
            return _studio_url(pid, error="Not rendering: " + gap)
        base_params, engine = _images_params(pid, request.form)

        _job = sjob._real()   # this channel's slot, read from the worker thread

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(cfg, pid, "images", {
                **base_params,
                "log": sjob.log.append,
                "cancel": (lambda _j=_job: _j.cancel),
            }))

        label = ("FlowBatch" if engine == "flowbatch"
                 else "Renderly API + FlowBatch")
        sjob.start(worker, f"image rendering ({label})")
        return _studio_url(pid, msg=f"Image rendering started ({label})")

    _IMAGE_JOB_KINDS = ("image rendering", "image generation",
                        "gallery recovery", "local upscale", "auto-run")

    @app.post("/studio/<int:pid>/images/stop")
    def studio_images_stop(pid):
        """KILL the running image job from the images stage (render, gallery
        recovery, local upscale, or the auto-run that is on this stage).
        Destructive and final, one mechanism for every engine: the job's
        cancel flag is set FIRST (so the resume loop exits instead of
        pausing and trying again), then the process tree WhisperRadar spawned
        for this production is killed (FlowBatch + its Chrome, or the Renderly
        API ImageGen run). Nothing is retried and nothing is re-rendered;
        images already rendered are kept and a later Render images only
        fills the gaps. The reply says what was actually killed."""
        if not sjob.running or not str(sjob.kind or "").startswith(
                _IMAGE_JOB_KINDS):
            return _studio_url(pid, error="No image job is running")
        sjob.cancel = True
        report = studio.kill_image_batch(studio.prod_dir(cfg, pid))
        if report["nothing_running"]:
            return _studio_url(
                pid, msg="Cancelled - no image process was running (the run "
                         "was between steps or waiting), so nothing needed "
                         "killing. It will not retry.")
        return _studio_url(
            pid, msg="Killed: " + ", ".join(report["killed"])
                     + ". Nothing will retry; rendered images are kept.")

    # one Stop for every running task EXCEPT audio (tts) and subtitles (srt alignment)
    _UNSTOPPABLE_KINDS = ("tts", "srt alignment")
    _KILL_KINDS = ("image rendering", "image generation", "gallery recovery",
                   "local upscale", "reference images", "motion clips")

    @app.post("/studio/<int:pid>/job/stop")
    def studio_job_stop(pid):
        """Stop whatever is running (render, storyboard, shotlist, references,
        motion, export...). Audio and subtitle jobs are left alone. The cancel flag
        is set first; image-engine jobs also have their process tree killed."""
        kind = str(sjob.kind or "")
        if not sjob.running:
            return _studio_url(pid, error="Nothing is running")
        if kind.startswith(_UNSTOPPABLE_KINDS):
            return _studio_url(pid, error=f"'{kind}' cannot be stopped from here")
        if "auto-run" in kind and kind != "auto-run":
            return _studio_url(pid, error="Use the auto-run stop button for this run")
        sjob.cancel = True
        if kind.startswith(_KILL_KINDS) or kind == "auto-run":
            report = studio.kill_image_batch(studio.prod_dir(cfg, pid))
            tail = ("Killed: " + ", ".join(report["killed"]) + "."
                    if report["killed"] else "No process was running; it will not retry.")
            return _studio_url(pid, msg="Stopped. " + tail + " Finished images are kept.")
        if "web chat" in kind or kind.startswith("explainer"):
            return _studio_url(pid, msg="Stopping after the current chat reply or scene; "
                                        "your saved files are not changed.")
        return _studio_url(pid, msg="Stop requested; it ends at the next safe point "
                                    "(finished work is kept).")

    @app.post("/studio/<int:pid>/images/recover")
    def studio_images_recover(pid):
        """Manual only: pull the images a stopped batch already generated in
        Flow out of the project gallery into images\\. Never automatic, never
        generates anything."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        pdir = studio.prepare_project_folder(cfg, pid)
        if not (pdir / "shotlist.json").exists():
            return _studio_url(pid, error="Generate the shotlist first")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            eff = settings.for_production(conn, prod)
        finally:
            conn.close()
        # same resolution the images stage uses (production choice ->
        # channel default -> global)
        mode = autorun._default_render_mode(cfg, prod)
        engine = studio.effective_engine(eff["engine"] or "renderly", mode)
        if engine == "renderly":
            return _studio_url(
                pid, error="The Renderly API has no gallery to recover from "
                           "- its results live in Renderly itself. Use the "
                           "FlowBatch engine (or render mode Flow) instead.")

        def worker():
            autorun.recover_images(cfg, pid, log=sjob.log.append,
                                   cancel=(lambda _j=sjob._real(): _j.cancel))

        label = "FlowBatch"
        sjob.start(worker, f"gallery recovery ({label})")
        return _studio_url(
            pid, msg=f"Gallery recovery started ({label}) - nothing will "
                     f"be generated; check the job log below")

    @app.post("/studio/<int:pid>/images/upscale")
    def studio_images_upscale(pid):
        """Manual: upscale the stills already in images\\ with the LOCAL
        engine - no Flow, no download, no re-render. This is the same pass
        a Flow native production runs at the end of a batch, and it is safe
        to re-run: files already at the tier are skipped."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        pdir = studio.prepare_project_folder(cfg, pid)
        img_dir = pdir / "images"
        if not img_dir.exists() or not any(img_dir.glob("*.png")):
            return _studio_url(pid, error="No rendered images to upscale yet")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            eff = settings.for_production(conn, db.get_production(conn, pid))
        finally:
            conn.close()
        tier = autorun.manual_upscale_tier(eff)
        if tier == "off":
            return _studio_url(
                pid, error="No upscale level is set - pick one under Render "
                           "resolution: Flow native (My Channels or Settings), "
                           "or set an upscale tier first")

        def worker():
            autorun.upscale_images(cfg, pid, log=sjob.log.append,
                                   cancel=(lambda _j=sjob._real(): _j.cancel))

        sjob.start(worker, f"local upscale ({tier})")
        return _studio_url(
            pid, msg="Local upscale started - nothing is downloaded or "
                     "re-rendered; check the job log below")

    @app.post("/studio/<int:pid>/stage/done")
    def studio_stage_done(pid):
        """Human override: mark the current stage done even if automation failed."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            if not prod:
                return redirect("/studio?error=Unknown+production")
            stage = prod["stage"]
            if stage in db.latest_steps(conn, pid):
                return _studio_url(pid, error="Stage is already done")
            db.add_step(conn, pid, stage, "manual",
                        detail="marked done by human override")
            autorun._advance(cfg, pid, stage)
        finally:
            conn.close()
        return _studio_url(pid, msg=f"{stage} marked done")

    @app.post("/studio/<int:pid>/video/render")
    def studio_video_render(pid):
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        pdir = studio.prepare_project_folder(cfg, pid)
        explainer = autorun.explainer_production(cfg, pid)
        if not studio.find_audio(pdir) or not studio.find_srt(pdir) \
                or (not explainer and not studio.find_images(pid_dir=pdir)):
            return _studio_url(
                pid, error=("Need audio and subtitles first" if explainer
                            else "Need audio, subtitles and images first"))
        # render even with opening clips missing (the stills fill the gaps)?
        # an explicit user choice from the merge panel's second button.
        with_stills = request.form.get("render_with_stills") == "1"
        gap = (None if explainer else
               autorun._merge_pause_reason(cfg, pid, with_stills=with_stills))
        if gap and with_stills:
            # with_stills only bypasses the clip gate; images still block
            return _studio_url(pid, error="Cannot render: " + gap)
        _job = sjob._real()
        draft = explainer and request.form.get("draft") == "1"

        def draft_worker():
            from .video.explainer import render as xrender
            from .video.explainer.validate import ExplainerError

            class _Cancel:
                def is_set(self_, _j=_job):
                    return bool(_j.cancel)
            try:
                xrender.render_video(str(pdir), audio=str(studio.find_audio(pdir)), final=False,
                                     draft=True, log=sjob.log.append, cancel=_Cancel())
            except ExplainerError as exc:
                raise RuntimeError("explainer: " + " | ".join(exc.errors[:6])) from None

        if draft:
            sjob.start(draft_worker, "explainer draft (half size, out/preview.mp4)")
            return _studio_url(pid, msg="Drawing a half-size draft; it is saved as out/preview.mp4 "
                                         "and does not replace the finished video.")

        def worker():
            # the merge itself renders any missing images first
            autorun.raise_result(autorun.run_stage_and_advance(
                cfg, pid, "merge", {
                    "mode": "cli", "log": sjob.log.append,
                    "cancel": (lambda _j=_job: _j.cancel),
                    "with_stills": with_stills}))

        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            # the production's own channel may override the global target
            eff = settings.for_production(conn, db.get_production(conn, pid))
            target = eff["render_target"]
        finally:
            conn.close()
        label = studio.RENDER_TARGET_LABELS[target]
        if explainer:
            sjob.start(worker, "explainer video (drawing the scenes)")
            return _studio_url(
                pid, msg="Explainer render started - the job log shows each "
                         "scene as it is drawn")
        if gap:
            sjob.start(worker, f"image rendering (missing images), then "
                               f"{label} export")
            return _studio_url(
                pid, msg="Images are missing - rendering them first, then "
                         f"the {label} export")
        if with_stills:
            sjob.start(worker, f"{label} export (stills stand in "
                               f"for the missing clips)")
            return _studio_url(pid, msg=f"{label} export "
                                        f"started (stills stand in for the "
                                        f"missing clips)")
        sjob.start(worker, f"{label} export (ImgToVideo)")
        return _studio_url(pid, msg=f"{label} export started")

    @app.post("/studio/<int:pid>/video/render_final")
    def studio_video_render_final(pid):
        """Full-size finished video for a normal channel (out/final/final.mp4),
        at the channel's / general Render resolution. This is the only video
        render for a normal channel (no preview); the NLE export is not touched."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        if autorun.explainer_production(cfg, pid):
            return _studio_url(pid, error="An explainer video is already rendered full size - "
                                          "use 'Render explainer video'.")
        pdir = studio.prepare_project_folder(cfg, pid)
        if not studio.find_audio(pdir) or not studio.find_srt(pdir) \
                or not studio.find_images(pid_dir=pdir):
            return _studio_url(pid, error="Need audio, subtitles and images first")
        _job = sjob._real()

        class _Cancel:
            def is_set(self_, _j=_job):
                return bool(_j.cancel)

        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            eff = settings.for_production(conn, db.get_production(conn, pid))
        finally:
            conn.close()
        size = studio.RENDER_RESOLUTION_LABELS.get(
            str(eff.get("render_resolution") or "").lower(), "the channel's size")

        def worker():
            # simple mode: the stills are at Flow's size - upscale them once now
            autorun.upscale_before_render(cfg, pid, pdir, log=sjob.log.append,
                                          cancel=lambda: bool(_job.cancel))
            studio.run_final_render(cfg, pdir, animate=bool(eff.get("animate_enabled")),
                                    window_seconds=eff.get("animate_seconds"),
                                    log=sjob.log.append, cancel=_Cancel())

        sjob.start(worker, f"final video ({size})")
        return _studio_url(pid, msg=f"Final render started at {size}; the job log shows progress. "
                                    "The project export is unchanged.")

    @app.post("/studio/<int:pid>/images/upload")
    def studio_images_upload(pid):
        files = [f for f in request.files.getlist("image_files") if f.filename]
        if not files:
            return _studio_url(pid, error="No images selected")
        img_dir = studio.prod_dir(cfg, pid) / "images"
        img_dir.mkdir(parents=True, exist_ok=True)
        saved = 0
        for f in files:
            ext = Path(f.filename).suffix.lower() or ".jpg"
            if ext not in studio.IMAGE_EXTS:
                continue
            _save_upload(f, img_dir / f"{_slugify(Path(f.filename).stem)}{ext}")
            saved += 1
        if not saved:
            return redirect(f"/studio/{pid}?error=No+supported+image+files")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.add_step(conn, pid, "images", "manual", detail=f"{saved} image(s)")
            autorun._advance(cfg, pid, "images")
        finally:
            conn.close()
        return _studio_url(pid, msg=f"{saved} image(s) uploaded")

    @app.post("/studio/<int:pid>/images/generate")
    def studio_images_generate(pid):
        if not cfg.studio_imagegen_command:
            return _studio_url(pid, error="No imagegen_command in config.yaml")
        if sjob.running:
            return _studio_url(pid, error="A job is already running")

        def worker():
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            try:
                pdir = studio.prod_dir(cfg, pid)
                prompts = studio.find_prompts(pdir)
                if not prompts:
                    raise RuntimeError("Generate image prompts first")
                img_dir = pdir / "images"
                img_dir.mkdir(parents=True, exist_ok=True)
                before = {p.name for p in img_dir.iterdir()}
                studio.run_hook(cfg.studio_imagegen_command,
                                {"prompts": prompts, "outdir": img_dir})
                new = [p.name for p in img_dir.iterdir() if p.name not in before]
                if not new:
                    raise RuntimeError("imagegen produced no images")
                db.add_step(conn, pid, "images", "auto",
                            detail=f"{len(new)} image(s) rendered")
            finally:
                conn.close()

        sjob.start(worker, "image generation")
        return _studio_url(pid, msg="Image rendering started")

    @app.get("/studio/<int:pid>/images/list")
    def studio_images_list(pid):
        """The images in images\\ with their change time, for the grid to fill
        itself while a job runs."""
        out = []
        for p in studio.find_images(studio.prod_dir(cfg, pid)):
            try:
                out.append({"name": p.name, "v": str(p.stat().st_mtime_ns)})
            except OSError:
                pass
        return {"images": out}

    @app.get("/studio/<int:pid>/images/detail")
    def studio_images_detail(pid):
        """What the side panel shows for one image."""
        name = request.args.get("name") or ""
        pdir = studio.prod_dir(cfg, pid)
        if name not in [p.name for p in studio.find_images(pdir)]:
            abort(404)
        try:
            board = storyboard_view.load(pdir, studio.parse_srt_cues) or {}
        except (OSError, ValueError):
            board = {}
        row = next((r for r in board.get("rows", []) if r["shot"] == name), {})

        def url(path):
            try:
                rel = Path(path).relative_to(pdir.resolve()).as_posix()
            except ValueError:
                return ""
            return f"/studio/file/{pid}/{rel}"

        folder = studio.image_versions.folder(pdir, name).resolve()
        return {
            "name": name,
            "v": str((pdir / "images" / name).stat().st_mtime_ns),
            "narration": row.get("narration", ""),
            "prompt": row.get("prompt", ""),
            "refs": [{"name": r["name"], "checked": r["checked"], "url": url(r["path"])}
                     for r in studio.edit_ref_choices(pdir, name)],
            "versions": [{**v, "url": url(folder / v["file"])}
                         for v in studio.image_versions.versions(pdir, name)],
        }

    @app.post("/studio/<int:pid>/images/pick")
    def studio_images_pick(pid):
        """Use a saved version of an image."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        name = request.form.get("name") or ""
        pdir = studio.prod_dir(cfg, pid)
        if name not in [p.name for p in studio.find_images(pdir)]:
            return _studio_url(pid, error="No such image")
        image = pdir / "images" / name
        repo = studio.flowbatch_dir(cfg)
        asset = studio.image_versions.current_asset(pdir, name) or (
            studio.flow_asset_of(repo, pid, image) if repo else {})
        try:
            studio.image_versions.pick(pdir, name, request.form.get("version") or "",
                                       asset)
        except RuntimeError as exc:
            return _studio_url(pid, error=str(exc))
        return _studio_url(pid, msg=f"{name} changed")

    @app.post("/studio/<int:pid>/images/edit")
    def studio_images_edit(pid):
        """Edit one image in Flow with the typed instruction."""
        if sjob.running:
            return _studio_url(pid, error="A job is already running")
        name = request.form.get("name") or ""
        instruction = " ".join((request.form.get("instruction") or "").split())
        if not instruction:
            return _studio_url(pid, error="Type what to change")
        pdir = studio.prod_dir(cfg, pid)
        if name not in [p.name for p in studio.find_images(pdir)]:
            return _studio_url(pid, error="No such image")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            eff = settings.for_production(conn, db.get_production(conn, pid))
        finally:
            conn.close()
        upscale = autorun._upscale_for(eff)
        refs = request.form.getlist("ref")
        _job = sjob._real()

        def worker():
            studio.run_flowbatch_edit(cfg, pdir, pid, name, instruction,
                                      upscale=upscale, refs=refs,
                                      log=sjob.log.append,
                                      cancel=(lambda _j=_job: _j.cancel))

        sjob.start(worker, f"image generation (Flow edit {name})")
        return _studio_url(pid, msg=f"Editing {name} in Flow")

    @app.post("/studio/<int:pid>/images/delete")
    def studio_images_delete(pid):
        name = request.form.get("name") or ""
        studio.delete_image(studio.prod_dir(cfg, pid), name, keep=False)
        return _studio_url(pid, msg="Image removed")

    @app.post("/studio/<int:pid>/images/delete-selected")
    def studio_images_delete_selected(pid):
        pdir = studio.prod_dir(cfg, pid)
        count = sum(studio.delete_image(pdir, name, keep=True)
                    for name in request.form.getlist("name"))
        if not count:
            return _studio_url(pid, error="No images selected")
        return _studio_url(pid, msg=f"{count} image(s) moved to the deleted folder")

    @app.post("/studio/<int:pid>/merge/upload")
    def studio_merge_upload(pid):
        f = request.files.get("video_file")
        if not f or not f.filename:
            return _studio_url(pid, error="No video file selected")
        pdir = studio.prod_dir(cfg, pid)
        _save_upload(f, pdir / "final.mp4")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            db.add_step(conn, pid, "merge", "manual", detail="final.mp4")
            autorun._advance(cfg, pid, "merge")
        finally:
            conn.close()
        return _studio_url(pid, msg="Final video uploaded")

    @app.post("/studio/<int:pid>/merge/generate")
    def studio_merge_generate(pid):
        if not cfg.studio_merge_command:
            return _studio_url(pid, error="No merge_command in config.yaml")
        if sjob.running:
            return _studio_url(pid, error="A job is already running")

        def worker():
            autorun.raise_result(autorun.run_stage_and_advance(
                cfg, pid, "merge", {"mode": "hook"}))

        sjob.start(worker, "merge")
        return _studio_url(pid, msg="Merge started")

    @app.post("/studio/<int:pid>/review/approve")
    def studio_review_approve(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
            db.add_step(conn, pid, "review", "manual", detail="approved")
            db.update_production(conn, pid, status="ready")
            if prod and prod["source_video_id"]:
                db.set_video(conn, prod["source_video_id"], produced=1)
        finally:
            conn.close()
        return _studio_url(pid, msg="Approved - ready to publish")

    @app.get("/studio/file/<int:pid>/<path:rel>")
    def studio_file(pid, rel):
        pdir = studio.prod_dir(cfg, pid).resolve()
        target = (pdir / rel).resolve()
        try:
            target.relative_to(pdir)
        except ValueError:
            abort(404)
        if rel == "batch_sheet.txt" and (pdir / "shotlist.json").is_file():
            # built from shotlist.json every time, so it never goes stale
            try:
                data = json.loads((pdir / "shotlist.json").read_text(
                    encoding="utf-8"))
            except ValueError:
                abort(404)
            resp = make_response(studio.batch_sheet_text(data))
            resp.headers["Content-Type"] = "text/plain; charset=utf-8"
            return resp
        if not target.is_file():
            abort(404)
        return send_file(target)

    def storyboard_state_for(pdir):
        sb = storyboard_mod.load(pdir)
        if sb is None:
            return None
        return {"rows": len(sb["rows"]), "approved": bool(sb.get("approved")),
                "faults": len(sb.get("faults") or []),
                "warnings": len(sb.get("warnings") or []),
                "stale": len(storyboard_mod.out_of_date(sb))}

    def _storyboard_recheck(pid, rows):
        """(ranges, faults, warnings, cues) of rows against this production's
        subtitles and channel settings."""
        from . import webstages
        ctx, plan, profile, cap, tol, allowed = webstages._storyboard_inputs(cfg, pid)
        _s, ranges, faults, warns = storyboard_mod.check_rows(
            rows, plan["cues"], allowed, cap, tol, profile=profile,
            allow_reveal=profile.reveal)
        return ranges, faults, warns, plan["cues"]

    def _storyboard_title(pid):
        conn = db.connect(cfg.db_path)
        try:
            row = db.get_production(conn, pid)
        finally:
            conn.close()
        return (row["title"] if row is not None and "title" in row.keys() else "") or f"production {pid}"

    def _storyboard_provided_refs(pdir):
        """Reference names that already have a file (or a path in the saved shotlist)."""
        names = {Path(f).stem for f in studio.find_supplied_refs(pdir, active_only=False)}
        try:
            old = json.loads((Path(pdir) / "shotlist.json").read_text(encoding="utf-8"))
            for n, v in (old.get("refs") or {}).items():
                if isinstance(v, str) and v.strip():
                    names.add(n)
        except (OSError, ValueError, AttributeError):
            pass
        return names

    @app.get("/studio/<int:pid>/storyboard/edit")
    def studio_storyboard_edit(pid):
        """The pass-1 storyboard as an editable table."""
        pdir = studio.prod_dir(cfg, pid)
        sb = storyboard_mod.load(pdir)
        if sb is None:
            return _studio_url(pid, error="Create the storyboard first")
        cues = {}
        srt = studio.find_srt(pdir)
        if srt:
            cues = {c["index"]: c["text"] for c in studio.parse_srt_cues(
                srt.read_text(encoding="utf-8", errors="replace"))}
        page = storyboard_view.render_edit_html(
            sb, _storyboard_title(pid), pid, cues, storyboard_mod.STATUSES,
            storyboard_mod.beatsmod.TYPE_CODES,
            stale=storyboard_mod.out_of_date(sb),
            msg=request.args.get("msg", ""), error=request.args.get("error", ""),
            provided=_storyboard_provided_refs(pdir), cap=studio.REFS_ON_THE_FLY_CAP,
            library=storyboard_mod.library_refs(pdir),
            version=_file_version(storyboard_mod.path(pdir)))
        resp = make_response(page)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        return resp

    def _storyboard_save(pid, approve):
        from urllib.parse import quote
        pdir = studio.prod_dir(cfg, pid)
        sb = storyboard_mod.load(pdir)
        if sb is None:
            return _studio_url(pid, error="Create the storyboard first")
        seen = request.form.get("base_version", "")
        if seen != _file_version(storyboard_mod.path(pdir)):
            return redirect(f"/studio/{pid}/storyboard/edit?error=" + quote(
                "The storyboard changed after this page was loaded (a stage ran or it was "
                "saved elsewhere). Nothing was saved: reload the page and edit again."))
        rows = storyboard_mod.apply_edits(sb["rows"], request.form)
        try:
            ranges, faults, warns, _c = _storyboard_recheck(pid, rows)
        except Exception as e:  # PromptError etc: show it, change nothing
            return redirect(f"/studio/{pid}/storyboard/edit?error=" + quote(str(e)[:300]))
        keep = sb.get("compiled") or {}
        chars, locs = storyboard_mod.apply_maps(request.form)
        objs = storyboard_mod.apply_object_map(request.form)
        rvs = storyboard_mod.apply_ref_versions(request.form)
        # a person with age or period versions must resolve to ONE reference in every row
        faults = list(faults) + storyboard_mod.version_faults(
            rows, storyboard_mod.row_ids(rows),
            chars if chars is not None else sb.get("characters"),
            rvs if rvs is not None else sb.get("ref_versions"))
        approved = bool(approve and not faults)
        storyboard_mod.save(pdir, rows, ranges, sb.get("style", ""), faults, warns,
                            approved=approved, compiled=keep,
                            characters=chars, locations=locs, objects=objs, ref_versions=rvs)
        if approve and faults:
            return redirect(f"/studio/{pid}/storyboard/edit?error=" + quote(
                f"Not approved: {len(faults)} fault(s) left. Fix them first."))
        return redirect(f"/studio/{pid}/storyboard/edit?msg=" + quote(
            "Approved. You can write the prompts now." if approved else
            f"Saved and checked: {len(faults)} fault(s), {len(warns)} warning(s). Not approved."))

    @app.post("/studio/<int:pid>/storyboard/import")
    def studio_storyboard_import(pid):
        """Rows written by an external LLM (from the copied prompt), pasted back.
        They are checked like the app's own rows and saved as an UNAPPROVED
        storyboard; the previous one is kept as storyboard_before.json."""
        from . import webstages
        pdir = studio.prod_dir(cfg, pid)
        try:
            ctx, plan, profile, cap, tol, allowed = webstages._storyboard_inputs(cfg, pid)
        except Exception as e:
            return _studio_url(pid, error=f"Cannot check the rows: {e}"[:300])
        got = storyboard_mod.parse_many(request.form.get("reply") or "", allowed)
        if not got:
            return _studio_url(pid, error="No storyboard rows found in the pasted text. "
                               "Paste the whole reply, including the JSON with \"rows\".")
        rows = got["rows"]
        _s, ranges, faults, warns = storyboard_mod.check_rows(
            rows, plan["cues"], allowed, cap, tol, profile=profile,
            allow_reveal=profile.reveal)
        old = storyboard_mod.path(pdir)
        if old.is_file():
            shutil.copyfile(old, Path(pdir) / "storyboard_before.json")
        storyboard_mod.save(pdir, rows, ranges, got["style"] or ctx.get("visual_style", ""),
                            faults, warns, approved=False)
        from urllib.parse import quote
        return redirect(f"/studio/{pid}/storyboard/edit?msg=" + quote(
            f"Imported {len(rows)} rows: {len(faults)} fault(s), {len(warns)} warning(s). "
            "Not approved - read it, fix what is flagged, then approve."))

    @app.post("/studio/<int:pid>/storyboard/save")
    def studio_storyboard_save(pid):
        return _storyboard_save(pid, approve=False)

    @app.post("/studio/<int:pid>/storyboard/approve")
    def studio_storyboard_approve(pid):
        return _storyboard_save(pid, approve=True)

    @app.post("/studio/<int:pid>/storyboard/refresh")
    def studio_storyboard_refresh(pid):
        """Refresh the "changed after their prompt" marks of rows whose saved prompt and
        references were corrected by hand: each stale row is checked against the approved
        row (the same checks as the prompt writer). A row that passes is refreshed; one that
        fails stays stale with its reasons. Backs up storyboard.json first, refuses a page
        older than the file, and changes nothing else (rows, maps and prompts stay)."""
        pdir = studio.prod_dir(cfg, pid)
        sb = storyboard_mod.load(pdir)
        if sb is None:
            return _studio_url(pid, error="Create the storyboard first")
        seen = request.form.get("base_version", "")
        if seen != _file_version(storyboard_mod.path(pdir)):
            return redirect(f"/studio/{pid}/storyboard/edit?error=" + quote(
                "The storyboard changed after this page was loaded. Nothing was refreshed: "
                "reload the page and try again."))
        try:
            data = json.loads((pdir / "shotlist.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return redirect(f"/studio/{pid}/storyboard/edit?error=" + quote(
                "shotlist.json is missing or not valid JSON: nothing was refreshed."))
        if not storyboard_mod.out_of_date(sb):
            return redirect(f"/studio/{pid}/storyboard/edit?msg=" + quote(
                "No shot is marked as changed after its prompt."))
        got = storyboard_mod.refresh_reviewed(sb, data)
        if got["refresh"]:
            shutil.copyfile(storyboard_mod.path(pdir), Path(pdir) / (
                f"storyboard_before_refresh_{time.strftime('%Y%m%d_%H%M%S')}.json"))
            storyboard_mod.write_fingerprints(pdir, got["compiled"], got["compiled_refs"],
                                              got.get("compiled_fields"))
        held = got["held"]
        text = f"Refreshed {len(got['refresh'])} shot(s)."
        if held:
            first = "; ".join(f"{a}: {v[0].split(':', 1)[-1].strip()}" for a, v in
                              sorted(held.items())[:4])
            text += f" {len(held)} stay marked: their prompt or references do not pass, or their record changed after the prompt was written: {first}"
        return redirect(f"/studio/{pid}/storyboard/edit?" + ("error=" if held and not got["refresh"] else "msg=")
                        + quote(text[:900]))

    @app.post("/studio/<int:pid>/storyboard/flags")
    def studio_storyboard_flags(pid):
        """Acknowledge the contradictions the prompt writer flagged: the held candidate
        may then be accepted by running the prompt stage again. Rows are not changed."""
        from urllib.parse import quote
        pdir = studio.prod_dir(cfg, pid)
        n = storyboard_mod.acknowledge_flags(pdir)
        return redirect(f"/studio/{pid}/storyboard/edit?msg=" + quote(
            f"Acknowledged {n} writer flag(s). Run 'Write prompts from the approved "
            "storyboard' again to use the prompts."))

    @app.get("/studio/<int:pid>/storyboard")
    def studio_storyboard(pid):
        """Read-only storyboard of shotlist.json + the SRT (nothing written).
        ?export=1 downloads it as one standalone HTML file."""
        pdir = studio.prod_dir(cfg, pid)
        try:
            built = storyboard_view.load(pdir, studio.parse_srt_cues)
        except ValueError:
            return _studio_url(pid, error="shotlist.json is not valid JSON")
        if built is None:
            return _studio_url(pid, error="Create the shotlist first")
        conn = db.connect(cfg.db_path)
        try:
            row = db.get_production(conn, pid)
        finally:
            conn.close()
        title = (row["title"] if row is not None and "title" in row.keys() else "") or f"production {pid}"
        export = request.args.get("export") == "1"
        page = storyboard_view.render_html(
            built, title, "" if export else f"/studio/file/{pid}/images/")
        resp = make_response(page)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        if export:
            resp.headers["Content-Disposition"] = f'attachment; filename="storyboard-{pid}.html"'
        return resp

    @app.get("/studio/<int:pid>/capcut.zip")
    def studio_capcut_zip(pid):
        """Download the exported CapCut draft folder as a zip. CapCut wants
        the folder (not a file), so this is how it leaves the dashboard."""
        pdir = studio.prod_dir(cfg, pid).resolve()
        src = (pdir / "out" / "capcut" / pdir.name).resolve()
        try:
            src.relative_to(pdir)
        except ValueError:
            abort(404)
        if not src.is_dir():
            abort(404)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(src.rglob("*")):
                if f.is_file():
                    zf.write(f, f.relative_to(src.parent))
        buf.seek(0)
        return send_file(buf, mimetype="application/zip", as_attachment=True,
                         download_name=f"{pdir.name}-capcut.zip")

    @app.get("/studio/produce/plan")
    def studio_produce_plan():
        """Dry-run: what the Auto Run producer would create right now. Makes
        no LLM calls and spends nothing."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            plan = producer.build_plan(cfg, conn,
                                       _selected_channel() or None)
        finally:
            conn.close()
        return {"plan": plan, "running": sjob.running}

    @app.post("/studio/produce")
    def studio_produce():
        """Create + run a production per runnable own channel (Auto Run)."""
        if sjob.running:
            return redirect("/studio?error=A+job+is+already+running")

        only = _selected_channel() or None   # read before the thread starts

        def worker():
            result = producer.run(cfg, log=sjob.log.append,
                                  job=sjob._real(), only_channel=only)
            sjob.log.append(
                f"=== produce: {len(result['created'])} created, "
                f"{len(result['skipped'])} skipped, result={result['result']} ===")
            if result["result"].startswith(("paused:", "failed:")):
                raise RuntimeError(result["result"].split(":", 1)[1])

        sjob.start(worker, "auto-run producer")
        return redirect("/studio?msg=Producer+started")

    @app.get("/studio/<int:pid>/auto-run/plan")
    def studio_autorun_plan(pid):
        """Dry-run: what auto-run would do from the current state."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                abort(404)
        finally:
            conn.close()
        return {"plan": autorun.build_plan(cfg, pid),
                "providers": [p["name"] for p in studio.providers(cfg)],
                "provider": autorun._default_provider(cfg, pid) or "",
                "running": sjob.running,
                "paused": sjob.pause_reason if sjob.pid == pid else None}

    def _run_back(pid, msg: str | None = None, error: str | None = None):
        """Back to where a run was started: the In production list when the
        button was there, else the production page."""
        if request.form.get("back") == "in-production":
            parts = []
            if msg:
                parts.append(f"msg={quote(msg)}")
            if error:
                parts.append(f"error={quote(error)}")
            return redirect("/in-production"
                            + ("?" + "&".join(parts) if parts else ""))
        return _studio_url(pid, msg=msg, error=error)

    @app.get("/in-production")
    def in_production():
        """Every active production in one list: channel, id, title, stage,
        what is running right now, and Continue / Auto-run buttons."""
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            channels = db.list_own_channels(conn)
            own_by_id = {c["id"]: c["name"] for c in channels}
            codes = db.channel_codes(channels)
            paused = {c["id"] for c in channels if not c["active"]}
            # finished work and paused channels do not belong here
            prods = [p for p in db.list_productions(conn)
                     if p["status"] not in ("ready", "youtube_queued", "published",
                                            "unlisted")
                     and p["own_channel_id"] not in paused]
        finally:
            conn.close()
        with channel_jobs_lock:
            slots = list(channel_jobs.values())
        slots += [scheduler_job]
        running = {j.pid: j for j in slots if j.running and j.pid}
        rows = []
        for p in prods:
            job = running.get(p["id"])
            nxt = None
            skipped = None
            try:
                plan = autorun.build_plan(cfg, p["id"])
                nxt = next((e for e in plan if e["action"] != "skip"), None)
                skipped = next((e["detail"] for e in plan
                                if e["stage"] == p["stage"]
                                and e["action"] == "skip"), None)
            except Exception:  # noqa: BLE001 - one bad folder must not hide the list
                nxt = None
            rows.append({
                "id": p["id"],
                "channel": own_by_id.get(p["own_channel_id"]) or "No channel",
                "label": db.production_label(p, codes),
                "title": (p["title"] or "")[:100],
                "stage": p["stage"],
                # a stage that will be skipped (no motion clips for this
                # channel, say) is shown grayed out
                "skipped": skipped,
                "created": (p["created_at"] or "")[:16],
                "updated": (p["updated_at"] or p["created_at"] or "")[:16],
                "failed": p["status"] == "failed",
                "next": nxt,
                "job": ({"kind": job.kind, "stage": job.stage}
                        if job else None)})
        sort = request.args.get("sort") or "channel"
        stage_pos = {n: i for i, n in enumerate(db.STAGES)}
        if sort == "stage":
            # earliest stage first; inside a stage the most recently touched
            # production on top (stable sorts: last key applied first)
            rows.sort(key=lambda r: (r["updated"], r["id"]), reverse=True)
            rows.sort(key=lambda r: stage_pos.get(r["stage"], 99))
        elif sort == "updated":          # most recently touched first
            rows.sort(key=lambda r: (r["updated"], r["id"]), reverse=True)
        elif sort == "created":          # newest first
            rows.sort(key=lambda r: (r["created"], r["id"]), reverse=True)
        elif sort == "created_old":
            rows.sort(key=lambda r: (r["created"], r["id"]))
        else:
            sort = "channel"
            rows.sort(key=lambda r: (r["channel"].lower(), r["id"]))
        group = "none" if request.args.get("group") == "none" else "channel"
        groups = []
        if group == "channel":
            # channels A-Z; each keeps the order the chosen sort gave its rows
            by_channel: dict[str, list] = {}
            for r in rows:
                by_channel.setdefault(r["channel"], []).append(r)
            groups = [{"name": n, "rows": by_channel[n]}
                      for n in sorted(by_channel, key=str.lower)]
            rows = [r for g in groups for r in g["rows"]]
        conn = db.connect(cfg.db_path)
        try:
            import_channels = [(c["id"], c["name"]) for c in db.list_own_channels(conn)
                               if c["active"]]
        finally:
            conn.close()
        return render_template("in_production.html", rows=rows, sort=sort,
                               group=group, groups=groups,
                               chan_counts={g["name"]: len(g["rows"]) for g in groups},
                               import_channels=import_channels,
                               any_running=any(r["job"] for r in rows),
                               msg=request.args.get("msg"),
                               error=request.args.get("error"))

    @app.post("/studio/<int:pid>/open-folder")
    def studio_open_folder(pid):
        """Open this production's working folder in the file manager."""
        try:
            local = ipaddress.ip_address(
                request.remote_addr or "").is_loopback
        except ValueError:
            local = False
        if not local or any(request.headers.get(h)
                            for h in remote.PROXY_HEADERS):
            return _studio_url(pid, error="The folder can only be opened "
                               "from the computer WhisperRadar runs on")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return redirect("/studio?error=Unknown+production")
        finally:
            conn.close()
        folder = studio.prod_dir(cfg, pid)
        try:
            studio.open_folder(folder)
        except OSError as exc:
            return _studio_url(pid, error=str(exc)[:150])
        return _studio_url(pid, msg="Opened the working folder")

    @app.post("/studio/<int:pid>/continue")
    def studio_continue(pid):
        """Run just the next stage that has work to do, then stop."""
        if sjob.running:
            return _run_back(pid, error="A job is already running")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return redirect("/in-production?error=Unknown+production")
        finally:
            conn.close()
        plan = autorun.build_plan(cfg, pid)
        nxt = next((e for e in plan if e["action"] != "skip"), None)
        if nxt is None:
            return _run_back(pid, error="Every stage up to review is "
                                        "already done")
        if nxt["action"] == "pause":
            return _run_back(pid, error=f"Cannot continue - {nxt['detail']}")

        def worker():
            result = autorun.run_pipeline(cfg, pid, job=sjob._real(),
                                          log=sjob.log.append,
                                          one_stage=True)
            if result.startswith(("failed:", "paused:")):
                raise RuntimeError(result.split(":", 1)[1])

        if not sjob.start(worker, "continue"):
            return _run_back(pid, error="A job is already running")
        sjob.pid = pid
        return _run_back(pid, msg=f"Running {nxt['stage']}")

    @app.post("/studio/<int:pid>/auto-run")
    def studio_autorun(pid):
        """Run every remaining pipeline stage in order, skipping the done
        ones, pausing on missing manual input, and always stopping before
        review."""
        if sjob.running:
            return _run_back(pid, error="A job is already running")
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            if not db.get_production(conn, pid):
                return redirect("/studio?error=Unknown+production")
        finally:
            conn.close()
        wait = autorun.source_wait(cfg, pid, "script")
        if wait:
            return _autorun_after_source(pid, wait)
        plan = autorun.build_plan(cfg, pid)
        if not any(e["action"] == "run" for e in plan):
            pause = next((e for e in plan if e["action"] == "pause"), None)
            if pause:
                return _run_back(pid,
                                   error=f"Nothing to run - {pause['detail']}")
            return _run_back(
                pid, error="Every stage up to review is already done")

        provider = (request.form.get("provider") or "").strip() or None

        def worker():
            result = autorun.run_pipeline(cfg, pid, job=sjob._real(),
                                          log=sjob.log.append,
                                          provider=provider)
            if result.startswith("failed:"):
                raise RuntimeError(result.split(":", 1)[1])

        if not sjob.start(worker, "auto-run"):
            return _run_back(pid, error="A job is already running")
        sjob.pid = pid  # pause/summary state belongs to this production
        return _run_back(pid, msg="Auto-run started")

    @app.post("/studio/<int:pid>/auto-run/stop")
    def studio_autorun_stop(pid):
        if not sjob.running or sjob.kind != "auto-run":
            return _studio_url(pid, error="No auto-run is running")
        sjob.cancel = True
        return _studio_url(pid,
                           msg="Stopping after the current stage finishes")

    # ---- publish kit (packaging.py): title, description, chapters ----------

    def _chat_options(form, remember: bool = True):
        """The z.ai / DeepSeek settings a web-chat form posts."""
        level = (form.get("zai_thinking") or "Low").strip()
        model = (form.get("zai_model") or "flash").strip()
        custom = {}
        for site in webchat.custom_sites_ui():
            key = site["key"]
            opts = {"model": (form.get(f"wc_{key}_model") or "").strip()
                    or None,
                    "level": (form.get(f"wc_{key}_level") or "").strip()
                    or None,
                    "toggles": {t["id"]: form.get(f"wc_{key}_{t['id']}")
                                == "on" for t in site.get("toggles") or []}}
            custom[key] = opts
        opts_all = {
            **custom,
            "zai": {"thinking": level if level in ("Low", "High", "Max")
                    else "Low",
                    "model": model if model in ("flash", "5.3", "5.2")
                    else "flash"},
            "deepseek": {
                "deepthink": (form.get("deepseek_deepthink")
                              or "on") != "off",
                "search": True}}      # web search is always on
        for key in webchat.DEEPSEEK_ACCOUNTS:
            opts_all[key] = {
                "deepthink": (form.get(f"{key}_deepthink") or "on") != "off",
                "search": True}
        # remember them: Auto Run runs with the settings used last
        if not remember:
            return opts_all
        try:
            conn = db.connect(cfg.db_path)
            db.init_db(conn)
            try:
                db.set_setting(conn, "webchat_last_options",
                               json.dumps(opts_all))
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - remembering is a convenience
            pass
        return opts_all

    def _kit_page_data(pid):
        from . import packaging
        pdir = studio.prod_dir(cfg, pid)
        kit = packaging.load_kit(pdir)
        _cues, chapters = packaging.load_chapters(pdir)
        items = packaging.checks(kit, chapters)
        return pdir, kit, chapters, items

    @app.get("/studio/<int:pid>/kit")
    def studio_kit(pid):
        from . import packaging
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
        finally:
            conn.close()
        if not prod:
            return redirect("/finished?error=Unknown+production")
        pdir, kit, chapters, items = _kit_page_data(pid)
        names = list(kit.get("chapter_titles") or [])
        names += [""] * (len(chapters) - len(names))
        return render_template(
            "kit.html", prod=prod, kit=kit, chapters=chapters,
            chapter_names=names[:len(chapters)] if chapters else [],
            checks=items, score=packaging.kit_score(items),
            has_script=(pdir / "script.md").exists(),
            description_full=packaging.assemble_description(kit, chapters),
            fmt_ts=packaging.fmt_ts, job=sjob._real(),
            msg=request.args.get("msg"), error=request.args.get("error"))

    @app.post("/studio/<int:pid>/kit/generate")
    def studio_kit_generate(pid):
        from . import packaging, webchat
        if sjob.running:
            return redirect(f"/studio/{pid}/kit?error=A+job+is+already+running")
        writer = (request.form.get("writer") or "zai").strip()
        judge = (request.form.get("judge") or "deepseek").strip()
        if writer not in webchat.SITES or judge not in webchat.SITES:
            return redirect(f"/studio/{pid}/kit?error=Unknown+chat+site")
        if not (studio.prod_dir(cfg, pid) / "script.md").exists():
            return redirect(f"/studio/{pid}/kit?error=This+production+has+no+script+yet")
        options = _chat_options(request.form)
        log = sjob.log.append
        job = sjob._real()

        def worker():
            packaging.kit_job(cfg, pid, writer, judge, log,
                              lambda: job.cancel, options)

        sjob.start(worker, f"publish kit in web chat ({writer} writes, "
                           f"{judge} judges)")
        return redirect(f"/studio/{pid}/kit?msg=Publish+kit+run+started+-+a+"
                        f"browser+window+will+open")

    @app.post("/studio/<int:pid>/kit/save")
    def studio_kit_save(pid):
        """Keep the user's edits: title, description body, chapter titles,
        hashtags, tags, pinned comment."""
        from . import packaging
        pdir, kit, chapters, _items = _kit_page_data(pid)
        form = request.form
        kit["title"] = (form.get("title") or "").strip()
        kit["keyword"] = (form.get("keyword") or "").strip()
        kit["description"] = (form.get("description") or "").strip()
        kit["pinned_comment"] = (form.get("pinned_comment") or "").strip()
        kit["chapter_titles"] = [
            (form.get(f"chapter_{i}") or "").strip()
            for i in range(len(chapters))]
        parsed = packaging.parse_kit({
            "hashtags": form.get("hashtags") or "",
            "tags": form.get("tags") or ""})
        kit["hashtags"] = parsed["hashtags"]
        kit["tags"] = parsed["tags"]
        faults = packaging.local_faults(kit, chapters)
        kit["status"] = "ready" if (kit["title"] and not faults) else "draft"
        packaging.save_kit(pdir, kit)
        note = ("Saved - the kit is ready" if kit["status"] == "ready"
                else "Saved - still to fix: " + "; ".join(faults[:3]))
        return redirect(f"/studio/{pid}/kit?msg=" + quote(note))

    # ---- thumbnails (thumbnails.py) -------------------------------------------

    def _thumbs_back(pid, **kw):
        key, val = next(iter(kw.items()))
        return redirect(f"/studio/{pid}/thumbnails?{key}=" + quote(val))

    @app.get("/studio/<int:pid>/thumbnails")
    def studio_thumbnails(pid):
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
        finally:
            conn.close()
        if not prod:
            return redirect("/finished?error=Unknown+production")
        pdir = studio.prod_dir(cfg, pid)
        data = thumbnails.load_thumbs(pdir)
        stamp = int(time.time())
        for c in data["concepts"]:      # bust the browser cache after a redo
            c["final_url"] = (f"/studio/file/{pid}/{c['final']}?t={stamp}"
                              if c.get("final") else "")
        sheet = thumbnails.thumbs_dir(pdir) / "sheet.jpg"
        return render_template(
            "thumbs.html", prod=prod, data=data, layouts=thumbnails.LAYOUTS,
            sheet_url=(f"/studio/file/{pid}/{sheet.relative_to(pdir).as_posix()}?t={stamp}"
                       if sheet.is_file() else ""),
            msg=request.args.get("msg"), error=request.args.get("error"))

    @app.post("/studio/<int:pid>/thumbnails/choose")
    def studio_thumbnails_choose(pid):
        pdir = studio.prod_dir(cfg, pid)
        data = thumbnails.load_thumbs(pdir)
        cid = (request.form.get("id") or "").strip()
        if cid not in [c["id"] for c in data["concepts"]]:
            return _thumbs_back(pid, error="Unknown thumbnail")
        data["chosen"] = None if data.get("chosen") == cid else cid
        thumbnails.save_thumbs(pdir, data)
        return _thumbs_back(pid, msg="Chosen - this is the one to upload"
                            if data["chosen"] else "Choice cleared")

    # ---- packaging plan (plan.py): title + promise + hook before the script --

    def _plan_back(pid, **kw):
        key, val = next(iter(kw.items()))
        return redirect(f"/studio/{pid}/plan?{key}=" + quote(val))

    @app.get("/studio/<int:pid>/plan")
    def studio_plan(pid):
        from . import plan as packplan
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
        finally:
            conn.close()
        if not prod:
            return redirect("/studio?error=Unknown+production")
        plan = packplan.load_plan(studio.prod_dir(cfg, pid))
        return render_template(
            "plan.html", prod=prod, plan=plan, job=sjob._real(),
            faults=packplan.faults_for(cfg, pid, plan) if plan["title"] else [],
            layouts=thumbnails.LAYOUTS, **_instructions_ctx(prod),
            msg=request.args.get("msg"), error=request.args.get("error"))

    @app.get("/studio/<int:pid>/shorts")
    def studio_shorts(pid):
        from . import shorts as shorts_mod
        conn = db.connect(cfg.db_path)
        db.init_db(conn)
        try:
            prod = db.get_production(conn, pid)
        finally:
            conn.close()
        if not prod:
            return redirect("/studio?error=Unknown+production")
        pdir = studio.prod_dir(cfg, pid)
        ready = bool(studio.find_srt(pdir) and studio.find_final(pdir))
        plan = []
        if studio.find_srt(pdir):
            cues = shorts_mod.parse_srt(studio.find_srt(pdir).read_text(
                encoding="utf-8", errors="replace"))
            plan = shorts_mod.plan_clips(cues, n=3)
        d = shorts_mod.shorts_dir(pdir)
        files = sorted(p.name for p in d.glob("short*.mp4")) \
            if d.is_dir() else []
        # proposals for new Short productions (made after the subtitles; a
        # video without a plan yet - older ones - gets one on first visit)
        splan = shorts_plan.plan_for_production(cfg, pid)
        sstale = False
        if splan is not None and studio.find_srt(pdir):
            sstale = shorts_plan.is_stale(splan, studio.find_srt(pdir).read_text(
                encoding="utf-8", errors="replace"))
        return render_template(
            "shorts.html", prod=prod, ready=ready, plan=plan, files=files,
            splan=splan, sstale=sstale, is_short=(pdir / "short_source.json").exists(),
            msg=request.args.get("msg"), error=request.args.get("error"))

    @app.post("/studio/<int:pid>/shorts/plan/replan")
    def studio_shorts_replan(pid):
        """Propose again (after the subtitles changed, or to get new ideas).
        Shorts already created or skipped are kept."""
        try:
            plan = shorts_plan.plan_for_production(cfg, pid, refresh=True)
        except ValueError as exc:
            return redirect(f"/studio/{pid}/shorts?error=" + quote(str(exc)))
        if plan is None:
            return redirect(f"/studio/{pid}/shorts?error=" + quote(
                "This video cannot get Short proposals (no subtitles, or it is a Short itself)"))
        return redirect(f"/studio/{pid}/shorts?msg=" + quote(
            f"{len(shorts_plan.waiting(plan))} Short idea(s) proposed"))

    @app.post("/studio/<int:pid>/shorts/plan/<item_id>/skip")
    def studio_shorts_skip(pid, item_id):
        try:
            shorts_plan.mark_skipped(studio.prod_dir(cfg, pid), item_id)
        except KeyError as exc:
            return redirect(f"/studio/{pid}/shorts?error=" + quote(str(exc.args[0])))
        return redirect(f"/studio/{pid}/shorts?msg=Skipped")

    @app.post("/studio/<int:pid>/shorts/plan/<item_id>/unskip")
    def studio_shorts_unskip(pid, item_id):
        try:
            shorts_plan.unskip(studio.prod_dir(cfg, pid), item_id)
        except KeyError as exc:
            return redirect(f"/studio/{pid}/shorts?error=" + quote(str(exc.args[0])))
        return redirect(f"/studio/{pid}/shorts?msg=Back+in+the+list")

    @app.post("/studio/<int:pid>/shorts/plan/create")
    def studio_shorts_create_selected(pid):
        """Create a new vertical production for each ticked proposal. Nothing
        is created for a proposal you did not tick."""
        from . import shortfrom
        pdir = studio.prod_dir(cfg, pid)
        plan = shorts_plan.load(pdir)
        picked = request.form.getlist("pick")
        if plan is None or not picked:
            return redirect(f"/studio/{pid}/shorts?error=" + quote(
                "Tick at least one Short to create"))
        made, problems = [], []
        for item_id in picked:
            try:
                item = shorts_plan.update_item(
                    pdir, item_id,
                    start=shorts_plan.parse_clock(request.form.get(f"start_{item_id}")),
                    end=shorts_plan.parse_clock(request.form.get(f"end_{item_id}")),
                    title=request.form.get(f"title_{item_id}"))
                new_pid = shortfrom.create(
                    cfg, pid, f"{item['start']:.2f}", f"{item['end']:.2f}", item["title"])
                shorts_plan.mark_created(pdir, item_id, new_pid)
                made.append(new_pid)
            except (shortfrom.ShortError, ValueError, KeyError) as exc:
                problems.append(f"{item_id}: {exc.args[0] if exc.args else exc}")
        if made and not problems and len(made) == 1:
            return redirect(f"/studio/{made[0]}?msg=" + quote(
                "New Short created from the video - plan its shots next"))
        text = f"{len(made)} Short(s) created" if made else ""
        if problems:
            return redirect(f"/studio/{pid}/shorts?" + ("msg=" + quote(text) + "&" if text else "")
                            + "error=" + quote("; ".join(problems)))
        return redirect(f"/studio/{pid}/shorts?msg=" + quote(text))

    @app.post("/studio/<int:pid>/shorts/make")
    def studio_shorts_make(pid):
        from . import shorts as shorts_mod
        try:
            n = max(1, min(int(request.form.get("n") or 3), 6))
        except ValueError:
            n = 3
        try:
            done = shorts_mod.make_clips(studio.prod_dir(cfg, pid), n=n)
        except ValueError as exc:
            return redirect(f"/studio/{pid}/shorts?error=" + quote(str(exc)))
        return redirect(f"/studio/{pid}/shorts?msg=" + quote(
            f"{len(done)} clip(s) made"))

    @app.post("/studio/<int:pid>/shorts/new")
    def studio_shorts_new(pid):
        """A new vertical production from a window of this video."""
        from . import shortfrom
        try:
            new_pid = shortfrom.create(
                cfg, pid, request.form.get("start"), request.form.get("end"),
                request.form.get("title"))
        except shortfrom.ShortError as exc:
            return redirect(f"/studio/{pid}/shorts?error=" + quote(str(exc)))
        return redirect(f"/studio/{new_pid}?msg=" + quote(
            "New Short created from the video - plan its shots next"))

    @app.post("/studio/<int:pid>/plan/generate")
    def studio_plan_generate(pid):
        from . import plan as packplan, webchat
        if sjob.running:
            return _plan_back(pid, error="A job is already running")
        writer = (request.form.get("writer") or "zai").strip()
        judge = (request.form.get("judge") or "deepseek").strip()
        if writer not in webchat.SITES or judge not in webchat.SITES:
            return _plan_back(pid, error="Unknown chat site")
        options = _chat_options(request.form)
        log = sjob.log.append
        job = sjob._real()

        def worker():
            packplan.plan_job(cfg, pid, writer, judge, log,
                              lambda: job.cancel, options)

        sjob.start(worker, f"packaging plan in web chat ({writer} writes, "
                           f"{judge} judges)")
        return _plan_back(pid, msg="Plan run started - a browser window "
                                   "will open")

    @app.post("/studio/<int:pid>/plan/save")
    def studio_plan_save(pid):
        """Keep the user's edits; "apply" also makes the title the
        production's title."""
        from . import plan as packplan
        pdir = studio.prod_dir(cfg, pid)
        plan = packplan.load_plan(pdir)
        form = request.form
        plan["title"] = (form.get("title") or "").strip()
        plan["keyword"] = (form.get("keyword") or "").strip()
        plan["promise"] = (form.get("promise") or "").strip()
        plan["hook"] = (form.get("hook") or "").strip()
        layout = (form.get("layout") or "").strip()
        plan["thumbnail"] = {
            "layout": layout if layout in packplan.LAYOUTS
            else plan["thumbnail"]["layout"],
            "text": thumbnails.clean_text(form.get("thumb_text")),
            "idea": (form.get("thumb_idea") or "").strip()}
        faults = packplan.faults_for(cfg, pid, plan)
        plan["status"] = "ready" if not faults else "draft"
        packplan.save_plan(pdir, plan)
        if form.get("apply") and plan["title"]:
            # a title typed on the page is the person's own choice, so it
            # is passed explicitly (the vetted-candidate rule is for the
            # writer's pick)
            try:
                packplan.apply_plan(cfg, pid, title=plan["title"])
            except ValueError as exc:
                return _plan_back(pid, msg=str(exc))
            return _plan_back(pid, msg="Saved - the title is now this "
                                       "production's title, and the script "
                                       "will be written to this plan")
        return _plan_back(pid, msg="Saved" + (
            "" if not faults else " - still to fix: " + "; ".join(faults[:3])))

    @app.get("/research/job")
    def research_job_status():
        return {"running": research_job.running, "kind": research_job.kind,
                "error": research_job.error,
                "log": list(research_job.log)[-40:]}

    @app.get("/studio/job")
    def studio_job():
        return {"running": sjob.running, "kind": sjob.kind,
                "error": sjob.error, "log": list(sjob.log)[-40:],
                "stage": sjob.stage, "pipeline": sjob.pipeline,
                "paused": sjob.pause_reason, "pid": sjob.pid,
                "seq": sjob.seq}

    # warm the Renderly readiness probe so the first page load is fast too
    threading.Thread(target=lambda: studio.renderly_ready(cfg.renderly_url),
                     daemon=True).start()
    from . import look_routes
    look_routes.register(app, cfg, research_job)
    from . import opening_routes
    opening_routes.register(app, cfg)
    from . import script_rules_routes
    script_rules_routes.register(app, cfg)
    from . import instructions_routes
    instructions_routes.register(app, cfg)
    from . import exploding_routes
    exploding_routes.register(app, cfg, research_job)
    from . import competitor_routes
    competitor_routes.register(app, cfg)
    from . import comment_routes
    comment_routes.register(app, cfg)
    from . import mychannel_routes
    mychannel_routes.register(app, cfg)
    from . import research_scope as _rs
    _rs.carry_scope(app)
    from . import analytics_routes
    analytics_routes.register(app, cfg)

    from . import cueframe_routes
    cueframe_routes.register(app, cfg)
    from . import ytsearch_routes
    ytsearch_routes.register(app, cfg)
    from . import video_routes
    video_routes.register(app, cfg)
    from . import explainer_routes
    explainer_routes.register(app, cfg)
    from . import explainer_channel
    explainer_channel.register(app, cfg)

    return app
