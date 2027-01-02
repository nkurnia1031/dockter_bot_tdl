"""Persistent Gateway store for saved >6 GiB (and manually pinned) shared folder links.

Stores redacted display URLs alongside AES-256-GCM encrypted source URLs and
optional passcode/token secrets so failed or pending files can be retried
later without exposing credentials in API responses or logs.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit

from tme3bot.infrastructure.secret_store import AesGcmSecretStore

SHARED_LINK_THRESHOLD_BYTES = 6 * 1024 * 1024 * 1024  # 6 GiB
CLOUD_PROVIDERS = frozenset({"pikpak", "yandex", "terabox"})
ARIA2_FOLDER_PROVIDERS = frozenset({"bunkr", "vidoy", "ucdrive"})
VALID_PROVIDERS = CLOUD_PROVIDERS | ARIA2_FOLDER_PROVIDERS
VALID_FILE_STATUSES = frozenset({"pending", "queued", "running", "complete", "failed", "cancelled"})
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)


def sanitize_error_message(raw: Any, *, max_len: int = 300) -> str:
    """Strip query strings, fragments, and userinfo from any URL embedded in error text."""
    text = str(raw or "").strip()
    if not text:
        return ""
    cleaned = _URL_IN_TEXT_RE.sub(lambda m: redact_share_url(m.group(0)), text)
    return cleaned[:max_len]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def redact_share_url(url: str) -> str:
    """Return URL without query string, fragment, or userinfo for UI display/logs."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.split("?", 1)[0].split("#", 1)[0]
    if not parts.scheme or not parts.netloc:
        return raw.split("?", 1)[0].split("#", 1)[0]
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, "", ""))


def make_shared_link_id(provider: str, share_id: str, url: str) -> str:
    prov = str(provider or "").strip().lower()
    key = str(share_id or "").strip() or redact_share_url(url).lower()
    digest = hashlib.sha256(f"{prov}:{key}".encode("utf-8")).hexdigest()
    return digest[:24]


class SqliteSharedLinkStore:
    """Gateway SQLite store for Shared Link Map and per-file manifest statuses."""

    def __init__(self, database: Path, key_path: Path) -> None:
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._secrets = AesGcmSecretStore(
            key_path, require_existing_key=self._has_encrypted_rows()
        )
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.database), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _has_encrypted_rows(self) -> bool:
        if not self.database.exists():
            return False
        try:
            with closing(sqlite3.connect(str(self.database))) as conn:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_links'"
                ).fetchone()
                if exists is None:
                    return False
                return (
                    conn.execute(
                        "SELECT 1 FROM shared_links WHERE url_ciphertext IS NOT NULL LIMIT 1"
                    ).fetchone()
                    is not None
                )
        except sqlite3.DatabaseError as exc:
            raise RuntimeError("Database Shared Link tidak dapat dibuka.") from exc

    def _initialize(self) -> None:
        with self._db() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shared_links (
                    link_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    share_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    url_display TEXT NOT NULL DEFAULT '',
                    url_ciphertext BLOB NOT NULL,
                    pass_code_ciphertext BLOB,
                    has_pass_code INTEGER NOT NULL DEFAULT 0,
                    has_token INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    total_files INTEGER NOT NULL DEFAULT 0,
                    estimated_exceeds_6gb INTEGER NOT NULL DEFAULT 0,
                    size_complete INTEGER NOT NULL DEFAULT 1,
                    saved_reason TEXT NOT NULL DEFAULT 'auto_over_6gb',
                    last_worker TEXT NOT NULL DEFAULT '',
                    last_directory TEXT NOT NULL DEFAULT '',
                    last_route TEXT NOT NULL DEFAULT 'non',
                    last_batch_id TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shared_link_files (
                    link_id TEXT NOT NULL,
                    file_key TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    relative_path TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT 'file',
                    size_bytes INTEGER,
                    item_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    worker TEXT NOT NULL DEFAULT '',
                    batch_id TEXT NOT NULL DEFAULT '',
                    task_ref TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (link_id, file_key),
                    FOREIGN KEY (link_id) REFERENCES shared_links(link_id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_shared_link_files_status "
                "ON shared_link_files(link_id, status)"
            )
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(shared_link_files)").fetchall()
            }
            if "item_count" not in cols:
                conn.execute(
                    "ALTER TABLE shared_link_files ADD COLUMN item_count INTEGER NOT NULL DEFAULT 0"
                )

    @staticmethod
    def _url_aad(link_id: str) -> bytes:
        return f"shared-link-url:v1:{link_id}".encode("ascii")

    @staticmethod
    def _secret_aad(link_id: str) -> bytes:
        return f"shared-link-secret:v1:{link_id}".encode("ascii")

    def _encrypt_secret_bundle(
        self,
        link_id: str,
        pass_code: str,
        pass_code_token: str,
        *,
        existing_ciphertext: bytes | None = None,
    ) -> tuple[bytes | None, int, int]:
        merged_pc = ""
        merged_tok = ""
        if existing_ciphertext is not None:
            try:
                raw_old = self._secrets.decrypt(existing_ciphertext, self._secret_aad(link_id))
                old_bundle = json.loads(raw_old)
                if isinstance(old_bundle, dict):
                    merged_pc = str(old_bundle.get("pass_code") or "").strip()
                    merged_tok = str(old_bundle.get("pass_code_token") or "").strip()
            except Exception:
                merged_pc = ""
                merged_tok = ""
        pc = str(pass_code or "").strip() or merged_pc
        tok = str(pass_code_token or "").strip() or merged_tok
        if not pc and not tok:
            return None, 0, 0
        raw = json.dumps(
            {"pass_code": pc, "pass_code_token": tok},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return self._secrets.encrypt(raw, self._secret_aad(link_id)), int(bool(pc)), int(bool(tok))

    def _row_to_summary(self, row: sqlite3.Row, counts: dict[str, Any]) -> dict[str, Any]:
        return {
            "link_id": str(row["link_id"]),
            "provider": str(row["provider"]),
            "share_id": str(row["share_id"] or ""),
            "title": str(row["title"] or row["share_id"] or row["url_display"]),
            "url_display": str(row["url_display"] or ""),
            "has_pass_code": bool(row["has_pass_code"]),
            "has_token": bool(row["has_token"]),
            "total_bytes": int(row["total_bytes"] or 0),
            "total_files": max(int(row["total_files"] or 0), int(counts.get("total", 0))),
            "completed_files": int(counts.get("complete", 0)),
            "failed_files": int(counts.get("failed", 0)),
            "active_files": int(counts.get("active", 0)),
            "pending_files": int(counts.get("pending", 0)),
            "downloaded_bytes": int(counts.get("downloaded_bytes", 0)),
            "estimated_exceeds_6gb": bool(row["estimated_exceeds_6gb"]),
            "size_complete": bool(row["size_complete"]),
            "saved_reason": str(row["saved_reason"] or "auto_over_6gb"),
            "last_worker": str(row["last_worker"] or ""),
            "last_directory": str(row["last_directory"] or ""),
            "last_route": str(row["last_route"] or "non"),
            "last_batch_id": str(row["last_batch_id"] or ""),
            "account_id": str(row["account_id"] or ""),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def _count_map(self, conn: sqlite3.Connection, link_id: str | None = None) -> dict[str, dict[str, Any]]:
        if link_id is not None:
            rows = conn.execute(
                """
                SELECT link_id, status, COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS sum_bytes
                FROM shared_link_files WHERE link_id=? AND kind='file' GROUP BY link_id, status
                """,
                (link_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT link_id, status, COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS sum_bytes
                FROM shared_link_files WHERE kind='file' GROUP BY link_id, status
                """
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            lid = str(r["link_id"])
            bucket = out.setdefault(
                lid,
                {"total": 0, "complete": 0, "failed": 0, "active": 0, "pending": 0, "downloaded_bytes": 0},
            )
            st = str(r["status"] or "pending")
            cnt = int(r["cnt"] or 0)
            b = int(r["sum_bytes"] or 0)
            bucket["total"] += cnt
            if st == "complete":
                bucket["complete"] += cnt
                bucket["downloaded_bytes"] += b
            elif st in {"failed", "cancelled"}:
                bucket["failed"] += cnt
            elif st in {"queued", "running"}:
                bucket["active"] += cnt
            else:
                bucket["pending"] += cnt
        return out

    def upsert_link(
        self,
        *,
        provider: str,
        url: str,
        share_id: str = "",
        title: str = "",
        pass_code: str = "",
        pass_code_token: str = "",
        total_bytes: int = 0,
        total_files: int = 0,
        size_complete: bool = True,
        estimated_exceeds_6gb: bool | None = None,
        saved_reason: str = "auto_over_6gb",
        last_worker: str = "",
        last_directory: str = "",
        last_route: str = "",
        last_batch_id: str = "",
        account_id: str = "",
        files: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        prov = str(provider or "").strip().lower()
        if prov not in VALID_PROVIDERS:
            raise ValueError(f"Provider shared link tidak didukung: {prov}")
        raw_url = str(url or "").strip()
        if not raw_url:
            raise ValueError("URL shared link wajib diisi.")

        link_id = make_shared_link_id(prov, share_id, raw_url)
        url_display = redact_share_url(raw_url)
        url_ct = self._secrets.encrypt(raw_url, self._url_aad(link_id))
        exceeds = (
            bool(estimated_exceeds_6gb)
            if estimated_exceeds_6gb is not None
            else int(total_bytes) > SHARED_LINK_THRESHOLD_BYTES
        )
        now = _utc_now()
        clean_route = last_route if last_route in {"non", "tor"} else ""

        with self._db() as conn:
            existing = conn.execute(
                "SELECT * FROM shared_links WHERE link_id=?", (link_id,)
            ).fetchone()

            # Merge with existing encrypted passcode/token so partial updates never wipe the other field
            if pass_code or pass_code_token:
                existing_ct = existing["pass_code_ciphertext"] if existing is not None else None
                secret_ct, has_pc, has_tok = self._encrypt_secret_bundle(
                    link_id,
                    pass_code,
                    pass_code_token,
                    existing_ciphertext=existing_ct,
                )
            elif existing is not None:
                secret_ct = existing["pass_code_ciphertext"]
                has_pc = int(existing["has_pass_code"] or 0)
                has_tok = int(existing["has_token"] or 0)
            else:
                secret_ct, has_pc, has_tok = None, 0, 0

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO shared_links(
                        link_id, provider, share_id, title, url_display, url_ciphertext,
                        pass_code_ciphertext, has_pass_code, has_token,
                        total_bytes, total_files, estimated_exceeds_6gb, size_complete,
                        saved_reason, last_worker, last_directory, last_route, last_batch_id,
                        account_id, created_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        link_id,
                        prov,
                        str(share_id or ""),
                        str(title or share_id or url_display)[:240],
                        url_display,
                        url_ct,
                        secret_ct,
                        has_pc,
                        has_tok,
                        max(0, int(total_bytes or 0)),
                        max(0, int(total_files or 0)),
                        int(exceeds),
                        int(bool(size_complete)),
                        saved_reason if saved_reason in {"auto_over_6gb", "manual"} else "auto_over_6gb",
                        str(last_worker or ""),
                        str(last_directory or ""),
                        clean_route or "non",
                        str(last_batch_id or ""),
                        str(account_id or ""),
                        now,
                        now,
                    ),
                )
            else:
                new_reason = (
                    "auto_over_6gb"
                    if existing["saved_reason"] == "auto_over_6gb" or saved_reason == "auto_over_6gb"
                    else "manual"
                )
                conn.execute(
                    """
                    UPDATE shared_links SET
                        share_id = CASE WHEN ? != '' THEN ? ELSE share_id END,
                        title = CASE WHEN ? != '' THEN ? ELSE title END,
                        url_display = ?,
                        url_ciphertext = ?,
                        pass_code_ciphertext = ?,
                        has_pass_code = ?,
                        has_token = ?,
                        total_bytes = CASE WHEN ? > 0 THEN ? ELSE total_bytes END,
                        total_files = CASE WHEN ? > 0 THEN ? ELSE total_files END,
                        estimated_exceeds_6gb = MAX(estimated_exceeds_6gb, ?),
                        size_complete = ?,
                        saved_reason = ?,
                        last_worker = CASE WHEN ? != '' THEN ? ELSE last_worker END,
                        last_directory = CASE WHEN ? != '' THEN ? ELSE last_directory END,
                        last_route = CASE WHEN ? != '' THEN ? ELSE last_route END,
                        last_batch_id = CASE WHEN ? != '' THEN ? ELSE last_batch_id END,
                        account_id = CASE WHEN ? != '' THEN ? ELSE account_id END,
                        updated_at = ?
                    WHERE link_id = ?
                    """,
                    (
                        str(share_id or ""),
                        str(share_id or ""),
                        str(title or "")[:240],
                        str(title or "")[:240],
                        url_display,
                        url_ct,
                        secret_ct,
                        has_pc,
                        has_tok,
                        int(total_bytes or 0),
                        int(total_bytes or 0),
                        int(total_files or 0),
                        int(total_files or 0),
                        int(exceeds),
                        int(bool(size_complete)),
                        new_reason,
                        str(last_worker or ""),
                        str(last_worker or ""),
                        str(last_directory or ""),
                        str(last_directory or ""),
                        clean_route,
                        clean_route,
                        str(last_batch_id or ""),
                        str(last_batch_id or ""),
                        str(account_id or ""),
                        str(account_id or ""),
                        now,
                        link_id,
                    ),
                )

            if files:
                for entry in files:
                    file_key = str(entry.get("file_key") or entry.get("id") or entry.get("item_id") or "").strip()
                    file_name = str(entry.get("file_name") or entry.get("name") or "").strip()[:300]
                    if not file_key:
                        rel_fallback = str(entry.get("relative_path") or file_name).strip()
                        file_key = hashlib.sha256(rel_fallback.encode("utf-8")).hexdigest()[:24]
                    if not file_name:
                        continue
                    rel_path = str(entry.get("relative_path") or entry.get("path") or "").strip()[:500]
                    raw_size = entry.get("size_bytes")
                    size_val = int(raw_size) if raw_size is not None and int(raw_size) >= 0 else None
                    raw_cnt = entry.get("item_count")
                    item_cnt = max(0, int(raw_cnt)) if raw_cnt is not None else 0
                    st = str(entry.get("status") or "pending").strip().lower()
                    if st not in VALID_FILE_STATUSES:
                        st = "pending"
                    worker = str(entry.get("worker") or "")
                    batch_id = str(entry.get("batch_id") or "")
                    task_ref = str(entry.get("task_ref") or "")
                    err_msg = sanitize_error_message(entry.get("error_message"))
                    conn.execute(
                        """
                        INSERT INTO shared_link_files(
                            link_id, file_key, file_name, relative_path, kind, size_bytes, item_count,
                            status, worker, batch_id, task_ref, error_message, updated_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(link_id, file_key) DO UPDATE SET
                            file_name = excluded.file_name,
                            relative_path = CASE WHEN excluded.relative_path != '' THEN excluded.relative_path ELSE shared_link_files.relative_path END,
                            size_bytes = CASE WHEN excluded.size_bytes IS NOT NULL AND (excluded.size_bytes > 0 OR shared_link_files.size_bytes IS NULL) THEN excluded.size_bytes ELSE shared_link_files.size_bytes END,
                            item_count = CASE WHEN excluded.item_count > 0 THEN excluded.item_count ELSE shared_link_files.item_count END,
                            status = CASE
                                WHEN excluded.status != 'pending' THEN excluded.status
                                ELSE shared_link_files.status
                            END,
                            worker = CASE WHEN excluded.worker != '' THEN excluded.worker ELSE shared_link_files.worker END,
                            batch_id = CASE WHEN excluded.batch_id != '' THEN excluded.batch_id ELSE shared_link_files.batch_id END,
                            task_ref = CASE WHEN excluded.task_ref != '' THEN excluded.task_ref ELSE shared_link_files.task_ref END,
                            error_message = CASE WHEN excluded.status != 'pending' THEN excluded.error_message ELSE shared_link_files.error_message END,
                            updated_at = excluded.updated_at
                        """,
                        (
                            link_id,
                            file_key,
                            file_name,
                            rel_path,
                            str(entry.get("kind") or "file"),
                            size_val,
                            item_cnt,
                            st,
                            worker,
                            batch_id,
                            task_ref,
                            err_msg,
                            now,
                        ),
                    )
                # Keep aggregate totals in sync with manifest (files only, not folder placeholders)
                agg = conn.execute(
                    "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS total_b FROM shared_link_files WHERE link_id=? AND kind='file'",
                    (link_id,),
                ).fetchone()
                if agg is not None:
                    agg_cnt = int(agg["cnt"] or 0)
                    agg_bytes = int(agg["total_b"] or 0)
                    conn.execute(
                        """
                        UPDATE shared_links SET
                            total_files = MAX(total_files, ?),
                            total_bytes = MAX(total_bytes, ?),
                            estimated_exceeds_6gb = CASE WHEN MAX(total_bytes, ?) > ? THEN 1 ELSE estimated_exceeds_6gb END,
                            updated_at = ?
                        WHERE link_id = ?
                        """,
                        (agg_cnt, agg_bytes, agg_bytes, SHARED_LINK_THRESHOLD_BYTES, now, link_id),
                    )

            row = conn.execute("SELECT * FROM shared_links WHERE link_id=?", (link_id,)).fetchone()
            counts = self._count_map(conn, link_id).get(link_id, {})
            return self._row_to_summary(row, counts)

    def list_links(self) -> list[dict[str, Any]]:
        with self._db() as conn:
            rows = conn.execute(
                "SELECT * FROM shared_links ORDER BY updated_at DESC"
            ).fetchall()
            counts_by_link = self._count_map(conn)
            return [
                self._row_to_summary(row, counts_by_link.get(str(row["link_id"]), {}))
                for row in rows
            ]

    def get_link(self, link_id: str) -> dict[str, Any] | None:
        clean_id = str(link_id or "").strip()
        if not clean_id:
            return None
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM shared_links WHERE link_id=?", (clean_id,)
            ).fetchone()
            if row is None:
                return None
            counts = self._count_map(conn, clean_id).get(clean_id, {})
            files_rows = conn.execute(
                """
                SELECT file_key, file_name, relative_path, kind, size_bytes, item_count,
                       status, worker, batch_id, task_ref, error_message, updated_at
                FROM shared_link_files
                WHERE link_id=?
                ORDER BY
                    CASE status
                        WHEN 'failed' THEN 0
                        WHEN 'cancelled' THEN 1
                        WHEN 'running' THEN 2
                        WHEN 'queued' THEN 3
                        WHEN 'pending' THEN 4
                        WHEN 'complete' THEN 5
                        ELSE 6
                    END,
                    relative_path ASC, file_name ASC
                """,
                (clean_id,),
            ).fetchall()
            summary = self._row_to_summary(row, counts)
            summary["files"] = [
                {
                    "file_key": str(f["file_key"]),
                    "file_name": str(f["file_name"]),
                    "relative_path": str(f["relative_path"] or ""),
                    "kind": str(f["kind"] or "file"),
                    "size_bytes": int(f["size_bytes"]) if f["size_bytes"] is not None else None,
                    "item_count": int(f["item_count"] or 0),
                    "status": str(f["status"] or "pending"),
                    "worker": str(f["worker"] or ""),
                    "batch_id": str(f["batch_id"] or ""),
                    "task_ref": str(f["task_ref"] or ""),
                    "error_message": str(f["error_message"] or ""),
                    "updated_at": str(f["updated_at"]),
                }
                for f in files_rows
            ]
            return summary

    def get_link_secrets(self, link_id: str) -> dict[str, str] | None:
        """Decrypt URL and optional passcode/token strictly for server-side retry/re-download."""
        clean_id = str(link_id or "").strip()
        if not clean_id:
            return None
        with self._db() as conn:
            row = conn.execute(
                "SELECT url_ciphertext, pass_code_ciphertext FROM shared_links WHERE link_id=?",
                (clean_id,),
            ).fetchone()
            if row is None:
                return None
            url = self._secrets.decrypt(row["url_ciphertext"], self._url_aad(clean_id))
            pass_code = ""
            pass_code_token = ""
            if row["pass_code_ciphertext"] is not None:
                raw = self._secrets.decrypt(row["pass_code_ciphertext"], self._secret_aad(clean_id))
                bundle = json.loads(raw)
                if isinstance(bundle, dict):
                    pass_code = str(bundle.get("pass_code") or "")
                    pass_code_token = str(bundle.get("pass_code_token") or "")
            return {
                "url": url,
                "pass_code": pass_code,
                "pass_code_token": pass_code_token,
            }

    def find_link_id(self, *, provider: str, share_id: str = "", url: str = "") -> str | None:
        candidate = make_shared_link_id(provider, share_id, url)
        with self._db() as conn:
            row = conn.execute(
                "SELECT link_id FROM shared_links WHERE link_id=?", (candidate,)
            ).fetchone()
            return str(row["link_id"]) if row is not None else None

    def update_file_statuses(self, link_id: str, updates: list[dict[str, Any]]) -> int:
        if not updates:
            return 0
        now = _utc_now()
        changed = 0
        with self._db() as conn:
            for u in updates:
                file_key = str(u.get("file_key") or "").strip()
                if not file_key:
                    continue
                status = str(u.get("status") or "").strip().lower()
                if status not in VALID_FILE_STATUSES:
                    continue
                raw_size = u.get("size_bytes")
                size_val = int(raw_size) if raw_size is not None and int(raw_size) >= 0 else None
                cur = conn.execute(
                    """
                    UPDATE shared_link_files SET
                        status = ?,
                        worker = CASE WHEN ? != '' THEN ? ELSE worker END,
                        batch_id = CASE WHEN ? != '' THEN ? ELSE batch_id END,
                        task_ref = CASE WHEN ? != '' THEN ? ELSE task_ref END,
                        size_bytes = CASE WHEN ? IS NOT NULL AND ? > 0 THEN ? ELSE size_bytes END,
                        error_message = ?,
                        updated_at = ?
                    WHERE link_id = ? AND file_key = ?
                    """,
                    (
                        status,
                        str(u.get("worker") or ""),
                        str(u.get("worker") or ""),
                        str(u.get("batch_id") or ""),
                        str(u.get("batch_id") or ""),
                        str(u.get("task_ref") or ""),
                        str(u.get("task_ref") or ""),
                        size_val,
                        size_val,
                        size_val,
                        sanitize_error_message(u.get("error_message")),
                        now,
                        link_id,
                        file_key,
                    ),
                )
                changed += cur.rowcount
            if changed:
                agg = conn.execute(
                    "SELECT COALESCE(SUM(size_bytes), 0) AS total_b FROM shared_link_files WHERE link_id=? AND kind='file'",
                    (link_id,),
                ).fetchone()
                total_b = int(agg["total_b"] or 0) if agg else 0
                conn.execute(
                    """
                    UPDATE shared_links SET
                        total_bytes = MAX(total_bytes, ?),
                        estimated_exceeds_6gb = CASE WHEN MAX(total_bytes, ?) > ? THEN 1 ELSE estimated_exceeds_6gb END,
                        updated_at = ?
                    WHERE link_id = ?
                    """,
                    (total_b, total_b, SHARED_LINK_THRESHOLD_BYTES, now, link_id),
                )
        return changed

    def update_link_target(
        self,
        link_id: str,
        *,
        last_worker: str = "",
        last_directory: str = "",
        last_route: str = "",
        last_batch_id: str = "",
        account_id: str = "",
    ) -> None:
        now = _utc_now()
        clean_route = last_route if last_route in {"non", "tor"} else ""
        with self._db() as conn:
            conn.execute(
                """
                UPDATE shared_links SET
                    last_worker = CASE WHEN ? != '' THEN ? ELSE last_worker END,
                    last_directory = CASE WHEN ? != '' THEN ? ELSE last_directory END,
                    last_route = CASE WHEN ? != '' THEN ? ELSE last_route END,
                    last_batch_id = CASE WHEN ? != '' THEN ? ELSE last_batch_id END,
                    account_id = CASE WHEN ? != '' THEN ? ELSE account_id END,
                    updated_at = ?
                WHERE link_id = ?
                """,
                (
                    last_worker, last_worker,
                    last_directory, last_directory,
                    clean_route, clean_route,
                    last_batch_id, last_batch_id,
                    account_id, account_id,
                    now, link_id,
                ),
            )

    def delete_link(self, link_id: str) -> bool:
        clean_id = str(link_id or "").strip()
        if not clean_id:
            return False
        with self._db() as conn:
            conn.execute("DELETE FROM shared_link_files WHERE link_id=?", (clean_id,))
            cur = conn.execute("DELETE FROM shared_links WHERE link_id=?", (clean_id,))
            return cur.rowcount > 0
