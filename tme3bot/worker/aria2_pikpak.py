"""Worker-side managed Aria2 download queue for PikPak files and folders.

Credentials never enter the worker.  The worker receives a sanitized manifest
from Gateway, enforces PikPak CDN concurrency ceilings (max 2 active files per
account x split 8 = 16 connections), requests fresh signed CDN URLs on demand
from Gateway over mTLS, skips existing destination files without overwriting,
materializes 0-byte files directly on disk, and refreshes expired CDN links
(HTTP 401/403) while resuming partial downloads with ``continue=true``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from tme3bot.pikpak import (
    PIKPAK_DEFAULT_UA,
    PIKPAK_TASK_ACTIONS,
    sanitize_pikpak_component,
)
from tme3bot.workspace_permissions import ensure_workspace_permissions

LOGGER = logging.getLogger(__name__)

PIKPAK_MAX_ACTIVE_PER_ACCOUNT = 2
PIKPAK_SPLIT = 8
PIKPAK_MAX_CONN_PER_SERVER = 8
PIKPAK_MIN_SPLIT_SIZE = "4M"

_GID = re.compile(r"^[0-9a-fA-F]{16}$")
_EXPIRED_LINK_ERR = re.compile(r"\b(401|403)\b|status=40[13]|forbidden|unauthorized", re.I)

_IN_FLIGHT_STATUSES = ("queued", "active", "refreshing")
_ACTIVE_DEST_STATUSES = ("pending", "queued", "active", "paused", "refreshing", "captcha_blocked")
_VALID_CLEANUP_MODES = ("none", "staging_folder", "empty_folders_bottom_up")


class PikpakDownloadError(ValueError):
    """Validation or path-safety failure on a PikPak download request."""


class PikpakLinkBlockedError(RuntimeError):
    """PikPak demanded interactive captcha verification (must not be bypassed)."""

    def __init__(self, message: str, *, captcha_url: str = "") -> None:
        super().__init__(message)
        self.captcha_url = str(captcha_url or "").strip()


class PikpakLinkRejectedError(RuntimeError):
    """Definitive token rejection on Gateway while minting a PikPak download link."""


class PikpakLinkTransientError(RuntimeError):
    """Temporary Gateway/PikPak failure while minting a link (safe to retry)."""


class TeraBoxLinkRejectedError(RuntimeError):
    """Definitive TeraBox session/share error with a safe public message."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code if code in {
            "TERABOX_SESSION_INVALID", "TERABOX_SHARE_UNAVAILABLE",
            "TERABOX_SESSION_REQUIRED", "TERABOX_SHARE_PASSCODE_REQUIRED",
            "TERABOX_SHARE_PASSCODE_INVALID", "TERABOX_VERIFICATION_REQUIRED",
            "TERABOX_DOWNLOAD_CONTEXT_NOT_FOUND", "TERABOX_UPSTREAM_UNAVAILABLE",
            "YANDEX_DOWNLOAD_LIMIT", "YANDEX_SHARE_NOT_FOUND",
            "YANDEX_CONTEXT_NOT_FOUND", "YANDEX_FILE_NOT_FOUND",
            "YANDEX_HLS_CAPTCHA_REQUIRED", "YANDEX_HLS_UNAVAILABLE",
            "YANDEX_URL_INVALID", "YANDEX_UPSTREAM_ERROR",
        } else ("YANDEX_UPSTREAM_ERROR" if str(code or "").startswith("YANDEX_") else "TERABOX_UPSTREAM_UNAVAILABLE")
        self.safe_message = str(message or "Provider menolak permintaan unduhan.")[:240]
        super().__init__(self.safe_message)


class PikpakTrashBlockedError(PikpakLinkBlockedError):
    """PikPak demanded interactive captcha verification while moving items to Trash."""


class PikpakTrashRejectedError(RuntimeError):
    """Definitive token/scope rejection while moving PikPak items to Trash."""


class PikpakTrashTransientError(RuntimeError):
    """Temporary Gateway/PikPak failure while moving items to Trash (safe to retry)."""


def sanitize_relative_dir(relative_dir: str) -> list[str]:
    raw = str(relative_dir or "").replace("\\", "/")
    segments: list[str] = []
    for part in raw.split("/"):
        stripped = part.strip()
        if not stripped or stripped == ".":
            continue
        if stripped == "..":
            segments.append("_")
            continue
        segments.append(sanitize_pikpak_component(stripped, fallback="folder"))
    return segments


def _as_nonnegative_int(value: object) -> int:
    try:
        return max(0, int(str(value or "0")))
    except (TypeError, ValueError):
        return 0


class PikpakTaskStore:
    """SQLite state for managed PikPak Aria2 tasks on a worker."""

    def __init__(self, database: Path) -> None:
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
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
                CREATE TABLE IF NOT EXISTS aria2_pikpak_tasks (
                    task_key TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL DEFAULT '',
                    gid TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT 'pikpak',
                    file_id TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    relative_dir TEXT NOT NULL DEFAULT '',
                    destination TEXT NOT NULL,
                    expected_size INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    reason_code TEXT NOT NULL DEFAULT '',
                    reason_message TEXT NOT NULL DEFAULT '',
                    captcha_url TEXT NOT NULL DEFAULT '',
                    completed_length INTEGER NOT NULL DEFAULT 0,
                    total_length INTEGER NOT NULL DEFAULT 0,
                    download_speed INTEGER NOT NULL DEFAULT 0,
                    refresh_attempts INTEGER NOT NULL DEFAULT 0,
                    next_refresh_at REAL NOT NULL DEFAULT 0,
                    cleanup_status TEXT NOT NULL DEFAULT '',
                    cleanup_attempts INTEGER NOT NULL DEFAULT 0,
                    next_cleanup_at REAL NOT NULL DEFAULT 0,
                    cleanup_message TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_aria2_pikpak_gid
                    ON aria2_pikpak_tasks(gid);
                CREATE INDEX IF NOT EXISTS idx_aria2_pikpak_destination
                    ON aria2_pikpak_tasks(destination);
                CREATE INDEX IF NOT EXISTS idx_aria2_pikpak_account_status
                    ON aria2_pikpak_tasks(account_id, status);
                CREATE TABLE IF NOT EXISTS aria2_pikpak_batches (
                    batch_id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    target_dir TEXT NOT NULL,
                    cleanup_mode TEXT NOT NULL DEFAULT 'none',
                    cleanup_folder_ids TEXT NOT NULL DEFAULT '[]',
                    cleanup_status TEXT NOT NULL DEFAULT '',
                    cleanup_attempts INTEGER NOT NULL DEFAULT 0,
                    next_cleanup_at REAL NOT NULL DEFAULT 0,
                    cleanup_message TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            cols = {
                row["name"]
                for row in db.execute("PRAGMA table_info(aria2_pikpak_tasks)").fetchall()
            }
            if "batch_id" not in cols:
                db.execute(
                    "ALTER TABLE aria2_pikpak_tasks ADD COLUMN batch_id TEXT NOT NULL DEFAULT ''"
                )
            if "provider" not in cols:
                db.execute(
                    "ALTER TABLE aria2_pikpak_tasks ADD COLUMN provider TEXT NOT NULL DEFAULT 'pikpak'"
                )
            if "cleanup_status" not in cols:
                db.execute(
                    "ALTER TABLE aria2_pikpak_tasks ADD COLUMN cleanup_status TEXT NOT NULL DEFAULT ''"
                )
            if "cleanup_attempts" not in cols:
                db.execute(
                    "ALTER TABLE aria2_pikpak_tasks ADD COLUMN cleanup_attempts INTEGER NOT NULL DEFAULT 0"
                )
            if "next_cleanup_at" not in cols:
                db.execute(
                    "ALTER TABLE aria2_pikpak_tasks ADD COLUMN next_cleanup_at REAL NOT NULL DEFAULT 0"
                )
            if "cleanup_message" not in cols:
                db.execute(
                    "ALTER TABLE aria2_pikpak_tasks ADD COLUMN cleanup_message TEXT NOT NULL DEFAULT ''"
                )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_aria2_pikpak_batch "
                "ON aria2_pikpak_tasks(batch_id)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_aria2_pikpak_cleanup "
                "ON aria2_pikpak_tasks(cleanup_status, next_cleanup_at)"
            )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_key": str(row["task_key"]),
            "batch_id": str(row["batch_id"] or ""),
            "gid": str(row["gid"]),
            "account_id": str(row["account_id"]),
            "provider": str(row["provider"] or "pikpak"),
            "file_id": str(row["file_id"]),
            "file_name": str(row["file_name"]),
            "relative_dir": str(row["relative_dir"]),
            "destination": str(row["destination"]),
            "expected_size": int(row["expected_size"] or 0),
            "status": str(row["status"]),
            "reason_code": str(row["reason_code"]),
            "reason_message": str(row["reason_message"]),
            "captcha_url": str(row["captcha_url"]),
            "completed_length": int(row["completed_length"] or 0),
            "total_length": int(row["total_length"] or 0),
            "download_speed": int(row["download_speed"] or 0),
            "refresh_attempts": int(row["refresh_attempts"] or 0),
            "next_refresh_at": float(row["next_refresh_at"] or 0),
            "cleanup_status": str(row["cleanup_status"] or ""),
            "cleanup_attempts": int(row["cleanup_attempts"] or 0),
            "next_cleanup_at": float(row["next_cleanup_at"] or 0),
            "cleanup_message": str(row["cleanup_message"] or ""),
            "created_at": float(row["created_at"] or 0),
            "updated_at": float(row["updated_at"] or 0),
        }

    @staticmethod
    def _batch_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            folder_ids = json.loads(str(row["cleanup_folder_ids"] or "[]"))
            if not isinstance(folder_ids, list):
                folder_ids = []
        except (TypeError, ValueError):
            folder_ids = []
        return {
            "batch_id": str(row["batch_id"]),
            "account_id": str(row["account_id"]),
            "target_dir": str(row["target_dir"]),
            "cleanup_mode": str(row["cleanup_mode"] or "none"),
            "cleanup_folder_ids": [str(fid) for fid in folder_ids if str(fid).strip()],
            "cleanup_status": str(row["cleanup_status"] or ""),
            "cleanup_attempts": int(row["cleanup_attempts"] or 0),
            "next_cleanup_at": float(row["next_cleanup_at"] or 0),
            "cleanup_message": str(row["cleanup_message"] or ""),
            "created_at": float(row["created_at"] or 0),
            "updated_at": float(row["updated_at"] or 0),
        }

    def contains_gid(self, gid: str) -> bool:
        clean = str(gid or "").strip()
        if not clean:
            return False
        with self._db() as db:
            row = db.execute(
                "SELECT 1 FROM aria2_pikpak_tasks WHERE gid=? LIMIT 1", (clean,)
            ).fetchone()
        return row is not None

    def has_active_destination(self, destination: str) -> bool:
        placeholders = ",".join("?" for _ in _ACTIVE_DEST_STATUSES)
        with self._db() as db:
            row = db.execute(
                f"SELECT 1 FROM aria2_pikpak_tasks WHERE destination=? "
                f"AND status IN ({placeholders}) LIMIT 1",
                (destination, *_ACTIVE_DEST_STATUSES),
            ).fetchone()
        return row is not None

    def insert(self, record: dict[str, Any]) -> dict[str, Any]:
        now = float(record.get("created_at") or time.time())
        task_key = str(record.get("task_key") or uuid.uuid4().hex)
        with self._db() as db:
            db.execute(
                """
                INSERT INTO aria2_pikpak_tasks(
                    task_key, batch_id, gid, account_id, provider, file_id, file_name, relative_dir,
                    destination, expected_size, status, reason_code, reason_message,
                    captcha_url, completed_length, total_length, download_speed,
                    refresh_attempts, next_refresh_at,
                    cleanup_status, cleanup_attempts, next_cleanup_at, cleanup_message,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    task_key,
                    str(record.get("batch_id") or ""),
                    str(record.get("gid") or ""),
                    str(record["account_id"]),
                    str(record.get("provider") or "pikpak"),
                    str(record["file_id"]),
                    str(record["file_name"]),
                    str(record.get("relative_dir") or ""),
                    str(record["destination"]),
                    int(record.get("expected_size") or 0),
                    str(record["status"]),
                    str(record.get("reason_code") or ""),
                    str(record.get("reason_message") or ""),
                    str(record.get("captcha_url") or ""),
                    int(record.get("completed_length") or 0),
                    int(record.get("total_length") or record.get("expected_size") or 0),
                    int(record.get("download_speed") or 0),
                    int(record.get("refresh_attempts") or 0),
                    float(record.get("next_refresh_at") or 0),
                    str(record.get("cleanup_status") or ""),
                    int(record.get("cleanup_attempts") or 0),
                    float(record.get("next_cleanup_at") or 0),
                    str(record.get("cleanup_message") or ""),
                    now,
                    now,
                ),
            )
            row = db.execute(
                "SELECT * FROM aria2_pikpak_tasks WHERE task_key=?", (task_key,)
            ).fetchone()
        assert row is not None
        return self._row_to_dict(row)

    def get(self, task_key: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM aria2_pikpak_tasks WHERE task_key=? OR gid=? LIMIT 1",
                (task_key, task_key),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def update(self, task_key: str, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get(task_key)
        allowed = {
            "gid",
            "destination",
            "file_name",
            "status",
            "reason_code",
            "reason_message",
            "captcha_url",
            "completed_length",
            "total_length",
            "download_speed",
            "refresh_attempts",
            "next_refresh_at",
            "cleanup_status",
            "cleanup_attempts",
            "next_cleanup_at",
            "cleanup_message",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        updates["updated_at"] = time.time()
        clauses = ", ".join(f"{col}=?" for col in updates)
        params = list(updates.values()) + [task_key]
        with self._db() as db:
            db.execute(f"UPDATE aria2_pikpak_tasks SET {clauses} WHERE task_key=?", params)
            row = db.execute(
                "SELECT * FROM aria2_pikpak_tasks WHERE task_key=?", (task_key,)
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def list_tasks(self, *, limit: int = 200) -> list[dict[str, Any]]:
        # Unfinished tasks are always returned in full: a large pending backlog
        # must never push the running tasks (older rows) out of the window.
        terminal = ("complete", "error", "cancelled")
        placeholders = ",".join("?" for _ in terminal)
        with self._db() as db:
            live_rows = db.execute(
                "SELECT * FROM aria2_pikpak_tasks "
                f"WHERE status NOT IN ({placeholders}) ORDER BY created_at DESC",
                terminal,
            ).fetchall()
            done_rows = db.execute(
                "SELECT * FROM aria2_pikpak_tasks "
                f"WHERE status IN ({placeholders}) ORDER BY created_at DESC LIMIT ?",
                (*terminal, max(1, min(int(limit), 500))),
            ).fetchall()
        rows = sorted(
            [*live_rows, *done_rows], key=lambda row: row["created_at"], reverse=True
        )
        return [self._row_to_dict(row) for row in rows]

    def list_all_tasks(self) -> list[dict[str, Any]]:
        """Return all stored PikPak tasks ordered newest-first for batch grouping."""
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM aria2_pikpak_tasks ORDER BY created_at DESC"
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def list_by_batch(self, batch_id: str) -> list[dict[str, Any]]:
        """Return all tasks belonging to a specific batch_id."""
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM aria2_pikpak_tasks WHERE batch_id=? ORDER BY created_at DESC",
                (str(batch_id or ""),),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def list_by_status(self, statuses: tuple[str, ...]) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in statuses)
        with self._db() as db:
            rows = db.execute(
                f"SELECT * FROM aria2_pikpak_tasks WHERE status IN ({placeholders}) "
                "ORDER BY created_at ASC",
                statuses,
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def list_pending_cleanup_tasks(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM aria2_pikpak_tasks WHERE cleanup_status='pending' "
                "ORDER BY created_at ASC"
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def upsert_batch(self, record: dict[str, Any]) -> dict[str, Any]:
        batch_id = str(record["batch_id"])
        now = float(record.get("created_at") or time.time())
        folder_ids = json.dumps(list(record.get("cleanup_folder_ids") or []))
        with self._db() as db:
            db.execute(
                """
                INSERT INTO aria2_pikpak_batches(
                    batch_id, account_id, target_dir, cleanup_mode, cleanup_folder_ids,
                    cleanup_status, cleanup_attempts, next_cleanup_at, cleanup_message,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(batch_id) DO UPDATE SET
                    account_id=excluded.account_id,
                    target_dir=excluded.target_dir,
                    cleanup_mode=excluded.cleanup_mode,
                    cleanup_folder_ids=excluded.cleanup_folder_ids,
                    cleanup_status=excluded.cleanup_status,
                    cleanup_attempts=excluded.cleanup_attempts,
                    next_cleanup_at=excluded.next_cleanup_at,
                    cleanup_message=excluded.cleanup_message,
                    updated_at=excluded.updated_at
                """,
                (
                    batch_id,
                    str(record["account_id"]),
                    str(record["target_dir"]),
                    str(record.get("cleanup_mode") or "none"),
                    folder_ids,
                    str(record.get("cleanup_status") or ""),
                    int(record.get("cleanup_attempts") or 0),
                    float(record.get("next_cleanup_at") or 0),
                    str(record.get("cleanup_message") or ""),
                    now,
                    now,
                ),
            )
            row = db.execute(
                "SELECT * FROM aria2_pikpak_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        assert row is not None
        return self._batch_row_to_dict(row)

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM aria2_pikpak_batches WHERE batch_id=? LIMIT 1",
                (str(batch_id or ""),),
            ).fetchone()
        return self._batch_row_to_dict(row) if row else None

    def update_batch(self, batch_id: str, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_batch(batch_id)
        allowed = {
            "cleanup_status",
            "cleanup_attempts",
            "next_cleanup_at",
            "cleanup_message",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        updates["updated_at"] = time.time()
        clauses = ", ".join(f"{col}=?" for col in updates)
        params = list(updates.values()) + [str(batch_id)]
        with self._db() as db:
            db.execute(f"UPDATE aria2_pikpak_batches SET {clauses} WHERE batch_id=?", params)
            row = db.execute(
                "SELECT * FROM aria2_pikpak_batches WHERE batch_id=?", (str(batch_id),)
            ).fetchone()
        return self._batch_row_to_dict(row) if row else None

    def list_pending_cleanup_batches(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM aria2_pikpak_batches WHERE cleanup_status='pending' "
                "ORDER BY created_at ASC"
            ).fetchall()
        return [self._batch_row_to_dict(row) for row in rows]

    def list_all_batches(self) -> dict[str, dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM aria2_pikpak_batches ORDER BY created_at DESC"
            ).fetchall()
        return {str(row["batch_id"]): self._batch_row_to_dict(row) for row in rows}

    def count_in_flight(self, account_id: str) -> int:
        placeholders = ",".join("?" for _ in _IN_FLIGHT_STATUSES)
        with self._db() as db:
            row = db.execute(
                f"SELECT COUNT(*) AS n FROM aria2_pikpak_tasks "
                f"WHERE account_id=? AND status IN ({placeholders})",
                (account_id, *_IN_FLIGHT_STATUSES),
            ).fetchone()
        return int(row["n"] or 0) if row else 0


class Aria2PikpakDownloads:
    """Managed PikPak download queue backed by Aria2 and Gateway link minting."""

    def __init__(
        self,
        *,
        workspace_root: Path | str,
        state_root: Path | str,
        rpc: Callable[..., Any],
        link_provider: Callable[[str, str], dict[str, Any]] | None = None,
        terabox_link_provider: Callable[[str, str], dict[str, Any]] | None = None,
        yandex_link_provider: Callable[[str, str], dict[str, Any]] | None = None,
        terabox_cookie_add: Callable[[str, dict[str, Any], str], Any] | None = None,
        tor_proxy_url: Callable[[], str | None] | None = None,
        yandex_hls_runner: Any = None,
        trash_provider: Callable[[str, list[str], bool], dict[str, Any]] | None = None,
        clock: Callable[[], float] = time.time,
        max_active_per_account: int = PIKPAK_MAX_ACTIVE_PER_ACCOUNT,
    ) -> None:
        self.workspace_root = Path(workspace_root)
        self.state_root = Path(state_root)
        self.rpc = rpc
        self.link_provider = link_provider
        self.terabox_link_provider = terabox_link_provider
        self.yandex_link_provider = yandex_link_provider
        self.terabox_cookie_add = terabox_cookie_add
        self.tor_proxy_url = tor_proxy_url
        self.trash_provider = trash_provider
        self.clock = clock
        self.max_active_per_account = max(1, int(max_active_per_account))
        self.store = PikpakTaskStore(self.state_root / "aria2-pikpak-tasks.sqlite3")
        self._tick_lock = threading.RLock()
        self._yandex_hls_meta: dict[str, dict[str, Any]] = {}
        self._yandex_hls_runner = yandex_hls_runner

    def _get_yandex_hls_runner(self):
        if self._yandex_hls_runner is None:
            from tme3bot.worker.yandex_hls import YandexHlsFallbackRunner

            self._yandex_hls_runner = YandexHlsFallbackRunner(
                tor_proxy_url=self.tor_proxy_url,
                on_update=self._on_yandex_hls_update,
                workspace_root=self.workspace_root,
            )
        return self._yandex_hls_runner

    def _on_yandex_hls_update(self, task_key: str, fields: dict[str, Any]) -> None:
        with self._tick_lock:
            self.store.update(task_key, **fields)
            if fields.get("status") in {"complete", "error", "cancelled"}:
                self._yandex_hls_meta.pop(task_key, None)

    def is_pikpak_task(self, gid: str) -> bool:
        return self.store.contains_gid(gid)

    def _workspace_base_dir(self, raw_directory: object) -> Path:
        raw = str(raw_directory or "").strip()
        if not raw:
            raise PikpakDownloadError("Folder tujuan Workspace wajib dipilih.")
        if "\\" in raw or any(ord(ch) < 32 for ch in raw):
            raise PikpakDownloadError("Folder tujuan Workspace tidak valid.")
        raw_parts = [part for part in raw.split("/") if part and part != "."]
        if ".." in raw_parts:
            raise PikpakDownloadError("Folder tujuan Workspace tidak boleh mengandung '..'.")
        workspace = self.workspace_root.resolve(strict=True)
        raw_root = self.workspace_root
        candidate = Path(raw)
        if candidate.is_absolute():
            ws_parts = workspace.parts
            raw_ws_parts = raw_root.parts
            cand_parts = candidate.parts
            if len(cand_parts) >= len(ws_parts) and cand_parts[: len(ws_parts)] == ws_parts:
                segments = list(cand_parts[len(ws_parts) :])
            elif len(cand_parts) >= len(raw_ws_parts) and cand_parts[: len(raw_ws_parts)] == raw_ws_parts:
                segments = list(cand_parts[len(raw_ws_parts) :])
            elif raw == "/workspace" or raw.startswith("/workspace/"):
                segments = [part for part in raw[len("/workspace") :].split("/") if part and part != "."]
            else:
                raise PikpakDownloadError("Folder tujuan harus berada di dalam Workspace.")
        else:
            segments = raw_parts

        if segments and segments[0] == "tme3bot":
            raise PikpakDownloadError("Folder sistem /workspace/tme3bot tidak dapat dipakai sebagai tujuan unduhan.")

        current = workspace
        for segment in segments:
            if segment in {"", ".", ".."}:
                raise PikpakDownloadError("Folder tujuan Workspace tidak valid.")
            step = current / segment
            if step.is_symlink():
                raise PikpakDownloadError("Folder tujuan tidak boleh berupa symlink.")
            try:
                step.mkdir(mode=0o755, exist_ok=True)
                resolved = step.resolve(strict=True)
                resolved.relative_to(workspace)
            except (OSError, ValueError) as exc:
                raise PikpakDownloadError("Folder tujuan harus berada di dalam Workspace.") from exc
            if not resolved.is_dir():
                raise PikpakDownloadError("Path folder tujuan bertabrakan dengan file.")
            current = resolved
        ensure_workspace_permissions(current, workspace_root=workspace, recursive=False)
        return current

    def _resolve_target_subdir(self, base_dir: Path, relative_dir: str) -> tuple[Path, str]:
        workspace = self.workspace_root.resolve(strict=True)
        segments = sanitize_relative_dir(relative_dir)
        current = base_dir
        for segment in segments:
            candidate = current / segment
            if candidate.is_symlink():
                raise PikpakDownloadError("Subfolder tujuan tidak boleh berupa symlink.")
            candidate.mkdir(mode=0o755, exist_ok=True)
            resolved = candidate.resolve(strict=True)
            try:
                resolved.relative_to(workspace)
                resolved.relative_to(base_dir)
            except ValueError as exc:
                raise PikpakDownloadError("Subfolder tujuan keluar dari Workspace.") from exc
            if not resolved.is_dir():
                raise PikpakDownloadError("Path subfolder tujuan bertabrakan dengan file.")
            current = resolved
        ensure_workspace_permissions(current, workspace_root=workspace, recursive=False)
        return current, "/".join(segments)

    def _insert_skipped(
        self,
        *,
        batch_id: str = "",
        provider: str = "pikpak",
        account_id: str,
        file_id: str,
        file_name: str,
        relative_dir: str,
        destination: Path,
        size: int,
    ) -> dict[str, Any]:
        record = self.store.insert(
            {
                "batch_id": batch_id,
                "provider": provider,
                "account_id": account_id,
                "file_id": file_id,
                "file_name": file_name,
                "relative_dir": relative_dir,
                "destination": str(destination),
                "expected_size": size,
                "status": "skipped",
                "reason_code": "FILE_EXISTS",
                "reason_message": "File tujuan sudah ada; dilewati tanpa menimpa.",
                "total_length": size,
                "cleanup_status": "pending" if provider == "pikpak" else "",
                "created_at": self.clock(),
            }
        )
        return self._public_task(record)

    def _schedule_transient_retry(
        self, task: dict[str, Any], *, is_refresh: bool, message: str
    ) -> None:
        attempts = int(task["refresh_attempts"]) + 1
        delay = min(300.0, float(5 * (2 ** min(attempts - 1, 6))))
        self.store.update(
            task["task_key"],
            status="refreshing" if is_refresh else "pending",
            reason_code=("TERABOX_LINK_RETRYING" if task.get("provider") == "terabox" else "PIKPAK_LINK_RETRYING"),
            reason_message=message,
            refresh_attempts=attempts,
            next_refresh_at=self.clock() + delay,
            download_speed=0,
        )

    def _resolve_destination_for_enqueue(
        self, target_dir: Path, file_name: str, size: int
    ) -> tuple[Path, str, bool]:
        destination = target_dir / file_name
        if destination.parent.resolve(strict=True) != target_dir.resolve(strict=True):
            raise PikpakDownloadError("Nama file tujuan tidak valid.")
        has_active = self.store.has_active_destination(str(destination))
        if not has_active and not destination.is_symlink() and destination.is_file():
            try:
                if destination.stat().st_size == size:
                    return destination, file_name, True
            except OSError:
                pass
        if not destination.exists() and not destination.is_symlink() and not has_active:
            return destination, file_name, False
        stem = Path(file_name).stem
        suffix = Path(file_name).suffix
        counter = 1
        while True:
            candidate_name = f"{stem} ({counter}){suffix}"
            candidate = target_dir / candidate_name
            if (
                not candidate.exists()
                and not candidate.is_symlink()
                and not self.store.has_active_destination(str(candidate))
            ):
                return candidate, candidate_name, False
            counter += 1

    def enqueue(self, payload: object) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise PikpakDownloadError("Format permintaan Unduhan PikPak tidak valid.")
        provider = str(payload.get("provider") or "pikpak").strip().lower()
        if provider not in {"pikpak", "terabox", "yandex"}:
            raise PikpakDownloadError("Provider unduhan tidak didukung.")
        account_id = str(
            payload.get("account_id")
            or (provider if provider in {"terabox", "yandex"} else "")
        ).strip()
        if not account_id:
            raise PikpakDownloadError("ID akun PikPak wajib diisi.")
        if provider in {"terabox", "yandex"} and not re.fullmatch(r"[a-f0-9]{32}", str(payload.get("batch_id") or "")):
            raise PikpakDownloadError(f"Batch unduhan {provider} tidak valid.")
        items = payload.get("items")
        if items is None:
            items = []
        if not isinstance(items, list):
            raise PikpakDownloadError("Daftar item Unduhan PikPak tidak valid.")
        raw_empty_dirs = payload.get("empty_dirs") or []
        if not isinstance(raw_empty_dirs, list):
            raise PikpakDownloadError("Daftar folder kosong tidak valid.")
        clean_empty_dirs = [str(d).strip() for d in raw_empty_dirs if isinstance(d, str) and d.strip()]
        if not items and not clean_empty_dirs:
            raise PikpakDownloadError("Minimal satu item wajib dipilih untuk diunduh.")
        base_dir = self._workspace_base_dir(payload.get("directory"))
        batch_id = str(payload.get("batch_id") or "").strip() or uuid.uuid4().hex
        cleanup_mode = str(payload.get("cleanup_mode") or "none").strip() or "none"
        if cleanup_mode not in _VALID_CLEANUP_MODES:
            raise PikpakDownloadError("Mode cleanup PikPak tidak valid.")
        raw_folder_ids = payload.get("cleanup_folder_ids") or []
        if not isinstance(raw_folder_ids, list):
            raise PikpakDownloadError("Daftar ID folder cleanup PikPak tidak valid.")
        cleanup_folder_ids: list[str] = []
        seen_folder_ids: set[str] = set()
        for fid in raw_folder_ids:
            clean_fid = str(fid or "").strip()
            if clean_fid and clean_fid not in seen_folder_ids:
                seen_folder_ids.add(clean_fid)
                cleanup_folder_ids.append(clean_fid)
        batch_cleanup_status = (
            "pending" if cleanup_mode != "none" and cleanup_folder_ids else ""
        )

        # Create explicit empty directories from recursive folder walk if supplied.
        created_dirs: list[str] = []
        for empty_rel in clean_empty_dirs:
            created_path, _ = self._resolve_target_subdir(base_dir, empty_rel)
            created_dirs.append(str(created_path))

        recorded_keys: list[str] = []
        with self._tick_lock:
            now = self.clock()
            self.store.upsert_batch(
                {
                    "batch_id": batch_id,
                    "account_id": account_id,
                    "target_dir": str(base_dir),
                    "cleanup_mode": cleanup_mode,
                    "cleanup_folder_ids": cleanup_folder_ids,
                    "cleanup_status": batch_cleanup_status,
                    "created_at": now,
                }
            )
            has_immediate_work = bool(batch_cleanup_status == "pending")
            for raw_item in items:
                if not isinstance(raw_item, dict):
                    continue
                file_id = str(raw_item.get("file_id") or "").strip()
                raw_name = str(raw_item.get("file_name") or "").strip()
                if not file_id or not raw_name:
                    raise PikpakDownloadError("Item unduhan PikPak tidak lengkap.")
                file_name = sanitize_pikpak_component(raw_name)
                rel_raw = str(raw_item.get("relative_dir") or "")
                size = _as_nonnegative_int(raw_item.get("size"))

                target_dir, clean_rel = self._resolve_target_subdir(base_dir, rel_raw)
                destination, file_name, should_skip = self._resolve_destination_for_enqueue(
                    target_dir, file_name, size
                )
                if should_skip:
                    skipped = self._insert_skipped(
                        batch_id=batch_id,
                        provider=provider,
                        account_id=account_id,
                        file_id=file_id,
                        file_name=file_name,
                        relative_dir=clean_rel,
                        destination=destination,
                        size=size,
                    )
                    recorded_keys.append(skipped["task_key"])
                    has_immediate_work = True
                    continue

                if size == 0:
                    try:
                        with open(destination, "xb"):
                            pass
                    except FileExistsError:
                        skipped = self._insert_skipped(
                            batch_id=batch_id,
                            provider=provider,
                            account_id=account_id,
                            file_id=file_id,
                            file_name=file_name,
                            relative_dir=clean_rel,
                            destination=destination,
                            size=0,
                        )
                        recorded_keys.append(skipped["task_key"])
                        has_immediate_work = True
                        continue
                    record = self.store.insert(
                        {
                            "batch_id": batch_id,
                            "provider": provider,
                            "account_id": account_id,
                            "file_id": file_id,
                            "file_name": file_name,
                            "relative_dir": clean_rel,
                            "destination": str(destination),
                            "expected_size": 0,
                            "status": "complete",
                            "reason_code": "ZERO_BYTE_CREATED",
                            "reason_message": "File 0-byte dibuat langsung di disk.",
                            "completed_length": 0,
                            "total_length": 0,
                            "cleanup_status": "pending" if provider == "pikpak" else "",
                            "created_at": self.clock(),
                        }
                    )
                    recorded_keys.append(record["task_key"])
                    has_immediate_work = True
                    continue

                record = self.store.insert(
                    {
                        "batch_id": batch_id,
                        "provider": provider,
                        "account_id": account_id,
                        "file_id": file_id,
                        "file_name": file_name,
                        "relative_dir": clean_rel,
                        "destination": str(destination),
                        "expected_size": size,
                        "status": "pending",
                        "total_length": size,
                        "created_at": self.clock(),
                    }
                )
                recorded_keys.append(record["task_key"])
                has_immediate_work = True

            # Immediately dispatch up to the per-account concurrency ceiling and run cleanups.
            if has_immediate_work:
                self.tick()

        results: list[dict[str, Any]] = []
        for task_key in recorded_keys:
            refreshed = self.store.get(task_key)
            if refreshed is not None:
                results.append(self._public_task(refreshed))
        return {"batch_id": batch_id, "items": results, "created_dirs": created_dirs}

    def tick(self) -> None:
        with self._tick_lock:
            self._sync_live_tasks()
            self._process_refreshing_tasks()
            self._dispatch_pending_tasks()
            self._process_file_cleanups()
            self._process_batch_folder_cleanups()

    def _sync_live_tasks(self) -> None:
        live = self.store.list_by_status(("queued", "active", "paused"))
        for task in live:
            gid = task["gid"]
            if not gid:
                # Recover Yandex HLS tasks stranded in 'active' after a worker restart.
                if (
                    task.get("provider") == "yandex"
                    and task.get("status") == "active"
                    and (
                        self._yandex_hls_runner is None
                        or not self._yandex_hls_runner.is_managed(task["task_key"])
                    )
                ):
                    self.store.update(
                        task["task_key"],
                        status="pending",
                        download_speed=0,
                        next_refresh_at=0,
                    )
                continue
            try:
                info = self.rpc("tellStatus", gid)
            except Exception:
                continue
            if not isinstance(info, dict):
                continue
            aria_status = str(info.get("status") or "").lower()
            completed = _as_nonnegative_int(info.get("completedLength"))
            total = _as_nonnegative_int(info.get("totalLength")) or task["expected_size"]
            speed = _as_nonnegative_int(info.get("downloadSpeed"))
            if aria_status == "complete":
                self._yandex_hls_meta.pop(task["task_key"], None)
                fields: dict[str, Any] = {
                    "status": "complete",
                    "completed_length": total or completed,
                    "total_length": total,
                    "download_speed": 0,
                    "reason_code": "",
                    "reason_message": "",
                }
                if task.get("provider") == "pikpak" and not task.get("cleanup_status"):
                    fields["cleanup_status"] = "pending"
                self.store.update(task["task_key"], **fields)
            elif aria_status == "active":
                self.store.update(
                    task["task_key"],
                    status="active",
                    completed_length=completed,
                    total_length=total,
                    download_speed=speed,
                )
            elif aria_status == "waiting":
                self.store.update(
                    task["task_key"],
                    status="queued",
                    completed_length=completed,
                    total_length=total,
                    download_speed=0,
                )
            elif aria_status == "paused":
                self.store.update(
                    task["task_key"],
                    status="paused",
                    completed_length=completed,
                    total_length=total,
                    download_speed=0,
                )
            elif aria_status == "removed":
                self._yandex_hls_meta.pop(task["task_key"], None)
                self.store.update(
                    task["task_key"],
                    status="cancelled",
                    download_speed=0,
                )
            elif aria_status == "error":
                error_code = str(info.get("errorCode") or "")
                error_msg = str(info.get("errorMessage") or "")
                provider = str(task.get("provider") or "pikpak")
                if provider == "yandex":
                    hls_meta = self._yandex_hls_meta.get(task["task_key"])
                    if hls_meta is None and self.yandex_link_provider is not None:
                        try:
                            refreshed_link = self.yandex_link_provider(task["batch_id"], task["file_id"])
                            if isinstance(refreshed_link, dict):
                                hls_meta = {
                                    "share_url": str(refreshed_link.get("share_url") or ""),
                                    "file_path": str(refreshed_link.get("file_path") or ""),
                                    "is_video": bool(refreshed_link.get("is_video")),
                                    "optional_cookie": str(refreshed_link.get("optional_cookie") or ""),
                                }
                        except Exception:
                            hls_meta = None
                    if hls_meta and hls_meta.get("is_video"):
                        try:
                            self.rpc("forceRemove", gid)
                        except Exception:
                            pass
                        try:
                            self.rpc("removeDownloadResult", gid)
                        except Exception:
                            pass
                        dest_path = Path(task["destination"])
                        try:
                            dest_path.unlink(missing_ok=True)
                            Path(f"{dest_path}.aria2").unlink(missing_ok=True)
                        except Exception:
                            pass
                        self._yandex_hls_meta.pop(task["task_key"], None)
                        self.store.update(task["task_key"], gid="", download_speed=0)
                        self._get_yandex_hls_runner().enqueue(
                            task_key=task["task_key"],
                            share_url=str(hls_meta.get("share_url") or ""),
                            file_path=str(hls_meta.get("file_path") or ""),
                            destination=dest_path,
                            optional_cookie=str(hls_meta.get("optional_cookie") or ""),
                        )
                        continue
                if self._is_expired_link_error(error_code, error_msg):
                    self.store.update(
                        task["task_key"],
                        status="refreshing",
                        completed_length=completed,
                        total_length=total,
                        download_speed=0,
                        reason_code=(
                            "TERABOX_LINK_REFRESH_PENDING"
                            if provider == "terabox"
                            else ("YANDEX_LINK_REFRESH_PENDING" if provider == "yandex" else "PIKPAK_LINK_REFRESH_PENDING")
                        ),
                        reason_message=(
                            "Link TeraBox kedaluwarsa; meminta link segar dari Gateway…"
                            if provider == "terabox"
                            else (
                                "Link Yandex Disk kedaluwarsa; meminta link segar dari Gateway…"
                                if provider == "yandex"
                                else "Link unduh kedaluwarsa; meminta link segar dari Gateway…"
                            )
                        ),
                        next_refresh_at=0,
                    )
                else:
                    self._yandex_hls_meta.pop(task["task_key"], None)
                    self.store.update(
                        task["task_key"],
                        status="error",
                        completed_length=completed,
                        total_length=total,
                        download_speed=0,
                        reason_code=f"ARIA2_ERROR_{error_code}" if error_code else "ARIA2_ERROR",
                        reason_message=(
                            "Unduhan TeraBox terhenti karena error."
                            if provider == "terabox"
                            else (
                                "Unduhan Yandex Disk terhenti karena error."
                                if provider == "yandex"
                                else "Unduhan PikPak terhenti karena error."
                            )
                        ),
                    )

    @staticmethod
    def _is_expired_link_error(error_code: str, error_message: str) -> bool:
        return error_code == "24" or bool(_EXPIRED_LINK_ERR.search(error_message or ""))

    def _has_link_provider(self, provider: str) -> bool:
        if provider == "terabox":
            return self.terabox_link_provider is not None
        if provider == "yandex":
            return self.yandex_link_provider is not None
        return self.link_provider is not None

    def _process_refreshing_tasks(self) -> None:
        now = self.clock()
        for task in self.store.list_by_status(("refreshing",)):
            if task["next_refresh_at"] > now:
                continue
            if not self._has_link_provider(str(task.get("provider") or "pikpak")):
                continue
            self._mint_and_start(task, is_refresh=True)

    def _dispatch_pending_tasks(self) -> None:
        now = self.clock()
        pending = self.store.list_by_status(("pending",))
        for task in pending:
            if task["next_refresh_at"] > now:
                continue
            if not self._has_link_provider(str(task.get("provider") or "pikpak")):
                continue
            if self.store.count_in_flight(task["account_id"]) >= self.max_active_per_account:
                continue
            self._mint_and_start(task, is_refresh=False)

    def _process_file_cleanups(self) -> None:
        if self.trash_provider is None:
            return
        now = self.clock()
        for task in self.store.list_pending_cleanup_tasks():
            if task["next_cleanup_at"] > now:
                continue
            try:
                self.trash_provider(task["account_id"], [task["file_id"]], False)
            except PikpakTrashBlockedError as exc:
                updates: dict[str, Any] = {
                    "cleanup_status": "captcha_blocked",
                    "cleanup_message": str(exc)
                    or "PikPak meminta verifikasi captcha saat memindahkan file ke Trash.",
                }
                if exc.captcha_url and not task.get("captcha_url"):
                    updates["captcha_url"] = exc.captcha_url
                self.store.update(task["task_key"], **updates)
            except PikpakTrashRejectedError as exc:
                self.store.update(
                    task["task_key"],
                    cleanup_status="error",
                    cleanup_message=str(exc)
                    or "Gagal memindahkan file ke Trash PikPak: izin atau token ditolak.",
                )
            except PikpakTrashTransientError as exc:
                attempts = int(task["cleanup_attempts"]) + 1
                delay = min(300.0, float(5 * (2 ** min(attempts - 1, 6))))
                self.store.update(
                    task["task_key"],
                    cleanup_status="pending",
                    cleanup_attempts=attempts,
                    next_cleanup_at=now + delay,
                    cleanup_message=str(exc)
                    or "Gagal sementara memindahkan file ke Trash PikPak; mencoba ulang…",
                )
            except Exception:
                attempts = int(task["cleanup_attempts"]) + 1
                delay = min(300.0, float(5 * (2 ** min(attempts - 1, 6))))
                self.store.update(
                    task["task_key"],
                    cleanup_status="pending",
                    cleanup_attempts=attempts,
                    next_cleanup_at=now + delay,
                    cleanup_message="Gagal sementara menghubungi Gateway untuk menghapus file PikPak.",
                )
            else:
                self.store.update(
                    task["task_key"],
                    cleanup_status="done",
                    cleanup_attempts=0,
                    next_cleanup_at=0.0,
                    cleanup_message="",
                )

    def _process_batch_folder_cleanups(self) -> None:
        if self.trash_provider is None:
            return
        now = self.clock()
        for batch in self.store.list_pending_cleanup_batches():
            if batch["next_cleanup_at"] > now:
                continue
            folder_ids = list(batch.get("cleanup_folder_ids") or [])
            cleanup_mode = str(batch.get("cleanup_mode") or "none")
            if not folder_ids or cleanup_mode == "none":
                self.store.update_batch(
                    batch["batch_id"],
                    cleanup_status="done",
                    cleanup_attempts=0,
                    next_cleanup_at=0.0,
                    cleanup_message="",
                )
                continue
            rows = self.store.list_by_batch(batch["batch_id"])
            if any(
                row["status"] not in {"complete", "skipped", "cancelled"}
                for row in rows
            ):
                continue
            if any(row["status"] == "cancelled" for row in rows):
                self.store.update_batch(
                    batch["batch_id"],
                    cleanup_status="skipped",
                    cleanup_attempts=0,
                    next_cleanup_at=0.0,
                    cleanup_message="",
                )
                continue
            if any(row.get("cleanup_status") != "done" for row in rows):
                continue
            only_if_empty = cleanup_mode == "empty_folders_bottom_up"
            try:
                self.trash_provider(batch["account_id"], folder_ids, only_if_empty)
            except PikpakTrashBlockedError as exc:
                self.store.update_batch(
                    batch["batch_id"],
                    cleanup_status="captcha_blocked",
                    cleanup_message=str(exc)
                    or "PikPak meminta verifikasi captcha saat membersihkan folder sumber.",
                )
            except PikpakTrashRejectedError as exc:
                self.store.update_batch(
                    batch["batch_id"],
                    cleanup_status="error",
                    cleanup_message=str(exc)
                    or "Gagal memindahkan folder ke Trash PikPak: izin atau token ditolak.",
                )
            except PikpakTrashTransientError as exc:
                attempts = int(batch["cleanup_attempts"]) + 1
                delay = min(300.0, float(5 * (2 ** min(attempts - 1, 6))))
                self.store.update_batch(
                    batch["batch_id"],
                    cleanup_status="pending",
                    cleanup_attempts=attempts,
                    next_cleanup_at=now + delay,
                    cleanup_message=str(exc)
                    or "Gagal sementara membersihkan folder di PikPak; mencoba ulang…",
                )
            except Exception:
                attempts = int(batch["cleanup_attempts"]) + 1
                delay = min(300.0, float(5 * (2 ** min(attempts - 1, 6))))
                self.store.update_batch(
                    batch["batch_id"],
                    cleanup_status="pending",
                    cleanup_attempts=attempts,
                    next_cleanup_at=now + delay,
                    cleanup_message="Gagal sementara menghubungi Gateway untuk membersihkan folder PikPak.",
                )
            else:
                self.store.update_batch(
                    batch["batch_id"],
                    cleanup_status="done",
                    cleanup_attempts=0,
                    next_cleanup_at=0.0,
                    cleanup_message="",
                )

    def _mint_and_start(self, task: dict[str, Any], *, is_refresh: bool) -> None:
        is_terabox = task.get("provider") == "terabox"
        is_yandex = task.get("provider") == "yandex"
        try:
            if is_terabox:
                if self.terabox_link_provider is None:
                    raise PikpakLinkTransientError("Gateway TeraBox belum dapat membuat link unduh.")
                link_info = self.terabox_link_provider(task["batch_id"], task["file_id"])
            elif is_yandex:
                if self.yandex_link_provider is None:
                    raise PikpakLinkTransientError("Gateway Yandex Disk belum dapat membuat link unduh.")
                link_info = self.yandex_link_provider(task["batch_id"], task["file_id"])
            else:
                if self.link_provider is None:
                    raise PikpakLinkTransientError("Gateway PikPak belum dapat membuat link unduh.")
                link_info = self.link_provider(task["account_id"], task["file_id"])
        except PikpakLinkBlockedError as exc:
            self.store.update(
                task["task_key"],
                status="captcha_blocked",
                reason_code="PIKPAK_CAPTCHA_REQUIRED",
                reason_message=str(exc)
                or "PikPak meminta verifikasi captcha; tugas ditahan tanpa dilewati.",
                captcha_url=exc.captcha_url,
                download_speed=0,
            )
            return
        except PikpakLinkRejectedError as exc:
            self.store.update(
                task["task_key"],
                status="error",
                reason_code=("TERABOX_SESSION_INVALID" if is_terabox else "PIKPAK_TOKEN_REJECTED"),
                reason_message=(
                    str(exc) or "Cookie TeraBox ditolak; ganti sesi TeraBox."
                    if is_terabox
                    else str(exc) or "Token akun PikPak ditolak; perbarui token."
                ),
                download_speed=0,
            )
            return
        except TeraBoxLinkRejectedError as exc:
            self.store.update(
                task["task_key"],
                status="error",
                reason_code=exc.code,
                reason_message=exc.safe_message,
                download_speed=0,
            )
            return
        except PikpakLinkTransientError as exc:
            self._schedule_transient_retry(
                task,
                is_refresh=is_refresh,
                message=str(exc) or (
                    "Gagal sementara meminta link TeraBox; mencoba ulang…"
                    if is_terabox
                    else (
                        "Gagal sementara meminta link Yandex Disk; mencoba ulang…"
                        if is_yandex
                        else "Gagal sementara meminta link PikPak; mencoba ulang…"
                    )
                ),
            )
            return
        except Exception:
            self._schedule_transient_retry(
                task,
                is_refresh=is_refresh,
                message=(
                    "Gagal sementara menghubungi Gateway untuk link TeraBox."
                    if is_terabox
                    else (
                        "Gagal sementara menghubungi Gateway untuk link Yandex Disk."
                        if is_yandex
                        else "Gagal sementara menghubungi Gateway untuk link PikPak."
                    )
                ),
            )
            return

        if is_yandex:
            self._yandex_hls_meta[task["task_key"]] = {
                "share_url": str(link_info.get("share_url") or ""),
                "file_path": str(link_info.get("file_path") or ""),
                "is_video": bool(link_info.get("is_video")),
                "optional_cookie": str(link_info.get("optional_cookie") or ""),
            }
            if str(link_info.get("mode") or "") == "hls_fallback":
                self._get_yandex_hls_runner().enqueue(
                    task_key=task["task_key"],
                    share_url=str(link_info.get("share_url") or ""),
                    file_path=str(link_info.get("file_path") or ""),
                    destination=Path(task["destination"]),
                    optional_cookie=str(link_info.get("optional_cookie") or ""),
                )
                return

        signed_url = str(link_info.get("url") or "").strip()
        if not signed_url:
            self.store.update(
                task["task_key"],
                status="error",
                reason_code=(
                    "TERABOX_LINK_UNAVAILABLE"
                    if is_terabox
                    else ("YANDEX_LINK_UNAVAILABLE" if is_yandex else "PIKPAK_LINK_UNAVAILABLE")
                ),
                reason_message=(
                    "Gateway tidak mengembalikan link unduh TeraBox."
                    if is_terabox
                    else (
                        "Gateway tidak mengembalikan link unduh Yandex Disk."
                        if is_yandex
                        else "Gateway tidak mengembalikan link unduh PikPak."
                    )
                ),
                download_speed=0,
            )
            return

        dest = Path(task["destination"])
        options = self._build_aria2_options(dest, link_info)
        old_gid = task["gid"]
        if old_gid:
            # Remove any old stopped/paused GID before re-adding with continue=true
            # so aria2 resumes seamlessly from the existing .aria2 partial file.
            try:
                self.rpc("forceRemove", old_gid)
            except Exception:
                pass
            try:
                self.rpc("removeDownloadResult", old_gid)
            except Exception:
                pass
        try:
            if is_terabox:
                cookie = str(link_info.get("cookie") or "")
                if self.terabox_cookie_add is None or not cookie:
                    raise RuntimeError("TERABOX_COOKIE_RELAY_UNAVAILABLE")
                gid = self.terabox_cookie_add(signed_url, options, cookie)
            else:
                gid = self.rpc("addUri", [signed_url], options)
            if not isinstance(gid, str) or not _GID.fullmatch(gid):
                raise RuntimeError("ARIA2_ADD_FAILED")
        except Exception:
            self.store.update(
                task["task_key"],
                status="error",
                reason_code="ARIA2_ADD_FAILED",
                reason_message=(
                    "Gagal menambahkan tugas TeraBox ke relay Aria2."
                    if is_terabox
                    else (
                        "Gagal menambahkan tugas Yandex Disk ke Aria2."
                        if is_yandex
                        else "Gagal menambahkan tugas PikPak ke Aria2."
                    )
                ),
                download_speed=0,
            )
            return

        # Sync immediate status (active or queued)
        initial_status = "queued"
        completed = task["completed_length"]
        total = task["total_length"]
        speed = 0
        try:
            live = self.rpc("tellStatus", gid)
            if isinstance(live, dict):
                aria_state = str(live.get("status") or "").lower()
                if aria_state == "active":
                    initial_status = "active"
                elif aria_state == "complete":
                    initial_status = "complete"
                completed = _as_nonnegative_int(live.get("completedLength"))
                total = _as_nonnegative_int(live.get("totalLength")) or total
                speed = _as_nonnegative_int(live.get("downloadSpeed"))
        except Exception:
            pass

        update_fields: dict[str, Any] = {
            "gid": gid,
            "status": initial_status,
            "reason_code": "",
            "reason_message": "",
            "captcha_url": "",
            "completed_length": completed,
            "total_length": total,
            "download_speed": speed,
            "refresh_attempts": 0,
            "next_refresh_at": 0,
        }
        if initial_status == "complete" and not is_terabox and not task.get("cleanup_status"):
            update_fields["cleanup_status"] = "pending"
        self.store.update(task["task_key"], **update_fields)

    @staticmethod
    def _build_aria2_options(destination: Path, link_info: dict[str, Any]) -> dict[str, Any]:
        user_agent = str(link_info.get("user_agent") or PIKPAK_DEFAULT_UA).strip()
        raw_headers = link_info.get("headers")
        headers: list[str] = []
        if isinstance(raw_headers, dict):
            for key, value in raw_headers.items():
                k = str(key or "").strip()
                v = str(value or "").strip()
                if not k or not v:
                    continue
                lower = k.lower()
                # Never forward PikPak auth/captcha or Accept: application/json to CDN.
                if lower in {"authorization", "x-captcha-token", "x-device-id", "x-client-id", "accept"}:
                    continue
                headers.append(f"{k}: {v}")
        options: dict[str, Any] = {
            "dir": str(destination.parent),
            "out": destination.name,
            "continue": "true",
            "split": str(PIKPAK_SPLIT),
            "max-connection-per-server": str(PIKPAK_MAX_CONN_PER_SERVER),
            "min-split-size": PIKPAK_MIN_SPLIT_SIZE,
            "allow-overwrite": "false",
            "auto-file-renaming": "false",
            "max-tries": "5",
            "retry-wait": "10",
            "user-agent": user_agent,
        }
        if headers:
            options["header"] = headers
        return options

    @staticmethod
    def _task_target_dir(row: dict[str, Any]) -> str:
        dest = str(row.get("destination") or "").replace("\\", "/")
        parts = [p for p in dest.split("/") if p]
        if not parts:
            return "/workspace"
        parts = parts[:-1]
        rel_parts = [p for p in str(row.get("relative_dir") or "").replace("\\", "/").split("/") if p]
        if rel_parts and len(parts) >= len(rel_parts) and parts[-len(rel_parts):] == rel_parts:
            parts = parts[:-len(rel_parts)]
        return "/" + "/".join(parts) if parts else "/"

    @classmethod
    def _task_batch_key(cls, row: dict[str, Any]) -> str:
        batch_id = str(row.get("batch_id") or "").strip()
        if batch_id:
            return batch_id
        return f"legacy:{cls._task_target_dir(row)}"

    def _rows_for_batch(self, batch_id: str) -> list[dict[str, Any]]:
        clean = str(batch_id or "").strip()
        if not clean:
            return []
        if clean.startswith("legacy:"):
            return [
                row
                for row in self.store.list_all_tasks()
                if not str(row.get("batch_id") or "").strip()
                and self._task_batch_key(row) == clean
            ]
        return self.store.list_by_batch(clean)

    def batches(self) -> dict[str, Any]:
        """Return lightweight per-batch summaries for Phase 1 UI rendering."""
        with self._tick_lock:
            self._sync_live_tasks()
            rows = self.store.list_all_tasks()
            batch_records = self.store.list_all_batches()

        groups: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = self._task_batch_key(row)
            entry = groups.get(key)
            if entry is None:
                batch_meta = batch_records.get(key)
                entry = {
                    "batch_id": key,
                    "account_id": str(row.get("account_id") or ""),
                    "target_dir": (batch_meta or {}).get("target_dir") or self._task_target_dir(row),
                    "folders": set(),
                    "sample_names": [],
                    "total_files": 0,
                    "done_tasks": 0,
                    "error_count": 0,
                    "cancelled_count": 0,
                    "cleaned_tasks": 0,
                    "cleanup_pending_count": 0,
                    "cleanup_error_count": 0,
                    "total_bytes": 0,
                    "completed_bytes": 0,
                    "download_speed": 0,
                    "has_active": False,
                    "pausable_count": 0,
                    "resumable_count": 0,
                    "cancellable_count": 0,
                    "all_terminal": True,
                    "created_at": float(row.get("created_at") or 0),
                    "updated_at": float(row.get("updated_at") or 0),
                }
                groups[key] = entry

            entry["total_files"] += 1
            file_name = str(row.get("file_name") or "").strip()
            if file_name and len(entry["sample_names"]) < 3 and file_name not in entry["sample_names"]:
                entry["sample_names"].append(file_name)
            rel = str(row.get("relative_dir") or "").replace("\\", "/").strip("/")
            if rel:
                acc = []
                for part in rel.split("/"):
                    if part:
                        acc.append(part)
                        entry["folders"].add("/".join(acc))

            status = str(row.get("status") or "")
            cleanup_status = str(row.get("cleanup_status") or "")
            total = int(row.get("total_length") or row.get("expected_size") or 0)
            completed = int(row.get("completed_length") or 0)
            if status in {"complete", "skipped"} and total > 0:
                completed = total
            entry["total_bytes"] += total
            entry["completed_bytes"] += min(completed, total) if total > 0 else completed
            entry["download_speed"] += int(row.get("download_speed") or 0)
            if status in {"pending", "queued", "active", "refreshing"}:
                entry["has_active"] = True
                entry["pausable_count"] += 1
            if status in {"paused", "error", "captcha_blocked"} or cleanup_status in {
                "error",
                "captcha_blocked",
            }:
                entry["resumable_count"] += 1
            if status in {"error", "captcha_blocked"}:
                entry["error_count"] += 1
            if status == "cancelled":
                entry["cancelled_count"] += 1
            if status not in {"complete", "skipped", "cancelled"}:
                entry["cancellable_count"] += 1
                entry["all_terminal"] = False
            else:
                entry["done_tasks"] += 1
            if cleanup_status == "done":
                entry["cleaned_tasks"] += 1
            elif cleanup_status == "pending" and status in {"complete", "skipped"}:
                entry["cleanup_pending_count"] += 1
            elif cleanup_status in {"error", "captcha_blocked"}:
                entry["cleanup_error_count"] += 1
            entry["created_at"] = max(entry["created_at"], float(row.get("created_at") or 0))
            entry["updated_at"] = max(entry["updated_at"], float(row.get("updated_at") or 0))

        for bid, meta in batch_records.items():
            if bid in groups:
                continue
            if meta.get("cleanup_mode") == "none" and not meta.get("cleanup_status"):
                continue
            groups[bid] = {
                "batch_id": bid,
                "account_id": str(meta.get("account_id") or ""),
                "target_dir": str(meta.get("target_dir") or ""),
                "folders": set(),
                "sample_names": [],
                "total_files": 0,
                "done_tasks": 0,
                "error_count": 0,
                "cancelled_count": 0,
                "cleaned_tasks": 0,
                "cleanup_pending_count": 0,
                "cleanup_error_count": 0,
                "total_bytes": 0,
                "completed_bytes": 0,
                "download_speed": 0,
                "has_active": meta.get("cleanup_status") == "pending",
                "pausable_count": 0,
                "resumable_count": 1 if meta.get("cleanup_status") in {"error", "captcha_blocked"} else 0,
                "cancellable_count": 0,
                "all_terminal": meta.get("cleanup_status")
                not in {"pending", "error", "captcha_blocked"},
                "created_at": float(meta.get("created_at") or 0),
                "updated_at": float(meta.get("updated_at") or 0),
            }

        summaries: list[dict[str, Any]] = []
        for entry in groups.values():
            batch_meta = batch_records.get(entry["batch_id"]) or {}
            folder_cleanup_status = str(batch_meta.get("cleanup_status") or "")
            folder_cleanup_message = str(batch_meta.get("cleanup_message") or "")
            if folder_cleanup_status in {"error", "captcha_blocked"} and entry["resumable_count"] == 0:
                entry["resumable_count"] = 1
            downloads_settled = entry["cancellable_count"] == 0
            has_pending_cleanup = entry["cleanup_pending_count"] > 0 or (
                folder_cleanup_status == "pending" and downloads_settled
            )
            has_cleanup_error = (
                entry["cleanup_error_count"] > 0
                or folder_cleanup_status in {"error", "captcha_blocked"}
            )
            if has_pending_cleanup and not has_cleanup_error:
                entry["has_active"] = True
            if has_pending_cleanup or has_cleanup_error or folder_cleanup_status == "pending":
                entry["all_terminal"] = False
            total_b = entry["total_bytes"]
            comp_b = entry["completed_bytes"]
            if total_b > 0:
                percent = min(100, round((comp_b / total_b) * 100))
            elif entry["total_files"] > 0:
                percent = round((entry["done_tasks"] / entry["total_files"]) * 100)
            else:
                percent = 100
            summaries.append(
                {
                    "batch_id": entry["batch_id"],
                    "account_id": entry["account_id"],
                    "target_dir": entry["target_dir"],
                    "total_files": entry["total_files"],
                    "total_folders": len(entry["folders"]),
                    "sample_names": list(entry["sample_names"]),
                    "done_tasks": entry["done_tasks"],
                    "error_count": entry["error_count"],
                    "cancelled_count": entry["cancelled_count"],
                    "cleaned_tasks": entry["cleaned_tasks"],
                    "cleanup_pending_count": entry["cleanup_pending_count"],
                    "cleanup_error_count": entry["cleanup_error_count"],
                    "folder_cleanup_status": folder_cleanup_status,
                    "folder_cleanup_message": folder_cleanup_message,
                    "total_bytes": total_b,
                    "completed_bytes": comp_b,
                    "download_speed": entry["download_speed"],
                    "percent": percent,
                    "has_active": entry["has_active"],
                    "pausable_count": entry["pausable_count"],
                    "resumable_count": entry["resumable_count"],
                    "cancellable_count": entry["cancellable_count"],
                    "all_terminal": entry["all_terminal"],
                    "created_at": entry["created_at"],
                    "updated_at": entry["updated_at"],
                }
            )
        summaries.sort(key=lambda b: (not b["has_active"], -b["created_at"]))
        return {"items": summaries}

    def tasks(self, *, batch_id: str | None = None) -> dict[str, Any]:
        with self._tick_lock:
            self._sync_live_tasks()
            rows = (
                self._rows_for_batch(batch_id)
                if batch_id is not None and str(batch_id).strip()
                else self.store.list_tasks()
            )
        return {"items": [self._public_task(row) for row in rows]}

    def _control_task_locked(self, task: dict[str, Any], clean_action: str) -> dict[str, Any]:
        gid = task["gid"]
        status = task["status"]

        if clean_action == "pause":
            if status in {"complete", "skipped", "cancelled"}:
                raise PikpakDownloadError("Tugas sudah selesai dan tidak dapat dijeda.")
            if self._yandex_hls_runner is not None and self._yandex_hls_runner.is_managed(task["task_key"]):
                self._yandex_hls_runner.cancel(task["task_key"], paused=True)
            if gid and status in {"active", "queued"}:
                try:
                    self.rpc("forcePause", gid)
                except Exception:
                    pass
            updated = self.store.update(
                task["task_key"],
                status="paused",
                download_speed=0,
                reason_code="OPERATOR_PAUSED",
                reason_message="Dijeda operator.",
            )
            assert updated is not None
            return self._public_task(updated)

        if clean_action == "resume":
            if status in {"complete", "skipped"} and task.get("cleanup_status") in {
                "error",
                "captcha_blocked",
            }:
                self.store.update(
                    task["task_key"],
                    cleanup_status="pending",
                    cleanup_attempts=0,
                    next_cleanup_at=0.0,
                    cleanup_message="",
                )
                self.tick()
                refreshed = self.store.get(task["task_key"])
                return self._public_task(refreshed or task)
            if status in {"complete", "skipped", "cancelled"}:
                raise PikpakDownloadError("Tugas sudah selesai dan tidak dapat dilanjutkan.")
            slot_available = (
                self.store.count_in_flight(task["account_id"]) < self.max_active_per_account
            )
            if gid and status == "paused" and slot_available:
                try:
                    self.rpc("unpause", gid)
                    updated = self.store.update(
                        task["task_key"],
                        status="queued",
                        reason_code="",
                        reason_message="",
                    )
                    self._sync_live_tasks()
                    refreshed = self.store.get(task["task_key"])
                    return self._public_task(refreshed or updated or task)
                except Exception:
                    pass
            self.store.update(
                task["task_key"],
                status="pending",
                reason_code="" if slot_available else "PIKPAK_WAITING_SLOT",
                reason_message="" if slot_available else "Menunggu slot unduhan akun tersedia.",
                captcha_url="",
                refresh_attempts=0,
                next_refresh_at=0,
            )
            if slot_available:
                self.tick()
            refreshed = self.store.get(task["task_key"])
            return self._public_task(refreshed or task)

        if status in {"complete", "skipped", "cancelled"}:
            return self._public_task(task)
        if self._yandex_hls_runner is not None:
            self._yandex_hls_runner.cancel(task["task_key"])
        self._yandex_hls_meta.pop(task["task_key"], None)
        if gid:
            try:
                self.rpc("forceRemove", gid)
            except Exception:
                pass
            try:
                self.rpc("removeDownloadResult", gid)
            except Exception:
                pass
        updated = self.store.update(
            task["task_key"],
            status="cancelled",
            download_speed=0,
            reason_code="OPERATOR_CANCELLED",
            reason_message="Dibatalkan operator.",
        )
        self._dispatch_pending_tasks()
        self._process_batch_folder_cleanups()
        assert updated is not None
        return self._public_task(updated)

    def control(self, task_key: str, action: str) -> dict[str, Any]:
        clean_action = str(action or "").strip().lower()
        if clean_action not in PIKPAK_TASK_ACTIONS:
            raise PikpakDownloadError("Aksi tugas PikPak tidak dikenal.")
        with self._tick_lock:
            task = self.store.get(task_key)
            if task is None:
                raise PikpakDownloadError("Tugas PikPak tidak ditemukan.")
            return {"item": self._control_task_locked(task, clean_action)}

    def control_batch(self, batch_id: str, action: str) -> dict[str, Any]:
        clean_action = str(action or "").strip().lower()
        if clean_action not in PIKPAK_TASK_ACTIONS:
            raise PikpakDownloadError("Aksi tugas PikPak tidak dikenal.")
        eligible_statuses = {
            "pause": {"pending", "queued", "active", "refreshing"},
            "resume": {"paused", "error", "captcha_blocked"},
            "cancel": {"pending", "queued", "active", "paused", "refreshing", "error", "captcha_blocked"},
        }[clean_action]
        with self._tick_lock:
            rows = self._rows_for_batch(batch_id)
            batch_meta = self.store.get_batch(batch_id)
            if not rows and batch_meta is None:
                raise PikpakDownloadError("Batch tugas PikPak tidak ditemukan.")
            updated_count = 0
            for task in rows:
                cleanup_stuck = clean_action == "resume" and task.get("cleanup_status") in {
                    "error",
                    "captcha_blocked",
                }
                if task["status"] not in eligible_statuses and not cleanup_stuck:
                    continue
                self._control_task_locked(task, clean_action)
                updated_count += 1
            if clean_action == "cancel":
                self._process_batch_folder_cleanups()
            if (
                clean_action == "resume"
                and batch_meta is not None
                and batch_meta.get("cleanup_status") in {"error", "captcha_blocked"}
            ):
                self.store.update_batch(
                    batch_id,
                    cleanup_status="pending",
                    cleanup_attempts=0,
                    next_cleanup_at=0.0,
                    cleanup_message="",
                )
                self.tick()
                updated_count += 1
        return {"batch_id": batch_id, "action": clean_action, "updated": updated_count}

    @staticmethod
    def _public_task(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "task_key": row["task_key"],
            "batch_id": row.get("batch_id") or "",
            "gid": row["gid"],
            "account_id": row["account_id"],
            "file_id": row["file_id"],
            "file_name": row["file_name"],
            "relative_dir": row["relative_dir"],
            "destination": row["destination"],
            "expected_size": row["expected_size"],
            "status": row["status"],
            "reason_code": row["reason_code"],
            "reason_message": row["reason_message"],
            "captcha_url": row["captcha_url"],
            "cleanup_status": row.get("cleanup_status") or "",
            "cleanup_message": row.get("cleanup_message") or "",
            "completed_length": row["completed_length"],
            "total_length": row["total_length"],
            "download_speed": row["download_speed"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
