import contextlib
import json
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, List, Optional
from app.config import get_settings

_db_lock = threading.Lock()


def _get_db_path(db_path: Optional[str] = None) -> str:
    if db_path is not None:
        return db_path
    settings = get_settings()
    return settings.db_path


@contextlib.contextmanager
def _connect(path: str):
    dirname = os.path.dirname(os.path.abspath(path))
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def _connect_ro(path: str):
    abs_path = os.path.abspath(path)
    uri_path = f"file:{abs_path}?mode=ro"
    conn = sqlite3.connect(uri_path, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    try:
        yield conn
    finally:
        conn.close()


def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    d = dict(row)
    if d.get("metadata") is not None and isinstance(d["metadata"], str):
        try:
            d["metadata"] = json.loads(d["metadata"])
        except json.JSONDecodeError:
            pass
    return d


def init_db(db_path: Optional[str] = None) -> None:
    path = _get_db_path(db_path)
    with _db_lock:
        with _connect(path) as conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                agent TEXT NOT NULL,
                model TEXT,
                effort TEXT,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL,
                workdir TEXT,
                exit_code INTEGER,
                stdout TEXT,
                stderr TEXT,
                error TEXT,
                metadata TEXT,
                wait INTEGER NOT NULL DEFAULT 60,
                timeout INTEGER NOT NULL DEFAULT 120,
                created_at REAL NOT NULL,
                started_at REAL,
                finished_at REAL,
                client_ip TEXT,
                auth_mode TEXT,
                input_tokens INTEGER,
                output_tokens INTEGER,
                cached_tokens INTEGER,
                total_tokens INTEGER,
                cost_usd REAL,
                api_key_name TEXT,
                effective_model TEXT
            );
            """)
            # Migration check for existing databases
            cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs);").fetchall()]
            new_cols = {
                "effort": "TEXT",
                "client_ip": "TEXT",
                "auth_mode": "TEXT",
                "input_tokens": "INTEGER",
                "output_tokens": "INTEGER",
                "cached_tokens": "INTEGER",
                "total_tokens": "INTEGER",
                "cost_usd": "REAL",
                "api_key_name": "TEXT",
                "effective_model": "TEXT",
            }
            for col_name, col_type in new_cols.items():
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_type};")

            conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_jobs_status_next_attempt 
            ON jobs(status, next_attempt_at, created_at);
            """)
            conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_jobs_created_at 
            ON jobs(created_at);
            """)
            conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_jobs_status 
            ON jobs(status);
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                agent TEXT NOT NULL,
                model TEXT,
                effort TEXT,
                status TEXT NOT NULL,
                upstream_conversation_id TEXT,
                turn_count INTEGER NOT NULL DEFAULT 0,
                idle_timeout INTEGER NOT NULL DEFAULT 900,
                turn_timeout INTEGER NOT NULL DEFAULT 120,
                max_lifetime INTEGER NOT NULL DEFAULT 86400,
                total_attachment_bytes INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER DEFAULT 0,
                output_tokens INTEGER DEFAULT 0,
                cached_tokens INTEGER DEFAULT 0,
                total_tokens INTEGER DEFAULT 0,
                cost_usd REAL,
                error TEXT,
                metadata TEXT,
                created_at REAL NOT NULL,
                last_active_at REAL NOT NULL,
                closed_at REAL,
                client_ip TEXT,
                auth_mode TEXT,
                api_key_name TEXT
            );
            """)
            sess_cols = [row[1] for row in conn.execute("PRAGMA table_info(sessions);").fetchall()]
            if "max_lifetime" not in sess_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN max_lifetime INTEGER NOT NULL DEFAULT 86400;")
            conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sessions_status 
            ON sessions(status);
            """)
            conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sessions_api_key 
            ON sessions(api_key_name);
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS session_turns (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                turn_index INTEGER NOT NULL,
                prompt TEXT NOT NULL,
                response TEXT,
                stderr TEXT,
                error TEXT,
                status TEXT NOT NULL,
                input_tokens INTEGER,
                output_tokens INTEGER,
                cached_tokens INTEGER,
                total_tokens INTEGER,
                cost_usd REAL,
                created_at REAL NOT NULL,
                started_at REAL,
                finished_at REAL
            );
            """)
            conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_session_turns_session_id 
            ON session_turns(session_id);
            """)
            conn.execute("""
            CREATE TABLE IF NOT EXISTS job_daily (
                day TEXT NOT NULL,
                agent TEXT NOT NULL,
                hour_bucket INTEGER NOT NULL,
                total_jobs INTEGER NOT NULL DEFAULT 0,
                completed_jobs INTEGER NOT NULL DEFAULT 0,
                failed_jobs INTEGER NOT NULL DEFAULT 0,
                canceled_jobs INTEGER NOT NULL DEFAULT 0,
                sum_input_tokens INTEGER NOT NULL DEFAULT 0,
                sum_output_tokens INTEGER NOT NULL DEFAULT 0,
                sum_total_tokens INTEGER NOT NULL DEFAULT 0,
                sum_cost_usd REAL NOT NULL DEFAULT 0.0,
                duration_p50 REAL NOT NULL DEFAULT 0.0,
                duration_p95 REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (day, agent, hour_bucket)
            );
            """)
            conn.commit()


def create_job(
    agent: str,
    prompt: str,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    wait: int = 60,
    timeout: int = 120,
    db_path: Optional[str] = None,
    job_id: Optional[str] = None,
    client_ip: Optional[str] = None,
    auth_mode: Optional[str] = None,
    api_key_name: Optional[str] = None,
) -> Dict[str, Any]:
    path = _get_db_path(db_path)
    job_id = job_id or str(uuid.uuid4())

    now = time.time()
    meta_json = json.dumps(metadata) if metadata is not None else None

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                """
                INSERT INTO jobs (
                    id, agent, model, effort, prompt, status, attempts, next_attempt_at,
                    metadata, wait, timeout, created_at, client_ip, auth_mode, api_key_name
                ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING *;
                """,
                (job_id, agent, model, effort, prompt, now, meta_json, wait, timeout, now, client_ip, auth_mode, api_key_name),
            )
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)



def claim_next_job(now: Optional[float] = None, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    path = _get_db_path(db_path)
    current_time = now if now is not None else time.time()

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'running',
                    started_at = ?,
                    attempts = attempts + 1,
                    effective_model = NULL
                WHERE id = (
                    SELECT id FROM jobs
                    WHERE status = 'pending' AND next_attempt_at <= ?
                    ORDER BY created_at ASC LIMIT 1
                )
                RETURNING *;
                """,
                (current_time, current_time),
            )
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)


def set_job_effective_model(job_id: str, model: str, db_path: Optional[str] = None) -> None:
    """Record the model a fallback ran this attempt on. jobs.model (the caller's intent, possibly NULL)
    is never overwritten, so retries re-resolve from it. Cleared at every claim."""
    path = _get_db_path(db_path)
    with _db_lock:
        with _connect(path) as conn:
            conn.execute("UPDATE jobs SET effective_model = ? WHERE id = ?", (model, job_id))


def finish_job(
    job_id: str,
    status: str,
    exit_code: Optional[int] = None,
    stdout: Optional[str] = None,
    stderr: Optional[str] = None,
    error: Optional[str] = None,
    finished_at: Optional[float] = None,
    db_path: Optional[str] = None,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    cached_tokens: Optional[int] = None,
    total_tokens: Optional[int] = None,
    cost_usd: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    path = _get_db_path(db_path)
    end_time = finished_at if finished_at is not None else time.time()

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = CASE WHEN status = 'canceled' THEN 'canceled' ELSE ? END,
                    exit_code = ?,
                    stdout = ?,
                    stderr = ?,
                    error = ?,
                    finished_at = ?,
                    input_tokens = ?,
                    output_tokens = ?,
                    cached_tokens = ?,
                    total_tokens = ?,
                    cost_usd = ?
                WHERE id = ?
                RETURNING *;
                """,
                (
                    status,
                    exit_code,
                    stdout,
                    stderr,
                    error,
                    end_time,
                    input_tokens,
                    output_tokens,
                    cached_tokens,
                    total_tokens,
                    cost_usd,
                    job_id,
                ),
            )
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)



def schedule_retry(
    job_id: str,
    next_attempt_at: float,
    db_path: Optional[str] = None,
    reset_attempts: bool = False,
    metadata: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    path = _get_db_path(db_path)

    with _db_lock:
        with _connect(path) as conn:
            query = "UPDATE jobs SET status = 'pending', next_attempt_at = ?"
            params = [next_attempt_at]
            if reset_attempts:
                query += ", attempts = 0"
            if metadata is not None:
                query += ", metadata = ?"
                params.append(json.dumps(metadata))
            query += " WHERE id = ? RETURNING *;"
            params.append(job_id)

            cur = conn.execute(query, tuple(params))
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)


def cancel_job(job_id: str, db_path: Optional[str] = None, api_key_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    path = _get_db_path(db_path)
    now = time.time()

    with _db_lock:
        with _connect(path) as conn:
            if api_key_name is not None and api_key_name != "bypass":
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'canceled',
                        finished_at = ?
                    WHERE id = ? AND (api_key_name = ? OR (api_key_name IS NULL AND ? = 'default'))
                    RETURNING *;
                    """,
                    (now, job_id, api_key_name, api_key_name),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'canceled',
                        finished_at = ?
                    WHERE id = ?
                    RETURNING *;
                    """,
                    (now, job_id),
                )
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)


def get_job(job_id: str, db_path: Optional[str] = None, api_key_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    path = _get_db_path(db_path)

    with _db_lock:
        with _connect(path) as conn:
            if api_key_name is not None and api_key_name != "bypass":
                cur = conn.execute(
                    "SELECT * FROM jobs WHERE id = ? AND (api_key_name = ? OR (api_key_name IS NULL AND ? = 'default'));",
                    (job_id, api_key_name, api_key_name),
                )
            else:
                cur = conn.execute("SELECT * FROM jobs WHERE id = ?;", (job_id,))
            row = cur.fetchone()
            return _row_to_dict(row)


def list_jobs(
    status: Optional[str] = None,
    limit: int = 50,
    db_path: Optional[str] = None,
    api_key_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    path = _get_db_path(db_path)

    with _db_lock:
        with _connect(path) as conn:
            where_clauses = []
            params: List[Any] = []

            if status is not None:
                where_clauses.append("status = ?")
                params.append(status)

            if api_key_name is not None and api_key_name != "bypass":
                where_clauses.append("(api_key_name = ? OR (api_key_name IS NULL AND ? = 'default'))")
                params.extend([api_key_name, api_key_name])

            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
            params.append(limit)

            sql = f"SELECT * FROM jobs {where_sql} ORDER BY created_at DESC LIMIT ?;"
            cur = conn.execute(sql, params)
            rows = cur.fetchall()
            return [_row_to_dict(r) for r in rows]


def list_queue_jobs(
    status: Optional[str] = None,
    limit: int = 50,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    path = _get_db_path(db_path)

    with _db_lock:
        with _connect(path) as conn:
            where_clauses = []
            params: List[Any] = []

            if status is not None:
                where_clauses.append("status = ?")
                params.append(status)

            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
            params.append(min(max(1, limit), 500))

            sql = f"""
                SELECT id, agent, model, effective_model, status, attempts, created_at, started_at, finished_at, api_key_name, error
                FROM jobs
                {where_sql}
                ORDER BY created_at DESC
                LIMIT ?;
            """
            cur = conn.execute(sql, params)
            rows = cur.fetchall()
            results = []
            for r in rows:
                d = dict(r)
                if d.get("error") and len(d["error"]) > 300:
                    d["error"] = d["error"][:300] + "... (truncated)"
                results.append(d)
            return results


def reset_orphans(db_path: Optional[str] = None) -> int:
    path = _get_db_path(db_path)

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = 'pending' WHERE status = 'running';"
            )
            count = cur.rowcount
            conn.commit()
            return count


def purge_old(before_ts: float, db_path: Optional[str] = None) -> int:
    path = _get_db_path(db_path)

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                """
                DELETE FROM jobs 
                WHERE status IN ('completed', 'failed', 'canceled')
                  AND (finished_at < ? OR (finished_at IS NULL AND created_at < ?));
                """,
                (before_ts, before_ts),
            )
            count = cur.rowcount
            conn.commit()
            return count


def sweep_stuck_running_jobs(db_path: Optional[str] = None) -> int:
    path = _get_db_path(db_path)
    now = time.time()
    stuck_count = 0

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                """
                SELECT id, timeout, started_at FROM jobs
                WHERE status = 'running' AND started_at IS NOT NULL;
                """
            )
            rows = cur.fetchall()
            for r in rows:
                job_id = r["id"]
                timeout_val = r["timeout"] or 120
                started_at = r["started_at"]
                if started_at and (now - started_at) > (timeout_val + 15):
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'failed',
                            exit_code = -1,
                            error = ?,
                            finished_at = ?
                        WHERE id = ? AND status = 'running';
                        """,
                        (f"Job timed out and was swept after {int(now - started_at)}s", now, job_id),
                    )
                    stuck_count += 1
            conn.commit()
    return stuck_count


def build_daily_rollups(target_day: Optional[str] = None, db_path: Optional[str] = None) -> int:
    path = _get_db_path(db_path)
    with _db_lock:
        with _connect(path) as conn:
            where_sql = "WHERE strftime('%Y-%m-%d', created_at, 'unixepoch', 'localtime') = ?" if target_day else ""
            params = [target_day] if target_day else []

            sql = f"""
                SELECT 
                    strftime('%Y-%m-%d', created_at, 'unixepoch', 'localtime') as day,
                    agent,
                    CAST(strftime('%H', created_at, 'unixepoch', 'localtime') AS INTEGER) as hour_bucket,
                    COUNT(*) as total_jobs,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as completed_jobs,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed_jobs,
                    SUM(CASE WHEN status = 'canceled' THEN 1 ELSE 0 END) as canceled_jobs,
                    SUM(COALESCE(input_tokens, 0)) as sum_input_tokens,
                    SUM(COALESCE(output_tokens, 0)) as sum_output_tokens,
                    SUM(COALESCE(total_tokens, 0)) as sum_total_tokens,
                    SUM(COALESCE(cost_usd, 0.0)) as sum_cost_usd
                FROM jobs
                {where_sql}
                GROUP BY day, agent, hour_bucket;
            """
            rows = conn.execute(sql, params).fetchall()
            count = 0
            for r in rows:
                day, agent, hr = r["day"], r["agent"], r["hour_bucket"]
                dur_rows = conn.execute("""
                    SELECT (finished_at - started_at) as dur
                    FROM jobs
                    WHERE strftime('%Y-%m-%d', created_at, 'unixepoch', 'localtime') = ?
                      AND agent = ?
                      AND CAST(strftime('%H', created_at, 'unixepoch', 'localtime') AS INTEGER) = ?
                      AND status = 'completed' AND started_at IS NOT NULL AND finished_at IS NOT NULL
                    ORDER BY dur ASC;
                """, (day, agent, hr)).fetchall()
                durs = [dr[0] for dr in dur_rows if dr[0] is not None]
                if durs:
                    n = len(durs)
                    p50 = round(durs[int(n * 0.50)], 2)
                    p95 = round(durs[min(int(n * 0.95), n - 1)], 2)
                else:
                    p50 = p95 = 0.0

                conn.execute("""
                    INSERT INTO job_daily (
                        day, agent, hour_bucket, total_jobs, completed_jobs, failed_jobs, canceled_jobs,
                        sum_input_tokens, sum_output_tokens, sum_total_tokens, sum_cost_usd, duration_p50, duration_p95
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(day, agent, hour_bucket) DO UPDATE SET
                        total_jobs = excluded.total_jobs,
                        completed_jobs = excluded.completed_jobs,
                        failed_jobs = excluded.failed_jobs,
                        canceled_jobs = excluded.canceled_jobs,
                        sum_input_tokens = excluded.sum_input_tokens,
                        sum_output_tokens = excluded.sum_output_tokens,
                        sum_total_tokens = excluded.sum_total_tokens,
                        sum_cost_usd = excluded.sum_cost_usd,
                        duration_p50 = excluded.duration_p50,
                        duration_p95 = excluded.duration_p95;
                """, (
                    day, agent, hr,
                    r["total_jobs"], r["completed_jobs"], r["failed_jobs"], r["canceled_jobs"],
                    r["sum_input_tokens"], r["sum_output_tokens"], r["sum_total_tokens"], r["sum_cost_usd"],
                    p50, p95
                ))
                count += 1
            conn.commit()
            return count


def create_session_row(
    agent: str,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    idle_timeout: int = 900,
    turn_timeout: int = 120,
    max_lifetime: int = 86400,
    metadata: Optional[Dict[str, Any]] = None,
    session_id: Optional[str] = None,
    client_ip: Optional[str] = None,
    auth_mode: Optional[str] = None,
    api_key_name: Optional[str] = None,
    status: str = "starting",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    path = _get_db_path(db_path)
    session_id = session_id or str(uuid.uuid4())
    now = time.time()
    meta_json = json.dumps(metadata) if metadata is not None else None

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                """
                INSERT INTO sessions (
                    id, agent, model, effort, status, turn_count,
                    idle_timeout, turn_timeout, max_lifetime, total_attachment_bytes,
                    input_tokens, output_tokens, cached_tokens, total_tokens,
                    cost_usd, error, metadata, created_at, last_active_at,
                    client_ip, auth_mode, api_key_name
                ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, 0, 0, 0, 0, 0, NULL, NULL, ?, ?, ?, ?, ?, ?)
                RETURNING *;
                """,
                (
                    session_id,
                    agent,
                    model,
                    effort,
                    status,
                    idle_timeout,
                    turn_timeout,
                    max_lifetime,
                    meta_json,
                    now,
                    now,
                    client_ip,
                    auth_mode,
                    api_key_name,
                ),
            )
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)


_UNSET = object()


def update_session_state(
    session_id: str,
    status: Optional[str] = None,
    upstream_conversation_id: Optional[str] = None,
    turn_count: Optional[int] = None,
    total_attachment_bytes: Optional[int] = None,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    cached_tokens: Optional[int] = None,
    total_tokens: Optional[int] = None,
    cost_usd: Optional[float] = None,
    error: Any = _UNSET,
    last_active_at: Optional[float] = None,
    closed_at: Optional[float] = None,
    metadata: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    path = _get_db_path(db_path)
    updates = []
    params: List[Any] = []

    if status is not None:
        updates.append("status = ?")
        params.append(status)
    if upstream_conversation_id is not None:
        updates.append("upstream_conversation_id = ?")
        params.append(upstream_conversation_id)
    if turn_count is not None:
        updates.append("turn_count = ?")
        params.append(turn_count)
    if total_attachment_bytes is not None:
        updates.append("total_attachment_bytes = ?")
        params.append(total_attachment_bytes)
    if input_tokens is not None:
        updates.append("input_tokens = ?")
        params.append(input_tokens)
    if output_tokens is not None:
        updates.append("output_tokens = ?")
        params.append(output_tokens)
    if cached_tokens is not None:
        updates.append("cached_tokens = ?")
        params.append(cached_tokens)
    if total_tokens is not None:
        updates.append("total_tokens = ?")
        params.append(total_tokens)
    if cost_usd is not None:
        updates.append("cost_usd = ?")
        params.append(cost_usd)
    if error is not _UNSET:
        updates.append("error = ?")
        params.append(error)
    if last_active_at is not None:
        updates.append("last_active_at = ?")
        params.append(last_active_at)
    if closed_at is not None:
        updates.append("closed_at = ?")
        params.append(closed_at)
    if metadata is not None:
        updates.append("metadata = ?")
        params.append(json.dumps(metadata))

    if not updates:
        return get_session(session_id, db_path=db_path)

    params.append(session_id)
    set_clause = ", ".join(updates)

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                f"UPDATE sessions SET {set_clause} WHERE id = ? RETURNING *;",
                tuple(params),
            )
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)


def get_session(
    session_id: str,
    db_path: Optional[str] = None,
    api_key_name: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    path = _get_db_path(db_path)
    with _db_lock:
        with _connect(path) as conn:
            if api_key_name is not None and api_key_name != "bypass":
                cur = conn.execute(
                    "SELECT * FROM sessions WHERE id = ? AND (api_key_name = ? OR (api_key_name IS NULL AND ? = 'default'));",
                    (session_id, api_key_name, api_key_name),
                )
            else:
                cur = conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
            row = cur.fetchone()
            return _row_to_dict(row)


def list_sessions(
    status: Optional[str] = None,
    limit: int = 50,
    db_path: Optional[str] = None,
    api_key_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    path = _get_db_path(db_path)
    with _db_lock:
        with _connect(path) as conn:
            where_clauses = []
            params: List[Any] = []

            if status is not None:
                where_clauses.append("status = ?")
                params.append(status)

            if api_key_name is not None and api_key_name != "bypass":
                where_clauses.append("(api_key_name = ? OR (api_key_name IS NULL AND ? = 'default'))")
                params.extend([api_key_name, api_key_name])

            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
            params.append(limit)

            sql = f"SELECT * FROM sessions {where_sql} ORDER BY created_at DESC LIMIT ?;"
            cur = conn.execute(sql, params)
            rows = cur.fetchall()
            return [_row_to_dict(r) for r in rows]


def create_session_turn(
    session_id: str,
    turn_index: int,
    prompt: str,
    turn_id: Optional[str] = None,
    status: str = "running",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    path = _get_db_path(db_path)
    turn_id = turn_id or str(uuid.uuid4())
    now = time.time()

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                """
                INSERT INTO session_turns (
                    id, session_id, turn_index, prompt, status, created_at, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                RETURNING *;
                """,
                (turn_id, session_id, turn_index, prompt, status, now, now),
            )
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)


def finish_session_turn(
    turn_id: str,
    status: str,
    response: Optional[str] = None,
    stderr: Optional[str] = None,
    error: Optional[str] = None,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    cached_tokens: Optional[int] = None,
    total_tokens: Optional[int] = None,
    cost_usd: Optional[float] = None,
    finished_at: Optional[float] = None,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    path = _get_db_path(db_path)
    end_time = finished_at if finished_at is not None else time.time()

    with _db_lock:
        with _connect(path) as conn:
            cur = conn.execute(
                """
                UPDATE session_turns
                SET status = ?,
                    response = ?,
                    stderr = ?,
                    error = ?,
                    finished_at = ?,
                    input_tokens = ?,
                    output_tokens = ?,
                    cached_tokens = ?,
                    total_tokens = ?,
                    cost_usd = ?
                WHERE id = ?
                RETURNING *;
                """,
                (
                    status,
                    response,
                    stderr,
                    error,
                    end_time,
                    input_tokens,
                    output_tokens,
                    cached_tokens,
                    total_tokens,
                    cost_usd,
                    turn_id,
                ),
            )
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)


def list_session_turns(
    session_id: str,
    db_path: Optional[str] = None,
    api_key_name: Optional[str] = None,
    after_turn: Optional[int] = None,
    limit: int = 100,
) -> Optional[List[Dict[str, Any]]]:
    path = _get_db_path(db_path)
    session = get_session(session_id, db_path=path, api_key_name=api_key_name)
    if session is None:
        return None

    eff_limit = max(1, min(int(limit), 501))
    with _db_lock:
        with _connect(path) as conn:
            if after_turn is not None:
                cur = conn.execute(
                    "SELECT * FROM session_turns WHERE session_id = ? AND turn_index > ? ORDER BY turn_index ASC LIMIT ?;",
                    (session_id, int(after_turn), eff_limit),
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM session_turns WHERE session_id = ? ORDER BY turn_index ASC LIMIT ?;",
                    (session_id, eff_limit),
                )
            rows = cur.fetchall()
            return [_row_to_dict(r) for r in rows]


def close_session_row(
    session_id: str,
    status: str = "closed",
    error: Optional[str] = None,
    db_path: Optional[str] = None,
    api_key_name: Optional[str] = None,
    only_if_non_terminal: bool = False,
) -> Optional[Dict[str, Any]]:
    path = _get_db_path(db_path)
    now = time.time()
    non_term_clause = " AND status NOT IN ('closed', 'expired', 'failed')" if only_if_non_terminal else ""

    with _db_lock:
        with _connect(path) as conn:
            if api_key_name is not None and api_key_name != "bypass":
                cur = conn.execute(
                    f"""
                    UPDATE sessions
                    SET status = ?,
                        error = COALESCE(?, error),
                        closed_at = ?
                    WHERE id = ? AND (api_key_name = ? OR (api_key_name IS NULL AND ? = 'default')){non_term_clause}
                    RETURNING *;
                    """,
                    (status, error, now, session_id, api_key_name, api_key_name),
                )
            else:
                cur = conn.execute(
                    f"""
                    UPDATE sessions
                    SET status = ?,
                        error = COALESCE(?, error),
                        closed_at = ?
                    WHERE id = ?{non_term_clause}
                    RETURNING *;
                    """,
                    (status, error, now, session_id),
                )
            row = cur.fetchone()
            conn.commit()
            return _row_to_dict(row)


def reset_orphan_sessions(db_path: Optional[str] = None) -> int:
    path = _get_db_path(db_path)
    now = time.time()

    with _db_lock:
        with _connect(path) as conn:
            conn.execute(
                """
                UPDATE session_turns
                SET status = 'failed',
                    finished_at = ?,
                    error = 'Interrupted by server restart'
                WHERE status = 'running';
                """,
                (now,),
            )
            cur = conn.execute(
                """
                UPDATE sessions
                SET status = 'closed',
                    closed_at = ?,
                    error = 'Closed on server startup (orphaned session)'
                WHERE status IN ('starting', 'idle', 'busy');
                """,
                (now,),
            )
            count = cur.rowcount
            conn.commit()
            return count


def purge_old_sessions(before_ts: float, db_path: Optional[str] = None) -> int:
    path = _get_db_path(db_path)

    with _db_lock:
        with _connect(path) as conn:
            conn.execute(
                """
                DELETE FROM session_turns
                WHERE session_id IN (
                    SELECT id FROM sessions
                    WHERE status IN ('closed', 'expired', 'failed')
                      AND (closed_at < ? OR (closed_at IS NULL AND created_at < ?))
                );
                """,
                (before_ts, before_ts),
            )
            cur = conn.execute(
                """
                DELETE FROM sessions
                WHERE status IN ('closed', 'expired', 'failed')
                  AND (closed_at < ? OR (closed_at IS NULL AND created_at < ?));
                """,
                (before_ts, before_ts),
            )
            count = cur.rowcount
            conn.commit()
            return count




from typing import Tuple as _Tuple


def complete_turn_and_update_session(
    turn_id: str,
    turn_status: str,
    session_id: str,
    *,
    response: Optional[str] = None,
    stderr: Optional[str] = None,
    turn_error: Optional[str] = None,
    turn_input_tokens: Optional[int] = None,
    turn_output_tokens: Optional[int] = None,
    turn_cached_tokens: Optional[int] = None,
    turn_total_tokens: Optional[int] = None,
    turn_cost_usd: Optional[float] = None,
    session_status: Optional[str] = None,
    upstream_conversation_id: Optional[str] = None,
    turn_count: Optional[int] = None,
    total_attachment_bytes: Optional[int] = None,
    cum_input_tokens: Optional[int] = None,
    cum_output_tokens: Optional[int] = None,
    cum_cached_tokens: Optional[int] = None,
    cum_total_tokens: Optional[int] = None,
    cum_cost_usd: Optional[float] = None,
    session_error: Any = _UNSET,
    last_active_at: Optional[float] = None,
    db_path: Optional[str] = None,
) -> _Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Atomically persist both the completed/failed turn row and updated session totals in one SQLite transaction."""
    path = _get_db_path(db_path)
    end_time = time.time()

    sess_updates: List[str] = []
    sess_params: List[Any] = []
    if session_status is not None:
        sess_updates.append("status = ?")
        sess_params.append(session_status)
    if upstream_conversation_id is not None:
        sess_updates.append("upstream_conversation_id = ?")
        sess_params.append(upstream_conversation_id)
    if turn_count is not None:
        sess_updates.append("turn_count = ?")
        sess_params.append(turn_count)
    if total_attachment_bytes is not None:
        sess_updates.append("total_attachment_bytes = ?")
        sess_params.append(total_attachment_bytes)
    if cum_input_tokens is not None:
        sess_updates.append("input_tokens = ?")
        sess_params.append(cum_input_tokens)
    if cum_output_tokens is not None:
        sess_updates.append("output_tokens = ?")
        sess_params.append(cum_output_tokens)
    if cum_cached_tokens is not None:
        sess_updates.append("cached_tokens = ?")
        sess_params.append(cum_cached_tokens)
    if cum_total_tokens is not None:
        sess_updates.append("total_tokens = ?")
        sess_params.append(cum_total_tokens)
    if cum_cost_usd is not None:
        sess_updates.append("cost_usd = ?")
        sess_params.append(cum_cost_usd)
    if session_error is not _UNSET:
        sess_updates.append("error = ?")
        sess_params.append(session_error)
    if last_active_at is not None:
        sess_updates.append("last_active_at = ?")
        sess_params.append(last_active_at)

    with _db_lock:
        with _connect(path) as conn:
            t_cur = conn.execute(
                """
                UPDATE session_turns
                SET status = ?,
                    response = ?,
                    stderr = ?,
                    error = ?,
                    finished_at = ?,
                    input_tokens = ?,
                    output_tokens = ?,
                    cached_tokens = ?,
                    total_tokens = ?,
                    cost_usd = ?
                WHERE id = ? AND session_id = ?
                RETURNING *;
                """,
                (
                    turn_status,
                    response,
                    stderr,
                    turn_error,
                    end_time,
                    turn_input_tokens,
                    turn_output_tokens,
                    turn_cached_tokens,
                    turn_total_tokens,
                    turn_cost_usd,
                    turn_id,
                    session_id,
                ),
            )
            turn_row = t_cur.fetchone()
            if turn_row is None:
                conn.rollback()
                raise LookupError(f"Turn '{turn_id}' not found for session '{session_id}'")

            if sess_updates:
                sess_params.append(session_id)
                s_cur = conn.execute(
                    f"UPDATE sessions SET {', '.join(sess_updates)} WHERE id = ? RETURNING *;",
                    tuple(sess_params),
                )
                sess_row = s_cur.fetchone()
            else:
                s_cur = conn.execute("SELECT * FROM sessions WHERE id = ?;", (session_id,))
                sess_row = s_cur.fetchone()

            if sess_row is None:
                conn.rollback()
                raise LookupError(f"Session '{session_id}' not found")

            conn.commit()
            return _row_to_dict(turn_row), _row_to_dict(sess_row)
