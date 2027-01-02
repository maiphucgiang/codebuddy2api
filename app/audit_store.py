"""Store metadata-only SQLite audits with bounded waits; detail eviction preserves aggregates.
ASGI callers must offload synchronous methods; capacity limits cover logical detail storage only.
"""
from __future__ import annotations

import json
import math
import os
import queue
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
import uuid
from typing import Any, cast
from urllib.parse import quote

SCHEMA_VERSION = 7
_CLEANUP_BATCH = 128
_CLEANUP_SECONDS = 0.05
METRICS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
           "reasoning_tokens", "total_tokens", "credit")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:/@-]{1,160}$")
_SECRET = re.compile(r"(?i)(bearer|sk-|cb-|access[_-]?token|refresh[_-]?token|api[_-]?key|eyJ|://)")


def safe_label(value: Any, limit: int = 160) -> str | None:
    """Accept identifiers, never free-form diagnostics, headers or bodies."""
    if not isinstance(value, str) or len(value) > limit:
        return None
    if not _IDENTIFIER.fullmatch(value) or _SECRET.search(value):
        return None
    return value



def safe_agent(value: Any) -> str | None:
    """Single-line printable User-Agent snippet; never header-shaped secrets."""
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())[:200]
    if not cleaned or not all(0x20 <= ord(char) <= 0x7E for char in cleaned):
        return None
    return None if _SECRET.search(cleaned) else cleaned


def safe_diagnostic(value: Any, limit: int = 256) -> str | None:
    """Short printable upstream diagnostic text; collapsed to one line and secret-checked."""
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())[:limit]
    if not cleaned or not cleaned.isprintable() or _SECRET.search(cleaned):
        return None
    return cleaned


_UPSTREAM_BODY_LIMIT = 256 * 1024
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{10,}")


def safe_body(value: Any, limit: int = _UPSTREAM_BODY_LIMIT) -> str | None:
    """Bounded upstream error JSON; redacted upstream, re-checked here for token leakage."""
    if not isinstance(value, str) or not value:
        return None
    if len(value) > limit:
        value = value[:limit] + "...[truncated]"
    if _JWT.search(value):
        return None
    return value


def number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) and 0 <= value <= 1e18 else None
    except OverflowError:
        return None


def safe_attempt(value: Any) -> dict:
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("stage", "code", "error_code", "model", "upstream_model", "profile",
                "credential", "usage_source", "outcome", "consent_source", "agreement_revision", "conversation_id", "request_id",
                "attempt_id", "upstream_request_id", "session_source", "upstream_code"):
        clean = safe_label(value.get(key))
        if clean is not None:
            result[key] = clean
    for key in ("upstream_msg",):
        clean = safe_diagnostic(value.get(key))
        if clean is not None:
            result[key] = clean
    for key in ("upstream_body",):
        clean = safe_body(value.get(key))
        if clean is not None:
            result[key] = clean
    for key in ("status_code", "duration_ms", "attempt", "retry_after", "max_attempts", "total_tokens",
                "attempt_index", "dropped", "merged_runs", "merged_messages"):
        clean = number(value.get(key))
        if clean is not None:
            result[key] = clean
    return result


def safe_growth_result(value):
    from .growth_tasks import KNOWN_TASK_CODES, MP_ONLY_CODES

    code = value.get("task_code")
    result = {"task_code": code if isinstance(code, str) and code in KNOWN_TASK_CODES | MP_ONLY_CODES else "other"}
    for key, allowed in (("source", ("manual_single", "manual_batch", "manual_list", "scheduled", "sweep")),
                         ("operation", ("chain", "list", "scan", "accept", "claim")),
                         ("outcome", ("claimed", "already_claimed", "progressed", "pending", "skipped", "failed",
                                      "accepted", "empty"))):
        if value.get(key) in allowed:
            result[key] = value[key]

    def safe_int(n):
        return type(n) is int and 0 <= n < 2**53

    for key in ("before", "after"):
        progress = value.get(key)
        if not isinstance(progress, dict):
            continue
        current, target = progress.get("current"), progress.get("target")
        if safe_int(current) and safe_int(target) and target > 0:
            result[key] = {"current": current, "target": target}
    if result.get("outcome") == "claimed":
        for key in ("credit", "energy"):
            if safe_int(value.get(key)):
                result[key] = value[key]
    if value.get("restricted") is True:
        result["restricted"] = True
    return result


CREDIT_CHANGES = ("income", "consume", "expire", "adjust")


def safe_credit_change(value: Any) -> dict:
    """Signed credit deltas plus the upstream package label; never account names or tokens."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("credential", "package_code"):
        clean = safe_label(value.get(key))
        if clean is not None:
            result[key] = clean
    source = value.get("source")
    # Package labels are short upstream display text, often Chinese, so they cannot be identifiers.
    if (isinstance(source, str) and 0 < len(source) <= 60 and source.isprintable()
            and not _SECRET.search(source)):
        result["source"] = source
    delta = value.get("delta")
    if not isinstance(delta, bool) and isinstance(delta, (int, float)) and math.isfinite(delta) \
            and abs(delta) <= 1e12:
        result["delta"] = delta
    for key in ("balance", "expires_at"):
        clean = number(value.get(key))
        if clean is not None:
            result[key] = clean
    return result


def _secure_path(path: str | os.PathLike) -> Path:
    path = Path(os.path.abspath(os.fspath(path)))
    for ancestor in (*reversed(path.parents), path):
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            if ancestor != path:
                ancestor.mkdir(mode=0o700)
            continue
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("audit path must not contain symlinks")
        if ancestor != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError("audit parent is not a directory")
    os.chmod(path.parent, 0o700)
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("audit files must be regular, unlinked files")
        if candidate != path:
            os.chmod(candidate, 0o600)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid audit database file")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        else:
            os.chmod(path, 0o600)
    finally:
        os.close(fd)
    return path


class _WriteQueueFull(RuntimeError):
    """The bounded audit writer queue could not accept a job."""


class _WriteQueueClosed(RuntimeError):
    """The audit writer is closing or has already closed."""


class _WriteJobTimeout(RuntimeError):
    """The writer did not finish a job within the caller's wait budget."""


class _ArchiveStepFailed(RuntimeError):
    """The archive could not complete a queued database step."""


class _WriteJob:
    def __init__(self, callback, fallback, write, dropped, on_commit, *, maintenance=False,
                 continue_cleanup=False):
        self.callback = callback
        self.fallback = fallback
        self.write = write
        self.dropped = dropped
        self.on_commit = on_commit
        self.maintenance = maintenance
        self.continue_cleanup = continue_cleanup
        self.done = threading.Event()
        self.result = fallback
        self._state_lock = threading.Lock()
        self._started_at = None
        self._cancelled = False

    def claim(self):
        with self._state_lock:
            if self._cancelled:
                return False
            self._started_at = time.monotonic()
            return True

    def cancel_if_pending(self):
        with self._state_lock:
            if self._started_at is not None:
                return False
            self._cancelled = True
            return True

    @property
    def started_at(self):
        with self._state_lock:
            return self._started_at


_WRITE_STOP = object()

class AuditStore:
    # A single writer owns the writable SQLite connection; reads use WAL snapshots.
    DEGRADED_WINDOW_SECONDS = 24 * 3600
    TRANSIENT_WINDOW_SECONDS = 3600
    WRITE_QUEUE_SIZE = 256
    WRITE_WAIT_TIMEOUT_SECONDS = 1.0
    CLEANUP_INTERVAL_SECONDS = 1.0

    def __init__(self, path, max_bytes=256 * 1024 * 1024, retention_days=30,
                 preview_limit=1536 * 1024):
        self._validate(max_bytes, retention_days, preview_limit)
        self.max_bytes, self.retention_days, self.preview_limit = max_bytes, retention_days, preview_limit
        self._archive_lock = threading.Lock()
        self._health_lock = threading.Lock()
        self._epoch_lock = threading.Lock()
        self._write_state_lock = threading.Lock()
        self._close_finish_lock = threading.Lock()
        self._close_done = threading.Event()
        self._write_queue = queue.Queue(maxsize=self.WRITE_QUEUE_SIZE)
        self._writer_thread = None
        self._maintenance_thread = None
        self._writer_started = False
        self._closing = False
        self._closed = False
        self._stop_enqueued = False
        self._cleanup_lock = threading.Lock()
        self._cleanup_job = None
        self._maintenance_stop = threading.Event()
        self.failure_count = self.dropped_records = self.transient_count = 0
        self.queue_full_count = self.queue_closed_count = 0
        self.queue_timeout_count = 0
        self.failure_events: list[float] = []
        self.transient_events: list[float] = []
        self.last_failure_at: float | None = None
        self.last_error = None
        self._epoch = 0
        self._detail_generation = 0
        self.path = _secure_path(path)
        self._db = sqlite3.connect(str(self.path), timeout=0.25, check_same_thread=False,
                                   isolation_level=None)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA busy_timeout=250")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("BEGIN IMMEDIATE")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            tables = self._db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if version not in (0, 1, 2, 3, 4, 5, 6, SCHEMA_VERSION) or (version == 0 and tables):
                raise ValueError("unsupported audit schema")
            self._db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL, detail_generation INTEGER NOT NULL, cleared_at REAL NOT NULL)")
            self._db.execute("INSERT OR IGNORE INTO state VALUES(1,0,0,0)")
            self._db.execute("CREATE TABLE IF NOT EXISTS ingest (id TEXT PRIMARY KEY, kind TEXT NOT NULL, created_at REAL NOT NULL)")
            self._db.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, started_at REAL NOT NULL, model TEXT, profile TEXT, credential TEXT, outcome TEXT, status_code INTEGER, payload TEXT NOT NULL, logical_bytes INTEGER NOT NULL, audit_identity INTEGER)")
            self._db.execute("CREATE INDEX IF NOT EXISTS requests_time ON requests(started_at,id)")
            self._db.execute("CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, started_at REAL NOT NULL, kind TEXT NOT NULL, action TEXT, payload TEXT NOT NULL, logical_bytes INTEGER NOT NULL, audit_identity INTEGER)")
            self._db.execute("CREATE INDEX IF NOT EXISTS events_time ON events(started_at,id)")
            self._db.execute("""CREATE TABLE IF NOT EXISTS audit_detail_identity (
                identity INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                detail_id TEXT NOT NULL,
                UNIQUE(kind, detail_id)
            )""")
            self._db.execute("""CREATE TABLE IF NOT EXISTS audit_archive_jobs (
                id INTEGER PRIMARY KEY CHECK(id=1),
                claim TEXT NOT NULL UNIQUE,
                filename TEXT NOT NULL,
                cutoff REAL NOT NULL,
                state TEXT NOT NULL,
                created_at REAL NOT NULL
            )""")
            self._db.execute("""CREATE TABLE IF NOT EXISTS audit_archive_items (
                claim TEXT NOT NULL,
                kind TEXT NOT NULL,
                identity INTEGER NOT NULL,
                PRIMARY KEY(claim, kind, identity)
            )""")
            self._db.execute("CREATE INDEX IF NOT EXISTS audit_archive_items_lookup ON audit_archive_items(kind, identity)")
            self._migrate_archive_identity(version)
            self._init_accounting()
            self._migrate_attempts()
            for table in ("stats_hourly", "stats_daily", "stats_totals"):
                self._db.execute(f"CREATE TABLE IF NOT EXISTS {table} (bucket INTEGER NOT NULL, dimension TEXT NOT NULL, dimension_key TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(bucket,dimension,dimension_key))")
            self._migrate_ingest_time()
            self._migrate_client_ip()
            self._migrate_duration()
            self._migrate_api_key()
            self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            state = self._db.execute("SELECT epoch,detail_generation FROM state").fetchone()
            self._publish_state(state["epoch"], state["detail_generation"])
            self._db.execute("COMMIT")
        except Exception:
            self._db.close()
            raise
        self._maintenance_started = False

    def _backfill_archive_identity(self):
        for table, kind in (("requests", "request"), ("events", "event")):
            for row in self._db.execute(f"SELECT id FROM {table} WHERE audit_identity IS NULL").fetchall():
                self._db.execute(
                    "INSERT OR IGNORE INTO audit_detail_identity(kind,detail_id) VALUES(?,?)",
                    (kind, row[0]))
                identity = self._db.execute(
                    "SELECT identity FROM audit_detail_identity WHERE kind=? AND detail_id=?",
                    (kind, row[0])).fetchone()[0]
                self._db.execute(
                    f"UPDATE {table} SET audit_identity=? WHERE id=? AND audit_identity IS NULL",
                    (identity, row[0]))

    def _migrate_archive_identity(self, version):
        for table in ("requests", "events"):
            columns = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})").fetchall()}
            if "audit_identity" not in columns:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN audit_identity INTEGER")

        old_mapping = self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_row_identity'"
        ).fetchone() is not None
        item_columns = {row[1] for row in self._db.execute(
            "PRAGMA table_info(audit_archive_items)"
        ).fetchall()}
        legacy_items = "source_rowid" in item_columns
        legacy_identity_max = 0
        if old_mapping:
            legacy_identity_max = self._db.execute(
                "SELECT COALESCE(MAX(identity),0) FROM audit_row_identity"
            ).fetchone()[0]
        if legacy_items:
            legacy_identity_max = max(legacy_identity_max, self._db.execute(
                "SELECT COALESCE(MAX(identity),0) FROM audit_archive_items"
            ).fetchone()[0])
        if old_mapping or legacy_items:
            # Schema 6 claims were tied to rowids and cannot be trusted after VACUUM.
            self._db.execute("DROP TRIGGER IF EXISTS audit_requests_identity_insert")
            self._db.execute("DROP TRIGGER IF EXISTS audit_requests_identity_delete")
            self._db.execute("DROP TRIGGER IF EXISTS audit_events_identity_insert")
            self._db.execute("DROP TRIGGER IF EXISTS audit_events_identity_delete")
            self._db.execute("DELETE FROM audit_archive_items")
            self._db.execute("DELETE FROM audit_archive_jobs")
            if legacy_items:
                self._db.execute("DROP TABLE audit_archive_items")
                self._db.execute("""CREATE TABLE audit_archive_items (
                    claim TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    identity INTEGER NOT NULL,
                    PRIMARY KEY(claim, kind, identity)
                )""")
            if old_mapping:
                self._db.execute("DROP TABLE audit_row_identity")
            if legacy_identity_max:
                self._db.execute(
                    "INSERT INTO audit_detail_identity(identity,kind,detail_id) VALUES(?,?,?)",
                    (legacy_identity_max, "migration", uuid.uuid4().hex))
                self._db.execute(
                    "DELETE FROM audit_detail_identity WHERE identity=?", (legacy_identity_max,))

        self._db.execute("""CREATE TABLE IF NOT EXISTS audit_identity_migration (
            id INTEGER PRIMARY KEY CHECK(id=1),
            completed_at REAL NOT NULL
        )""")
        marker = self._db.execute(
            "SELECT 1 FROM audit_identity_migration WHERE id=1"
        ).fetchone()
        missing_identity = any(
            self._db.execute(f"SELECT 1 FROM {table} WHERE audit_identity IS NULL LIMIT 1").fetchone()
            for table in ("requests", "events")
        )
        if version < SCHEMA_VERSION or marker is None or missing_identity or old_mapping or legacy_items:
            self._backfill_archive_identity()
            self._db.execute(
                "INSERT OR REPLACE INTO audit_identity_migration(id,completed_at) VALUES(1,?)",
                (time.time(),))

        self._db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS requests_audit_identity "
            "ON requests(audit_identity)")
        self._db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS events_audit_identity "
            "ON events(audit_identity)")
        self._db.execute("CREATE INDEX IF NOT EXISTS audit_archive_items_lookup ON audit_archive_items(kind, identity)")
        self._db.execute("""CREATE TRIGGER IF NOT EXISTS audit_requests_archive_identity_insert
            AFTER INSERT ON requests
            WHEN NEW.audit_identity IS NULL
            BEGIN
                INSERT INTO audit_detail_identity(kind,detail_id) VALUES('request', NEW.id);
                UPDATE requests SET audit_identity=(
                    SELECT identity FROM audit_detail_identity
                    WHERE kind='request' AND detail_id=NEW.id
                ) WHERE id=NEW.id AND audit_identity IS NULL;
            END""")
        self._db.execute("""CREATE TRIGGER IF NOT EXISTS audit_requests_archive_identity_delete
            AFTER DELETE ON requests
            WHEN OLD.audit_identity IS NOT NULL
            BEGIN
                DELETE FROM audit_detail_identity
                WHERE identity=OLD.audit_identity AND kind='request' AND detail_id=OLD.id;
            END""")
        self._db.execute("""CREATE TRIGGER IF NOT EXISTS audit_events_archive_identity_insert
            AFTER INSERT ON events
            WHEN NEW.audit_identity IS NULL
            BEGIN
                INSERT INTO audit_detail_identity(kind,detail_id) VALUES('event', NEW.id);
                UPDATE events SET audit_identity=(
                    SELECT identity FROM audit_detail_identity
                    WHERE kind='event' AND detail_id=NEW.id
                ) WHERE id=NEW.id AND audit_identity IS NULL;
            END""")
        self._db.execute("""CREATE TRIGGER IF NOT EXISTS audit_events_archive_identity_delete
            AFTER DELETE ON events
            WHEN OLD.audit_identity IS NOT NULL
            BEGIN
                DELETE FROM audit_detail_identity
                WHERE identity=OLD.audit_identity AND kind='event' AND detail_id=OLD.id;
            END""")
    def _migrate_ingest_time(self):
        # Backfill dedup timestamps so retention can expire them alongside request details.
        columns = [row[1] for row in self._db.execute("PRAGMA table_info(ingest)").fetchall()]
        if "created_at" not in columns:
            self._db.execute("ALTER TABLE ingest ADD COLUMN created_at REAL")
            self._db.execute("""UPDATE ingest SET created_at=COALESCE(
                (SELECT started_at FROM requests WHERE requests.id=ingest.id),
                (SELECT started_at FROM events WHERE events.id=ingest.id), ?)""", (time.time(),))
        self._db.execute("CREATE INDEX IF NOT EXISTS ingest_time ON ingest(created_at)")

    def _migrate_client_ip(self):
        # Additive v3 migration: record the audit-visible client address per request.
        columns = [row[1] for row in self._db.execute("PRAGMA table_info(requests)").fetchall()]
        if "client_ip" not in columns:
            self._db.execute("ALTER TABLE requests ADD COLUMN client_ip TEXT")
        # Exact-match client filters must not scan the retained time range.
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS requests_client ON requests(client_ip, started_at)")

    def _migrate_duration(self):
        # Additive v4 migration: a covered (started_at, duration_ms) index keeps
        # the dashboard P95 scan off per-row json_extract payload parsing.
        columns = [row[1] for row in self._db.execute("PRAGMA table_info(requests)").fetchall()]
        if "duration_ms" not in columns:
            self._db.execute("ALTER TABLE requests ADD COLUMN duration_ms REAL")
            self._db.execute("UPDATE requests SET duration_ms=json_extract(payload,'$.duration_ms')")
        self._db.execute("CREATE INDEX IF NOT EXISTS requests_duration ON requests(started_at,duration_ms)")

    def _migrate_api_key(self):
        columns = [row[1] for row in self._db.execute("PRAGMA table_info(requests)").fetchall()]
        if "api_key" not in columns:
            self._db.execute("ALTER TABLE requests ADD COLUMN api_key TEXT")
        self._db.execute("CREATE INDEX IF NOT EXISTS requests_api_key ON requests(api_key, started_at)")

    def _migrate_attempts(self):
        # Attempts live only in the request payload; the per-row copy was never read.
        if not self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'").fetchone():
            return
        # Recount without the duplicated attempts; audit_requests_update keeps detail_accounting in step.
        self._db.execute("UPDATE requests SET logical_bytes=length(CAST(payload AS BLOB))+256")
        # The old delete trigger cascades into the table dropped below.
        self._db.execute("DROP TRIGGER IF EXISTS audit_requests_delete")
        self._init_accounting()
        self._db.execute("DROP TABLE attempts")

    def _open_read(self):
        """Fresh read-only WAL snapshot per call; None falls back to the write path."""
        try:
            conn = sqlite3.connect(f"file:{quote(str(self.path))}?mode=ro", uri=True, timeout=5,
                                   check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            return conn
        except sqlite3.Error:
            return None

    def _init_accounting(self):
        # Additive v1 migration: scan legacy details only once, under the same
        # write transaction that installs triggers. Reopening never recounts.
        self._db.execute("CREATE TABLE IF NOT EXISTS detail_accounting (id INTEGER PRIMARY KEY CHECK(id=1), logical_bytes INTEGER NOT NULL, request_count INTEGER NOT NULL, event_count INTEGER NOT NULL, ingest_count INTEGER NOT NULL, cleanup_target INTEGER)")
        if not self._db.execute("SELECT 1 FROM detail_accounting WHERE id=1").fetchone():
            self._db.execute("INSERT INTO detail_accounting SELECT 1,COALESCE((SELECT SUM(logical_bytes) FROM requests),0)+COALESCE((SELECT SUM(logical_bytes) FROM events),0),(SELECT COUNT(*) FROM requests),(SELECT COUNT(*) FROM events),(SELECT COUNT(*) FROM ingest),NULL")
        for table, counter in (("requests", "request_count"), ("events", "event_count")):
            self._db.execute(f"CREATE TRIGGER IF NOT EXISTS audit_{table}_insert AFTER INSERT ON {table} BEGIN UPDATE detail_accounting SET logical_bytes=logical_bytes+NEW.logical_bytes,{counter}={counter}+1 WHERE id=1; END")
            self._db.execute(f"CREATE TRIGGER IF NOT EXISTS audit_{table}_delete AFTER DELETE ON {table} BEGIN UPDATE detail_accounting SET logical_bytes=logical_bytes-OLD.logical_bytes,{counter}={counter}-1 WHERE id=1; END")
            self._db.execute(f"CREATE TRIGGER IF NOT EXISTS audit_{table}_update AFTER UPDATE OF logical_bytes ON {table} BEGIN UPDATE detail_accounting SET logical_bytes=logical_bytes+NEW.logical_bytes-OLD.logical_bytes WHERE id=1; END")
        for operation, delta in (("INSERT", "+1"), ("DELETE", "-1")):
            self._db.execute(f"CREATE TRIGGER IF NOT EXISTS audit_ingest_{operation.lower()} AFTER {operation} ON ingest BEGIN UPDATE detail_accounting SET ingest_count=ingest_count{delta} WHERE id=1; END")

    @staticmethod
    def _validate(max_bytes, retention_days, preview_limit):
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not 0 <= max_bytes <= 2**40:
            raise ValueError("invalid max_bytes")
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or not 1 <= retention_days <= 36500:
            raise ValueError("invalid retention_days")
        if isinstance(preview_limit, bool) or not isinstance(preview_limit, int) or not 0 <= preview_limit <= 4 * 1024 * 1024:
            raise ValueError("invalid preview_limit")


    def _on_writer_thread(self):
        return self._writer_thread is not None and threading.current_thread() is self._writer_thread

    @staticmethod
    def _thread_started(thread):
        return thread is not None and isinstance(getattr(thread, "ident", None), int)

    def _writer_alive(self):
        thread = self._writer_thread
        if not self._writer_started or thread is None:
            return False
        return thread.is_alive()

    def _join_maintenance(self):
        thread = self._maintenance_thread
        if not self._maintenance_started or thread is None:
            return
        if threading.current_thread() is thread:
            return
        thread.join()

    def _join_writer(self):
        thread = self._writer_thread
        if not self._writer_started or thread is None:
            return
        if threading.current_thread() is thread:
            return
        thread.join()

    def _request_writer_stop(self):
        with self._write_state_lock:
            if self._closed or self._stop_enqueued:
                return
            self._stop_enqueued = True
            try:
                self._write_queue.put_nowait(_WRITE_STOP)
            except queue.Full:
                pass

    def _ensure_started(self):
        error = None
        stop_writer = False
        with self._write_state_lock:
            if self._closed or self._closing:
                return False
            if self._writer_started:
                return True
            try:
                self._writer_thread = threading.Thread(target=self._writer_loop, name="audit-writer", daemon=True)
                self._maintenance_thread = threading.Thread(target=self._maintenance_loop,
                                                            name="audit-maintenance", daemon=True)
                assert self._writer_thread is not None
                assert self._maintenance_thread is not None
                self._writer_thread.start()
                self._writer_started = self._thread_started(self._writer_thread)
                self._maintenance_thread.start()
                self._maintenance_started = self._thread_started(self._maintenance_thread)
            except BaseException as exc:
                self._closing = True
                self._maintenance_stop.set()
                stop_writer = self._writer_started and self._thread_started(self._writer_thread)
                error = exc
        if error is not None:
            if stop_writer:
                self._request_writer_stop()
                self._join_writer()
            else:
                self._finish_close()
            raise error
        return True

    def _state_value(self):
        with self._epoch_lock:
            return self._epoch, self._detail_generation

    def _publish_state(self, epoch, detail_generation):
        with self._epoch_lock:
            self._epoch = max(self._epoch, epoch)
            self._detail_generation = max(self._detail_generation, detail_generation)
            return {"epoch": self._epoch, "detail_generation": self._detail_generation}
    def _fault(self, exc, dropped=False):
        with self._health_lock:
            self.failure_count += 1
            self.dropped_records += int(dropped)
            self.last_failure_at = time.time()
            if isinstance(exc, TimeoutError):
                self.transient_count += 1
                self.transient_events.append(time.monotonic())
                return
            self.failure_events.append(time.monotonic())
            if isinstance(exc, _WriteQueueFull):
                self.queue_full_count += 1
            elif isinstance(exc, _WriteQueueClosed):
                self.queue_closed_count += 1
            elif isinstance(exc, _WriteJobTimeout):
                self.queue_timeout_count += 1
            self.last_error = type(exc).__name__

    def _recent_failures(self):
        with self._health_lock:
            deadline = time.monotonic() - self.DEGRADED_WINDOW_SECONDS
            while self.failure_events and self.failure_events[0] <= deadline:
                self.failure_events.pop(0)
            return len(self.failure_events)

    def _recent_transients(self):
        with self._health_lock:
            deadline = time.monotonic() - self.TRANSIENT_WINDOW_SECONDS
            while self.transient_events and self.transient_events[0] <= deadline:
                self.transient_events.pop(0)
            return len(self.transient_events)

    def note_failure(self, code="ObservationError"):
        self._fault(RuntimeError(), dropped=True)

    def _run_direct(self, callback, fallback=None, write=False, dropped=False, on_commit=None):
        try:
            if self._closed:
                raise RuntimeError("closed")
            deadline = time.monotonic() + 1
            self._sql_deadline = deadline
            self._db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            if write:
                self._db.execute("BEGIN IMMEDIATE")
            result = callback(self._db)
            if write:
                self._db.execute("COMMIT")
            if on_commit is not None:
                on_commit(result)
            return result
        except Exception as exc:
            if not self._closed:
                try:
                    self._db.set_progress_handler(None, 0)
                except sqlite3.Error:
                    pass
                try:
                    if self._db.in_transaction:
                        self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            self._fault(exc, dropped=dropped)
            return fallback
        finally:
            if not self._closed:
                try:
                    self._db.set_progress_handler(None, 0)
                except sqlite3.Error:
                    pass

    def _submit(self, job):
        if not self._ensure_started():
            self._fault(_WriteQueueClosed(), dropped=job.dropped)
            return job.fallback
        with self._write_state_lock:
            if self._closing or self._closed:
                self._fault(_WriteQueueClosed(), dropped=job.dropped)
                return job.fallback
            try:
                self._write_queue.put_nowait(job)
            except queue.Full:
                self._fault(_WriteQueueFull(), dropped=job.dropped)
                return job.fallback
        if job.done.wait(self.WRITE_WAIT_TIMEOUT_SECONDS):
            return job.result
        if job.cancel_if_pending():
            self._fault(_WriteJobTimeout(), dropped=job.dropped)
            return job.fallback
        while not job.done.wait(0.5):
            if not self._writer_alive():
                self._fault(RuntimeError("writer stopped"), dropped=job.dropped)
                return job.fallback
        return job.result

    def _writer_loop(self):
        while True:
            job = self._write_queue.get()
            followup_cleanup = False
            stop = job is _WRITE_STOP
            try:
                if stop:
                    self._finish_close()
                    return
                if job.claim():
                    job.result = self._run_direct(job.callback, job.fallback, job.write,
                                                  job.dropped, job.on_commit)
                else:
                    job.result = job.fallback
                if job.maintenance:
                    followup_cleanup = (job.continue_cleanup and isinstance(job.result, dict)
                                        and job.result.get("pending_cleanup")
                                        and not job.result.get("cleanup_deferred"))
                    self._finish_cleanup(job)
            except BaseException as exc:
                job.result = job.fallback
                self._fault(exc, dropped=job.dropped)
                if job.maintenance:
                    self._finish_cleanup(job)
            finally:
                self._write_queue.task_done()
                if not stop:
                    job.done.set()
                if followup_cleanup:
                    self._enqueue_cleanup_followup()
                with self._write_state_lock:
                    should_finish = not stop and self._closing and self._write_queue.empty()
                    if should_finish:
                        self._stop_enqueued = True
                if should_finish:
                    self._finish_close()
                del job
            if should_finish:
                return

    def _finish_close(self):
        with self._close_finish_lock:
            with self._write_state_lock:
                if self._closed:
                    self._close_done.set()
                    return
            try:
                try:
                    self._db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except Exception as exc:
                    self._fault(exc)
                try:
                    self._db.close()
                except Exception as exc:
                    self._fault(exc)
            finally:
                with self._write_state_lock:
                    self._closed = True
                self._close_done.set()

    def _cleanup_needed(self):
        def pending(db):
            if db.execute("SELECT 1 FROM audit_archive_jobs WHERE id=1").fetchone():
                return False
            return self._cleanup_pending(db=db)
        return bool(self._read_run(pending, False))

    def _cleanup_write(self, db):
        if db.execute("SELECT 1 FROM audit_archive_jobs WHERE id=1").fetchone():
            return {"ok": True, "pending_cleanup": True, "cleanup_deferred": True}
        if not self._archive_lock.acquire(blocking=False):
            return {"ok": True, "pending_cleanup": True, "cleanup_deferred": True}
        try:
            if not self._cleanup_pending(db=db):
                return {"ok": True, "pending_cleanup": False}
            self._prune()
            return {"ok": True, "pending_cleanup": self._cleanup_pending(db=db)}
        finally:
            self._archive_lock.release()

    def _finish_cleanup(self, job):
        with self._cleanup_lock:
            if self._cleanup_job is job:
                self._cleanup_job = None

    def _enqueue_cleanup_followup(self):
        with self._cleanup_lock:
            if self._cleanup_job is not None:
                return
            job = _WriteJob(self._cleanup_write, {"ok": False}, True, False, None,
                            maintenance=True, continue_cleanup=True)
            with self._write_state_lock:
                if self._closing or self._closed:
                    return
                try:
                    self._write_queue.put_nowait(job)
                except queue.Full:
                    return
                self._cleanup_job = job

    def _enqueue_cleanup(self, *, force=False, wait=False):
        if not self._on_writer_thread() and not self._ensure_started():
            return None
        if self._on_writer_thread():
            if wait:
                return self._run_direct(self._cleanup_write, {"ok": False}, write=True)
            self._enqueue_cleanup_followup()
            return None
        with self._cleanup_lock:
            job = self._cleanup_job
            if job is None:
                if not force and not self._cleanup_needed():
                    return None
                job = _WriteJob(self._cleanup_write, {"ok": False}, True, False, None,
                                maintenance=True, continue_cleanup=not wait)
                with self._write_state_lock:
                    if self._closing or self._closed:
                        return None
                    try:
                        self._write_queue.put_nowait(job)
                    except queue.Full:
                        return None
                    self._cleanup_job = job
        if wait:
            while not job.done.wait(0.5):
                if not self._writer_alive():
                    return {"ok": False}
            return job.result
        return None

    def _maintenance_loop(self):
        while not self._maintenance_stop.wait(self.CLEANUP_INTERVAL_SECONDS):
            try:
                if self._cleanup_needed():
                    self._enqueue_cleanup(force=True)
            except Exception as exc:
                self._fault(exc)

    def _run(self, callback, fallback=None, write=False, dropped=False, on_commit=None,
             *, maintenance=False):
        if self._on_writer_thread():
            return self._run_direct(callback, fallback, write, dropped, on_commit)
        job = _WriteJob(callback, fallback, write, dropped, on_commit, maintenance=maintenance)
        return self._submit(job)

    def drain(self):
        """Wait for all accepted writer jobs without closing the store."""
        if not self._on_writer_thread():
            self._write_queue.join()

    def _read_run(self, callback, fallback=None):
        """Each read takes a fresh read-only WAL snapshot: dashboards and log
        listings never queue behind write transactions or each other."""
        conn = self._open_read()
        if conn is None:
            with self._write_state_lock:
                if not self._writer_started and not self._closing:
                    return self._run_direct(callback, fallback)
            return self._run(callback, fallback)
        try:
            if self._closed:
                raise RuntimeError("closed")
            deadline = time.monotonic() + 5
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            conn.execute("BEGIN")
            result = callback(conn)
            conn.execute("COMMIT")
            return result
        except Exception as exc:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            self._fault(exc)
            return fallback
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    @property
    def epoch(self):
        return self.ticket()["epoch"]

    def ticket(self):
        def fetch(db):
            row = db.execute("SELECT epoch,detail_generation FROM state").fetchone()
            return self._publish_state(row["epoch"], row["detail_generation"])
        epoch, detail_generation = self._state_value()
        return self._read_run(fetch, {"epoch": epoch, "detail_generation": detail_generation})

    @staticmethod
    def _empty_stats():
        return {"requests": 0, "success": 0, "error": 0, "cancelled": 0,
                **{key: None for key in METRICS},
                **{key + "_known": 0 for key in METRICS},
                "duration_ms_sum": 0, "duration_ms_known": 0,
                "first_token_ms_sum": 0, "first_token_ms_known": 0}

    @staticmethod
    def _merge(target, source):
        for key, value in source.items():
            if isinstance(value, (int, float)):
                target[key] = (target.get(key) or 0) + value
        return target

    def _aggregate(self, db, record):
        increment = self._empty_stats()
        increment["requests"] = 1
        increment[record["outcome"]] = 1
        for key in METRICS:
            increment[key] = record[key]
            increment[key + "_known"] = int(record[key] is not None)
        for key in ("duration_ms", "first_token_ms"):
            increment[key + "_sum"] = record[key] or 0
            increment[key + "_known"] = int(record[key] is not None)
        dimensions = [("global", "")]
        # Unknown model/profile/credential values get no bucket of their own: the global
        # row still counts the request, and an empty key would rank as "未识别模型".
        dimensions += [(key, value)
                       for key in ("model", "profile", "credential", "api_key")
                       if (value := record.get("public_model" if key == "model" else key))]
        for table, seconds in (("stats_hourly", 3600), ("stats_daily", 86400), ("stats_totals", 0)):
            bucket = int(record["started_at"] // seconds) * seconds if seconds else 0
            for dimension, key in dimensions:
                old = db.execute(f"SELECT payload FROM {table} WHERE bucket=? AND dimension=? AND dimension_key=?", (bucket, dimension, key)).fetchone()
                stats = self._merge(json.loads(old[0]) if old else self._empty_stats(), increment)
                db.execute(f"INSERT OR REPLACE INTO {table} VALUES(?,?,?,?)", (bucket, dimension, key, json.dumps(stats)))

    def _sanitize_record(self, source):
        result = {key: safe_label(source.get(key)) for key in
                  ("upstream_model", "profile", "credential", "protocol", "error_code", "usage_source")}
        result["client_ip"] = safe_label(source.get("client_ip"))
        api_key = source.get("api_key")
        result["api_key"] = api_key if isinstance(api_key, str) and (
            re.fullmatch(r"k_[A-Za-z0-9_-]{12}", api_key)
            or api_key in ("admin-external", "anonymous")) else None
        result["user_agent"] = safe_agent(source.get("user_agent"))
        result["stream_mode"] = (source.get("stream_mode")
                                 if source.get("stream_mode") in ("compatible", "realtime") else None)
        projection_mode = source.get("responses_projection_mode")
        if projection_mode in ("balanced", "passthrough"):
            result["responses_projection_mode"] = projection_mode
            result["responses_projection_max_bytes"] = number(source.get("responses_projection_max_bytes"))
            result["responses_truncated_items"] = number(source.get("responses_truncated_items"))
        result["public_model"] = safe_label(source.get("public_model", source.get("model")))
        result["model"] = result["public_model"]
        result["id"] = safe_label(source.get("id", source.get("event_id"))) or uuid.uuid4().hex
        result["event_id"] = result["id"]
        result["epoch"] = source.get("epoch", self._state_value()[0])
        result["started_at"] = number(source.get("started_at"))
        if result["started_at"] is None:
            result["started_at"] = time.time()
        result["outcome"] = source.get("outcome") if source.get("outcome") in ("success", "error", "cancelled") else "error"
        result["streaming"] = source.get("streaming") is True
        for key in (*METRICS, "duration_ms", "first_token_ms", "status_code"):
            result[key] = number(source.get(key))
        if result["cache_read_tokens"] is None:
            result["cache_read_tokens"] = number(source.get("cache", source.get("cached_tokens")))
        if result["reasoning_tokens"] is None:
            result["reasoning_tokens"] = number(source.get("reasoning"))
        sources = source.get("usage_sources")
        result["usage_sources"] = {key: safe_label(sources.get(key)) for key in METRICS
                                   if safe_label(sources.get(key)) is not None} if isinstance(sources, dict) else {}
        result["attempts"] = []
        used = 0
        attempts = source.get("attempts", [])
        if isinstance(attempts, (tuple, list)):
            for item in attempts[:32]:
                attempt = safe_attempt(item)
                used += len(json.dumps(attempt).encode())
                if used > self.preview_limit:
                    break
                if attempt:
                    result["attempts"].append(attempt)
        return result

    def record_request(self, record):
        if isinstance(record, dict):
            record = record.copy()

        def commit(db):
            data = self._sanitize_record(record)
            state = db.execute("SELECT * FROM state").fetchone()
            if data["epoch"] != state["epoch"]:
                return {"ok": True, "recorded": False, "reason": "stale_epoch"}
            if not db.execute("INSERT OR IGNORE INTO ingest VALUES(?, 'request', ?)", (data["id"], data["started_at"])).rowcount:
                return {"ok": True, "recorded": False, "reason": "duplicate"}
            self._aggregate(db, data)
            generation = record.get("detail_generation")
            keep = (data["started_at"] > state["cleared_at"] and
                    (generation is None or generation == state["detail_generation"]))
            if keep:
                payload = json.dumps(data, separators=(",", ":"))
                db.execute(
                    "INSERT INTO requests(id,started_at,model,profile,credential,outcome,status_code,payload,logical_bytes,client_ip,duration_ms,api_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (data["id"], data["started_at"], data["model"], data["profile"], data["credential"],
                     data["outcome"], data["status_code"], payload,
                     len(payload.encode()) + 256, data["client_ip"], data["duration_ms"], data["api_key"]))
            return {"ok": True, "recorded": True, "details": bool(keep and db.execute("SELECT 1 FROM requests WHERE id=?", (data["id"],)).fetchone())}
        return self._run(commit, {"ok": False, "recorded": False, "reason": "storage_failure"}, write=True, dropped=True)

    def _oldest(self, cutoff=None):
        # Each branch walks its time index, never sorts/scans the full union.
        rows = []
        for table, kind in (("requests", "request"), ("events", "event")):
            clauses, params = ["1=1"], []
            if cutoff is not None:
                clauses.append("detail.started_at<?")
                params.append(cutoff)
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM audit_archive_items item "
                "WHERE item.kind=? AND item.identity=detail.audit_identity)")
            params.append(kind)
            rows.extend((row[0], row[1], table, row[2]) for row in self._db.execute(
                f"SELECT detail.started_at,detail.id,detail.logical_bytes FROM {table} detail "
                f"WHERE {' AND '.join(clauses)} ORDER BY detail.started_at,detail.id LIMIT ?",
                (*params, _CLEANUP_BATCH)))
        return sorted(rows)[:_CLEANUP_BATCH]
    def _cleanup_deadline(self):
        # Reserve time for the rest of the transaction/commit. The SQL progress
        # handler remains the final 1s guard, including a single slow statement.
        return min(time.monotonic() + _CLEANUP_SECONDS, self._sql_deadline - 0.1)

    def _expire(self, retention_days=None, deadline=None):
        cutoff = time.time() - (self.retention_days if retention_days is None else retention_days) * 86400
        deadline = self._cleanup_deadline() if deadline is None else deadline
        for _, record_id, table, _ in self._oldest(cutoff):
            if time.monotonic() >= deadline:
                break
            self._db.execute(f"DELETE FROM {table} WHERE id=?", (record_id,))
        # Expire dedup records with request details to bound retention growth.
        for row in self._db.execute("SELECT id FROM ingest WHERE created_at<? ORDER BY created_at LIMIT ?",
                                    (cutoff, _CLEANUP_BATCH)):
            if time.monotonic() >= deadline:
                break
            self._db.execute("DELETE FROM ingest WHERE id=?", (row[0],))

    def _cleanup_pending(self, budget=None, retention_days=None, db=None):
        budget = self.max_bytes if budget is None else budget
        cutoff = time.time() - (self.retention_days if retention_days is None else retention_days) * 86400
        db = self._db if db is None else db
        accounting = db.execute("SELECT logical_bytes,cleanup_target FROM detail_accounting WHERE id=1").fetchone()
        ingest_expired = db.execute(
            "SELECT 1 FROM ingest WHERE created_at<? LIMIT 1", (cutoff,)).fetchone()
        return bool(accounting[0] > budget or accounting[1] is not None or ingest_expired or any(
            db.execute(f"SELECT 1 FROM {table} WHERE started_at<? LIMIT 1", (cutoff,)).fetchone()
            for table in ("requests", "events")))

    def _prune(self, max_bytes=None, retention_days=None):
        deadline = self._cleanup_deadline()
        self._expire(retention_days, deadline)
        budget = self.max_bytes if max_bytes is None else max_bytes
        used, target = self._db.execute("SELECT logical_bytes,cleanup_target FROM detail_accounting WHERE id=1").fetchone()
        if max_bytes is not None:
            target = None  # A new budget supersedes any prior headroom target.
        if used > budget and target is None:
            target = budget * 9 // 10
        if target is not None:
            target = min(target, budget)
            for _, record_id, table, cost in self._oldest():
                # Headroom is best effort: don't discard the last fitting large
                # detail just to reach 90%. Mandatory eviction still fits budget.
                if used <= target or (used <= budget and used - cost < target):
                    target = None
                    break
                if time.monotonic() >= deadline:
                    break
                self._db.execute(f"DELETE FROM {table} WHERE id=?", (record_id,))
                used -= cost
            if used <= (target if target is not None else budget):
                target = None
        self._db.execute("UPDATE detail_accounting SET cleanup_target=? WHERE id=1", (target,))

    def event(self, kind, action, details=None):
        if kind not in ("runtime", "admin", "credit"):
            raise ValueError("invalid event kind")
        started_at = time.time()
        if isinstance(details, dict):
            details = details.copy()

        def commit(db):
            source = details if isinstance(details, dict) else {}
            state = db.execute("SELECT * FROM state").fetchone()
            if source.get("epoch", state["epoch"]) != state["epoch"]:
                return {"ok": True, "recorded": False, "reason": "stale_epoch"}
            event_id = None if action == "growth.result" else safe_label(source.get("event_id", source.get("id")))
            event_id = event_id or uuid.uuid4().hex
            if not db.execute("INSERT OR IGNORE INTO ingest VALUES(?,?,?)", (event_id, kind, started_at)).rowcount:
                return {"ok": True, "recorded": False, "reason": "duplicate"}
            if (started_at <= state["cleared_at"] or
                    source.get("detail_generation", state["detail_generation"]) != state["detail_generation"]):
                return {"ok": True, "recorded": False, "reason": "details_cleared"}
            if action == "growth.result":
                clean = safe_growth_result(source)
            else:
                clean = safe_credit_change(source) if kind == "credit" else safe_attempt(source)
            data = {"id": event_id, "kind": kind, "action": safe_label(action),
                    "started_at": started_at,
                    "details": clean}
            payload = json.dumps(data)
            db.execute("INSERT INTO events(id,started_at,kind,action,payload,logical_bytes) VALUES(?,?,?,?,?,?)", (event_id, data["started_at"], kind, data["action"], payload, len(payload.encode()) + 128))
            return {"ok": True, "recorded": True, "id": event_id}
        return self._run(commit, {"ok": False, "recorded": False}, write=True, dropped=True)

    def list_records(self, kind="request", limit=50, cursor=None, **filters):
        if kind not in ("request", "runtime", "admin", "credit"):
            raise ValueError("invalid record kind")
        limit = max(1, min(int(limit), 200))
        # Expiry cleanup is incremental, but expired details are never visible.
        clauses, params = ["started_at>=?"], [None]
        table = "requests" if kind == "request" else "events"
        if kind != "request":
            clauses.append("kind=?")
            params.append(kind)
        if cursor:
            try:
                stamp, record_id = json.loads(cursor)
                if number(stamp) is None or not safe_label(record_id):
                    raise ValueError()
            except (ValueError, TypeError):
                raise ValueError("invalid cursor") from None
            clauses.append("(started_at<? OR (started_at=? AND id<?))")
            params.extend((stamp, stamp, record_id))
        if kind == "request":
            for key in ("model", "profile", "credential", "outcome", "status_code", "client_ip", "api_key"):
                value = filters.get(key)
                if value is not None and value != "":
                    clauses.append(f"{key}=?")
                    params.append(value)
            status = filters.get("status")
            if status is not None and status != "":
                column = "outcome" if status in ("success", "error", "cancelled") else "status_code"
                clauses.append(f"{column}=?")
                params.append(status)
        if kind == "credit":
            if filters.get("credential"):
                clauses.append("json_extract(payload,'$.details.credential')=?")
                params.append(filters["credential"])
            change = filters.get("type")
            if change:
                if change not in CREDIT_CHANGES:
                    raise ValueError("invalid credit change type")
                clauses.append("action=?")
                params.append("credit." + change)
        for key, op in (("since", ">="), ("until", "<=")):
            if filters.get(key) is not None:
                clauses.append(f"started_at{op}?")
                params.append(float(filters[key]))
        if filters.get("search"):
            # Literal identifier search, not full-body diagnostics.
            term = str(filters["search"])[:160].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            columns = ("id", "model", "profile", "credential") if kind == "request" else ("id", "action")
            clauses.append("(" + " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in columns) + ")")
            params.extend(["%" + term + "%"] * len(columns))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        def fetch(db):
            params[0] = time.time() - self.retention_days * 86400
            rows = db.execute(f"SELECT payload,started_at,id FROM {table}{where} ORDER BY started_at DESC,id DESC LIMIT ?", (*params, limit + 1)).fetchall()
            more = len(rows) > limit
            rows = rows[:limit]
            return {"items": [json.loads(row["payload"]) for row in rows],
                    "next_cursor": json.dumps([rows[-1]["started_at"], rows[-1]["id"]]) if more else None,
                    "has_more": more}
        return self._read_run(fetch, {"items": [], "next_cursor": None, "has_more": False, "degraded": True})

    def get_request(self, id):
        def fetch(db):
            row = db.execute("SELECT payload FROM requests WHERE id=? AND started_at>=?", (id, time.time() - self.retention_days * 86400)).fetchone()
            return json.loads(row[0]) if row else None
        return self._read_run(fetch)

    def dashboard(self, days=30, granularity="auto"):
        days = int(days)
        if not 1 <= days <= 36500 or granularity not in ("auto", "hour", "day"):
            raise ValueError("invalid dashboard range or granularity")
        grain = ("hour" if days == 1 else "day") if granularity == "auto" else granularity
        if grain == "hour" and days > 90:
            raise ValueError("hourly range exceeds 90 days")
        now = time.time()
        start = int(now // 86400) * 86400 - (days - 1) * 86400
        period = {"days": days, "start": start, "end": now, "timezone": "UTC", "granularity": grain}
        def fetch(db):
            summary = self._empty_stats()
            series, models, profiles = [], {}, {}
            rows = db.execute("SELECT * FROM stats_daily WHERE bucket>=? AND bucket<=? ORDER BY bucket", (start, now)).fetchall()
            for row in rows:
                stats = json.loads(row["payload"])
                if row["dimension"] == "global":
                    self._merge(summary, stats)
                    if grain == "day":
                        series.append({"bucket": row["bucket"], **stats})
                elif row["dimension"] in ("model", "profile"):
                    # Legacy rows recorded an empty key for unidentified models; skip
                    # them instead of surfacing an anonymous bucket in the ranking.
                    if not row["dimension_key"]:
                        continue
                    target = models if row["dimension"] == "model" else profiles
                    self._merge(target.setdefault(row["dimension_key"], self._empty_stats()), stats)
            if grain == "hour":
                rows = db.execute("SELECT bucket,payload FROM stats_hourly WHERE dimension='global' AND bucket>=? AND bucket<=? ORDER BY bucket", (start, now)).fetchall()
                series = [{"bucket": row["bucket"], **json.loads(row["payload"])} for row in rows]
            partial = grain == "hour" and sum(row["requests"] for row in series) != summary["requests"]
            step = 3600 if grain == "hour" else 86400
            if days <= 90 and not partial:
                recorded = {row["bucket"]: row for row in series}
                series = [recorded.get(bucket, {"bucket": bucket, **self._empty_stats()})
                          for bucket in range(start, int(now // step) * step + 1, step)]
            for row in series:
                row["date"] = time.strftime("%Y-%m-%d %H:00" if grain == "hour" else "%Y-%m-%d", time.gmtime(row["bucket"]))
            summary["success_rate"] = summary["success"] / summary["requests"] if summary["requests"] else None
            previous = self._empty_stats()
            for row in db.execute(
                    "SELECT payload FROM stats_daily WHERE dimension='global' AND bucket>=? AND bucket<?",
                    (start - days * 86400, start)).fetchall():
                self._merge(previous, json.loads(row["payload"]))
            previous["success_rate"] = previous["success"] / previous["requests"] if previous["requests"] else None
            known = db.execute(
                "SELECT COUNT(*) FROM requests WHERE started_at>=? AND started_at<=? AND duration_ms IS NOT NULL",
                (start, now)).fetchone()[0]
            # Detail rows can be pruned, archived, or cleared independently of daily
            # aggregates; only report P95 when the detail sample covers the period.
            summary["p95_duration_ms"] = (
                db.execute(
                    "SELECT duration_ms FROM requests WHERE started_at>=? AND started_at<=? AND duration_ms IS NOT NULL"
                    " ORDER BY duration_ms LIMIT 1 OFFSET ?",
                    (start, now, max(0, math.ceil(known * 0.95) - 1))).fetchone()[0]
                if known and known >= summary["duration_ms_known"]
                else None)
            return {"summary": summary, "previous": previous, "series": series,
                    "models": [{"model": key, **value} for key, value in models.items()],
                    "profiles": [{"profile": key, **value} for key, value in profiles.items()],
                    "generated_at": now, "range": {**period, "partial": partial}}
        return self._read_run(fetch, {"summary": {**self._empty_stats(), "p95_duration_ms": None},
                                 "previous": None, "series": [], "models": [], "profiles": [],
                                 "generated_at": now, "range": period, "degraded": True})

    def credential_stats(self):
        def fetch(db):
            out = {}
            for row in db.execute(
                    "SELECT dimension_key,payload FROM stats_totals WHERE dimension='credential' AND dimension_key!=''").fetchall():
                stats = json.loads(row["payload"])
                reqs = stats.get("requests") or 0
                dur_known = stats.get("duration_ms_known") or 0
                out[row["dimension_key"]] = {
                    "requests": reqs,
                    "success": stats.get("success") or 0,
                    "error": stats.get("error") or 0,
                    "success_rate": (stats.get("success") or 0) / reqs if reqs else None,
                    "input_tokens": stats.get("input_tokens"),
                    "output_tokens": stats.get("output_tokens"),
                    "cache_read_tokens": stats.get("cache_read_tokens"),
                    "total_tokens": stats.get("total_tokens"),
                    "credit": stats.get("credit"),
                    "avg_duration_ms": round((stats.get("duration_ms_sum") or 0) / dur_known, 1) if dur_known else None,
                }
            for row in db.execute(
                    "SELECT credential,MAX(started_at) AS last_at,model,outcome,status_code "
                    "FROM requests WHERE credential IS NOT NULL AND credential!='' GROUP BY credential").fetchall():
                entry = out.setdefault(row["credential"], {
                    "requests": 0, "success": 0, "error": 0, "success_rate": None,
                    "input_tokens": None, "output_tokens": None, "cache_read_tokens": None,
                    "total_tokens": None, "credit": None, "avg_duration_ms": None,
                })
                entry["last_request_at"] = row["last_at"]
                entry["last_model"] = row["model"]
                entry["last_outcome"] = row["outcome"]
                entry["last_status_code"] = row["status_code"]
            return out
        return self._read_run(fetch, {})

    def api_key_stats(self, now=None):
        """Return approximate rolling-24-hour aggregates keyed by API key id."""
        now = time.time() if now is None else float(now)
        start = int(now // 3600) * 3600 - 23 * 3600

        def fetch(db):
            result = {}
            rows = db.execute(
                "SELECT dimension_key,payload FROM stats_hourly "
                "WHERE dimension='api_key' AND bucket>=?", (start,)).fetchall()
            for row in rows:
                target = result.setdefault(row[0], {"requests": 0, "success": 0, "error": 0,
                                                     "total_tokens": None, "credit": None})
                stats = json.loads(row[1])
                for key in ("requests", "success", "error"):
                    target[key] += stats.get(key) or 0
                for key in ("total_tokens", "credit"):
                    value = stats.get(key)
                    if isinstance(value, (int, float)):
                        target[key] = (target[key] or 0) + value
            return {"degraded": False, "items": result}

        return self._read_run(fetch, {"degraded": True, "items": {}})

    def credit_samples(self, since):
        """Per-request upstream charges with their token counts, oldest first.

        Only requests whose upstream usage reported a credit figure are returned; the
        model is the upstream one, since billing follows what was actually sent.
        """
        def fetch(db):
            rows = db.execute(
                "SELECT started_at, profile, COALESCE(json_extract(payload,'$.upstream_model'), model) AS model, "
                "json_extract(payload,'$.credit') AS credit, "
                "COALESCE(json_extract(payload,'$.input_tokens'),0) AS input_tokens, "
                "COALESCE(json_extract(payload,'$.cache_read_tokens'),0) AS cache_read_tokens, "
                "COALESCE(json_extract(payload,'$.output_tokens'),0) AS output_tokens "
                "FROM requests WHERE started_at>=? AND json_extract(payload,'$.credit') IS NOT NULL "
                "AND profile IS NOT NULL "
                # Probes are logged too, but their calibrated samples come from the probe table.
                "AND COALESCE(json_extract(payload,'$.protocol'),'')!='rate_probe' "
                "ORDER BY started_at", (since,)).fetchall()
            return [dict(row) for row in rows if row["model"]]
        return self._read_run(fetch, [])

    def storage(self):
        def fetch(db):
            state = db.execute("SELECT epoch,detail_generation FROM state").fetchone()
            self._publish_state(state["epoch"], state["detail_generation"])
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            freelist = db.execute("PRAGMA freelist_count").fetchone()[0]
            archive_job = db.execute(
                "SELECT filename,state,created_at FROM audit_archive_jobs WHERE id=1"
            ).fetchone()
            return {**dict(db.execute("SELECT logical_bytes,request_count,event_count,ingest_count FROM detail_accounting WHERE id=1").fetchone()),
                    "pending_cleanup": self._cleanup_pending(db=db),
                    "pending_archive": self._archive_status(archive_job),
                    "page_count": db.execute("PRAGMA page_count").fetchone()[0],
                    "freelist_pages": freelist, "reclaimable_bytes": freelist * page_size,
                    "epoch": state["epoch"], "detail_generation": state["detail_generation"]}
        result = self._read_run(fetch, {"logical_bytes": None, "pending_cleanup": None,
                                        "pending_archive": {"pending": False, "file": None, "state": None,
                                                            "created_at": None, "file_exists": False},
                                        "reclaimable_bytes": None, "epoch": self._state_value()[0],
                                        "detail_generation": self._state_value()[1]})
        if not isinstance(result, dict):
            result = {"logical_bytes": None, "pending_cleanup": None,
                      "pending_archive": {"pending": False, "file": None, "state": None,
                                          "created_at": None, "file_exists": False},
                      "reclaimable_bytes": None, "epoch": self._state_value()[0],
                      "detail_generation": self._state_value()[1]}
        sizes = {}
        for key, suffix in (("db_bytes", ""), ("wal_bytes", "-wal"), ("shm_bytes", "-shm")):
            try:
                sizes[key] = Path(str(self.path) + suffix).lstat().st_size
            except FileNotFoundError:
                sizes[key] = 0
            except OSError as exc:
                self._fault(exc)
                sizes[key] = None
        recent = self._recent_failures()
        transient = self._recent_transients()
        with self._health_lock:
            failure_count = self.failure_count
            dropped_records = self.dropped_records
            transient_count = self.transient_count
            queue_full_count = self.queue_full_count
            queue_closed_count = self.queue_closed_count
            queue_timeout_count = self.queue_timeout_count
            last_error = self.last_error
            last_failure_at = self.last_failure_at
        return {**result, **sizes, "max_bytes": self.max_bytes, "retention_days": self.retention_days,
                "preview_limit": self.preview_limit, "schema_version": SCHEMA_VERSION,
                "epoch": result.get("epoch", self._state_value()[0]), "degraded": bool(recent),
                "recent_failures": recent, "failure_count": failure_count,
                "transient_contention": transient, "transient_count": transient_count,
                "dropped_records": dropped_records, "last_error": last_error,
                "last_failure_at": last_failure_at, "closed": self._closed,
                "budget_scope": "details_logical_bytes", "fault_counter_scope": "process_lifetime",
                "automatic_vacuum": False, "lock_timeout_ms": 250, "sql_deadline_ms": 1000,
                "write_queue_wait_timeout_seconds": self.WRITE_WAIT_TIMEOUT_SECONDS,
                "write_queue_size": self._write_queue.qsize(),
                "write_queue_capacity": self.WRITE_QUEUE_SIZE,
                "write_queue_closed": self._closing or self._closed,
                "queue_full_count": queue_full_count, "queue_closed_count": queue_closed_count,
                "queue_timeout_count": queue_timeout_count,
                "cleanup_interval_seconds": self.CLEANUP_INTERVAL_SECONDS}

    def clear(self, scope="details"):
        if scope not in ("details", "all"):
            raise ValueError("invalid clear scope")
        if not self._archive_lock.acquire(timeout=0.25):
            self._fault(TimeoutError())
            return {"ok": False, "scope": scope}
        try:
            def commit(db):
                if db.execute("SELECT 1 FROM audit_archive_jobs WHERE id=1").fetchone():
                    return {"ok": False, "scope": scope}
                for table in ("requests", "events"):
                    db.execute(f"DELETE FROM {table}")
                db.execute("UPDATE detail_accounting SET cleanup_target=NULL WHERE id=1")
                db.execute("UPDATE state SET detail_generation=detail_generation+1,cleared_at=? WHERE id=1", (time.time(),))
                if scope == "all":
                    for table in ("stats_hourly", "stats_daily", "stats_totals", "ingest"):
                        db.execute(f"DELETE FROM {table}")
                    db.execute("UPDATE state SET epoch=epoch+1 WHERE id=1")
                state = db.execute("SELECT epoch,detail_generation FROM state").fetchone()
                return {"ok": True, "scope": scope, "epoch": state["epoch"],
                        "detail_generation": state["detail_generation"],
                        "aggregates_preserved": scope == "details"}
            def publish(result):
                if result.get("ok"):
                    self._publish_state(result["epoch"], result["detail_generation"])
            return self._run(commit, {"ok": False, "scope": scope}, write=True, on_commit=publish)
        finally:
            self._archive_lock.release()

    @staticmethod
    def _archive_file_exists(path):
        try:
            info = path.lstat()
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1

    def _archive_status(self, row):
        if row is None:
            return {"pending": False, "file": None, "state": None,
                    "created_at": None, "file_exists": False}
        filename = row["filename"]
        if not isinstance(filename, str) or not filename or Path(filename).name != filename:
            filename = None
        target = Path(str(self.path)).parent / "archives" / filename if filename else None
        return {"pending": True, "file": filename, "state": row["state"],
                "created_at": row["created_at"],
                "file_exists": bool(target and self._archive_file_exists(target))}

    @staticmethod
    def _archive_release(db, claim):
        db.execute("DELETE FROM audit_archive_items WHERE claim=?", (claim,))
        db.execute("DELETE FROM audit_archive_jobs WHERE id=1 AND claim=?", (claim,))

    def _archive_create_job(self, db, cutoff):
        existing = db.execute("SELECT * FROM audit_archive_jobs WHERE id=1").fetchone()
        if existing:
            return existing
        claim = uuid.uuid4().hex
        filename = f"audit-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(cutoff))}-{uuid.uuid4().hex[:8]}.jsonl"
        db.execute(
            "INSERT INTO audit_archive_jobs(id,claim,filename,cutoff,state,created_at) VALUES(1,?,?,?,?,?)",
            (claim, filename, cutoff, "claimed", time.time()))
        for table, kind in (("requests", "request"), ("events", "event")):
            db.execute(
                "INSERT INTO audit_archive_items(claim,kind,identity) "
                f"SELECT ?, ?, audit_identity FROM {table} "
                "WHERE started_at<? AND audit_identity IS NOT NULL",
                (claim, kind, cutoff))
        job = db.execute("SELECT * FROM audit_archive_jobs WHERE id=1").fetchone()
        if not db.execute("SELECT 1 FROM audit_archive_items WHERE claim=? LIMIT 1", (claim,)).fetchone():
            self._archive_release(db, claim)
            return None
        return job

    def _archive_items(self, db, claim, kind, after_identity=0):
        return db.execute(
            "SELECT identity FROM audit_archive_items "
            "WHERE claim=? AND kind=? AND identity>? ORDER BY identity LIMIT ?",
            (claim, kind, after_identity, 500)).fetchall()
    def archive(self, days):
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 3650:
            raise ValueError("invalid archive window")
        cutoff = time.time() - days * 86400
        if not self._archive_lock.acquire(timeout=0.25):
            self._fault(TimeoutError())
            return {"ok": False}

        def step(callback, write=False):
            marker = object()
            result = self._run(lambda db: callback(db), marker, write=write)
            if result is marker:
                raise _ArchiveStepFailed()
            return result

        directory = Path(str(self.path)).parent / "archives"
        try:
            job = step(lambda db: db.execute(
                "SELECT * FROM audit_archive_jobs WHERE id=1").fetchone())
            target = None
            if job is not None:
                filename = job["filename"]
                if isinstance(filename, str) and Path(filename).name == filename:
                    target = directory / filename
                if target is None or not self._archive_file_exists(target):
                    step(lambda db, claim=job["claim"]: self._archive_release(db, claim), write=True)
                    if target is not None:
                        try:
                            target.with_suffix(".tmp").unlink()
                        except OSError:
                            pass
                    job = None

            if job is None:
                has_old = step(lambda db: (
                    db.execute("SELECT 1 FROM requests WHERE started_at<? LIMIT 1", (cutoff,)).fetchone()
                    or db.execute("SELECT 1 FROM events WHERE started_at<? LIMIT 1", (cutoff,)).fetchone()))
                if not has_old:
                    return {"ok": True, "archived_requests": 0, "archived_events": 0, "file": None}
                directory.mkdir(mode=0o700, exist_ok=True)
                job = step(lambda db: self._archive_create_job(db, cutoff), write=True)
                if job is None:
                    return {"ok": True, "archived_requests": 0, "archived_events": 0, "file": None}
                filename = job["filename"]
                target = directory / filename

            if target is None:
                raise _ArchiveStepFailed()
            archive_target = target
            claim = job["claim"]
            name = job["filename"]
            if not self._archive_file_exists(archive_target):
                tmp = archive_target.with_suffix(".tmp")
                try:
                    with open(tmp, "x", encoding="utf-8") as handle:
                        last = None
                        while True:
                            params = [claim]
                            after = ""
                            if last is not None:
                                after = " AND (detail.started_at>? OR (detail.started_at=? AND detail.id>?))"
                                params.extend((last[0], last[0], last[1]))
                            rows = step(lambda db, params=tuple(params), after=after: db.execute(
                                "SELECT item.identity,detail.id,detail.started_at,detail.model,"
                                "detail.profile,detail.credential,detail.outcome,detail.status_code,detail.payload,"
                                "detail.client_ip,detail.api_key FROM audit_archive_items item "
                                "JOIN requests detail ON detail.audit_identity=item.identity "
                                "WHERE item.claim=? AND item.kind='request'" + after +
                                " ORDER BY detail.started_at,detail.id LIMIT 2000", params).fetchall())
                            if not rows:
                                break
                            for row in rows:
                                handle.write(json.dumps(
                                    {"kind": "request", "id": row[1], "started_at": row[2], "model": row[3],
                                     "profile": row[4], "credential": row[5], "outcome": row[6],
                                     "status_code": row[7], "payload": json.loads(row[8]), "client_ip": row[9],
                                     "api_key": row[10]}, ensure_ascii=False) + "\n")
                            last = (rows[-1][2], rows[-1][1])

                        last = None
                        while True:
                            params = [claim]
                            after = ""
                            if last is not None:
                                after = " AND (detail.started_at>? OR (detail.started_at=? AND detail.id>?))"
                                params.extend((last[0], last[0], last[1]))
                            rows = step(lambda db, params=tuple(params), after=after: db.execute(
                                "SELECT item.identity,detail.id,detail.started_at,detail.kind,"
                                "detail.action,detail.payload FROM audit_archive_items item "
                                "JOIN events detail ON detail.audit_identity=item.identity "
                                "WHERE item.claim=? AND item.kind='event'" + after +
                                " ORDER BY detail.started_at,detail.id LIMIT 2000", params).fetchall())
                            if not rows:
                                break
                            for row in rows:
                                handle.write(json.dumps(
                                    {"kind": "event", "id": row[1], "started_at": row[2],
                                     "event_kind": row[3], "action": row[4], "payload": json.loads(row[5])},
                                    ensure_ascii=False) + "\n")
                            last = (rows[-1][2], rows[-1][1])
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, archive_target)
                    dir_fd = os.open(directory, os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except Exception:
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                    raise
                step(lambda db: db.execute(
                    "UPDATE audit_archive_jobs SET state='exported' WHERE id=1 AND claim=?", (claim,)),
                    write=True)
            elif job["state"] != "exported":
                step(lambda db: db.execute(
                    "UPDATE audit_archive_jobs SET state='exported' WHERE id=1 AND claim=?", (claim,)),
                    write=True)

            counts = step(lambda db: db.execute(
                "SELECT kind,COUNT(*) AS count FROM audit_archive_items WHERE claim=? GROUP BY kind",
                (claim,)).fetchall())
            if counts is None:
                raise _ArchiveStepFailed()
            count_rows = cast(list[Any], counts)
            count_by_kind = {row["kind"]: row["count"] for row in count_rows}
            for kind in ("request", "event"):
                last_identity = 0
                while True:
                    items = step(lambda db, last_identity=last_identity: self._archive_items(
                        db, claim, kind, last_identity))
                    if items is None:
                        raise _ArchiveStepFailed()
                    archive_items = cast(list[Any], items)
                    if not archive_items:
                        break
                    params = [(row["identity"],) for row in archive_items]
                    if kind == "request":
                        step(lambda db, params=params: db.executemany(
                            "DELETE FROM requests WHERE audit_identity=?", params), write=True)
                    else:
                        step(lambda db, params=params: db.executemany(
                            "DELETE FROM events WHERE audit_identity=?", params), write=True)
                    last_identity = archive_items[-1]["identity"]

            step(lambda db: self._archive_release(db, claim), write=True)
            if not self._archive_file_exists(archive_target):
                raise _ArchiveStepFailed()
            return {"ok": True, "archived_requests": count_by_kind.get("request", 0),
                    "archived_events": count_by_kind.get("event", 0), "file": name}
        except Exception as exc:
            if not isinstance(exc, _ArchiveStepFailed):
                self._fault(exc)
            return {"ok": False}
        finally:
            self._archive_lock.release()

    def configure(self, max_bytes=None, retention_days=None, preview_limit=None):
        values = (self.max_bytes if max_bytes is None else max_bytes,
                  self.retention_days if retention_days is None else retention_days,
                  self.preview_limit if preview_limit is None else preview_limit)
        self._validate(*values)
        def commit(db):
            # Resolve unspecified settings under the lock, not from a stale
            # snapshot taken before another configure() completed.
            current = (self.max_bytes if max_bytes is None else max_bytes,
                       self.retention_days if retention_days is None else retention_days,
                       self.preview_limit if preview_limit is None else preview_limit)
            archive_pending = db.execute("SELECT 1 FROM audit_archive_jobs WHERE id=1").fetchone() is not None
            if archive_pending:
                pending = True
            elif self._archive_lock.acquire(blocking=False):
                try:
                    self._prune(max_bytes=current[0], retention_days=current[1])
                finally:
                    self._archive_lock.release()
                pending = self._cleanup_pending(current[0], current[1], db=db)
            else:
                pending = True
            return {"ok": True, "max_bytes": current[0], "retention_days": current[1], "preview_limit": current[2],
                    "pending_cleanup": pending}
        def publish(result):
            self.max_bytes, self.retention_days, self.preview_limit = (
                result["max_bytes"], result["retention_days"], result["preview_limit"])
        return self._run(commit, {"ok": False}, write=True, on_commit=publish)

    def close(self):
        with self._write_state_lock:
            if self._closed:
                return
            if self._closing:
                owner = False
                writer_started = False
                maintenance_started = False
            else:
                owner = True
                self._closing = True
                self._maintenance_stop.set()
                writer_started = (self._writer_started
                                  and self._thread_started(self._writer_thread))
                maintenance_started = (self._maintenance_started
                                       and self._thread_started(self._maintenance_thread))
        if not owner:
            if not self._on_writer_thread():
                self._close_done.wait()
            return
        if maintenance_started:
            self._join_maintenance()
        if not writer_started:
            self._finish_close()
            return
        self._request_writer_stop()
        if not self._on_writer_thread():
            self._join_writer()
            if not self._closed:
                self._finish_close()
