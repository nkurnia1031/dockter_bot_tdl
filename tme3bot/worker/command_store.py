"""Durable worker command journal and progress-event outbox."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tme3bot.domain.models import DomainError


TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "needs_reconciliation"})
_TERMINAL_STATUSES_SQL = ",".join(f"'{status}'" for status in sorted(TERMINAL_STATUSES))
_ALLOWED_COMMAND_STATUSES = frozenset(
    {"accepted", "claimed", "queued", "running", "cancelling", *TERMINAL_STATUSES}
)
_TELEMETRY_EVENT_TYPES = ("command.started", "command.completed", "log.snapshot")
_TELEMETRY_EVENT_TYPES_SQL = ",".join(f"'{event_type}'" for event_type in _TELEMETRY_EVENT_TYPES)


def _event_telemetry_predicate(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    event_type = f"json_extract({prefix}event_json,'$.event_type')"
    return (
        f"({prefix}transient=1 OR {event_type} IN ({_TELEMETRY_EVENT_TYPES_SQL}) "
        f"OR {event_type} LIKE '%.snapshot')"
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class WorkerCommandStore:
    """SQLite journal kept on the worker's persistent data volume."""

    _WRITE_BEGIN_ATTEMPTS = 3
    _WRITE_BUSY_TIMEOUT_SECONDS = 0.25

    def __init__(self, path: Path, *, event_lease_seconds: int = 30) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.event_lease_seconds = max(1, int(event_lease_seconds))
        self._lock = threading.RLock()
        self._initialize()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            # Windows does not support POSIX mode bits; deployments run this
            # journal in the Linux worker container.
            pass

    @contextmanager
    def _db(self, *, timeout: float = 15):
        db = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute(f"PRAGMA busy_timeout={max(0, int(timeout * 1000))}")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def _write_transaction(self):
        """Serialize short writes and retry a busy SQLite writer lock briefly."""
        with self._lock, self._db(timeout=self._WRITE_BUSY_TIMEOUT_SECONDS) as db:
            for attempt in range(self._WRITE_BEGIN_ATTEMPTS):
                try:
                    db.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    message = str(exc).lower()
                    if not ("locked" in message or "busy" in message):
                        raise
                    if attempt + 1 >= self._WRITE_BEGIN_ATTEMPTS:
                        raise
                    time.sleep(0.05 * (2**attempt))
            try:
                yield db
            except BaseException:
                db.rollback()
                raise
            else:
                db.commit()

    def _initialize(self) -> None:
        with self._lock, self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS worker_commands (
                    command_id TEXT PRIMARY KEY,
                    job_id TEXT,
                    operation_id TEXT,
                    attempt INTEGER NOT NULL,
                    dispatch_token TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL DEFAULT 'accepted',
                    checkpoint TEXT,
                    ack TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(job_id, attempt)
                );
                CREATE INDEX IF NOT EXISTS idx_worker_commands_ready
                    ON worker_commands(status, created_at);
                CREATE TABLE IF NOT EXISTS worker_command_tombstones (
                    command_id TEXT PRIMARY KEY,
                    job_id TEXT,
                    operation_id TEXT,
                    attempt INTEGER NOT NULL,
                    payload_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(job_id, attempt),
                    UNIQUE(operation_id, attempt)
                );
                CREATE TABLE IF NOT EXISTS worker_storage_upload_items (
                    command_id TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    profile TEXT NOT NULL DEFAULT '',
                    retryable INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT,
                    error_message TEXT,
                    message_id INTEGER,
                    caption TEXT NOT NULL DEFAULT '',
                    result_json TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(command_id, relative_path),
                    FOREIGN KEY(command_id) REFERENCES worker_commands(command_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS worker_storage_upload_attempts (
                    command_id TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    profile TEXT NOT NULL,
                    status TEXT NOT NULL,
                    retryable INTEGER NOT NULL DEFAULT 0,
                    error_code TEXT,
                    error_message TEXT,
                    message_id INTEGER,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(command_id, relative_path, attempt),
                    FOREIGN KEY(command_id) REFERENCES worker_commands(command_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_worker_storage_upload_items_status
                    ON worker_storage_upload_items(command_id, status);
                CREATE TABLE IF NOT EXISTS worker_event_sequences (
                    job_id TEXT PRIMARY KEY,
                    last_sequence INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS worker_event_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    event_json TEXT NOT NULL,
                    transient INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    lease_token TEXT,
                    lease_until TEXT,
                    available_at TEXT NOT NULL,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(job_id, sequence)
                );
                CREATE INDEX IF NOT EXISTS idx_worker_event_outbox_ready
                    ON worker_event_outbox(status, available_at, id);
                CREATE TABLE IF NOT EXISTS worker_event_dispatch_cursor (
                    singleton_id INTEGER PRIMARY KEY CHECK(singleton_id=1),
                    last_job_id TEXT NOT NULL DEFAULT '',
                    last_event_id INTEGER NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO worker_event_dispatch_cursor(singleton_id) VALUES (1);
                """
            )
            event_columns = {
                str(row["name"])
                for row in db.execute("PRAGMA table_info(worker_event_outbox)").fetchall()
            }
            if "lease_token" not in event_columns:
                db.execute("ALTER TABLE worker_event_outbox ADD COLUMN lease_token TEXT")
            if "lease_until" not in event_columns:
                db.execute("ALTER TABLE worker_event_outbox ADD COLUMN lease_until TEXT")
            db.execute(
                "UPDATE worker_event_outbox SET lease_until='1970-01-01T00:00:00+00:00' "
                "WHERE status='sending' AND lease_until IS NULL"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_worker_event_outbox_lease "
                "ON worker_event_outbox(status,available_at,lease_until,id)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_worker_event_outbox_active_job_sequence "
                "ON worker_event_outbox(job_id,sequence) "
                "WHERE status IN ('pending','sending')"
            )
            self._compact_pending_terminal_event_backlogs(db)
            upload_columns = {
                str(row["name"])
                for row in db.execute("PRAGMA table_info(worker_storage_upload_items)").fetchall()
            }
            if "caption" not in upload_columns:
                db.execute(
                    "ALTER TABLE worker_storage_upload_items "
                    "ADD COLUMN caption TEXT NOT NULL DEFAULT ''"
                )

    @staticmethod
    def _supersede_telemetry_before_terminal(
        db: sqlite3.Connection, job_id: str, sequence: int, *, reason: str,
        keep_latest_snapshots: bool = True,
    ) -> None:
        latest_progress = latest_log = None
        latest_result_ids: set[int] = set()
        if keep_latest_snapshots:
            latest_progress = db.execute(
                "SELECT id FROM worker_event_outbox "
                "WHERE job_id=? AND sequence<? AND transient=1 "
                "AND status IN ('pending','sending') ORDER BY sequence DESC LIMIT 1",
                (str(job_id), int(sequence)),
            ).fetchone()
            latest_log = db.execute(
                "SELECT id FROM worker_event_outbox "
                "WHERE job_id=? AND sequence<? AND status IN ('pending','sending') "
                "AND json_extract(event_json,'$.event_type')='log.snapshot' "
                "ORDER BY sequence DESC LIMIT 1",
                (str(job_id), int(sequence)),
            ).fetchone()
        # command.completed carries actual TDL/rclone success evidence that
        # the gateway uses to update readiness. Preserve the latest result per
        # execution lane even when a cancel request drops progress snapshots.
        result_rows = db.execute(
            "SELECT id,event_json FROM worker_event_outbox "
            "WHERE job_id=? AND sequence<? AND status IN ('pending','sending') "
            "AND json_extract(event_json,'$.event_type')='command.completed' "
            "ORDER BY sequence DESC",
            (str(job_id), int(sequence)),
        ).fetchall()
        seen_result_lanes: set[tuple[str, str]] = set()
        for result_row in result_rows:
            try:
                payload = json.loads(result_row["event_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            result = payload.get("result") if isinstance(payload, dict) else None
            if not isinstance(result, dict):
                continue
            runtime = str(result.get("runtime") or "").strip().lower()
            profile = str(result.get("profile") or "").strip().lower()
            if not runtime:
                continue
            lane = (runtime, profile)
            if lane in seen_result_lanes:
                continue
            seen_result_lanes.add(lane)
            latest_result_ids.add(int(result_row["id"]))
        keep_ids = {
            int(row[0]) for row in (latest_progress, latest_log) if row is not None
        }
        keep_ids.update(latest_result_ids)
        telemetry = _event_telemetry_predicate()
        if keep_ids:
            placeholders = ",".join("?" for _ in keep_ids)
            db.execute(
                "UPDATE worker_event_outbox SET status='superseded',"
                "lease_token=NULL,lease_until=NULL,last_error=? "
                f"WHERE job_id=? AND sequence<? AND status IN ('pending','sending') "
                f"AND {telemetry} AND id NOT IN ({placeholders})",
                (reason, str(job_id), int(sequence), *sorted(keep_ids)),
            )
        else:
            db.execute(
                "UPDATE worker_event_outbox SET status='superseded',"
                "lease_token=NULL,lease_until=NULL,last_error=? "
                f"WHERE job_id=? AND sequence<? AND status IN ('pending','sending') "
                f"AND {telemetry}",
                (reason, str(job_id), int(sequence)),
            )

    def _compact_pending_terminal_event_backlogs(
        self, db: sqlite3.Connection
    ) -> None:
        """Repair terminal events persisted before telemetry was coalesced."""
        terminal_rows = db.execute(
            "SELECT job_id,sequence,json_extract(event_json,'$.event_type') AS event_type "
            "FROM worker_event_outbox e "
            "WHERE status IN ('pending','sending') AND ("
            "json_extract(event_json,'$.event_type')='cancel.requested' OR "
            f"json_extract(event_json,'$.status') IN ({_TERMINAL_STATUSES_SQL})) "
            "ORDER BY id"
        ).fetchall()
        for row in terminal_rows:
            self._supersede_telemetry_before_terminal(
                db,
                str(row["job_id"]),
                int(row["sequence"]),
                reason="terminal_event_superseded",
                keep_latest_snapshots=(
                    str(row["event_type"] or "").strip().lower() != "cancel.requested"
                ),
            )

    @staticmethod
    def _validate_envelope(envelope: Any) -> tuple[str, str | None, str | None, int, str]:
        if not isinstance(envelope, dict):
            raise DomainError("INVALID_WORKER_COMMAND", "Command worker tidak valid.", status_code=422)
        command_id = str(envelope.get("command_id") or "").strip()
        if not command_id or len(command_id) > 160:
            raise DomainError("INVALID_WORKER_COMMAND", "Command ID tidak valid.", status_code=422)
        attempt = envelope.get("attempt")
        if type(attempt) is not int or attempt < 1 or attempt > 1_000_000:
            raise DomainError("INVALID_WORKER_COMMAND", "Attempt command tidak valid.", status_code=422)
        dispatch_token = str(envelope.get("dispatch_token") or "").strip()
        if not dispatch_token or len(dispatch_token) > 512:
            raise DomainError("INVALID_WORKER_COMMAND", "Token dispatch tidak valid.", status_code=422)

        job_id: str | None = None
        operation_id: str | None = None
        job = envelope.get("job")
        operation = envelope.get("operation")
        if job is not None:
            if not isinstance(job, dict):
                raise DomainError("INVALID_WORKER_COMMAND", "Data job tidak valid.", status_code=422)
            job_id = str(envelope.get("job_id") or "").strip()
            if not job_id or len(job_id) > 160:
                raise DomainError("INVALID_WORKER_COMMAND", "Job ID tidak valid.", status_code=422)
            for key in ("kind", "profile", "worker"):
                if not str(job.get(key) or "").strip():
                    raise DomainError("INVALID_WORKER_COMMAND", f"Field job {key} wajib diisi.", status_code=422)
            if not isinstance(job.get("payload", {}), dict):
                raise DomainError("INVALID_WORKER_COMMAND", "Payload job tidak valid.", status_code=422)
        elif isinstance(operation, dict):
            operation_id = str(envelope.get("operation_id") or "").strip()
            if not operation_id or len(operation_id) > 160:
                raise DomainError("INVALID_WORKER_COMMAND", "Operation ID tidak valid.", status_code=422)
            if not str(operation.get("kind") or operation.get("type") or "").strip():
                raise DomainError("INVALID_WORKER_COMMAND", "Jenis operation tidak valid.", status_code=422)
        else:
            raise DomainError(
                "INVALID_WORKER_COMMAND",
                "Command harus berisi job atau operation.",
                status_code=422,
            )

        try:
            serialized = _dump(envelope)
        except (TypeError, ValueError) as exc:
            raise DomainError("INVALID_WORKER_COMMAND", "Payload command tidak dapat disimpan.", status_code=422) from exc
        if len(serialized.encode("utf-8")) > 8 * 1024 * 1024:
            raise DomainError("WORKER_COMMAND_TOO_LARGE", "Payload command melebihi batas 8 MiB.", status_code=413)
        return command_id, job_id, operation_id, attempt, dispatch_token

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "command_id": row["command_id"],
            "job_id": row["job_id"],
            "operation_id": row["operation_id"],
            "attempt": int(row["attempt"]),
            "status": row["status"],
            "phase": row["phase"],
            "checkpoint": json.loads(row["checkpoint"]) if row["checkpoint"] else None,
            "ack": json.loads(row["ack"]) if row["ack"] else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "accepted": row["status"] != "needs_reconciliation",
        }

    @staticmethod
    def _public_tombstone(row: sqlite3.Row) -> dict[str, Any]:
        updated_at = str(row["updated_at"])
        return {
            "command_id": row["command_id"],
            "job_id": row["job_id"],
            "operation_id": row["operation_id"],
            "attempt": int(row["attempt"]),
            "status": row["status"],
            "phase": "terminal_tombstone",
            "checkpoint": None,
            "ack": None,
            "created_at": updated_at,
            "updated_at": updated_at,
            "accepted": row["status"] != "needs_reconciliation",
        }

    def accept(self, envelope: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        command_id, job_id, operation_id, attempt, dispatch_token = self._validate_envelope(envelope)
        serialized = _dump(envelope)
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        now = _now()
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM worker_commands WHERE command_id=?", (command_id,)
            ).fetchone()
            if existing is not None:
                if existing["payload_hash"] != digest:
                    db.rollback()
                    raise DomainError(
                        "COMMAND_ID_CONFLICT",
                        "Command ID sudah digunakan dengan payload berbeda.",
                        status_code=409,
                    )
                db.commit()
                return self._public(existing), True
            tombstone = db.execute(
                "SELECT * FROM worker_command_tombstones WHERE command_id=?",
                (command_id,),
            ).fetchone()
            if tombstone is not None:
                if tombstone["payload_hash"] != digest:
                    db.rollback()
                    raise DomainError(
                        "COMMAND_ID_CONFLICT",
                        "Command ID sudah digunakan dengan payload berbeda.",
                        status_code=409,
                    )
                db.commit()
                return self._public_tombstone(tombstone), True
            if job_id is not None:
                duplicate = db.execute(
                    "SELECT command_id FROM worker_commands WHERE job_id=? AND attempt=?",
                    (job_id, attempt),
                ).fetchone()
                if duplicate is not None:
                    db.rollback()
                    raise DomainError(
                        "COMMAND_ATTEMPT_CONFLICT",
                        "Job dan attempt sudah terikat ke command lain.",
                        status_code=409,
                    )
                tombstone_duplicate = db.execute(
                    "SELECT command_id FROM worker_command_tombstones WHERE job_id=? AND attempt=?",
                    (job_id, attempt),
                ).fetchone()
                if tombstone_duplicate is not None:
                    db.rollback()
                    raise DomainError(
                        "COMMAND_ATTEMPT_CONFLICT",
                        "Job dan attempt sudah terikat ke command lain.",
                        status_code=409,
                    )
            elif operation_id is not None:
                duplicate = db.execute(
                    "SELECT command_id FROM worker_commands WHERE operation_id=? AND attempt=?",
                    (operation_id, attempt),
                ).fetchone()
                if duplicate is not None:
                    db.rollback()
                    raise DomainError(
                        "COMMAND_ATTEMPT_CONFLICT",
                        "Operation dan attempt sudah terikat ke command lain.",
                        status_code=409,
                    )
                tombstone_duplicate = db.execute(
                    "SELECT command_id FROM worker_command_tombstones WHERE operation_id=? AND attempt=?",
                    (operation_id, attempt),
                ).fetchone()
                if tombstone_duplicate is not None:
                    db.rollback()
                    raise DomainError(
                        "COMMAND_ATTEMPT_CONFLICT",
                        "Operation dan attempt sudah terikat ke command lain.",
                        status_code=409,
                    )
            try:
                db.execute(
                    """INSERT INTO worker_commands
                    (command_id,job_id,operation_id,attempt,dispatch_token,payload,payload_hash,status,phase,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,'accepted','accepted',?,?)""",
                    (command_id, job_id, operation_id, attempt, dispatch_token, serialized, digest, now, now),
                )
            except sqlite3.IntegrityError as exc:
                db.rollback()
                raise DomainError("COMMAND_ATTEMPT_CONFLICT", "Attempt command sudah tercatat.", status_code=409) from exc
            row = db.execute("SELECT * FROM worker_commands WHERE command_id=?", (command_id,)).fetchone()
            db.commit()
        return self._public(row), False

    def get(self, command_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM worker_commands WHERE command_id=?", (str(command_id),)).fetchone()
            tombstone = None if row is not None else db.execute(
                "SELECT * FROM worker_command_tombstones WHERE command_id=?",
                (str(command_id),),
            ).fetchone()
        if row is not None:
            return self._public(row)
        return self._public_tombstone(tombstone) if tombstone is not None else None

    def active_job_ids(self) -> set[str]:
        """Return job IDs that still have a non-terminal or unreported recovery command."""
        with self._db() as db:
            rows = db.execute(
                "SELECT DISTINCT job_id FROM worker_commands "
                "WHERE job_id IS NOT NULL AND job_id != '' AND ("
                "status IN ('accepted', 'claimed', 'queued', 'running', 'cancelling') "
                "OR (status = 'needs_reconciliation' AND phase = 'needs_reconciliation'))"
            ).fetchall()
        return {str(row["job_id"]) for row in rows if row["job_id"]}

    def pending_outbox_job_ids(self) -> set[str]:
        """Return job IDs with undelivered events still queued in the worker outbox."""
        with self._db() as db:
            rows = db.execute(
                "SELECT DISTINCT job_id FROM worker_event_outbox "
                "WHERE job_id IS NOT NULL AND job_id != '' AND status IN ('pending', 'sending')"
            ).fetchall()
        return {str(row["job_id"]) for row in rows if row["job_id"]}

    def progress_snapshots_for_jobs(self, job_ids: list[str]) -> list[dict[str, Any]]:
        """Return the latest persisted progress checkpoint for each requested job."""
        selected: list[str] = []
        for raw_job_id in job_ids:
            job_id = str(raw_job_id or "").strip()
            if not job_id or len(job_id) > 160 or job_id in selected:
                continue
            selected.append(job_id)
        if not selected:
            return []
        if len(selected) > 200:
            raise ValueError("At most 200 job IDs may be refreshed at once.")

        placeholders = ",".join("?" for _ in selected)
        with self._db() as db:
            rows = db.execute(
                "SELECT job_id,attempt,status,phase,checkpoint,updated_at "
                f"FROM worker_commands WHERE job_id IN ({placeholders}) "
                "ORDER BY job_id,attempt DESC,updated_at DESC",
                selected,
            ).fetchall()

        snapshots: dict[str, dict[str, Any]] = {}
        for row in rows:
            job_id = str(row["job_id"] or "")
            if not job_id or job_id in snapshots:
                continue
            try:
                checkpoint = json.loads(row["checkpoint"]) if row["checkpoint"] else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                checkpoint = {}
            progress = checkpoint.get("progress") if isinstance(checkpoint, dict) else {}
            snapshots[job_id] = {
                "job_id": job_id,
                "attempt": int(row["attempt"]),
                "status": str(row["status"] or ""),
                "phase": str(row["phase"] or ""),
                "updated_at": str(row["updated_at"] or ""),
                "progress": progress if isinstance(progress, dict) else {},
            }
        return [snapshots[job_id] for job_id in selected if job_id in snapshots]

    def event_binding(self, command_id: str) -> dict[str, Any] | None:
        """Return worker-internal event fencing metadata for one command."""
        with self._db() as db:
            row = db.execute(
                "SELECT command_id,job_id,attempt,dispatch_token,payload FROM worker_commands WHERE command_id=?",
                (str(command_id),),
            ).fetchone()
        if row is None or not row["job_id"]:
            return None
        try:
            envelope = json.loads(row["payload"])
            job = envelope.get("job") if isinstance(envelope, dict) else None
        except (TypeError, ValueError, json.JSONDecodeError):
            job = None
        return {
            "command_id": str(row["command_id"]),
            "job_id": str(row["job_id"]),
            "attempt": int(row["attempt"]),
            "dispatch_token": str(row["dispatch_token"]),
            "worker": str(job.get("worker") or "") if isinstance(job, dict) else "",
            "event_sequence_start": envelope.get("event_sequence_start")
            if isinstance(envelope, dict)
            else None,
        }

    def claim_next(self) -> tuple[str, dict[str, Any]] | None:
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT command_id,payload FROM worker_commands WHERE status='accepted' ORDER BY created_at,command_id LIMIT 1"
            ).fetchone()
            if row is None:
                db.commit()
                return None
            now = _now()
            updated = db.execute(
                "UPDATE worker_commands SET status='claimed',phase='admission',updated_at=? WHERE command_id=? AND status='accepted'",
                (now, row["command_id"]),
            ).rowcount
            db.commit()
            if not updated:
                return None
        return str(row["command_id"]), json.loads(row["payload"])

    def set_status(
        self,
        command_id: str,
        status: str,
        *,
        phase: str | None = None,
        checkpoint: dict[str, Any] | None = None,
        ack: dict[str, Any] | None = None,
        only_from: tuple[str, ...] | None = None,
    ) -> bool:
        if status not in _ALLOWED_COMMAND_STATUSES:
            raise ValueError("Unknown command status")
        clauses = "command_id=?"
        values: list[Any] = [status, str(phase or status), _dump(checkpoint) if checkpoint is not None else None, _dump(ack) if ack is not None else None, _now(), str(command_id)]
        if only_from:
            clauses += " AND status IN (" + ",".join("?" for _ in only_from) + ")"
            values.extend(only_from)
        with self._db() as db:
            updated = db.execute(
                f"UPDATE worker_commands SET status=?,phase=?,checkpoint=COALESCE(?,checkpoint),ack=COALESCE(?,ack),updated_at=? WHERE {clauses}",
                values,
            ).rowcount
        return bool(updated)

    def release_claim(self, command_id: str) -> bool:
        return self.set_status(command_id, "accepted", phase="accepted", only_from=("claimed",))

    def mark_running(self, command_id: str) -> bool:
        return self.set_status(command_id, "running", phase="running", only_from=("claimed", "queued"))

    def finish(self, command_id: str, status: str, *, ack: dict[str, Any] | None = None) -> bool:
        if status not in TERMINAL_STATUSES:
            raise ValueError("finish requires terminal command status")
        return self.set_status(
            command_id, status, phase=status, ack=ack,
            only_from=("claimed", "queued", "running", "cancelling", "accepted"),
        )

    @staticmethod
    def _event_requires_reconciliation(value: Any) -> bool:
        if isinstance(value, dict):
            for key, child in value.items():
                normalized_key = str(key).lower()
                if normalized_key in {"status", "outcome", "phase"} and str(child).lower() in {
                    "needs_reconciliation", "reconciliation_required"
                }:
                    return True
                if normalized_key in {
                    "needs_reconciliation", "reconciliation_required"
                } and child is True:
                    return True
                if WorkerCommandStore._event_requires_reconciliation(child):
                    return True
        elif isinstance(value, list):
            return any(WorkerCommandStore._event_requires_reconciliation(item) for item in value)
        return False

    @staticmethod
    def _storage_reconciliation_event_complete(
        event: dict[str, Any], payload: dict[str, Any]
    ) -> bool:
        """Confirm a final reconciliation returned one conclusive result per requested item."""
        result = event.get("result")
        if not isinstance(result, dict):
            return False
        while isinstance(result.get("value"), dict):
            result = result["value"]
        if str(result.get("source_job_id") or "") != str(payload.get("source_job_id") or ""):
            return False
        requested = payload.get("_storage_reconcile_items")
        returned = result.get("items")
        if not isinstance(requested, list) or not requested or not isinstance(returned, list):
            return False
        requested_indexes: set[int] = set()
        requested_by_index: dict[int, dict[str, Any]] = {}
        for item in requested:
            if not isinstance(item, dict):
                return False
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError):
                return False
            if index < 0 or index in requested_indexes:
                return False
            requested_indexes.add(index)
            requested_by_index[index] = item

        outcomes: dict[int, dict[str, Any]] = {}
        for item in returned:
            if not isinstance(item, dict):
                return False
            try:
                index = int(item.get("index"))
                match_count = int(item.get("match_count") or 0)
            except (TypeError, ValueError):
                return False
            status = str(item.get("status") or "").lower()
            if index in outcomes or match_count < 0:
                return False
            expected = requested_by_index.get(index)
            if expected is None or str(item.get("name") or "") != str(expected.get("name") or ""):
                return False
            if "target_path" in expected and str(item.get("target_path") or "") != str(
                expected.get("target_path") or ""
            ):
                return False
            if status == "succeeded" and match_count > 0:
                outcomes[index] = item
            elif status == "failed" and match_count == 0 and item.get("retryable") is True:
                outcomes[index] = item
            else:
                return False
        return set(outcomes) == requested_indexes

    @classmethod
    def _compact_command_in_transaction(
        cls,
        db: sqlite3.Connection,
        command_id: str,
        *,
        source_reconciliation_confirmed: bool = False,
    ) -> bool:
        row = db.execute(
            "SELECT command_id,job_id,operation_id,attempt,payload_hash,status,created_at,updated_at "
            "FROM worker_commands WHERE command_id=?",
            (str(command_id),),
        ).fetchone()
        if row is None or not row["job_id"] or row["status"] not in {
            "succeeded", "failed", "cancelled"
        }:
            return False
        pending = db.execute(
            "SELECT 1 FROM worker_event_outbox WHERE json_extract(event_json,'$.command_id')=? "
            "AND status IN ('pending','sending') LIMIT 1",
            (str(command_id),),
        ).fetchone()
        if pending is not None:
            return False
        terminal_ack = db.execute(
            "SELECT event_json FROM worker_event_outbox WHERE json_extract(event_json,'$.command_id')=? "
            "AND json_extract(event_json,'$.status') IN ('succeeded','failed','cancelled') "
            "AND status='acked' ORDER BY id DESC LIMIT 1",
            (str(command_id),),
        ).fetchone()
        if terminal_ack is None:
            return False
        if not source_reconciliation_confirmed and cls._event_requires_reconciliation(
            json.loads(terminal_ack["event_json"])
        ):
            return False
        db.execute(
            "INSERT OR REPLACE INTO worker_command_tombstones("
            "command_id,job_id,operation_id,attempt,payload_hash,status,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                str(row["command_id"]), row["job_id"], row["operation_id"],
                int(row["attempt"]), str(row["payload_hash"]), str(row["status"]),
                str(row["updated_at"]),
            ),
        )
        db.execute(
            "DELETE FROM worker_event_outbox WHERE json_extract(event_json,'$.command_id')=?",
            (str(command_id),),
        )
        db.execute("DELETE FROM worker_commands WHERE command_id=?", (str(command_id),))
        return True

    @classmethod
    def _compact_reconciled_source_in_transaction(
        cls, db: sqlite3.Connection, source_job_id: str
    ) -> int:
        rows = db.execute(
            "SELECT command_id FROM worker_commands WHERE job_id=? "
            "AND status IN ('succeeded','failed','cancelled')",
            (str(source_job_id),),
        ).fetchall()
        compacted = 0
        for row in rows:
            if cls._compact_command_in_transaction(
                db, str(row["command_id"]), source_reconciliation_confirmed=True
            ):
                compacted += 1
        return compacted

    def record_storage_upload_item(
        self,
        command_id: str,
        relative_path: str,
        *,
        file_name: str,
        status: str,
        attempt: int = 0,
        profile: str = "",
        retryable: bool = False,
        error_code: str = "",
        error_message: str = "",
        message_id: int | None = None,
        caption: str | None = None,
        result_item: dict[str, Any] | None = None,
    ) -> None:
        """Persist one Storage file outcome and its latest lane attempt."""
        selected_command = str(command_id or "").strip()
        selected_path = str(relative_path or "").replace("\\", "/").strip()
        parts = selected_path.split("/")
        if (
            not selected_command
            or not selected_path
            or selected_path.startswith("/")
            or any(part in {"", ".", ".."} for part in parts)
        ):
            raise ValueError("Storage upload checkpoint requires a safe relative file path.")
        if status not in {
            "pending", "sending", "resolving", "accepted", "succeeded",
            "failed", "needs_reconciliation", "skipped",
        }:
            raise ValueError("Unknown Storage upload item status")
        selected_attempt = max(0, int(attempt))
        selected_profile = str(profile or "").strip().lower()[:80]
        selected_code = str(error_code or "").strip().upper()[:100]
        selected_error = str(error_message or "").strip()[:500]
        selected_name = str(file_name or "").strip()[:255]
        selected_caption = str(caption)[:1024] if caption is not None else None
        selected_result = _dump(result_item) if isinstance(result_item, dict) else None
        now = _now()
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if selected_attempt > 0:
                db.execute(
                    "INSERT INTO worker_storage_upload_attempts "
                    "(command_id,relative_path,attempt,profile,status,retryable,error_code,error_message,message_id,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(command_id,relative_path,attempt) DO UPDATE SET "
                    "profile=excluded.profile,status=excluded.status,retryable=excluded.retryable,"
                    "error_code=excluded.error_code,error_message=excluded.error_message,"
                    "message_id=excluded.message_id,updated_at=excluded.updated_at",
                    (
                        selected_command, selected_path, selected_attempt, selected_profile,
                        status, int(bool(retryable)), selected_code or None,
                        selected_error or None, message_id, now,
                    ),
                )
            db.execute(
                "INSERT INTO worker_storage_upload_items "
                "(command_id,relative_path,file_name,status,attempt,profile,retryable,error_code,error_message,message_id,caption,result_json,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(command_id,relative_path) DO UPDATE SET "
                "file_name=excluded.file_name,status=excluded.status,attempt=excluded.attempt,"
                "profile=excluded.profile,retryable=excluded.retryable,error_code=excluded.error_code,"
                "error_message=excluded.error_message,message_id=excluded.message_id,"
                "caption=COALESCE(NULLIF(excluded.caption,''),worker_storage_upload_items.caption),"
                "result_json=COALESCE(excluded.result_json,worker_storage_upload_items.result_json),"
                "updated_at=excluded.updated_at",
                (
                    selected_command, selected_path, selected_name, status, selected_attempt,
                    selected_profile, int(bool(retryable)), selected_code or None,
                    selected_error or None, message_id, selected_caption or "", selected_result, now,
                ),
            )
            db.commit()

    def storage_upload_items(self, command_id: str) -> list[dict[str, Any]]:
        selected_command = str(command_id or "").strip()
        if not selected_command:
            return []
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM worker_storage_upload_items WHERE command_id=? "
                "ORDER BY relative_path",
                (selected_command,),
            ).fetchall()
            attempts = db.execute(
                "SELECT relative_path,attempt,profile,status,retryable,error_code,error_message,message_id "
                "FROM worker_storage_upload_attempts WHERE command_id=? ORDER BY relative_path,attempt",
                (selected_command,),
            ).fetchall()
        attempts_by_path: dict[str, list[dict[str, Any]]] = {}
        for row in attempts:
            attempts_by_path.setdefault(str(row["relative_path"]), []).append(
                {
                    "attempt": int(row["attempt"]),
                    "profile": str(row["profile"] or ""),
                    "status": str(row["status"]),
                    "retryable": bool(row["retryable"]),
                    "error_code": str(row["error_code"] or ""),
                    "error_message": str(row["error_message"] or ""),
                    "message_id": row["message_id"],
                }
            )
        result = []
        for row in rows:
            result_item = None
            if row["result_json"]:
                try:
                    decoded = json.loads(row["result_json"])
                    result_item = decoded if isinstance(decoded, dict) else None
                except (TypeError, ValueError, json.JSONDecodeError):
                    result_item = None
            if result_item is not None and str(row["status"]) == "needs_reconciliation":
                if result_item.get("upload_status") in {"sending", "pending"}:
                    result_item["upload_status"] = "needs_reconciliation"
                    if result_item.get("transfer_mode") == "move":
                        result_item["cleanup_status"] = "retained_ambiguous"
            result.append(
                {
                    "path": str(row["relative_path"]),
                    "name": str(row["file_name"]),
                    "status": str(row["status"]),
                    "attempt": int(row["attempt"]),
                    "profile": str(row["profile"] or ""),
                    "retryable": bool(row["retryable"]),
                    "error_code": str(row["error_code"] or ""),
                    "error": str(row["error_message"] or ""),
                    "message_id": row["message_id"],
                    "caption": str(row["caption"] or ""),
                    "uploaded_item": result_item,
                    "attempts": attempts_by_path.get(str(row["relative_path"]), []),
                }
            )
        return result

    def storage_upload_items_for_job(self, job_id: str) -> dict[str, Any] | None:
        """Load the durable upload checkpoint for a source job ID."""
        selected_job = str(job_id or "").strip()
        if not selected_job:
            return None
        with self._db() as db:
            rows = db.execute(
                "SELECT command_id,payload FROM worker_commands WHERE job_id=? "
                "ORDER BY attempt DESC,updated_at DESC",
                (selected_job,),
            ).fetchall()
        for row in rows:
            try:
                envelope = json.loads(row["payload"])
                job = envelope.get("job") if isinstance(envelope, dict) else None
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(job, dict) and str(job.get("kind") or "") == "storage_upload":
                command_id = str(row["command_id"])
                return {
                    "command_id": command_id,
                    "items": self.storage_upload_items(command_id),
                }
        return None

    def list_storage_reconciliation_commands(self) -> list[dict[str, Any]]:
        """Return unreported interrupted Storage commands for startup recovery."""
        with self._db() as db:
            rows = db.execute(
                "SELECT command_id,job_id,attempt,dispatch_token,payload FROM worker_commands "
                "WHERE status='needs_reconciliation' AND phase='needs_reconciliation' AND job_id IS NOT NULL "
                "ORDER BY updated_at,command_id"
            ).fetchall()
        result = []
        for row in rows:
            try:
                envelope = json.loads(row["payload"])
                job = envelope.get("job") if isinstance(envelope, dict) else None
                event_sequence_start = (
                    envelope.get("event_sequence_start")
                    if isinstance(envelope, dict)
                    else None
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                job = None
                event_sequence_start = None
            if isinstance(job, dict) and str(job.get("kind") or "") == "storage_upload":
                payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
                result.append(
                    {
                        "command_id": str(row["command_id"]),
                        "job_id": str(row["job_id"]),
                        "attempt": int(row["attempt"]),
                        "dispatch_token": str(row["dispatch_token"]),
                        "worker": str(job.get("worker") or ""),
                        "event_sequence_start": event_sequence_start,
                        "provider": str(payload.get("provider") or "telegram"),
                        "transfer_mode": str(payload.get("transfer_mode") or "copy"),
                        "folder_path": str(payload.get("folder_path") or ""),
                        "rclone_destination": str(payload.get("rclone_destination") or ""),
                    }
                )
        return result

    def list_recovery_commands(self) -> list[dict[str, Any]]:
        """Return interrupted non-Storage jobs that need one gateway outcome."""
        with self._db() as db:
            rows = db.execute(
                "SELECT command_id,job_id,attempt,dispatch_token,payload,phase,checkpoint FROM worker_commands "
                "WHERE status='needs_reconciliation' AND phase='needs_reconciliation' "
                "AND job_id IS NOT NULL ORDER BY updated_at,command_id"
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                envelope = json.loads(row["payload"])
                job = envelope.get("job") if isinstance(envelope, dict) else None
                event_sequence_start = (
                    envelope.get("event_sequence_start")
                    if isinstance(envelope, dict)
                    else None
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                job = None
                event_sequence_start = None
            if not isinstance(job, dict) or str(job.get("kind") or "") == "storage_upload":
                continue
            recovery = {
                "command_id": str(row["command_id"]),
                "job_id": str(row["job_id"]),
                "attempt": int(row["attempt"]),
                "dispatch_token": str(row["dispatch_token"]),
                "kind": str(job.get("kind") or "unknown"),
                "worker": str(job.get("worker") or ""),
                "event_sequence_start": event_sequence_start,
                "phase": str(row["phase"] or ""),
                "checkpoint": json.loads(row["checkpoint"]) if row["checkpoint"] else {},
            }
            if str(job.get("kind") or "") == "artifact_delete":
                job_payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
                keys = job_payload.get("artifact_keys") or []
                if not isinstance(keys, list):
                    keys = [keys]
                if not keys and job_payload.get("artifact_key"):
                    keys = [job_payload["artifact_key"]]
                recovery["profile"] = str(job.get("profile") or "")
                recovery["artifact_keys"] = [str(key) for key in keys if isinstance(key, str)]
                recovery["started_artifact_keys"] = self._started_artifact_delete_keys(
                    job_id=str(row["job_id"]),
                    command_id=str(row["command_id"]),
                    attempt=int(row["attempt"]),
                    dispatch_token=str(row["dispatch_token"]),
                )
            result.append(recovery)
        return result

    def _started_artifact_delete_keys(
        self,
        *,
        job_id: str,
        command_id: str,
        attempt: int,
        dispatch_token: str,
    ) -> list[str]:
        """Find deletes whose started event has no durable outcome event."""
        states: dict[str, str] = {}
        with self._db() as db:
            rows = db.execute(
                "SELECT event_json FROM worker_event_outbox WHERE job_id=? ORDER BY sequence",
                (job_id,),
            ).fetchall()
        for row in rows:
            try:
                event = json.loads(row["event_json"])
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if (
                not isinstance(event, dict)
                or str(event.get("command_id") or "") != command_id
                or int(event.get("attempt") or 0) != attempt
                or str(event.get("dispatch_token") or "") != dispatch_token
            ):
                continue
            event_type = str(event.get("event_type") or "")
            if event_type not in {
                "artifact.delete.started",
                "artifact.delete.completed",
                "artifact.delete.missing",
                "artifact.delete.failed",
            }:
                continue
            result = event.get("result") if isinstance(event.get("result"), dict) else {}
            artifact_key = str(result.get("artifact_key") or "").strip()
            if artifact_key:
                states[artifact_key] = event_type
        return [
            key
            for key, state in states.items()
            if state == "artifact.delete.started"
        ]

    def mark_recovery_reported(self, command_id: str) -> bool:
        """Fence duplicate local recovery reports once an event is durably queued."""
        with self._db() as db:
            changed = db.execute(
                "UPDATE worker_commands SET phase='recovery_reported',updated_at=? "
                "WHERE command_id=? AND status='needs_reconciliation' AND phase='needs_reconciliation'",
                (_now(), str(command_id)),
            ).rowcount
        return bool(changed)

    def mark_storage_reconciliation_reported(self, command_id: str) -> bool:
        with self._db() as db:
            changed = db.execute(
                "UPDATE worker_commands SET phase='reconciliation_reported',updated_at=? "
                "WHERE command_id=? AND status='needs_reconciliation' AND phase='needs_reconciliation'",
                (_now(), str(command_id)),
            ).rowcount
        return bool(changed)

    def append_recovery_events_once(
        self,
        command_id: str,
        job_id: str,
        payloads: list[dict[str, Any]],
        *,
        reported_phase: str,
    ) -> list[int] | None:
        """Atomically enqueue recovery events and fence future startup reports."""
        if not payloads:
            return None
        now = _now()
        with self._write_transaction() as db:
            command = db.execute(
                "SELECT status,phase,job_id,attempt,dispatch_token FROM worker_commands WHERE command_id=?",
                (str(command_id),),
            ).fetchone()
            if (
                command is None
                or command["status"] != "needs_reconciliation"
                or command["phase"] != "needs_reconciliation"
                or str(command["job_id"] or "") != str(job_id)
            ):
                return None
            row = db.execute(
                "SELECT last_sequence FROM worker_event_sequences WHERE job_id=?",
                (str(job_id),),
            ).fetchone()
            sequence = int(row["last_sequence"]) if row else 1
            sequences = []
            for payload in payloads:
                sequence += 1
                bound_payload = {
                    **payload,
                    "command_id": str(command_id),
                    "attempt": int(command["attempt"]),
                    "dispatch_token": str(command["dispatch_token"]),
                    "sequence": sequence,
                }
                db.execute(
                    "INSERT INTO worker_event_outbox "
                    "(job_id,sequence,event_json,transient,status,available_at,created_at) "
                    "VALUES (?,?,?,0,'pending',?,?)",
                    (str(job_id), sequence, _dump(bound_payload), now, now),
                )
                sequences.append(sequence)
            if sequences:
                db.execute(
                    "INSERT INTO worker_event_sequences(job_id,last_sequence) VALUES (?,?) "
                    "ON CONFLICT(job_id) DO UPDATE SET last_sequence=excluded.last_sequence",
                    (str(job_id), sequences[-1]),
                )
            db.execute(
                "UPDATE worker_commands SET phase=?,updated_at=? "
                "WHERE command_id=? AND status='needs_reconciliation' AND phase='needs_reconciliation'",
                (str(reported_phase), now, str(command_id)),
            )
        return sequences

    def request_cancel_by_job(
        self,
        job_id: str,
        *,
        attempt: int | None = None,
        cancellable_kinds: set[str] | frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            query = (
                "SELECT * FROM worker_commands WHERE job_id=? "
                "AND status IN ('accepted','claimed','queued','running','cancelling')"
            )
            values: list[Any] = [str(job_id)]
            if attempt is not None:
                query += " AND attempt=?"
                values.append(max(1, int(attempt)))
            query += " ORDER BY attempt DESC LIMIT 1"
            row = db.execute(query, values).fetchone()
            if row is None:
                db.commit()
                return None
            try:
                envelope = json.loads(row["payload"])
                job = envelope.get("job") if isinstance(envelope, dict) else None
            except (TypeError, ValueError, json.JSONDecodeError):
                job = None
            kind = str(job.get("kind") or "") if isinstance(job, dict) else ""
            if (
                row["status"] in {"running", "cancelling"}
                and cancellable_kinds is not None
                and kind not in cancellable_kinds
            ):
                db.commit()
                return {**self._public(row), "kind": kind, "cancel_rejected": True}
            status = "cancelled" if row["status"] in {"accepted", "claimed"} else "cancelling"
            db.execute(
                "UPDATE worker_commands SET status=?,phase=?,updated_at=? WHERE command_id=?",
                (status, status, _now(), row["command_id"]),
            )
            updated = db.execute("SELECT * FROM worker_commands WHERE command_id=?", (row["command_id"],)).fetchone()
            db.commit()
        return {**self._public(updated), "kind": kind, "cancel_rejected": False}

    def recover_startup(self) -> dict[str, int]:
        with self._write_transaction() as db:
            now = _now()
            accepted = db.execute(
                "UPDATE worker_commands SET status='accepted',phase='accepted',updated_at=? WHERE status IN ('claimed','queued')",
                (now,),
            ).rowcount
            uncertain = 0
            for row in db.execute(
                "SELECT command_id,status,payload,phase,checkpoint FROM worker_commands WHERE status IN ('running','cancelling')"
            ).fetchall():
                envelope = json.loads(row["payload"])
                job = envelope.get("job") if isinstance(envelope.get("job"), dict) else {}
                checkpoint = json.loads(row["checkpoint"]) if row["checkpoint"] else {}
                checkpoint_progress = checkpoint.get("progress") if isinstance(checkpoint, dict) else {}
                checkpoint_progress = checkpoint_progress if isinstance(checkpoint_progress, dict) else {}
                phase = str(checkpoint_progress.get("phase") or row["phase"] or "")
                # TTS part files are deterministic checkpoints. Re-running the
                # synthesis stage reuses completed parts; delivery has not
                # started before the telegram_delivery phase marker.
                safe_tts_resume = (
                    row["status"] == "running"
                    and str(job.get("kind") or "") == "tts"
                    and phase in {"starting", "synthesizing", "merging"}
                )
                safe_export_commit_resume = (
                    row["status"] in {"running", "cancelling"}
                    and str(job.get("kind") or "") == "export"
                    and isinstance(checkpoint, dict)
                    and isinstance(checkpoint.get("cursor_commit"), dict)
                )
                safe_resume = safe_tts_resume or safe_export_commit_resume
                next_status = "accepted" if safe_resume else "needs_reconciliation"
                next_phase = (
                    "recovered_cursor_commit"
                    if safe_export_commit_resume
                    else "recovered"
                    if safe_tts_resume
                    else "needs_reconciliation"
                )
                db.execute(
                    "UPDATE worker_commands SET status=?,phase=?,updated_at=? WHERE command_id=?",
                    (next_status, next_phase, now, row["command_id"]),
                )
                if (
                    not safe_resume
                    and str(job.get("kind") or "") == "storage_upload"
                ):
                    db.execute(
                        "UPDATE worker_storage_upload_attempts SET status='needs_reconciliation',retryable=0,"
                        "error_code='STORAGE_UPLOAD_INTERRUPTED',error_message='Hasil pengiriman terputus dan perlu rekonsiliasi.',updated_at=? "
                        "WHERE command_id=? AND status IN ('sending','resolving','accepted')",
                        (now, row["command_id"]),
                    )
                    db.execute(
                        "UPDATE worker_storage_upload_items SET status='needs_reconciliation',retryable=0,"
                        "error_code='STORAGE_UPLOAD_INTERRUPTED',error_message='Hasil pengiriman terputus dan perlu rekonsiliasi.',updated_at=? "
                        "WHERE command_id=? AND status IN ('sending','resolving','accepted')",
                        (now, row["command_id"]),
                    )
                if safe_resume:
                    accepted += 1
                else:
                    uncertain += 1
            events = db.execute(
                "UPDATE worker_event_outbox SET status='pending',available_at=?,lease_token=NULL,lease_until=NULL WHERE status='sending'",
                (now,),
            ).rowcount
        return {"requeued": accepted, "needs_reconciliation": uncertain, "events_recovered": events}

    def seed_sequence(self, job_id: str, sequence: int | None) -> None:
        if sequence is None:
            return
        with self._write_transaction() as db:
            db.execute(
                "INSERT INTO worker_event_sequences(job_id,last_sequence) VALUES (?,?) "
                "ON CONFLICT(job_id) DO UPDATE SET last_sequence=MAX(last_sequence,excluded.last_sequence)",
                (str(job_id), max(0, int(sequence))),
            )

    def append_event(self, job_id: str, payload: dict[str, Any], *, transient: bool) -> int:
        now = _now()
        with self._write_transaction() as db:
            row = db.execute("SELECT last_sequence FROM worker_event_sequences WHERE job_id=?", (str(job_id),)).fetchone()
            sequence = int(row["last_sequence"]) + 1 if row else 2
            event_type = str(payload.get("event_type") or "").strip().lower()
            terminal_status = str(payload.get("status") or "").strip().lower()
            cancellation_priority = (
                event_type == "cancel.requested"
                or terminal_status in TERMINAL_STATUSES
            )
            if cancellation_priority:
                # Drop telemetry backlog so stop control can advance, while
                # retaining non-telemetry events that carry catalog or other
                # durable side effects.
                self._supersede_telemetry_before_terminal(
                    db,
                    str(job_id),
                    sequence,
                    reason=(
                        "cancel_request_superseded"
                        if event_type == "cancel.requested"
                        else "terminal_event_superseded"
                    ),
                    keep_latest_snapshots=event_type != "cancel.requested",
                )
            db.execute(
                "INSERT INTO worker_event_sequences(job_id,last_sequence) VALUES (?,?) ON CONFLICT(job_id) DO UPDATE SET last_sequence=excluded.last_sequence",
                (str(job_id), sequence),
            )
            payload = {**payload, "sequence": sequence}
            if transient:
                db.execute(
                    "UPDATE worker_event_outbox SET status='superseded' WHERE job_id=? AND transient=1 AND status='pending' AND attempts=0",
                    (str(job_id),),
                )
            db.execute(
                "INSERT INTO worker_event_outbox(job_id,sequence,event_json,transient,status,available_at,created_at) VALUES (?,?,?,?, 'pending',?,?)",
                (str(job_id), sequence, _dump(payload), int(bool(transient)), now, now),
            )
            command_id = str(payload.get("command_id") or "")
            if command_id:
                progress = payload.get("progress")
                progress_snapshot = progress if isinstance(progress, dict) else {}
                checkpoint = {
                    "event_type": str(payload.get("event_type") or ""),
                    "status": str(payload.get("status") or ""),
                    "progress": progress_snapshot,
                    "event_sequence": sequence,
                }
                command_row = db.execute(
                    "SELECT checkpoint FROM worker_commands WHERE command_id=? AND job_id=? AND attempt=? AND dispatch_token=?",
                    (
                        command_id,
                        str(job_id),
                        int(payload.get("attempt") or 0),
                        str(payload.get("dispatch_token") or ""),
                    ),
                ).fetchone()
                if command_row is not None and command_row["checkpoint"]:
                    try:
                        existing_checkpoint = json.loads(command_row["checkpoint"])
                    except (TypeError, json.JSONDecodeError):
                        existing_checkpoint = {}
                    if isinstance(existing_checkpoint, dict) and isinstance(
                        existing_checkpoint.get("cursor_commit"), dict
                    ):
                        checkpoint["cursor_commit"] = existing_checkpoint["cursor_commit"]
                db.execute(
                    """UPDATE worker_commands SET phase=?,checkpoint=?,updated_at=?
                    WHERE command_id=? AND job_id=? AND attempt=? AND dispatch_token=?""",
                    (
                        str(progress_snapshot.get("phase") or payload.get("event_type") or "running"),
                        _dump(checkpoint),
                        now,
                        command_id,
                        str(job_id),
                        int(payload.get("attempt") or 0),
                        str(payload.get("dispatch_token") or ""),
                    ),
                )
        return sequence

    def claim_event(self) -> tuple[int, str, int, dict[str, Any], str] | None:
        now = _now()
        lease_until = (
            datetime.now(timezone.utc) + timedelta(seconds=self.event_lease_seconds)
        ).isoformat()
        lease_token = secrets.token_urlsafe(24)
        with self._write_transaction() as db:
            cursor = db.execute(
                "SELECT last_job_id,last_event_id FROM worker_event_dispatch_cursor WHERE singleton_id=1"
            ).fetchone()
            last_job_id = str(cursor["last_job_id"] or "") if cursor else ""
            last_event_id = int(cursor["last_event_id"] or 0) if cursor else 0
            eligible = """((e.status='pending' AND e.available_at<=?)
                OR (e.status='sending' AND (e.lease_until IS NULL OR e.lease_until<=?)))
                AND NOT EXISTS (
                    SELECT 1 FROM worker_event_outbox p
                    WHERE p.job_id=e.job_id AND p.sequence<e.sequence
                      AND p.status IN ('pending','sending')
                )"""
            cancellation_event = """(
                json_extract(e.event_json,'$.event_type')='cancel.requested'
                OR json_extract(e.event_json,'$.status')='cancelled'
            )"""
            semantic_cancel_predecessor = (
                "EXISTS (SELECT 1 FROM worker_event_outbox c "
                "WHERE c.job_id=e.job_id AND c.sequence>e.sequence "
                "AND c.status IN ('pending','sending') "
                "AND (json_extract(c.event_json,'$.event_type')='cancel.requested' "
                "OR json_extract(c.event_json,'$.status')='cancelled') "
                f"AND NOT {_event_telemetry_predicate('e')})"
            )
            cancellation_priority = (
                f"({cancellation_event} OR {semantic_cancel_predecessor})"
            )
            # Stop control traffic outranks unrelated jobs. Ordinary terminal
            # events use the regular fair scheduler after their own telemetry
            # backlog has been compacted.
            row = db.execute(
                f"SELECT e.id,e.job_id,e.sequence,e.event_json FROM worker_event_outbox e "
                f"WHERE {eligible} AND {cancellation_priority} ORDER BY e.id LIMIT 1",
                (now, now),
            ).fetchone()
            # Deliver at most one event for a job while another job has a
            # ready head. Per-job sequence ordering and leases remain intact.
            if row is None:
                row = db.execute(
                    f"SELECT e.id,e.job_id,e.sequence,e.event_json FROM worker_event_outbox e "
                    f"WHERE {eligible} AND e.job_id<>? AND e.id>? ORDER BY e.id LIMIT 1",
                    (now, now, last_job_id, last_event_id),
                ).fetchone()
            if row is None:
                row = db.execute(
                    f"SELECT e.id,e.job_id,e.sequence,e.event_json FROM worker_event_outbox e "
                    f"WHERE {eligible} AND e.job_id<>? ORDER BY e.id LIMIT 1",
                    (now, now, last_job_id),
                ).fetchone()
            if row is None:
                row = db.execute(
                    f"SELECT e.id,e.job_id,e.sequence,e.event_json FROM worker_event_outbox e "
                    f"WHERE {eligible} ORDER BY e.id LIMIT 1",
                    (now, now),
                ).fetchone()
            if row is None:
                return None
            changed = db.execute(
                """UPDATE worker_event_outbox
                SET status='sending',attempts=attempts+1,lease_token=?,lease_until=?
                WHERE id=? AND ((status='pending' AND available_at<=?)
                    OR (status='sending' AND (lease_until IS NULL OR lease_until<=?)))""",
                (lease_token, lease_until, row["id"], now, now),
            ).rowcount
            if not changed:
                return None
            db.execute(
                "UPDATE worker_event_dispatch_cursor SET last_job_id=?,last_event_id=? WHERE singleton_id=1",
                (str(row["job_id"]), int(row["id"])),
            )
        return (
            int(row["id"]),
            str(row["job_id"]),
            int(row["sequence"]),
            json.loads(row["event_json"]),
            lease_token,
        )

    def acknowledge_event(
        self,
        event_id: int,
        lease_token: str,
        *,
        accepted: bool,
        reason: str = "",
    ) -> bool:
        with self._write_transaction() as db:
            row = db.execute(
                "SELECT job_id,event_json FROM worker_event_outbox "
                "WHERE id=? AND status='sending' AND lease_token=?",
                (int(event_id), str(lease_token)),
            ).fetchone()
            if row is None:
                return False
            changed = db.execute(
                """UPDATE worker_event_outbox
                SET status=?,last_error=?,lease_token=NULL,lease_until=NULL
                WHERE id=? AND status='sending' AND lease_token=?""",
                (
                    "acked" if accepted else "ignored",
                    str(reason)[:160] or None,
                    int(event_id),
                    str(lease_token),
                ),
            ).rowcount
            if not changed:
                return False
            event = json.loads(row["event_json"])
            event_status = str(event.get("status") or "").lower()
            command_id = str(event.get("command_id") or "")
            if command_id:
                terminal = accepted and event_status in {"succeeded", "failed", "cancelled"}
                ack = _dump(
                    {
                        "event_sequence": int(event.get("sequence") or 0),
                        "accepted": bool(accepted),
                        "reason": str(reason)[:160],
                    }
                )
                db.execute(
                    """UPDATE worker_commands SET
                    status=CASE WHEN ? THEN ? ELSE status END,
                    phase=CASE WHEN ? THEN ? ELSE phase END,
                    ack=?,updated_at=?
                    WHERE command_id=? AND job_id=? AND attempt=? AND dispatch_token=?""",
                    (
                        int(terminal),
                        event_status,
                        int(terminal),
                        event_status,
                        ack,
                        _now(),
                        command_id,
                        str(row["job_id"]),
                        int(event.get("attempt") or 0),
                        str(event.get("dispatch_token") or ""),
                    ),
                )
                if terminal:
                    command = db.execute(
                        "SELECT payload FROM worker_commands WHERE command_id=? "
                        "AND job_id=? AND attempt=? AND dispatch_token=?",
                        (
                            command_id,
                            str(row["job_id"]),
                            int(event.get("attempt") or 0),
                            str(event.get("dispatch_token") or ""),
                        ),
                    ).fetchone()
                    if command is not None:
                        envelope = json.loads(command["payload"])
                        job = envelope.get("job") if isinstance(envelope, dict) else None
                        payload = job.get("payload") if isinstance(job, dict) else None
                        payload = payload if isinstance(payload, dict) else {}
                        final_reconciliation = (
                            accepted
                            and event_status == "succeeded"
                            and not self._event_requires_reconciliation(event)
                            and isinstance(job, dict)
                            and job.get("kind") == "storage_reconcile"
                            and payload.get("_storage_reconcile_final_for_source") is True
                            and self._storage_reconciliation_event_complete(event, payload)
                        )
                        if final_reconciliation:
                            source_job_id = str(payload.get("source_job_id") or "").strip()
                            if source_job_id:
                                self._compact_reconciled_source_in_transaction(
                                    db, source_job_id
                                )
                        if not self._event_requires_reconciliation(event):
                            self._compact_command_in_transaction(db, command_id)
        return True

    def retry_event(self, event_id: int, lease_token: str, error_type: str) -> bool:
        with self._write_transaction() as db:
            row = db.execute(
                "SELECT attempts FROM worker_event_outbox "
                "WHERE id=? AND status='sending' AND lease_token=?",
                (int(event_id), str(lease_token)),
            ).fetchone()
            if row is None:
                return False
            delay = min(60, 2 ** min(max(0, int(row["attempts"]) - 1), 6))
            available = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
            safe_error_type = "".join(
                character
                for character in str(error_type)
                if character.isalnum() or character in "._-"
            )[:80] or "UnknownError"
            changed = db.execute(
                """UPDATE worker_event_outbox
                SET status='pending',available_at=?,last_error=?,lease_token=NULL,lease_until=NULL
                WHERE id=? AND status='sending' AND lease_token=?""",
                (available, safe_error_type, int(event_id), str(lease_token)),
            ).rowcount
        return bool(changed)

    def event_delivery_stats(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        with self._db(timeout=self._WRITE_BUSY_TIMEOUT_SECONDS) as db:
            summary = db.execute(
                """SELECT
                    COALESCE(SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END),0) AS pending,
                    COALESCE(SUM(CASE WHEN status='sending' THEN 1 ELSE 0 END),0) AS sending,
                    COALESCE(SUM(CASE WHEN status='sending' AND
                        (lease_until IS NULL OR lease_until<=?) THEN 1 ELSE 0 END),0) AS expired_leases,
                    MIN(created_at) AS oldest_created_at,
                    COALESCE(SUM(CASE WHEN attempts>1 THEN attempts-1 ELSE 0 END),0) AS retry_count
                FROM worker_event_outbox WHERE status IN ('pending','sending')""",
                (now.isoformat(),),
            ).fetchone()
            last_error = db.execute(
                "SELECT last_error FROM worker_event_outbox "
                "WHERE status IN ('pending','sending') AND last_error IS NOT NULL "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        try:
            oldest_created_at = (
                datetime.fromisoformat(str(summary["oldest_created_at"]))
                if summary["oldest_created_at"]
                else now
            )
            oldest_age = max(0.0, (now - oldest_created_at).total_seconds())
        except (TypeError, ValueError):
            oldest_age = 0.0
        return {
            "pending": int(summary["pending"]),
            "sending": int(summary["sending"]),
            "expired_leases": int(summary["expired_leases"]),
            "oldest_age_seconds": round(oldest_age, 3),
            "retry_count": int(summary["retry_count"]),
            "last_error_type": str(last_error["last_error"] or "") if last_error else "",
        }

    def pending_event_count(self) -> int:
        with self._db() as db:
            row = db.execute("SELECT COUNT(*) AS count FROM worker_event_outbox WHERE status IN ('pending','sending')").fetchone()
        return int(row["count"])
