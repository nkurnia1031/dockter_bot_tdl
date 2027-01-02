from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from tme3bot.infrastructure.secret_store import AesGcmSecretStore

GETLINK_HISTORY_RETENTION_LIMIT = 1000
GETLINK_ACTIVE_STATUSES = ("queued", "running")
GETLINK_TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
_RESTART_INTERRUPTED_MESSAGE = "Proses terputus karena Gateway restart. Silakan coba lagi."


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class SqliteGetlinkJobStore:
    """Persist Getlink background jobs encrypted and scoped to their actor."""

    def __init__(
        self,
        database: Path,
        key_path: Path,
        *,
        retention_limit: int = GETLINK_HISTORY_RETENTION_LIMIT,
    ) -> None:
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.retention_limit = max(1, int(retention_limit))
        self._lock = threading.RLock()
        self._secrets = AesGcmSecretStore(key_path, require_existing_key=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.database), timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        return db

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            db = self._connect()
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

    def _initialize(self) -> None:
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS getlink_jobs (
                    id TEXT PRIMARY KEY,
                    actor_user_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    payload_ciphertext BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS getlink_jobs_actor_status_updated
                    ON getlink_jobs(actor_user_id, status, updated_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS getlink_jobs_actor_finished
                    ON getlink_jobs(actor_user_id, finished_at DESC, id DESC);
                """
            )
            self._recover_interrupted_jobs_in_transaction(db)

    @staticmethod
    def _aad(actor_user_id: int, job_id: str) -> bytes:
        return f"getlink-job:v1:{int(actor_user_id)}:{job_id}".encode("utf-8")

    def _encrypt_payload(self, actor_user_id: int, job_id: str, payload: dict[str, Any]) -> bytes:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return self._secrets.encrypt(raw, self._aad(actor_user_id, job_id))

    def _decrypt_payload(self, actor_user_id: int, job_id: str, ciphertext: bytes) -> dict[str, Any]:
        raw = self._secrets.decrypt(bytes(ciphertext), self._aad(actor_user_id, job_id))
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        actor_id = int(row["actor_user_id"])
        job_id = str(row["id"])
        payload = self._decrypt_payload(actor_id, job_id, bytes(row["payload_ciphertext"]))
        return {
            "id": job_id,
            "actor_user_id": actor_id,
            "status": str(row["status"]),
            "target_url": str(payload.get("target_url") or ""),
            "final_url": str(payload.get("final_url") or "") or None,
            "last_log_line": str(payload.get("last_log_line") or "") or None,
            "error_message": str(payload.get("error_message") or "") or None,
            "error_log": str(payload.get("error_log") or "") or None,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "finished_at": str(row["finished_at"]) if row["finished_at"] else None,
        }

    def _recover_interrupted_jobs_in_transaction(self, db: sqlite3.Connection) -> int:
        rows = db.execute(
            "SELECT id, actor_user_id, payload_ciphertext FROM getlink_jobs "
            "WHERE status IN ('queued', 'running')"
        ).fetchall()
        if not rows:
            return 0
        now = _utc_now()
        affected_actors: set[int] = set()
        for row in rows:
            job_id = str(row["id"])
            actor_id = int(row["actor_user_id"])
            payload = self._decrypt_payload(actor_id, job_id, bytes(row["payload_ciphertext"]))
            payload["final_url"] = None
            payload["error_message"] = _RESTART_INTERRUPTED_MESSAGE
            if not payload.get("error_log") and payload.get("last_log_line"):
                payload["error_log"] = str(payload["last_log_line"])
            ciphertext = self._encrypt_payload(actor_id, job_id, payload)
            db.execute(
                "UPDATE getlink_jobs SET status='failed', payload_ciphertext=?, updated_at=?, finished_at=? "
                "WHERE id=?",
                (ciphertext, now, now, job_id),
            )
            affected_actors.add(actor_id)
        for actor_id in affected_actors:
            self._prune_terminal_for_actor_in_transaction(db, actor_id)
        return len(rows)

    def _prune_terminal_for_actor_in_transaction(self, db: sqlite3.Connection, actor_user_id: int) -> int:
        rows = db.execute(
            "SELECT id FROM getlink_jobs "
            "WHERE actor_user_id=? AND status IN ('succeeded', 'failed', 'cancelled') "
            "ORDER BY COALESCE(finished_at, updated_at) DESC, id DESC",
            (int(actor_user_id),),
        ).fetchall()
        if len(rows) <= self.retention_limit:
            return 0
        expired_ids = [str(row["id"]) for row in rows[self.retention_limit :]]
        db.executemany("DELETE FROM getlink_jobs WHERE id=?", [(jid,) for jid in expired_ids])
        return len(expired_ids)

    def create_many(self, actor_user_id: int, target_urls: list[str]) -> list[dict[str, Any]]:
        actor_id = int(actor_user_id)
        if actor_id <= 0:
            raise ValueError("ID pengguna Getlink tidak valid.")
        created: list[dict[str, Any]] = []
        with self._db() as db:
            for raw_url in target_urls:
                url = str(raw_url or "").strip()
                if not url:
                    continue
                job_id = str(uuid.uuid4())
                now = _utc_now()
                payload = {
                    "target_url": url,
                    "final_url": None,
                    "last_log_line": "Menunggu antrean…",
                    "error_message": None,
                    "error_log": None,
                }
                ciphertext = self._encrypt_payload(actor_id, job_id, payload)
                db.execute(
                    "INSERT INTO getlink_jobs(id,actor_user_id,status,payload_ciphertext,created_at,updated_at,finished_at) "
                    "VALUES(?,?,?,?,?,?,NULL)",
                    (job_id, actor_id, "queued", ciphertext, now, now),
                )
                created.append(
                    {
                        "id": job_id,
                        "actor_user_id": actor_id,
                        "status": "queued",
                        "target_url": url,
                        "final_url": None,
                        "last_log_line": "Menunggu antrean…",
                        "error_message": None,
                        "error_log": None,
                        "created_at": now,
                        "updated_at": now,
                        "finished_at": None,
                    }
                )
        return created

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def get_for_actor(self, actor_user_id: int, job_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM getlink_jobs WHERE id=? AND actor_user_id=?",
                (str(job_id), int(actor_user_id)),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def list_active(
        self, actor_user_id: int, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        actor_id = int(actor_user_id)
        if actor_id <= 0 or not 1 <= int(limit) <= 100 or int(offset) < 0:
            raise ValueError("Filter job Getlink aktif tidak valid.")
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM getlink_jobs "
                "WHERE actor_user_id=? AND status IN ('queued', 'running') "
                "ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, created_at ASC, id ASC "
                "LIMIT ? OFFSET ?",
                (actor_id, int(limit), int(offset)),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def count_active(self, actor_user_id: int) -> int:
        with self._db() as db:
            row = db.execute(
                "SELECT COUNT(*) AS total FROM getlink_jobs "
                "WHERE actor_user_id=? AND status IN ('queued', 'running')",
                (int(actor_user_id),),
            ).fetchone()
        return int(row["total"] if row else 0)

    def list_history(
        self, actor_user_id: int, *, limit: int = 10, offset: int = 0
    ) -> list[dict[str, Any]]:
        actor_id = int(actor_user_id)
        if actor_id <= 0 or not 1 <= int(limit) <= 100 or int(offset) < 0:
            raise ValueError("Filter riwayat Getlink tidak valid.")
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM getlink_jobs "
                "WHERE actor_user_id=? AND status IN ('succeeded', 'failed', 'cancelled') "
                "ORDER BY COALESCE(finished_at, updated_at) DESC, id DESC "
                "LIMIT ? OFFSET ?",
                (actor_id, int(limit), int(offset)),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def count_history(self, actor_user_id: int) -> int:
        with self._db() as db:
            row = db.execute(
                "SELECT COUNT(*) AS total FROM getlink_jobs "
                "WHERE actor_user_id=? AND status IN ('succeeded', 'failed', 'cancelled')",
                (int(actor_user_id),),
            ).fetchone()
        return int(row["total"] if row else 0)

    def mark_running(self, job_id: str, *, last_log_line: str = "Menghubungi layanan Getlink…") -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
            if row is None or str(row["status"]) != "queued":
                return None
            actor_id = int(row["actor_user_id"])
            payload = self._decrypt_payload(actor_id, str(job_id), bytes(row["payload_ciphertext"]))
            payload["last_log_line"] = last_log_line
            now = _utc_now()
            ciphertext = self._encrypt_payload(actor_id, str(job_id), payload)
            db.execute(
                "UPDATE getlink_jobs SET status='running', payload_ciphertext=?, updated_at=? WHERE id=?",
                (ciphertext, now, str(job_id)),
            )
            updated = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
        return self._row_to_dict(updated) if updated is not None else None

    def update_last_log_line(self, job_id: str, line: str) -> None:
        clean_line = str(line or "").strip()
        if not clean_line:
            return
        if len(clean_line) > 500:
            clean_line = clean_line[:497] + "..."
        with self._db() as db:
            row = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
            if row is None or str(row["status"]) != "running":
                return
            actor_id = int(row["actor_user_id"])
            payload = self._decrypt_payload(actor_id, str(job_id), bytes(row["payload_ciphertext"]))
            if payload.get("last_log_line") == clean_line:
                return
            payload["last_log_line"] = clean_line
            now = _utc_now()
            ciphertext = self._encrypt_payload(actor_id, str(job_id), payload)
            db.execute(
                "UPDATE getlink_jobs SET payload_ciphertext=?, updated_at=? WHERE id=?",
                (ciphertext, now, str(job_id)),
            )

    def mark_succeeded(self, job_id: str, final_url: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
            if row is None or str(row["status"]) not in GETLINK_ACTIVE_STATUSES:
                return None
            actor_id = int(row["actor_user_id"])
            payload = self._decrypt_payload(actor_id, str(job_id), bytes(row["payload_ciphertext"]))
            payload["final_url"] = str(final_url).strip()
            payload["last_log_line"] = None
            payload["error_message"] = None
            payload["error_log"] = None
            now = _utc_now()
            ciphertext = self._encrypt_payload(actor_id, str(job_id), payload)
            db.execute(
                "UPDATE getlink_jobs SET status='succeeded', payload_ciphertext=?, updated_at=?, finished_at=? "
                "WHERE id=?",
                (ciphertext, now, now, str(job_id)),
            )
            self._prune_terminal_for_actor_in_transaction(db, actor_id)
            updated = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
        return self._row_to_dict(updated) if updated is not None else None

    def mark_failed(
        self,
        job_id: str,
        error_message: str,
        *,
        error_log: str | None = None,
    ) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
            if row is None or str(row["status"]) not in GETLINK_ACTIVE_STATUSES:
                return None
            actor_id = int(row["actor_user_id"])
            payload = self._decrypt_payload(actor_id, str(job_id), bytes(row["payload_ciphertext"]))
            payload["final_url"] = None
            payload["error_message"] = str(error_message or "Proses Getlink gagal.").strip()
            payload["error_log"] = str(error_log).strip() if error_log and str(error_log).strip() else None
            now = _utc_now()
            ciphertext = self._encrypt_payload(actor_id, str(job_id), payload)
            db.execute(
                "UPDATE getlink_jobs SET status='failed', payload_ciphertext=?, updated_at=?, finished_at=? "
                "WHERE id=?",
                (ciphertext, now, now, str(job_id)),
            )
            self._prune_terminal_for_actor_in_transaction(db, actor_id)
            updated = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
        return self._row_to_dict(updated) if updated is not None else None

    def mark_cancelled(
        self,
        job_id: str,
        *,
        error_message: str = "Dibatalkan oleh pengguna.",
        error_log: str | None = None,
    ) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
            if row is None:
                return None
            if str(row["status"]) not in GETLINK_ACTIVE_STATUSES:
                return self._row_to_dict(row)
            actor_id = int(row["actor_user_id"])
            payload = self._decrypt_payload(actor_id, str(job_id), bytes(row["payload_ciphertext"]))
            payload["final_url"] = None
            payload["error_message"] = str(error_message or "Dibatalkan oleh pengguna.").strip()
            if error_log and str(error_log).strip():
                payload["error_log"] = str(error_log).strip()
            now = _utc_now()
            ciphertext = self._encrypt_payload(actor_id, str(job_id), payload)
            db.execute(
                "UPDATE getlink_jobs SET status='cancelled', payload_ciphertext=?, updated_at=?, finished_at=? "
                "WHERE id=?",
                (ciphertext, now, now, str(job_id)),
            )
            self._prune_terminal_for_actor_in_transaction(db, actor_id)
            updated = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
        return self._row_to_dict(updated) if updated is not None else None

    def reset_for_retry(self, actor_user_id: int, job_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM getlink_jobs WHERE id=? AND actor_user_id=?",
                (str(job_id), int(actor_user_id)),
            ).fetchone()
            if row is None:
                return None
            if str(row["status"]) not in ("failed", "cancelled"):
                raise ValueError("Hanya job gagal atau dibatalkan yang dapat dicoba ulang.")
            actor_id = int(row["actor_user_id"])
            payload = self._decrypt_payload(actor_id, str(job_id), bytes(row["payload_ciphertext"]))
            payload["final_url"] = None
            payload["last_log_line"] = "Menunggu antrean…"
            payload["error_message"] = None
            payload["error_log"] = None
            now = _utc_now()
            ciphertext = self._encrypt_payload(actor_id, str(job_id), payload)
            db.execute(
                "UPDATE getlink_jobs SET status='queued', payload_ciphertext=?, created_at=?, updated_at=?, finished_at=NULL "
                "WHERE id=?",
                (ciphertext, now, now, str(job_id)),
            )
            updated = db.execute("SELECT * FROM getlink_jobs WHERE id=?", (str(job_id),)).fetchone()
        return self._row_to_dict(updated) if updated is not None else None

    def delete_for_actor(self, actor_user_id: int, job_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM getlink_jobs WHERE id=? AND actor_user_id=?",
                (str(job_id), int(actor_user_id)),
            ).fetchone()
            if row is None:
                return None
            deleted = self._row_to_dict(row)
            db.execute(
                "DELETE FROM getlink_jobs WHERE id=? AND actor_user_id=?",
                (str(job_id), int(actor_user_id)),
            )
        return deleted
