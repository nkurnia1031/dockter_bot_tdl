"""Worker-side managed Aria2 download queue for PikPak files and folders.

Credentials never enter the worker.  The worker receives a sanitized manifest
from Gateway, enforces PikPak CDN concurrency ceilings (max 2 active files per
account x split 8 = 16 connections), requests fresh signed CDN URLs on demand
from Gateway over mTLS, skips existing destination files without overwriting,
materializes 0-byte files directly on disk, and refreshes expired CDN links
(HTTP 401/403) while resuming partial downloads with ``continue=true``.
"""

from __future__ import annotations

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

LOGGER = logging.getLogger(__name__)

PIKPAK_MAX_ACTIVE_PER_ACCOUNT = 2
PIKPAK_SPLIT = 8
PIKPAK_MAX_CONN_PER_SERVER = 8
PIKPAK_MIN_SPLIT_SIZE = "4M"

_GID = re.compile(r"^[0-9a-fA-F]{16}$")
_EXPIRED_LINK_ERR = re.compile(r"\b(401|403)\b|status=40[13]|forbidden|unauthorized", re.I)

_IN_FLIGHT_STATUSES = ("queued", "active", "refreshing")
_ACTIVE_DEST_STATUSES = ("pending", "queued", "active", "paused", "refreshing", "captcha_blocked")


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
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_aria2_pikpak_gid
                    ON aria2_pikpak_tasks(gid);
                CREATE INDEX IF NOT EXISTS idx_aria2_pikpak_destination
                    ON aria2_pikpak_tasks(destination);
                CREATE INDEX IF NOT EXISTS idx_aria2_pikpak_account_status
                    ON aria2_pikpak_tasks(account_id, status);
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
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_aria2_pikpak_batch "
                "ON aria2_pikpak_tasks(batch_id)"
            )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_key": str(row["task_key"]),
            "batch_id": str(row["batch_id"] or ""),
            "gid": str(row["gid"]),
            "account_id": str(row["account_id"]),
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
                    task_key, batch_id, gid, account_id, file_id, file_name, relative_dir,
                    destination, expected_size, status, reason_code, reason_message,
                    captcha_url, completed_length, total_length, download_speed,
                    refresh_attempts, next_refresh_at, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    task_key,
                    str(record.get("batch_id") or ""),
                    str(record.get("gid") or ""),
                    str(record["account_id"]),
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
            "status",
            "reason_code",
            "reason_message",
            "captcha_url",
            "completed_length",
            "total_length",
            "download_speed",
            "refresh_attempts",
            "next_refresh_at",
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
        clock: Callable[[], float] = time.time,
        max_active_per_account: int = PIKPAK_MAX_ACTIVE_PER_ACCOUNT,
    ) -> None:
        self.workspace_root = Path(workspace_root)
        self.state_root = Path(state_root)
        self.rpc = rpc
        self.link_provider = link_provider
        self.clock = clock
        self.max_active_per_account = max(1, int(max_active_per_account))
        self.store = PikpakTaskStore(self.state_root / "aria2-pikpak-tasks.sqlite3")
        self._tick_lock = threading.RLock()

    def is_pikpak_task(self, gid: str) -> bool:
        return self.store.contains_gid(gid)

    def _workspace_base_dir(self, raw_directory: object) -> Path:
        raw = str(raw_directory or "").strip()
        if not raw:
            raise PikpakDownloadError("Folder tujuan Workspace wajib dipilih.")
        workspace = self.workspace_root.resolve(strict=True)
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = workspace / candidate
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(workspace)
        except (OSError, ValueError) as exc:
            raise PikpakDownloadError("Folder tujuan harus berada di dalam Workspace.") from exc
        if not resolved.is_dir():
            raise PikpakDownloadError("Folder tujuan Workspace tidak ditemukan.")
        return resolved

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
        return current, "/".join(segments)

    def _insert_skipped(
        self,
        *,
        batch_id: str = "",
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
            reason_code="PIKPAK_LINK_RETRYING",
            reason_message=message,
            refresh_attempts=attempts,
            next_refresh_at=self.clock() + delay,
            download_speed=0,
        )

    def enqueue(self, payload: object) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise PikpakDownloadError("Format permintaan Unduhan PikPak tidak valid.")
        account_id = str(payload.get("account_id") or "").strip()
        if not account_id:
            raise PikpakDownloadError("ID akun PikPak wajib diisi.")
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

        # Create explicit empty directories from recursive folder walk if supplied.
        created_dirs: list[str] = []
        for empty_rel in clean_empty_dirs:
            created_path, _ = self._resolve_target_subdir(base_dir, empty_rel)
            created_dirs.append(str(created_path))

        enqueued_keys: list[str] = []
        results: list[dict[str, Any]] = []
        with self._tick_lock:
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
                destination = target_dir / file_name
                if destination.parent.resolve(strict=True) != target_dir.resolve(strict=True):
                    raise PikpakDownloadError("Nama file tujuan tidak valid.")

                if destination.exists() or destination.is_symlink() or self.store.has_active_destination(str(destination)):
                    results.append(
                        self._insert_skipped(
                            batch_id=batch_id,
                            account_id=account_id,
                            file_id=file_id,
                            file_name=file_name,
                            relative_dir=clean_rel,
                            destination=destination,
                            size=size,
                        )
                    )
                    continue

                if size == 0:
                    try:
                        with open(destination, "xb"):
                            pass
                    except FileExistsError:
                        results.append(
                            self._insert_skipped(
                                batch_id=batch_id,
                                account_id=account_id,
                                file_id=file_id,
                                file_name=file_name,
                                relative_dir=clean_rel,
                                destination=destination,
                                size=0,
                            )
                        )
                        continue
                    record = self.store.insert(
                        {
                            "batch_id": batch_id,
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
                            "created_at": self.clock(),
                        }
                    )
                    results.append(self._public_task(record))
                    continue

                record = self.store.insert(
                    {
                        "batch_id": batch_id,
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
                enqueued_keys.append(record["task_key"])

            # Immediately dispatch up to the per-account concurrency ceiling.
            if enqueued_keys:
                self.tick()

        for task_key in enqueued_keys:
            refreshed = self.store.get(task_key)
            if refreshed is not None:
                results.append(self._public_task(refreshed))
        return {"batch_id": batch_id, "items": results, "created_dirs": created_dirs}

    def tick(self) -> None:
        with self._tick_lock:
            self._sync_live_tasks()
            self._process_refreshing_tasks()
            self._dispatch_pending_tasks()

    def _sync_live_tasks(self) -> None:
        live = self.store.list_by_status(("queued", "active", "paused"))
        for task in live:
            gid = task["gid"]
            if not gid:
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
                self.store.update(
                    task["task_key"],
                    status="complete",
                    completed_length=total or completed,
                    total_length=total,
                    download_speed=0,
                    reason_code="",
                    reason_message="",
                )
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
                self.store.update(
                    task["task_key"],
                    status="cancelled",
                    download_speed=0,
                )
            elif aria_status == "error":
                error_code = str(info.get("errorCode") or "")
                error_msg = str(info.get("errorMessage") or "")
                if self._is_expired_link_error(error_code, error_msg):
                    self.store.update(
                        task["task_key"],
                        status="refreshing",
                        completed_length=completed,
                        total_length=total,
                        download_speed=0,
                        reason_code="PIKPAK_LINK_REFRESH_PENDING",
                        reason_message="Link unduh kedaluwarsa; meminta link segar dari Gateway…",
                        next_refresh_at=0,
                    )
                else:
                    self.store.update(
                        task["task_key"],
                        status="error",
                        completed_length=completed,
                        total_length=total,
                        download_speed=0,
                        reason_code=f"ARIA2_ERROR_{error_code}" if error_code else "ARIA2_ERROR",
                        reason_message="Unduhan PikPak terhenti karena error.",
                    )

    @staticmethod
    def _is_expired_link_error(error_code: str, error_message: str) -> bool:
        return error_code == "24" or bool(_EXPIRED_LINK_ERR.search(error_message or ""))

    def _process_refreshing_tasks(self) -> None:
        if self.link_provider is None:
            return
        now = self.clock()
        for task in self.store.list_by_status(("refreshing",)):
            if task["next_refresh_at"] > now:
                continue
            self._mint_and_start(task, is_refresh=True)

    def _dispatch_pending_tasks(self) -> None:
        if self.link_provider is None:
            return
        now = self.clock()
        pending = self.store.list_by_status(("pending",))
        for task in pending:
            if task["next_refresh_at"] > now:
                continue
            if self.store.count_in_flight(task["account_id"]) >= self.max_active_per_account:
                continue
            self._mint_and_start(task, is_refresh=False)

    def _mint_and_start(self, task: dict[str, Any], *, is_refresh: bool) -> None:
        assert self.link_provider is not None
        try:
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
                reason_code="PIKPAK_TOKEN_REJECTED",
                reason_message=str(exc) or "Token akun PikPak ditolak; perbarui token.",
                download_speed=0,
            )
            return
        except PikpakLinkTransientError as exc:
            self._schedule_transient_retry(
                task,
                is_refresh=is_refresh,
                message=str(exc) or "Gagal sementara meminta link PikPak; mencoba ulang…",
            )
            return
        except Exception:
            self._schedule_transient_retry(
                task,
                is_refresh=is_refresh,
                message="Gagal sementara menghubungi Gateway untuk link PikPak.",
            )
            return

        signed_url = str(link_info.get("url") or "").strip()
        if not signed_url:
            self.store.update(
                task["task_key"],
                status="error",
                reason_code="PIKPAK_LINK_UNAVAILABLE",
                reason_message="Gateway tidak mengembalikan link unduh PikPak.",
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
            gid = self.rpc("addUri", [signed_url], options)
            if not isinstance(gid, str) or not _GID.fullmatch(gid):
                raise RuntimeError("ARIA2_ADD_FAILED")
        except Exception:
            self.store.update(
                task["task_key"],
                status="error",
                reason_code="ARIA2_ADD_FAILED",
                reason_message="Gagal menambahkan tugas PikPak ke Aria2.",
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

        self.store.update(
            task["task_key"],
            gid=gid,
            status=initial_status,
            reason_code="",
            reason_message="",
            captcha_url="",
            completed_length=completed,
            total_length=total,
            download_speed=speed,
            refresh_attempts=0,
            next_refresh_at=0,
        )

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

        groups: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = self._task_batch_key(row)
            entry = groups.get(key)
            if entry is None:
                entry = {
                    "batch_id": key,
                    "account_id": str(row.get("account_id") or ""),
                    "target_dir": self._task_target_dir(row),
                    "folders": set(),
                    "total_files": 0,
                    "done_tasks": 0,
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
            rel = str(row.get("relative_dir") or "").replace("\\", "/").strip("/")
            if rel:
                acc = []
                for part in rel.split("/"):
                    if part:
                        acc.append(part)
                        entry["folders"].add("/".join(acc))

            status = str(row.get("status") or "")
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
            if status in {"paused", "error", "captcha_blocked"}:
                entry["resumable_count"] += 1
            if status not in {"complete", "skipped", "cancelled"}:
                entry["cancellable_count"] += 1
                entry["all_terminal"] = False
            else:
                entry["done_tasks"] += 1
            entry["created_at"] = max(entry["created_at"], float(row.get("created_at") or 0))
            entry["updated_at"] = max(entry["updated_at"], float(row.get("updated_at") or 0))

        summaries: list[dict[str, Any]] = []
        for entry in groups.values():
            total_b = entry["total_bytes"]
            comp_b = entry["completed_bytes"]
            if total_b > 0:
                percent = min(100, round((comp_b / total_b) * 100))
            elif entry["total_files"] > 0:
                percent = round((entry["done_tasks"] / entry["total_files"]) * 100)
            else:
                percent = 0
            summaries.append(
                {
                    "batch_id": entry["batch_id"],
                    "account_id": entry["account_id"],
                    "target_dir": entry["target_dir"],
                    "total_files": entry["total_files"],
                    "total_folders": len(entry["folders"]),
                    "done_tasks": entry["done_tasks"],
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
            if not rows:
                raise PikpakDownloadError("Batch tugas PikPak tidak ditemukan.")
            updated_count = 0
            for task in rows:
                if task["status"] not in eligible_statuses:
                    continue
                self._control_task_locked(task, clean_action)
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
            "completed_length": row["completed_length"],
            "total_length": row["total_length"],
            "download_speed": row["download_speed"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
