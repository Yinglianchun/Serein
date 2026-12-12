"""Backlog, throughput and a conservative ETA for the event pipeline.

The progress report is intentionally read-only and never fabricates a
countdown. Counts are separated by processing scope:

* ``archived`` is the full raw-event total;
* only events admitted to processing (no closed import boundary, no
  unresolved image hold, no archive-only processing outcome) belong to the
  processing scope, so archived-only history is never reported as a pending to-do;
* routing completion is never reported as whole-pipeline completion, and an
  ETA is suppressed immediately when the pipeline is paused or blocked.

An ETA is returned only when the recent samples are fresh, span a wide enough
window and show real progress; otherwise ``eta_reason`` explains why an
estimate would be misleading (cold start, pause, throttling, stall).
"""
import json
from datetime import datetime, timezone

from ..core.store import Store

# Sliding window used to measure throughput.
MIN_SAMPLES = 3
MIN_WINDOW_SECONDS = 60.0
WINDOW_SECONDS = 1800.0
# No successful advance within this age means the pipeline is paused/blocked.
STALE_SAMPLE_SECONDS = 300.0
# Keep the sample table bounded.
KEEP_RECENT_SAMPLES = 200
# Keep enough time between retained measurements, plus the latest observation.
SAMPLE_INTERVAL_SECONDS = MIN_WINDOW_SECONDS / (MIN_SAMPLES - 1)


def create_samples_table(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS pipeline_progress_samples(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sampled_at TEXT NOT NULL,
            stage TEXT NOT NULL,
            completed_count INTEGER NOT NULL,
            total_count INTEGER NOT NULL)"""
    )


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _admission_scope_clause(conn):
    """Restrict raw events to the admitted processing scope.

    Excludes archive-only outcomes, closed import boundaries and events held
    pending image transcription. Uses the ``raw_events r`` alias.
    """
    clause = ""
    if _table_exists(conn, "pipeline_import_boundaries"):
        clause += (
            " AND NOT EXISTS (SELECT 1 FROM pipeline_import_boundaries b "
            "WHERE b.upload_id=json_extract(r.metadata_json,"
            "'$.import_upload_id') AND b.released=0)")
    if _table_exists(conn, "pipeline_image_holds"):
        clause += (
            " AND NOT EXISTS (SELECT 1 FROM pipeline_image_holds h "
            "WHERE h.raw_id=r.id AND h.event_hash=r.event_hash)")
    if _table_exists(conn, "raw_processing"):
        clause += (
            " AND NOT EXISTS (SELECT 1 FROM raw_processing p "
            "WHERE p.raw_id=r.id AND p.outcome IN ('auto_boundary','archived_only'))")
    return clause


def counts(store):
    """Return archived totals separated from the processing backlog.

    Archived-only history (closed import boundary or archive-only processing
    outcome) and unresolved image holds are kept out of the processing scope,
    so they are never reported as a pending to-do. Routing and settlement are
    counted separately.
    """
    empty = {
        "archived": 0, "admitted": 0, "total": 0, "routed": 0,
        "processed": 0, "completed": 0, "pending": 0,
        "pending_unrouted": 0, "pending_unprocessed": 0,
    }
    if not _table_exists(store.conn, "raw_events"):
        return empty
    archived = store.conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
    scope = _admission_scope_clause(store.conn)
    # Each raw event has a unique primary key. Membership tests keep it a
    # single row even when it appears in both route histories. Evaluate the
    # admission checks once for all three counters, including on older stores.
    routes = []
    for table in ("pipeline_routes", "pipeline_route_provenance"):
        if _table_exists(store.conn, table):
            routes.append(f"r.id IN (SELECT raw_id FROM {table})")
    routed_when = " OR ".join(routes) or "0"
    processed_when = (
        "r.id IN (SELECT raw_id FROM raw_processing)"
        if _table_exists(store.conn, "raw_processing") else "0"
    )
    admitted, routed, processed = store.conn.execute(
        f"SELECT COUNT(*), COUNT(CASE WHEN {routed_when} THEN 1 END), "
        f"COUNT(CASE WHEN {processed_when} THEN 1 END) "
        "FROM raw_events r WHERE 1=1" + scope
    ).fetchone()
    return {
        "archived": archived,
        "admitted": admitted,
        "total": admitted,
        "routed": routed,
        "processed": processed,
        "pending_unrouted": admitted - routed,
        "pending_unprocessed": admitted - processed,
    }


def _completed_for(current):
    """Return (completed, pending) over the admitted scope, ignoring pauses.

    While routing is incomplete, completion tracks routing; once everything is
    routed, completion tracks downstream settlement so routing is never
    mistaken for whole-pipeline completion.
    """
    admitted = current["admitted"]
    if admitted == 0:
        return 0, 0
    if current["pending_unrouted"] > 0:
        return current["routed"], current["pending_unrouted"]
    if current["pending_unprocessed"] > 0:
        return current["processed"], current["pending_unprocessed"]
    return admitted, 0


def stage_for(current, result_status):
    """Stage over the admitted scope, honoring pause/block status."""
    if current["admitted"] == 0:
        return "empty"
    if result_status in ("paused", "blocked"):
        return "blocked"
    if current["pending_unrouted"] > 0:
        return "routing"
    if current["pending_unprocessed"] > 0:
        return "processing"
    return "done"


def record_sample(database, result_status=""):
    """Record current progress, retaining spaced samples within each stage."""
    with Store(database) as store, store.transaction(immediate=True):
        create_samples_table(store.conn)
        current = counts(store)
        stage = stage_for(current, result_status)
        completed, _ = _completed_for(current)
        values = (datetime.now(timezone.utc).isoformat(), stage, completed, current["admitted"])
        recent = store.conn.execute(
            "SELECT id, sampled_at, stage FROM pipeline_progress_samples ORDER BY id DESC LIMIT 2"
        ).fetchall()
        # Move the newest observation forward until it is far enough from the
        # preceding sample. Always insert stage changes so measurements cannot
        # bridge a pause or reuse an earlier visit to the same stage.
        if (len(recent) == 2 and recent[0]["stage"] == recent[1]["stage"] == stage
                and (_parse(recent[0]["sampled_at"]) - _parse(recent[1]["sampled_at"])).total_seconds()
                < SAMPLE_INTERVAL_SECONDS):
            store.conn.execute(
                "UPDATE pipeline_progress_samples SET sampled_at=?, stage=?, "
                "completed_count=?, total_count=? WHERE id=?", (*values, recent[0]["id"]))
        else:
            store.conn.execute(
                """INSERT INTO pipeline_progress_samples
                    (sampled_at, stage, completed_count, total_count)
                    VALUES (?,?,?,?)""", values)
        store.conn.execute(
            """DELETE FROM pipeline_progress_samples WHERE id NOT IN (
                SELECT id FROM pipeline_progress_samples
                ORDER BY id DESC LIMIT ?)""",
            (KEEP_RECENT_SAMPLES,),
        )


def _parse(value):
    return datetime.fromisoformat(value)


def _read_samples(store):
    if not _table_exists(store.conn, "pipeline_progress_samples"):
        return []
    rows = store.conn.execute(
        """SELECT sampled_at, stage, completed_count, total_count
            FROM pipeline_progress_samples
            ORDER BY id DESC LIMIT ?""",
        (KEEP_RECENT_SAMPLES,),
    ).fetchall()
    return [dict(row) for row in reversed(rows)]


def _task_blocked(store, now):
    # Read the durable task without status(), which recovers leases by writing.
    if not _table_exists(store.conn, "background_state"):
        return False
    row = store.conn.execute(
        "SELECT value_json FROM background_state WHERE name='work:pipeline'"
    ).fetchone()
    if row is None:
        return False
    task = json.loads(row[0])
    status = task.get("status")
    return (status in ("paused", "blocked", "failed", "interrupted",
                       "needs_repair", "awaiting_agent", "retry_wait")
            or (status == "running" and (task.get("stop_requested")
                or task.get("lease_until", 0) < now.timestamp())))


def _stage_samples(samples, stage):
    # A switch back to an earlier stage starts a new measurement segment too.
    start = len(samples)
    while start and samples[start - 1]["stage"] == stage:
        start -= 1
    return samples[start:]


def estimate(samples, pending, now):
    """Measure throughput over the sliding window; return a conservative ETA."""
    if not samples:
        return None, "insufficient_samples", 0
    latest = samples[-1]
    latest_time = _parse(latest["sampled_at"])
    if (now - latest_time).total_seconds() > STALE_SAMPLE_SECONDS:
        return None, "paused_or_throttled", 0
    # Walk back to the oldest sample still inside the window. Samples are
    # ascending in time, so the first one inside the window is the start.
    start = latest
    for item in samples:
        item_time = _parse(item["sampled_at"])
        if (latest_time - item_time).total_seconds() <= WINDOW_SECONDS:
            start = item
            break
    span = (latest_time - _parse(start["sampled_at"])).total_seconds()
    usable = [
        item for item in samples
        if _parse(start["sampled_at"]) <= _parse(item["sampled_at"]) <= latest_time
    ]
    if len(usable) < MIN_SAMPLES or span < MIN_WINDOW_SECONDS:
        return None, "insufficient_samples", 0
    completed_delta = latest["completed_count"] - start["completed_count"]
    if completed_delta <= 0 or span <= 0:
        return None, "stalled", 0
    rate = completed_delta / span  # completed messages per second in this stage
    if pending <= 0:
        return 0, None, rate
    return pending / rate, None, rate


def _humanize(seconds):
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分 {seconds} 秒"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时 {minutes} 分"
    days, hours = divmod(hours, 24)
    return f"{days} 天 {hours} 小时"


def progress_report(database, result_status=""):
    """Return a JSON-friendly backlog / throughput / ETA report."""
    now = datetime.now(timezone.utc)
    with Store(database, read_only=True) as store:
        current = counts(store)
        samples = _read_samples(store)
        task_blocked = _task_blocked(store, now)
    latest = samples[-1] if samples else None
    stage = stage_for(current, result_status)
    if stage in ("routing", "processing") and task_blocked:
        stage = "blocked"
    # A freshly recorded blocked sample must be honored even if the caller did
    # not pass the result status: suppress the ETA immediately rather than
    # waiting for the sample to age out.
    if stage in ("routing", "processing") and latest is not None:
        if latest["stage"] == "blocked":
            stage = "blocked"
    completed, pending = _completed_for(current)
    samples = _stage_samples(samples, stage)
    if stage == "done":
        eta_seconds, reason, rate = 0, None, 0
    elif stage == "empty":
        eta_seconds, reason, rate = None, "insufficient_samples", 0
    elif stage == "blocked":
        eta_seconds, reason, rate = None, "paused_or_blocked", 0
    else:
        eta_seconds, reason, rate = estimate(samples, pending, now)
    percent = (
        round(completed * 100.0 / current["admitted"], 2)
        if current["admitted"]
        else 0.0
    )
    return {
        "stage": stage,
        "archived": current["archived"],
        "admitted": current["admitted"],
        "total": current["admitted"],
        "routed": current["routed"],
        "processed": current["processed"],
        "completed": completed,
        "pending": pending,
        "percent": percent,
        "throughput_per_hour": round(rate * 3600.0, 1) if rate > 0 else None,
        "samples": len(samples),
        "eta_seconds": round(eta_seconds, 1) if eta_seconds is not None else None,
        "eta_human": "已完成" if stage == "done"
        else (_humanize(eta_seconds) if eta_seconds is not None else None),
        "eta_reliable": eta_seconds is not None,
        "eta_reason": reason,
    }
