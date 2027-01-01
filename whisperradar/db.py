"""SQLite storage for channels, videos and run history."""

import json
import re
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    channel_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'primary',
    genre TEXT NOT NULL DEFAULT 'general',
    active INTEGER NOT NULL DEFAULT 1,
    added_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- view counts over time: momentum = views gained per day recently
CREATE TABLE IF NOT EXISTS view_snapshots (
    video_id TEXT NOT NULL,
    taken_at TEXT NOT NULL,          -- UTC ISO-8601
    views INTEGER NOT NULL,
    PRIMARY KEY (video_id, taken_at)
);

-- channel size over time: who is growing before their videos look like
-- outliers yet
CREATE TABLE IF NOT EXISTS channel_snapshots (
    channel_id TEXT NOT NULL,
    taken_at TEXT NOT NULL,          -- UTC ISO-8601
    subscribers INTEGER,
    views INTEGER,
    video_count INTEGER,
    PRIMARY KEY (channel_id, taken_at)
);

-- the swipe file: winning patterns the person kept on purpose
CREATE TABLE IF NOT EXISTS swipes (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'thumbnail',
    note TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    thumb_url TEXT NOT NULL DEFAULT '',
    video_id TEXT NOT NULL DEFAULT '',
    channel_name TEXT NOT NULL DEFAULT '',
    genre TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- how each published video of ours did: views at 24h / 7d / 28d
CREATE TABLE IF NOT EXISTS prod_results (
    production_id INTEGER NOT NULL,
    horizon TEXT NOT NULL,            -- '24h' | '7d' | '28d'
    taken_at TEXT NOT NULL,           -- UTC ISO-8601
    hours_after REAL,                 -- hours since publishing when read
    views INTEGER NOT NULL,
    PRIMARY KEY (production_id, horizon)
);

CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES channels(channel_id) ON DELETE CASCADE,
    video_id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    published_at TEXT,
    discovered_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    status TEXT NOT NULL DEFAULT 'new',
    audio_path TEXT,
    transcript_path TEXT,
    duration REAL,
    view_count INTEGER,
    language TEXT,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_videos_status ON videos(status);
-- paging: the dashboard orders by published_at (newest) or view_count (most
-- viewed). These composite indexes match the ORDER BY exactly (including the
-- id tiebreak), so each page walks the index instead of sorting the table.
CREATE INDEX IF NOT EXISTS idx_videos_published
    ON videos(published_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_videos_views
    ON videos(view_count DESC, published_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    finished_at TEXT,
    new_videos INTEGER NOT NULL DEFAULT 0,
    downloaded INTEGER NOT NULL DEFAULT 0,
    transcribed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS productions (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    genre TEXT NOT NULL DEFAULT 'general',
    source_video_id TEXT,
    stage TEXT NOT NULL DEFAULT 'script',
    status TEXT NOT NULL DEFAULT 'active',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS production_steps (
    id INTEGER PRIMARY KEY,
    production_id INTEGER NOT NULL REFERENCES productions(id) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT 'auto',
    status TEXT NOT NULL DEFAULT 'done',
    artifact TEXT,
    detail TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- The channels the USER publishes on (distinct from `channels`, which are the
-- competitor/source channels being monitored for ideas). Mirrored into
-- Renderly lazily: renderly_channel_id is a cache, the name is the identity.
CREATE TABLE IF NOT EXISTS own_channels (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    genre TEXT NOT NULL DEFAULT 'general',
    youtube_handle TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    -- production defaults; NULL/'' means "inherit the global setting"
    default_voice TEXT,
    default_engine TEXT,
    default_render_mode TEXT,
    default_upscale INTEGER,
    bible_dir TEXT,
    refs_dir TEXT,
    -- text defaults seeded into a new production's style.md / bible.md
    style TEXT,
    bible TEXT,
    -- Google Flow project URL used by the FlowBatch engine
    flow_project_url TEXT,
    -- auto-run criteria (NULL = inherit the global setting)
    autorun_enabled INTEGER,
    per_day INTEGER,
    topic_pick TEXT,
    run_window_start TEXT,
    run_window_end TEXT,
    candidate_window_days INTEGER,
    producer_llm_provider TEXT,
    -- Renderly mirror (soft reference: never a FK, always re-resolved)
    renderly_channel_id INTEGER,
    renderly_channel_name TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Global key-value settings (Auto Run criteria and friends). Values are
-- stored as TEXT; settings.py owns their types/defaults.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

# Columns of `videos` that set_video() is allowed to update
_VIDEO_FIELDS = {
    "status",
    "audio_path",
    "transcript_path",
    "duration",
    "view_count",
    "language",
    "error",
    "auto",
    "produced",
    "single",
    "single_lookup",
}

# Groups for videos added one by one (the Single Videos page): the built-in
# Unsorted bucket plus any the user creates ("Scripting", "Storyboard"...).
# Each is a real `channels` row of kind 'single' so every JOIN keeps working,
# but inactive (the feed refresh never reads it as a YouTube channel) and
# `list_channels` leaves them out of the watched list.
GROUP_KIND = "single"
UNSORTED_ID = "unsorted"
UNSORTED_NAME = "Unsorted"


def connect(db_path: Path, timeout: float = 30.0) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()


def _migrate(conn: sqlite3.Connection) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(channels)")}
    if "genre" not in cols:
        conn.execute(
            "ALTER TABLE channels ADD COLUMN genre TEXT NOT NULL DEFAULT 'general'"
        )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(videos)")}
    if "auto" not in cols:
        conn.execute("ALTER TABLE videos ADD COLUMN auto INTEGER NOT NULL DEFAULT 1")
        # videos discovered but never downloaded are backlog, not auto-queue
        conn.execute("UPDATE videos SET auto = 0 WHERE status = 'new'")
    _add_column_if_missing(conn, "videos", "view_count", "INTEGER")
    # Set when a production sourced from this video reaches status='ready' -
    # lets the dashboard show it's already been turned into a finished video
    # and hides it from the "Based on" picker for new productions, without
    # stopping anyone from picking it again: the video row still exists and
    # a "re-enable" action just flips this back to 0.
    _add_column_if_missing(conn, "videos", "produced", "INTEGER NOT NULL DEFAULT 0")
    # 1 = added on the Single Videos page (pasted link), listed there
    _add_column_if_missing(conn, "videos", "single", "INTEGER NOT NULL DEFAULT 0")
    # a pasted link whose details are not read yet: 'auto' (file under the
    # uploader's channel if watched) or 'fixed' (keep the chosen group)
    _add_column_if_missing(conn, "videos", "single_lookup", "TEXT")
    cols = {row[1] for row in conn.execute("PRAGMA table_info(productions)")}
    if "llm_provider" not in cols:
        conn.execute("ALTER TABLE productions ADD COLUMN llm_provider TEXT")
    if "extra_prompt" not in cols:
        conn.execute("ALTER TABLE productions ADD COLUMN extra_prompt TEXT")
    if "work_dir" not in cols:
        conn.execute("ALTER TABLE productions ADD COLUMN work_dir TEXT")
    if "stage_extras" not in cols:
        conn.execute("ALTER TABLE productions ADD COLUMN stage_extras TEXT")
        # seed per-stage directions from the old shared field (LLM stages only)
        for pid, old in conn.execute(
                "SELECT id, extra_prompt FROM productions"
                " WHERE extra_prompt IS NOT NULL AND TRIM(extra_prompt) != ''"):
            conn.execute(
                "UPDATE productions SET stage_extras = ? WHERE id = ?",
                (json.dumps({"style": old, "script": old, "shots": old}), pid))
    if "stage_providers" not in cols:
        conn.execute("ALTER TABLE productions ADD COLUMN stage_providers TEXT")
    if "render_mode" not in cols:
        conn.execute("ALTER TABLE productions ADD COLUMN render_mode TEXT")
    if "voice" not in cols:
        conn.execute("ALTER TABLE productions ADD COLUMN voice TEXT")
    if "own_channel_id" not in cols:
        conn.execute("ALTER TABLE productions ADD COLUMN own_channel_id INTEGER")
    if "channel_no" not in cols:
        # the production's number inside its own channel (channel A #1, #2 ...;
        # channel B #1 ...). Display only: the id stays the key everywhere.
        conn.execute("ALTER TABLE productions ADD COLUMN channel_no INTEGER")
    _backfill_channel_numbers(conn)
    if "handover" not in cols:
        # JSON {"plan": template id, "script": template id}: what the judge
        # passes to the writer (handover.py); NULL = the default template
        conn.execute("ALTER TABLE productions ADD COLUMN handover TEXT")
    if "frame" not in cols:
        # picture frame: NULL/"16:9" = landscape, "9:16" = vertical (Shorts).
        # Copied from the channel when the production is created; locked once
        # images start (frames.py)
        conn.execute("ALTER TABLE productions ADD COLUMN frame TEXT")
    _migrate_own_channels(conn)
    for column, decl in (("flow_project_url", "TEXT"),
                         ("flow_account", "TEXT"),
                         ("run_window_start", "TEXT"),
                         ("run_window_end", "TEXT"),
                         ("candidate_window_days", "INTEGER"),
                         ("producer_llm_provider", "TEXT"),
                         ("style", "TEXT"),
                         ("bible", "TEXT"),
                         ("script_min_rating", "REAL"),
                         ("scene_plan_min_rating", "REAL"),
                         # narration speed (ffmpeg atempo after the voice is made); NULL = inherit
                         ("narration_speed", "REAL"),
                         # provider-specific TTS settings JSON keyed by provider; NULL = inherit
                         ("tts_settings", "TEXT"),
                         ("script_max_overlap", "REAL"),
                         ("script_max_attempts", "INTEGER"),
                         ("script_judge_provider", "TEXT"),
                         ("shotlist_min_alignment", "REAL"),
                         ("shotlist_max_attempts", "INTEGER"),
                         ("shotlist_judge_provider", "TEXT"),
                         ("render_target", "TEXT"),
                         ("render_resolution", "TEXT"),
                         ("frame", "TEXT"),
                         ("generate_references", "INTEGER"),
                         # animated opening (motion.py): per channel only
                         ("animate_enabled", "INTEGER"),
                         ("animate_seconds", "INTEGER"),
                         ("animate_model", "TEXT"),
                         # Flow native: upscale level (off|1k|2k|4k) for the
                         # one local ESRGAN pass; NULL = inherit
                         ("flow_native_upscale", "TEXT"),
                         # planning-brief profile: motion preset key (NULL =
                         # standard) + free-text presentation / narrator staging
                         ("brief_motion", "TEXT"),
                         ("brief_presentation", "TEXT"),
                         # 1 = the planning brief may use reveal shots (items
                         # shown one at a time); NULL = off
                         ("brief_reveal", "INTEGER"),
                         # the channel's sound effect name for reveal shots
                         # (NULL = "pop")
                         ("brief_sfx", "TEXT"),
                         # 1 = the renderer draws text itself (shotlist "overlays"):
                         # images are made WITHOUT readable text
                         ("brief_text_overlays", "INTEGER"),
                         # 1 = a phone / laptop / tablet that carries figures or
                         # messages is drawn with its screen turned away and the
                         # information as a small floating overlay beside it
                         ("brief_device_overlay", "INTEGER"),
                         # hold range (seconds) laid over the motion preset
                         ("brief_min_hold", "REAL"),
                         ("brief_max_hold", "REAL"),
                         # the "custom" motion preset: JSON spec (allowed
                         # codes, limits, free-text rules)
                         ("brief_custom", "TEXT"),
                         # shot-type caps + host-in-frame shares (JSON, see
                         # briefs.normalize_types); NULL = inherit the global caps
                         ("brief_types", "TEXT"),
                         # monitored (watched) channels whose videos this
                         # channel draws its sources from: JSON list of
                         # channels.channel_id; empty = all of them
                         ("watched_channels", "TEXT"),
                         # hand-over template per stage: JSON {"plan": id,
                         # "script": id}; NULL = Style only (handover.py)
                         ("handover_default", "TEXT"),
                         # ImgToVideo option overrides: flat JSON
                         # {"motion.easing": ...}; NULL = inherit the global ones
                         ("video_options", "TEXT"),
                         # writing-style variant ("time-beat"/"classic");
                         # NULL = inherit the global setting
                         ("style_variant", "TEXT"),
                         # frame density (minimal/moderate/rich); NULL = rich
                         ("visual_density", "TEXT"),
                         # the channel's FIXED narration writing style: stage 1
                         # loads it into every production (never generated)
                         ("writing_style", "TEXT")):
        _add_column_if_missing(conn, "own_channels", column, decl)
    _add_column_if_missing(conn, "own_channels", "opening_styles", "TEXT")
    # the channel's own script rules: they override the app's default rules
    _add_column_if_missing(conn, "own_channels", "script_rules", "TEXT")
    # permanent short label for the channel (NATURE, TLM ...): production
    # labels are CODE-number and survive a rename
    _add_column_if_missing(conn, "own_channels", "code", "TEXT")
    _add_column_if_missing(conn, "own_channels", "banana3", "INTEGER")
    _assign_channel_codes(conn)
    _add_column_if_missing(conn, "productions", "opening_config", "TEXT")
    _add_column_if_missing(conn, "productions", "banana3", "INTEGER")
    # how long a recorded step took (seconds); NULL for steps recorded before
    # this existed or outside a job
    _add_column_if_missing(conn, "production_steps", "duration_seconds", "REAL")
    _add_column_if_missing(conn, "productions", "warning", "TEXT")
    # set on productions imported from CueFrame (see cueframe_import)
    _add_column_if_missing(conn, "productions", "cueframe_id", "TEXT")
    _add_column_if_missing(conn, "productions", "cueframe_export", "TEXT")
    _add_column_if_missing(conn, "productions", "style_variant", "TEXT")
    _add_column_if_missing(conn, "productions", "visual_density", "TEXT")
    _add_column_if_missing(conn, "productions", "flow_project_url", "TEXT")
    _add_column_if_missing(conn, "productions", "flow_project_id", "TEXT")
    # autorun marks productions the producer created, so auto-resume only ever
    # touches its own work and never a production you are building by hand
    _add_column_if_missing(conn, "productions", "autorun", "INTEGER")
    _add_column_if_missing(conn, "productions", "last_attempt_at", "TEXT")
    # a production may override the channel's style/bible; the flag says
    # "use this production's own file" instead of the live channel value
    _add_column_if_missing(conn, "productions", "style_override", "INTEGER")
    _add_column_if_missing(conn, "productions", "bible_override", "INTEGER")
    # set once a "ready" production is actually published (e.g. uploaded
    # to YouTube) - distinct from status="ready", which only means it
    # passed review and is waiting to be published
    _add_column_if_missing(conn, "productions", "published_at", "TEXT")
    _add_column_if_missing(conn, "productions", "youtube_queued_at", "TEXT")
    _add_column_if_missing(conn, "productions", "youtube_video_id", "TEXT")
    # FlowImagesGen was renamed to FlowBatch (2026-09-25); carry the stored
    # engine choice over so channels keep their engine
    conn.execute("UPDATE own_channels SET default_engine = 'flowbatch'"
                 " WHERE default_engine = 'flowimagesgen'")
    conn.execute("UPDATE settings SET value = 'flowbatch'"
                 " WHERE key = 'default_engine' AND value = 'flowimagesgen'")
    # stage runners used to auto-pin the production's llm_provider, which then
    # silently outranked the Default LLM forever (a deleted provider kept
    # "coming back"). The pin was implicit, never deliberate - clear it ONCE
    # so productions follow the channel/global default again; the runners no
    # longer write it, so nothing re-pins it afterwards
    if get_setting(conn, "migration_llm_provider_cleared") is None:
        conn.execute("UPDATE productions SET llm_provider = NULL")
        set_setting(conn, "migration_llm_provider_cleared", "1")


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str,
                           decl: str) -> None:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _migrate_own_channels(conn: sqlite3.Connection) -> None:
    """own_channels shipped with NOT NULL defaults, which made "inherit the
    global setting" impossible. Rebuild it with nullable columns, preserving
    any rows (the table is new, so it is normally empty)."""
    info = {row[1]: row for row in conn.execute("PRAGMA table_info(own_channels)")}
    if not info or info["default_engine"][3] == 0:  # notnull flag clear
        return
    conn.executescript("""
        ALTER TABLE own_channels RENAME TO own_channels_old;
        CREATE TABLE own_channels (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            genre TEXT NOT NULL DEFAULT 'general',
            youtube_handle TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            default_voice TEXT,
            default_engine TEXT,
            default_render_mode TEXT,
            default_upscale INTEGER,
            bible_dir TEXT,
            refs_dir TEXT,
            autorun_enabled INTEGER,
            per_day INTEGER,
            topic_pick TEXT,
            renderly_channel_id INTEGER,
            renderly_channel_name TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );
        INSERT INTO own_channels (id, name, description, genre, youtube_handle,
            active, default_voice, default_engine, default_render_mode,
            default_upscale, bible_dir, refs_dir, autorun_enabled, per_day,
            topic_pick, renderly_channel_id, renderly_channel_name, created_at)
        SELECT id, name, description, genre, youtube_handle, active,
            default_voice, default_engine, default_render_mode,
            default_upscale, bible_dir, refs_dir, autorun_enabled, per_day,
            topic_pick, renderly_channel_id, renderly_channel_name, created_at
        FROM own_channels_old;
        DROP TABLE own_channels_old;
    """)


def add_channel(
    conn, name: str, channel_id: str, kind: str = "primary", genre: str = "general"
) -> None:
    # Re-adding a paused channel reactivates it: adding is an explicit
    # "watch this again", so the channel must not silently stay pruned.
    conn.execute(
        "INSERT INTO channels (name, channel_id, kind, genre) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(channel_id) DO UPDATE SET"
        " name = excluded.name, kind = excluded.kind, genre = excluded.genre,"
        " active = 1",
        (name, channel_id, kind, genre),
    )
    conn.commit()


def sync_channels(conn, channels: list[dict]) -> int:
    """Upsert channels declared in config.yaml. Keeps existing videos intact.

    `active` is only written when the config entry states it explicitly:
    a channel paused in the UI must survive the sync that runs on every page
    load, or pruning would be impossible for config-declared channels."""
    changed = 0
    for ch in channels:
        if not ch.get("id"):
            continue
        explicit_active = "active" in ch
        updates = ["name = excluded.name", "kind = excluded.kind",
                   "genre = excluded.genre"]
        if explicit_active:
            updates.append("active = excluded.active")
        sql = (
            "INSERT INTO channels (name, channel_id, kind, genre, active)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(channel_id) DO UPDATE SET " + ", ".join(updates)
        )
        cur = conn.execute(sql, (ch["name"], ch["id"], ch.get("kind", "primary"),
                                 ch.get("genre") or "general",
                                 1 if ch.get("active", True) else 0))
        changed += cur.rowcount
    conn.commit()
    return changed


def list_channels(conn, active_only: bool = False,
                  include_unsorted: bool = False):
    """Watched channels. Single Videos groups (Unsorted and the user's own)
    are not YouTube channels, so they are left out unless asked for."""
    clauses, params = [], []
    if active_only:
        clauses.append("active = 1")
    if not include_unsorted:
        clauses.append("kind != ?")
        params.append(GROUP_KIND)
    sql = "SELECT * FROM channels"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    return conn.execute(sql, params).fetchall()


def list_groups(conn):
    """Single Videos groups: Unsorted first, then the user's by name."""
    return conn.execute(
        "SELECT * FROM channels WHERE kind = ?"
        " ORDER BY channel_id != ?, lower(name)",
        (GROUP_KIND, UNSORTED_ID)).fetchall()


def add_group(conn, name: str, genre: str = "general") -> str:
    """Create a Single Videos group; returns its id. Raises ValueError when
    the name is empty or already used by a group or watched channel."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Enter a group name")
    if conn.execute("SELECT 1 FROM channels WHERE lower(name) = lower(?)",
                    (name,)).fetchone():
        raise ValueError(f"'{name}' already exists")
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "group"
    group_id, n = f"grp-{slug}", 2
    while conn.execute("SELECT 1 FROM channels WHERE channel_id = ?",
                       (group_id,)).fetchone():
        group_id, n = f"grp-{slug}-{n}", n + 1
    conn.execute(
        "INSERT INTO channels (name, channel_id, kind, genre, active)"
        " VALUES (?, ?, ?, ?, 0)",
        (name, group_id, GROUP_KIND, (genre or "").strip() or "general"))
    conn.commit()
    return group_id


def delete_group(conn, group_id: str) -> None:
    conn.execute("DELETE FROM channels WHERE channel_id = ? AND kind = ?"
                 " AND channel_id != ?", (group_id, GROUP_KIND, UNSORTED_ID))
    conn.commit()


def update_video_info(conn, video_id: str, info: dict) -> None:
    """Fill in a queued pasted link's details once yt-dlp has read them."""
    conn.execute(
        "UPDATE videos SET title = ?, url = ?, published_at = ?,"
        " view_count = ?, duration = ? WHERE video_id = ?",
        (info.get("title") or video_id, info.get("url") or "",
         info.get("published_at"), info.get("view_count"),
         info.get("duration"), video_id))
    conn.commit()


def next_single_queued(conn):
    """Oldest pasted link still waiting for its transcript, or None."""
    return conn.execute(
        "SELECT * FROM videos WHERE single = 1"
        " AND status IN ('new', 'downloaded') ORDER BY id LIMIT 1"
    ).fetchone()


def ensure_unsorted_channel(conn) -> None:
    """Create the inactive Unsorted bucket once; never reactivates it."""
    conn.execute(
        "INSERT OR IGNORE INTO channels (name, channel_id, kind, genre, active)"
        " VALUES (?, ?, ?, 'general', 0)",
        (UNSORTED_NAME, UNSORTED_ID, GROUP_KIND),
    )
    conn.commit()


def list_single_videos(conn):
    """Videos added on the Single Videos page, newest first."""
    return conn.execute(
        "SELECT v.*, c.name AS channel_name, c.genre AS channel_genre FROM videos v"
        " JOIN channels c ON c.channel_id = v.channel_id"
        " WHERE v.single = 1 ORDER BY v.id DESC"
    ).fetchall()


def set_video_channel(conn, video_id: str, channel_id: str) -> None:
    conn.execute("UPDATE videos SET channel_id = ? WHERE video_id = ?",
                 (channel_id, video_id))
    conn.commit()


def remove_channel(conn, key: str) -> bool:
    cur = conn.execute(
        "DELETE FROM channels WHERE channel_id = ? OR lower(name) = lower(?)",
        (key, key),
    )
    conn.commit()
    return cur.rowcount > 0


_CHANNEL_FIELDS = {"name", "kind", "genre", "active"}


def update_channel(conn, channel_id: str, **fields) -> None:
    cols, vals = [], []
    for key, value in fields.items():
        if key not in _CHANNEL_FIELDS:
            raise ValueError(f"Unknown channel field: {key}")
        cols.append(f"{key} = ?")
        vals.append(value)
    vals.append(channel_id)
    conn.execute(f"UPDATE channels SET {', '.join(cols)} WHERE channel_id = ?", vals)
    conn.commit()


def get_channel(conn, key: str):
    return conn.execute(
        "SELECT * FROM channels WHERE channel_id = ? OR lower(name) = lower(?)",
        (key, key),
    ).fetchone()


def upsert_video(conn, channel_id: str, video: dict, auto: int = 1) -> bool:
    """Insert a video if new. Returns True when a row was created.

    auto=0 marks backlog (pre-existing uploads found at first sync) which are
    only downloaded when explicitly queued.
    """
    cur = conn.execute(
        "INSERT OR IGNORE INTO videos (channel_id, video_id, title, url,"
        " published_at, view_count, auto) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            channel_id,
            video["video_id"],
            video.get("title", ""),
            video.get("url", ""),
            video.get("published_at"),
            video.get("view_count"),
            auto,
        ),
    )
    conn.commit()
    return cur.rowcount == 1


def upsert_videos(conn, channel_id: str, videos: list[dict],
                  auto: int = 0) -> int:
    """Bulk-insert videos (INSERT OR IGNORE), one transaction. Returns the
    number of rows actually created - used when importing a full channel
    history, which can be thousands of entries."""
    rows = [
        (
            channel_id,
            video["video_id"],
            video.get("title", ""),
            video.get("url", ""),
            video.get("published_at"),
            video.get("view_count"),
            auto,
        )
        for video in videos
        if video.get("video_id")
    ]
    if not rows:
        return 0
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO videos (channel_id, video_id, title, url,"
        " published_at, view_count, auto) VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    created = conn.total_changes - before
    record_snapshots(conn, [(r[1], r[5]) for r in rows])
    return created


SNAPSHOT_GAP_HOURS = 6


def record_snapshots(conn, pairs, now=None,
                     min_gap_hours: float = SNAPSHOT_GAP_HOURS) -> int:
    """Remember (video_id, views) pairs with the time, at most one snapshot
    per video per `min_gap_hours`, so a refresh loop cannot flood the table.
    Returns how many were stored."""
    import datetime as _dt
    now = now or _dt.datetime.now(_dt.timezone.utc)
    stamp = now.astimezone(_dt.timezone.utc).isoformat(timespec="seconds")
    cutoff = (now - _dt.timedelta(hours=min_gap_hours)).astimezone(
        _dt.timezone.utc).isoformat(timespec="seconds")
    stored = 0
    for video_id, views in pairs:
        if not video_id or views is None:
            continue
        last = conn.execute(
            "SELECT MAX(taken_at) FROM view_snapshots WHERE video_id = ?",
            (video_id,)).fetchone()[0]
        if last and last > cutoff:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO view_snapshots (video_id, taken_at, views)"
            " VALUES (?, ?, ?)", (video_id, stamp, int(views)))
        stored += 1
    conn.commit()
    return stored


def list_snapshots(conn, since_days: int = 60, now=None) -> dict:
    """{video_id: [(datetime, views), ...]} oldest first, for the last
    `since_days` days."""
    import datetime as _dt
    now = now or _dt.datetime.now(_dt.timezone.utc)
    since = (now - _dt.timedelta(days=since_days)).astimezone(
        _dt.timezone.utc).isoformat(timespec="seconds")
    out: dict = {}
    for row in conn.execute(
            "SELECT video_id, taken_at, views FROM view_snapshots"
            " WHERE taken_at >= ? ORDER BY taken_at", (since,)):
        try:
            when = _dt.datetime.fromisoformat(row[1])
        except ValueError:
            continue
        out.setdefault(row[0], []).append((when, row[2]))
    return out


CHANNEL_SNAPSHOT_GAP_HOURS = 22      # a day, minus a little clock drift


def record_channel_snapshots(conn, stats: list[dict], now=None,
                             min_gap_hours: float = CHANNEL_SNAPSHOT_GAP_HOURS
                             ) -> int:
    """stats: [{channel_id, subscribers, views, video_count}]. At most one
    snapshot per channel per day. Returns how many were stored."""
    import datetime as _dt
    now = now or _dt.datetime.now(_dt.timezone.utc)
    stamp = now.astimezone(_dt.timezone.utc).isoformat(timespec="seconds")
    cutoff = (now - _dt.timedelta(hours=min_gap_hours)).astimezone(
        _dt.timezone.utc).isoformat(timespec="seconds")
    stored = 0
    for s in stats:
        cid = s.get("channel_id")
        if not cid:
            continue
        last = conn.execute(
            "SELECT MAX(taken_at) FROM channel_snapshots"
            " WHERE channel_id = ?", (cid,)).fetchone()[0]
        if last and last > cutoff:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO channel_snapshots"
            " (channel_id, taken_at, subscribers, views, video_count)"
            " VALUES (?, ?, ?, ?, ?)",
            (cid, stamp, s.get("subscribers"), s.get("views"),
             s.get("video_count")))
        stored += 1
    conn.commit()
    return stored


def list_channel_snapshots(conn, since_days: int = 90, now=None) -> dict:
    """{channel_id: [{taken_at, subscribers, views, video_count}, ...]}
    oldest first, for the last `since_days` days."""
    import datetime as _dt
    now = now or _dt.datetime.now(_dt.timezone.utc)
    since = (now - _dt.timedelta(days=since_days)).astimezone(
        _dt.timezone.utc).isoformat(timespec="seconds")
    out: dict = {}
    for row in conn.execute(
            "SELECT channel_id, taken_at, subscribers, views, video_count"
            " FROM channel_snapshots WHERE taken_at >= ? ORDER BY taken_at",
            (since,)):
        out.setdefault(row[0], []).append(
            {"taken_at": row[1], "subscribers": row[2], "views": row[3],
             "video_count": row[4]})
    return out


SWIPE_KINDS = ("thumbnail", "title", "hook", "structure")


def add_swipe(conn, kind: str = "thumbnail", title: str = "", note: str = "",
              video_id: str = "", channel_name: str = "", genre: str = "",
              thumb_url: str = "") -> int:
    """Save a winning pattern. Re-saving the same video+kind returns the
    existing row instead of duplicating it."""
    if video_id:
        dup = conn.execute(
            "SELECT id FROM swipes WHERE video_id = ? AND kind = ?",
            (video_id, kind)).fetchone()
        if dup:
            return dup["id"]
    cur = conn.execute(
        "INSERT INTO swipes (kind, note, title, thumb_url, video_id,"
        " channel_name, genre) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (kind, note, title, thumb_url, video_id, channel_name, genre))
    conn.commit()
    return cur.lastrowid


def list_swipes(conn, limit: int = 50, kind: str = "") -> list[dict]:
    sql = "SELECT * FROM swipes"
    args: list = []
    if kind:
        sql += " WHERE kind = ?"
        args.append(kind)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in conn.execute(sql, args)]


def delete_swipe(conn, swipe_id: int) -> None:
    conn.execute("DELETE FROM swipes WHERE id = ?", (swipe_id,))
    conn.commit()


def set_view_counts(conn, videos: list[dict]) -> int:
    """Update the stored view count for videos that already exist.

    Used when a channel's history is re-read: INSERT OR IGNORE never touches an
    existing row, so the counts would otherwise stay stale. Returns the number
    of rows matched."""
    rows = [
        (video["view_count"], video["video_id"])
        for video in videos
        if video.get("video_id") and video.get("view_count") is not None
    ]
    if not rows:
        return 0
    before = conn.total_changes
    conn.executemany(
        "UPDATE videos SET view_count = ? WHERE video_id = ?", rows)
    conn.commit()
    changed = conn.total_changes - before
    record_snapshots(conn, [(r[1], r[0]) for r in rows])
    return changed


def set_video(conn, video_id: str, **fields) -> None:
    cols, vals = [], []
    for key, value in fields.items():
        if key not in _VIDEO_FIELDS:
            raise ValueError(f"Unknown video field: {key}")
        cols.append(f"{key} = ?")
        vals.append(value)
    vals.append(video_id)
    conn.execute(f"UPDATE videos SET {', '.join(cols)} WHERE video_id = ?", vals)
    conn.commit()


def delete_video(conn, video_id: str) -> None:
    conn.execute("DELETE FROM videos WHERE video_id = ?", (video_id,))
    conn.commit()


def get_video(conn, video_id: str):
    return conn.execute(
        "SELECT v.*, c.name AS channel_name, c.genre AS channel_genre FROM videos v"
        " JOIN channels c ON c.channel_id = v.channel_id WHERE v.video_id = ?",
        (video_id,),
    ).fetchone()


def _video_filters(status: str | None, genre: str | None, backlog: bool,
                   channel: str | None, q: str | None = None,
                   produced: int | None = None, active_only: bool = False):
    clauses, params = [], []
    if active_only:
        clauses.append("c.active = 1")
    if backlog:
        clauses.append("v.auto = 0")
        clauses.append("v.status = 'new'")
    if status:
        clauses.append("v.status = ?")
        params.append(status)
    if genre:
        clauses.append("c.genre = ?")
        params.append(genre)
    chans = ([channel] if isinstance(channel, str) else list(channel or []))
    chans = [c for c in chans if c]
    if chans:
        # one or several channels (the dashboard's channel picker)
        one = "(c.channel_id = ? OR lower(c.name) = lower(?))"
        clauses.append("(" + " OR ".join([one] * len(chans)) + ")")
        for c in chans:
            params.extend([c, c])
    if q:
        clauses.append("v.title LIKE ?")
        params.append(f"%{q}%")
    if produced is not None:
        clauses.append("v.produced = ?")
        params.append(produced)
    return clauses, params


def _video_order(sort: str | None) -> str:
    """ORDER BY for the video list. `id` is the final tiebreak so paging is
    stable when view counts or publish dates are equal. SQLite sorts NULLs
    last on DESC, so unrecorded view counts sink to the bottom."""
    if sort == "views":
        return " ORDER BY v.view_count DESC, v.published_at DESC, v.id DESC"
    return " ORDER BY v.published_at DESC, v.id DESC"


def count_videos(conn, status: str | None = None, genre: str | None = None,
                 backlog: bool = False, channel: str | None = None,
                 q: str | None = None, produced: int | None = None,
                 active_only: bool = False) -> int:
    sql = ("SELECT COUNT(*) FROM videos v"
           " JOIN channels c ON c.channel_id = v.channel_id")
    clauses, params = _video_filters(status, genre, backlog, channel, q,
                                     produced, active_only=active_only)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return conn.execute(sql, params).fetchone()[0]


def get_videos(conn, status: str | None = None, genre: str | None = None,
               backlog: bool = False, channel: str | None = None,
               limit: int | None = None, offset: int = 0,
               sort: str | None = None, q: str | None = None,
               produced: int | None = None, active_only: bool = False):
    sql = ("SELECT v.*, c.name AS channel_name, c.genre AS channel_genre FROM videos v"
           " JOIN channels c ON c.channel_id = v.channel_id")
    clauses, params = _video_filters(status, genre, backlog, channel, q,
                                     produced, active_only=active_only)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += _video_order(sort)
    if limit:
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    return conn.execute(sql, params).fetchall()


# what the topic picker shows next to a source that is taken, by the status of
# the production built on it
SOURCE_USE_LABELS = {"active": "in production", "ready": "ready",
                     "youtube_queued": "queued on YouTube",
                     "published": "published", "unlisted": "unlisted",
                     "failed": "failed"}


def source_use_tags(conn, own_channel_id, videos) -> dict[str, str]:
    """{video_id: label} for the source videos that are already taken IN THIS
    CHANNEL, so the topic picker greys them out. Per channel: the same video
    used by another channel's production stays free here. `own_channel_id` is
    the channel's id, 0 for "no channel" (productions without one), None for
    no channel at all (nothing is matched).

    A video flagged `produced` with no production anywhere (marked by hand on
    the dashboard) is taken for every channel - there is no channel to ask."""
    ids = [v["video_id"] for v in videos]
    if not ids:
        return {}
    tags: dict[str, str] = {}
    if own_channel_id is not None:
        where = ("own_channel_id IS NULL" if not own_channel_id
                 else "own_channel_id = ?")
        params = [] if not own_channel_id else [own_channel_id]
        rows = conn.execute(
            "SELECT source_video_id, status FROM productions"
            f" WHERE source_video_id IS NOT NULL AND {where}", params
        ).fetchall()
        best: dict[str, int] = {}
        order = ["active", "ready", "youtube_queued", "published", "unlisted",
                 "failed"]
        for r in rows:
            status = r["status"] if r["status"] in order else "active"
            rank = order.index(status)
            if r["source_video_id"] not in best or rank < best[
                    r["source_video_id"]]:
                best[r["source_video_id"]] = rank
                tags[r["source_video_id"]] = SOURCE_USE_LABELS[status]
    anywhere = {r[0] for r in conn.execute(
        "SELECT DISTINCT source_video_id FROM productions"
        " WHERE source_video_id IS NOT NULL")}
    for v in videos:
        if v["produced"] and v["video_id"] not in anywhere:
            tags.setdefault(v["video_id"], "marked produced")
    wanted = set(ids)
    return {vid: tag for vid, tag in tags.items() if vid in wanted}


def source_uses(conn, video_ids) -> dict[str, list[dict]]:
    """{video_id: [{"id", "status", "label", "channel"}]} for every production
    built on one of these source videos, in ANY channel and ANY state, so the
    Research page can show a video that is already taken before a second
    production is started on it. A video flagged `produced` by hand with no
    production anywhere gets a single "marked produced" entry."""
    ids = [v for v in video_ids if v]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT p.id, p.source_video_id AS vid, p.status,"
        " COALESCE(o.name, '') AS channel FROM productions p"
        " LEFT JOIN own_channels o ON o.id = p.own_channel_id"
        f" WHERE p.source_video_id IN ({marks}) ORDER BY p.id", ids).fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        status = r["status"] or "active"
        out.setdefault(r["vid"], []).append({
            "id": r["id"], "status": status,
            "label": SOURCE_USE_LABELS.get(status, status),
            "channel": r["channel"]})
    for r in conn.execute(
            f"SELECT video_id FROM videos WHERE produced = 1"
            f" AND video_id IN ({marks})", ids):
        out.setdefault(r[0], [{"id": None, "status": "marked",
                               "label": "marked produced", "channel": ""}])
    return out


def source_in_channel(conn, video_id: str, own_channel_id):
    """The production already built on this source in this channel (the
    newest), or None."""
    where = ("own_channel_id IS NULL" if not own_channel_id
             else "own_channel_id = ?")
    params = [video_id] + ([] if not own_channel_id else [own_channel_id])
    return conn.execute(
        "SELECT id, title, status FROM productions"
        f" WHERE source_video_id = ? AND {where} ORDER BY id DESC LIMIT 1",
        params).fetchone()


def get_videos_page(conn, status: str | None = None, genre: str | None = None,
                    backlog: bool = False, channel: str | None = None,
                    q: str | None = None, sort: str | None = None,
                    limit: int = 50, offset: int = 0,
                    produced: int | None = None, active_only: bool = False):
    """One page of videos plus the total number of matching rows.

    Deliberately two queries: a `COUNT(*) OVER ()` would force SQLite to
    materialise and sort the whole result set, which defeats the paging
    indexes (each request would sort every row instead of walking the index).
    """
    rows = get_videos(conn, status=status, genre=genre, backlog=backlog,
                      channel=channel, q=q, sort=sort, limit=limit,
                      offset=offset, produced=produced, active_only=active_only)
    total = count_videos(conn, status=status, genre=genre, backlog=backlog,
                         channel=channel, q=q, produced=produced,
                         active_only=active_only)
    return rows, total


def get_pending_downloads(conn):
    return conn.execute(
        "SELECT v.*, c.name AS channel_name, c.genre AS channel_genre FROM videos v"
        " JOIN channels c ON c.channel_id = v.channel_id"
        " WHERE v.status = 'new' AND v.auto = 1 AND c.active = 1"
        " ORDER BY v.published_at"
    ).fetchall()


def get_pending_transcripts(conn):
    return conn.execute(
        "SELECT v.*, c.name AS channel_name, c.genre AS channel_genre FROM videos v"
        " JOIN channels c ON c.channel_id = v.channel_id"
        " WHERE v.status = 'downloaded' AND c.active = 1 ORDER BY v.published_at"
    ).fetchall()


def reset_errors(conn) -> int:
    """Move errored videos back to their retry state. Returns count."""
    total = 0
    cur = conn.execute(
        "UPDATE videos SET status = 'downloaded', error = NULL"
        " WHERE status = 'error' AND audio_path IS NOT NULL"
    )
    total += cur.rowcount
    cur = conn.execute(
        "UPDATE videos SET status = 'new', error = NULL WHERE status = 'error'"
    )
    total += cur.rowcount
    conn.commit()
    return total


def start_run(conn) -> int:
    cur = conn.execute("INSERT INTO runs DEFAULT VALUES")
    conn.commit()
    return cur.lastrowid


# ---------------------------------------------------------------- studio ---

STAGES = ["style", "script", "audio", "srt", "shots", "refs", "images",
          "motion", "merge", "review"]

_PROD_FIELDS = {"youtube_video_id", "title", "genre", "stage", "status", "notes",
                "source_video_id", "llm_provider", "extra_prompt", "work_dir",
                "stage_extras", "stage_providers", "render_mode", "voice",
                "own_channel_id", "warning", "flow_project_url",
                "flow_project_id", "autorun", "last_attempt_at",
                "style_override", "bible_override", "published_at",
                "style_variant", "visual_density", "banana3",
                "handover", "opening_config", "frame"}


def stage_extra(prod, stage: str) -> str:
    """Per-stage additional direction for the LLM (JSON map in stage_extras)."""
    try:
        data = json.loads(prod["stage_extras"] or "{}")
    except (ValueError, TypeError):
        data = {}
    value = data.get(stage) if isinstance(data, dict) else None
    return value if isinstance(value, str) else ""


def stage_provider(prod, stage: str) -> str | None:
    """The LLM chosen for one stage (JSON map in stage_providers), or None.

    A None means "no override": the stage follows the global Default LLM."""
    try:
        data = json.loads(prod["stage_providers"] or "{}")
    except (ValueError, TypeError):
        data = {}
    value = data.get(stage) if isinstance(data, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def set_stage_provider(conn, pid: int, stage: str, name: str | None) -> None:
    """Remember (name) or clear (None) a stage's LLM override."""
    prod = get_production(conn, pid)
    try:
        data = json.loads((prod["stage_providers"] if prod else None) or "{}")
    except (ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if name:
        data[stage] = name
    else:
        data.pop(stage, None)
    update_production(conn, pid, stage_providers=json.dumps(data))


def _backfill_channel_numbers(conn) -> None:
    """Give every production without a channel number the next one in its
    channel, oldest first. Idempotent; numbers are never reused or shifted."""
    rows = conn.execute(
        "SELECT id, own_channel_id FROM productions WHERE channel_no IS NULL"
        " ORDER BY created_at, id").fetchall()
    for r in rows:
        conn.execute("UPDATE productions SET channel_no = ? WHERE id = ?",
                     (take_channel_no(conn, r[1]), r[0]))
    if rows:
        conn.commit()


def take_channel_no(conn, own_channel_id) -> int:
    """Hand out the next number in a channel. A counter per channel (0 = no
    channel) makes sure a deleted production's number is never given again."""
    conn.execute("CREATE TABLE IF NOT EXISTS channel_counters ("
                 "chan INTEGER PRIMARY KEY, last_no INTEGER NOT NULL)")
    key = own_channel_id or 0
    seen = conn.execute(
        "SELECT MAX(channel_no) FROM productions WHERE "
        + ("own_channel_id IS NULL" if not key else "own_channel_id = ?"),
        () if not key else (key,)).fetchone()[0] or 0
    row = conn.execute("SELECT last_no FROM channel_counters WHERE chan = ?",
                       (key,)).fetchone()
    number = max(seen, row[0] if row else 0) + 1
    conn.execute("INSERT INTO channel_counters (chan, last_no) VALUES (?, ?)"
                 " ON CONFLICT(chan) DO UPDATE SET last_no = excluded.last_no",
                 (key, number))
    return number


# codes picked by the owner for the channels that exist today; everything
# else gets initials. Only used once, when a channel has no code yet.
PREFERRED_CODES = {"the nature made us": "NATURE", "to live and more": "TLM",
                   "simply ai explained": "AI"}


def normalize_channel_code(raw) -> str:
    code = re.sub(r"\s+", "", str(raw or "")).upper()
    if not re.fullmatch(r"[A-Z0-9]{1,8}", code):
        raise ValueError("A channel code is 1-8 letters or digits, e.g. NATURE or TLM")
    return code


def derive_channel_code(name: str, taken) -> str:
    """Initials of the name (never reused: a clash gets a digit)."""
    taken = {t.upper() for t in taken}
    preferred = PREFERRED_CODES.get((name or "").strip().lower())
    words = [w for w in re.findall(r"[A-Za-z0-9]+", name or "")
             if w.lower() not in ("and", "of")]
    base = preferred or ("".join(w[0] for w in words).upper() or "CH")[:6]
    code, n = base, 2
    while code in taken:
        code, n = f"{base}{n}", n + 1
    return code


def _assign_channel_codes(conn) -> None:
    """Give every channel without a code one, once; then keep codes unique."""
    rows = conn.execute("SELECT id, name, code FROM own_channels ORDER BY id").fetchall()
    taken = {r[2].upper() for r in rows if r[2]}
    changed = False
    for r in rows:
        if not r[2]:
            code = derive_channel_code(r[1], taken)
            taken.add(code)
            conn.execute("UPDATE own_channels SET code = ? WHERE id = ?", (code, r[0]))
            changed = True
    if changed:
        conn.commit()
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_own_channels_code"
                 " ON own_channels(code COLLATE NOCASE)")


def channel_codes(channels) -> dict:
    """id -> the channel's stored code (initials only if somehow missing)."""
    codes: dict = {}
    for ch in channels:
        stored = ch["code"] if "code" in ch.keys() else None
        codes[ch["id"]] = stored or derive_channel_code(ch["name"], codes.values())
    return codes


def production_label(prod, codes: dict) -> str:
    """"TNMU-12" for a production in a channel, "#id" when it has none."""
    ch, no = prod["own_channel_id"], prod["channel_no"]
    if ch in codes and no:
        return f"{codes[ch]}-{no}"
    return f"#{prod['id']}"


def create_production(conn, title: str, genre: str = "general",
                      source_video_id: str | None = None,
                      work_dir: str | None = None) -> int:
    # created_at/updated_at set explicitly, in local time: this table already
    # existed before its DEFAULT clause was changed to 'localtime', and
    # SQLite never retroactively applies a new column default to an existing
    # table, so relying on it here would keep inserting UTC.
    cur = conn.execute(
        "INSERT INTO productions (title, genre, source_video_id, work_dir,"
        " stage, created_at, updated_at, channel_no)"
        " VALUES (?, ?, ?, ?, 'style', datetime('now', 'localtime'),"
        " datetime('now', 'localtime'), ?)",
        (title, genre or "general", source_video_id, work_dir,
         take_channel_no(conn, None)),
    )
    conn.commit()
    return cur.lastrowid


def get_production(conn, pid: int):
    return conn.execute("SELECT * FROM productions WHERE id = ?", (pid,)).fetchone()


def list_productions(conn):
    return conn.execute(
        "SELECT * FROM productions ORDER BY updated_at DESC, id DESC"
    ).fetchall()


def update_production(conn, pid: int, **fields) -> None:
    cols, vals = [], []
    for key, value in fields.items():
        if key not in _PROD_FIELDS:
            raise ValueError(f"Unknown production field: {key}")
        cols.append(f"{key} = ?")
        vals.append(value)
    if "own_channel_id" in fields:
        current = conn.execute("SELECT own_channel_id FROM productions WHERE id = ?",
                               (pid,)).fetchone()
        if current is not None and current[0] != fields["own_channel_id"]:
            # a new channel means the next free number there; the old number
            # belongs to the old channel
            cols.append("channel_no = ?")
            vals.append(take_channel_no(conn, fields["own_channel_id"]))
    cols.append("updated_at = datetime('now', 'localtime')")
    vals.append(pid)
    conn.execute(f"UPDATE productions SET {', '.join(cols)} WHERE id = ?", vals)
    conn.commit()


def delete_production(conn, pid: int) -> None:
    conn.execute("DELETE FROM productions WHERE id = ?", (pid,))
    conn.commit()


def mark_production_youtube_queued(conn, pid: int, queued: bool = True) -> bool:
    """Manually track YouTube scheduling without starting publication tracking."""
    source, target = ("ready", "youtube_queued") if queued else ("youtube_queued", "ready")
    stamp = "datetime('now', 'localtime')" if queued else "NULL"
    result = conn.execute(
        f"UPDATE productions SET status = ?, youtube_queued_at = {stamp},"
        " updated_at = datetime('now', 'localtime') WHERE id = ? AND status = ?",
        (target, pid, source))
    conn.commit()
    return result.rowcount == 1


def mark_production_unlisted(conn, pid: int, unlisted: bool = True) -> bool:
    """A published video set to unlisted on YouTube, to be deleted there later
    (or back). published_at is kept."""
    source, target = (("published", "unlisted") if unlisted
                      else ("unlisted", "published"))
    result = conn.execute(
        "UPDATE productions SET status = ?,"
        " updated_at = datetime('now', 'localtime') WHERE id = ? AND status = ?",
        (target, pid, source))
    conn.commit()
    return result.rowcount == 1


def mark_production_published(conn, pid: int, published: bool = True) -> None:
    """Flip a "ready" production to "published" (or back). Kept separate
    from update_production so published_at always comes from SQLite's own
    clock, matching created_at/updated_at's 'localtime' formatting instead
    of a Python-side timestamp that could drift or format differently."""
    if published:
        conn.execute(
            "UPDATE productions SET status = 'published',"
            " published_at = datetime('now', 'localtime'),"
            " updated_at = datetime('now', 'localtime') WHERE id = ?",
            (pid,))
    else:
        conn.execute(
            "UPDATE productions SET status = 'ready', published_at = NULL, youtube_queued_at = NULL,"
            " updated_at = datetime('now', 'localtime') WHERE id = ?",
            (pid,))
    conn.commit()


# Step timing: a job thread calls start_step_clock() when it starts; every
# add_step() on that thread then records the time since the clock was last
# started or the previous step on the thread finished, whichever is later.
_STEP_CLOCK = threading.local()


def start_step_clock() -> None:
    _STEP_CLOCK.t = time.time()


def _step_duration() -> float | None:
    start = getattr(_STEP_CLOCK, "t", None)
    if start is None:
        return None
    now = time.time()
    _STEP_CLOCK.t = now
    return round(max(0.0, now - start), 1)


def add_step(conn, pid: int, stage: str, method: str = "auto",
             artifact: str | None = None, detail: str = "",
             status: str = "done") -> None:
    """Record a step. `status='failed'` is used for a stage that errored:
    latest_steps() only counts 'done', so a failure never looks like
    completion and the stage is retried on resume.

    created_at is set explicitly, in local time - this table already
    existed before its DEFAULT clause was changed to 'localtime', and
    SQLite never retroactively applies a new column default to an
    existing table, so relying on it here would keep inserting UTC (the
    History panel showing times that don't match the PC's clock)."""
    conn.execute(
        "INSERT INTO production_steps (production_id, stage, method, status,"
        " artifact, detail, created_at, duration_seconds)"
        " VALUES (?, ?, ?, ?, ?, ?, datetime('now', 'localtime'), ?)",
        (pid, stage, method, status, artifact, detail, _step_duration()),
    )
    conn.commit()


def latest_steps(conn, pid: int) -> dict:
    """Map of stage -> most recent done step for that stage."""
    rows = conn.execute(
        "SELECT s.* FROM production_steps s"
        " JOIN (SELECT stage, MAX(id) AS mid FROM production_steps"
        "       WHERE production_id = ? AND status = 'done' GROUP BY stage) m"
        " ON s.id = m.mid",
        (pid,),
    ).fetchall()
    return {row["stage"]: row for row in rows}


def step_history(conn, pid: int):
    return conn.execute(
        "SELECT * FROM production_steps WHERE production_id = ? ORDER BY id DESC",
        (pid,),
    ).fetchall()


def delete_steps(conn, pid: int, stages: list[str] | None = None) -> int:
    """Remove a production's step history - all of it, or per stage.
    Used by the studio start-over reset. An explicit empty list deletes
    nothing; None deletes everything."""
    if stages is not None:
        marks = ",".join("?" for _ in stages)
        cur = conn.execute(
            f"DELETE FROM production_steps"
            f" WHERE production_id = ? AND stage IN ({marks})",
            (pid, *stages),
        )
    else:
        cur = conn.execute(
            "DELETE FROM production_steps WHERE production_id = ?", (pid,)
        )
    conn.commit()
    return cur.rowcount


def stage_done(conn, pid: int, stage: str) -> bool:
    return stage in latest_steps(conn, pid)


def finish_run(conn, run_id: int, **counts) -> None:
    conn.execute(
        "UPDATE runs SET finished_at = datetime('now', 'localtime'), new_videos = ?,"
        " downloaded = ?, transcribed = ?, failed = ? WHERE id = ?",
        (
            counts.get("new_videos", 0),
            counts.get("downloaded", 0),
            counts.get("transcribed", 0),
            counts.get("failed", 0),
            run_id,
        ),
    )
    conn.commit()


# ------------------------------------------------------- own channels ---
# The channels the user publishes on. Kept separate from `channels` (the
# monitored competitor/source channels) so the two never mix.

_OWN_CHANNEL_FIELDS = {
    "opening_styles", "script_rules", "code",
    "flow_account", "frame",
    "name", "description", "genre", "youtube_handle", "active",
    "handover_default", "video_options",
    "default_voice", "default_engine", "default_render_mode", "narration_speed", "tts_settings",
    "default_upscale", "bible_dir", "refs_dir", "style", "bible",
    "flow_project_url", "style_variant", "visual_density", "writing_style",
    "autorun_enabled", "per_day", "topic_pick",
    "run_window_start", "run_window_end", "candidate_window_days",
    "producer_llm_provider",
    "script_min_rating", "script_max_overlap", "script_max_attempts",
    "script_judge_provider", "scene_plan_min_rating",
    "shotlist_min_alignment", "shotlist_max_attempts",
    "shotlist_judge_provider", "render_target", "render_resolution",
    "generate_references", "flow_native_upscale", "brief_motion", "brief_presentation",
    "animate_enabled", "animate_seconds", "animate_model",
    "brief_reveal", "brief_sfx", "brief_text_overlays", "brief_device_overlay", "brief_min_hold", "brief_max_hold", "brief_custom", "brief_types",
    "watched_channels", "banana3",
    "renderly_channel_id", "renderly_channel_name",
}


def own_channel_watched(row) -> list[str]:
    """The watched channel ids linked to an own channel ([] = no filter)."""
    try:
        raw = row["watched_channels"] if row is not None else None
        data = json.loads(raw) if raw else []
    except (KeyError, IndexError, ValueError, TypeError):
        return []
    return [str(x) for x in data if str(x).strip()] if isinstance(data, list) else []


def list_own_channels(conn, active_only: bool = False):
    sql = "SELECT * FROM own_channels"
    if active_only:
        sql += " WHERE active = 1"
    sql += " ORDER BY name COLLATE NOCASE"
    return conn.execute(sql).fetchall()


def get_own_channel(conn, key):
    """Look up an own channel by numeric id or by name (case-insensitive)."""
    if key is None or key == "":
        return None
    try:
        return conn.execute("SELECT * FROM own_channels WHERE id = ?",
                            (int(key),)).fetchone()
    except (TypeError, ValueError):
        return conn.execute(
            "SELECT * FROM own_channels WHERE name = ? COLLATE NOCASE",
            (str(key),)).fetchone()


def create_own_channel(conn, name: str, **fields) -> int:
    values = {k: v for k, v in fields.items() if k in _OWN_CHANNEL_FIELDS}
    taken = [r[0] for r in conn.execute("SELECT code FROM own_channels WHERE code IS NOT NULL")]
    if values.get("code"):
        values["code"] = normalize_channel_code(values["code"])
        if values["code"] in {t.upper() for t in taken}:
            raise ValueError(f"The code {values['code']} is already used by another channel")
    else:
        values["code"] = derive_channel_code(name, taken)
    cols = ["name", *values]
    marks = ",".join("?" for _ in cols)
    cur = conn.execute(
        f"INSERT INTO own_channels ({', '.join(cols)}) VALUES ({marks})",
        [name, *values.values()],
    )
    conn.commit()
    return cur.lastrowid


def update_own_channel(conn, oc_id: int, **fields) -> None:
    cols, vals = [], []
    for key, value in fields.items():
        if key not in _OWN_CHANNEL_FIELDS:
            raise ValueError(f"Unknown own_channel field: {key}")
        if key == "code":
            value = normalize_channel_code(value)
            clash = conn.execute("SELECT name FROM own_channels WHERE code = ?"
                                 " COLLATE NOCASE AND id != ?", (value, oc_id)).fetchone()
            if clash:
                raise ValueError(f"The code {value} is already used by {clash[0]}")
        cols.append(f"{key} = ?")
        vals.append(value)
    if not cols:
        return
    vals.append(oc_id)
    conn.execute(f"UPDATE own_channels SET {', '.join(cols)} WHERE id = ?", vals)
    conn.commit()


# Channel fields that are production DEFAULTS (a global setting of the same
# name exists; NULL on the channel = inherit it). Only these can be applied to
# every channel at once - identity and art direction (name, handle, voice,
# bible, bible_dir, refs_dir, style, flow_project_url, planning brief ...) are
# channel-specific and never are.
APPLY_ALL_FIELDS = frozenset({
    "autorun_enabled", "candidate_window_days", "default_engine",
    "default_render_mode", "default_upscale", "flow_native_upscale",
    "generate_references", "narration_speed", "tts_settings", "per_day", "producer_llm_provider",
    "render_resolution", "render_target", "run_window_end",
    "run_window_start", "script_judge_provider", "script_max_attempts",
    "script_max_overlap", "script_min_rating", "scene_plan_min_rating", "shotlist_judge_provider",
    "shotlist_max_attempts", "shotlist_min_alignment", "topic_pick",
})


def _is_set(value) -> bool:
    return value is not None and value != ""


def channels_overriding(conn, field: str) -> list:
    """Own channels that set their own value for `field` (not inheriting)."""
    if field not in APPLY_ALL_FIELDS:
        raise ValueError(f"Not an apply-to-all field: {field}")
    return [r for r in list_own_channels(conn) if _is_set(r[field])]


def reset_channel_overrides(conn, field: str) -> list[str]:
    """Make EVERY channel inherit the global value of `field` (set it NULL).
    Returns the names of the channels that actually changed. Productions are
    never touched - a value saved on a production still wins."""
    changed = [r["name"] for r in channels_overriding(conn, field)]
    conn.execute(f"UPDATE own_channels SET {field} = NULL"
                 f" WHERE {field} IS NOT NULL")
    conn.commit()
    return changed


def copy_channel_value_to_all(conn, source_id: int, field: str) -> list[str]:
    """Copy one channel's saved value of `field` to every OTHER channel (a
    NULL source value makes the others inherit). Returns the names of the
    channels whose value changed."""
    if field not in APPLY_ALL_FIELDS:
        raise ValueError(f"Not an apply-to-all field: {field}")
    source = get_own_channel(conn, source_id)
    if source is None:
        raise ValueError("Unknown channel")
    value = source[field]
    changed = []
    for row in list_own_channels(conn):
        if row["id"] == source["id"]:
            continue
        old = row[field]
        if (old if _is_set(old) else None) != (value if _is_set(value) else None):
            changed.append(row["name"])
    conn.execute(f"UPDATE own_channels SET {field} = ? WHERE id != ?",
                 (value if _is_set(value) else None, source["id"]))
    conn.commit()
    return changed


def remove_own_channel(conn, oc_id: int) -> bool:
    """Delete an own channel from WhisperRadar only - the Renderly mirror is
    deliberately left alone (deleting there cascades assets/generations)."""
    cur = conn.execute("DELETE FROM own_channels WHERE id = ?", (oc_id,))
    conn.execute("UPDATE productions SET own_channel_id = NULL"
                 " WHERE own_channel_id = ?", (oc_id,))
    conn.commit()
    return cur.rowcount > 0


# ----------------------------------------------------------- settings ---

def all_settings(conn) -> dict:
    return {row["key"]: row["value"] for row in
            conn.execute("SELECT key, value FROM settings")}


def get_setting(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key = ?",
                       (key,)).fetchone()
    return default if row is None else row["value"]


def set_setting(conn, key: str, value) -> None:
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, None if value is None else str(value)),
    )
    conn.commit()
