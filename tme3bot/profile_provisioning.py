from __future__ import annotations

import io
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
import zipfile
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from tme3bot.background_schedule import run_event_driven_loop

from tme3bot.names import normalize_profile_name
from tme3bot.worker_registry import worker_names_for_mode


MAX_SESSION_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_PROFILE_BUNDLE_BYTES = 300 * 1024 * 1024
LOCAL_ONLY_PROVISIONING_SOURCES = frozenset({"local_upload", "local_login"})
_PROFILE_LOGIN_TTL_SECONDS = 15 * 60
_PHONE_RE = re.compile(r"^[+0-9(). -]{4,32}$")


def profile_transfer_is_secure(worker_url: str) -> bool:
    """Allow HTTPS remote workers and explicit internal Compose service hosts."""
    try:
        parsed = urlsplit(str(worker_url))
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            return False
        return parsed.scheme == "https" or (
            parsed.scheme == "http"
            and parsed.hostname
            in {"worker-local", "resolver", "local", "localhost", "127.0.0.1", "::1"}
        )
    except ValueError:
        return False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_zip_entries(
    data: bytes, max_bytes: int = MAX_SESSION_ARCHIVE_BYTES
) -> list[tuple[zipfile.ZipInfo, tuple[str, ...]]]:
    if not data or len(data) > max_bytes:
        raise ValueError("Ukuran ZIP sesi kosong atau melebihi batas.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError("File sesi harus berupa ZIP yang valid.") from exc
    if len(infos) > 10_000:
        raise ValueError("ZIP sesi memiliki terlalu banyak file.")
    total = 0
    normalized: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
    seen: set[tuple[str, ...]] = set()
    for info in infos:
        path = PurePosixPath(info.filename.replace("\\", "/"))
        parts = tuple(part for part in path.parts if part not in {"", "."})
        mode = info.external_attr >> 16
        if (
            path.is_absolute()
            or not parts
            or any(part == ".." for part in parts)
            or stat.S_ISLNK(mode)
        ):
            raise ValueError("ZIP sesi berisi path yang tidak aman.")
        if any(len(part.encode("utf-8")) > 255 for part in parts) or len(
            "/".join(parts).encode("utf-8")
        ) > 1024:
            raise ValueError("ZIP sesi memiliki nama file terlalu panjang.")
        if parts in seen:
            raise ValueError("ZIP sesi berisi nama file duplikat.")
        seen.add(parts)
        if info.flag_bits & 0x1:
            raise ValueError("ZIP sesi terenkripsi tidak didukung.")
        total += int(info.file_size)
        if info.file_size < 0 or total > max_bytes:
            raise ValueError("Ukuran isi ZIP sesi melebihi batas.")
        normalized.append((info, parts))
    return normalized


def extract_single_session(data: bytes) -> dict[str, bytes]:
    """Read a ZIP containing exactly one top-level .tdl directory."""
    entries = _safe_zip_entries(data)
    files: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info, parts in entries:
            if info.is_dir():
                continue
            if len(parts) < 2 or parts[0] != ".tdl":
                raise ValueError("ZIP harus berisi satu folder .tdl/ pada root.")
            relative = "/".join(parts[1:])
            files[relative] = archive.read(info)
    if not any(name.startswith("data/") and payload for name, payload in files.items()):
        raise ValueError("Folder .tdl tidak berisi database sesi TDL.")
    return files


def build_profile_bundle(single_session: dict[str, bytes], telegram_user_id: int) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for root in ("root/.tdl", "user1/.tdl"):
            for name, data in single_session.items():
                archive.writestr(f"{root}/{name}", data)
        archive.writestr(
            "identity.json",
            json.dumps(
                {
                    "telegram_user_id": int(telegram_user_id),
                    "tdl_user_id": int(telegram_user_id),
                },
                separators=(",", ":"),
            ),
        )
    return output.getvalue()


def validate_profile_bundle(data: bytes) -> list[tuple[zipfile.ZipInfo, tuple[str, ...]]]:
    entries = _safe_zip_entries(data, MAX_PROFILE_BUNDLE_BYTES)
    found = {"root/.tdl": False, "user1/.tdl": False}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info, parts in entries:
            path = "/".join(parts)
            for root in found:
                if path.startswith(root + "/") and not info.is_dir():
                    found[root] = True
            if path not in {"identity.json", "root", "user1", "root/.tdl", "user1/.tdl"} and not (
                path.startswith("root/.tdl/") or path.startswith("user1/.tdl/")
            ):
                raise ValueError("Bundle profil memiliki struktur yang tidak dikenal.")
    if not all(found.values()):
        raise ValueError("Bundle harus memiliki sesi root/.tdl dan user1/.tdl.")
    return entries


def profile_bundle_identity(data: bytes) -> int:
    """Read the Telegram identity embedded in a validated bundle."""
    validate_profile_bundle(data)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            identity = json.loads(archive.read("identity.json").decode("utf-8"))
        if not isinstance(identity, dict):
            raise TypeError("Identity bundle harus berupa object.")
        return int(identity.get("telegram_user_id", identity.get("tdl_user_id")))
    except (KeyError, ValueError, TypeError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
        raise ValueError("Identity bundle profil tidak valid.") from exc


class ProfileProvisioningStore:
    """Persistent encrypted session vault and profile distribution state."""

    def __init__(self, database: Path, vault_root: Path) -> None:
        self.database = Path(database)
        self.vault_root = Path(vault_root)
        self.key_path = self.vault_root / "vault.key"
        self.vault_root.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(self.vault_root, 0o700)
        self._lock = threading.RLock()
        self._key = self._load_or_create_key()
        self._initialize()

    def _load_or_create_key(self) -> bytes:
        try:
            key = self.key_path.read_bytes()
            if len(key) != 32:
                raise RuntimeError("Kunci profile vault tidak valid.")
            if os.name == "posix":
                os.chmod(self.key_path, 0o600)
            return key
        except FileNotFoundError:
            if self.database.exists():
                db = None
                try:
                    db = sqlite3.connect(self.database)
                    present = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_sessions'"
                    ).fetchone()
                    if present and db.execute("SELECT 1 FROM profile_sessions LIMIT 1").fetchone():
                        raise RuntimeError("Kunci profile vault hilang; data sesi terenkripsi tidak dapat dibuka.")
                except sqlite3.Error:
                    pass
                finally:
                    if db is not None:
                        db.close()
            key = AESGCM.generate_key(bit_length=256)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            try:
                fd = os.open(str(self.key_path), flags, 0o600)
            except FileExistsError:
                for _ in range(50):
                    try:
                        key = self.key_path.read_bytes()
                    except FileNotFoundError:
                        key = b""
                    if len(key) == 32:
                        if os.name == "posix":
                            os.chmod(self.key_path, 0o600)
                        return key
                    time.sleep(0.01)
                raise RuntimeError("Kunci profile vault tidak valid.")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(key)
                    handle.flush()
                    os.fsync(handle.fileno())
            except Exception:
                self.key_path.unlink(missing_ok=True)
                raise
            return key

    def _connect(self) -> sqlite3.Connection:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database, timeout=30)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _db(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._db() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS profile_sessions (
                    profile TEXT PRIMARY KEY,
                    telegram_user_id INTEGER NOT NULL,
                    encrypted_bundle BLOB NOT NULL,
                    active INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    desired_revision INTEGER NOT NULL DEFAULT 0,
                    format_version INTEGER NOT NULL DEFAULT 1,
                    bundle_sha256 TEXT,
                    source_worker TEXT
                );
                CREATE TABLE IF NOT EXISTS profile_session_revisions (
                    profile TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    format_version INTEGER NOT NULL,
                    bundle_sha256 TEXT NOT NULL,
                    telegram_user_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    source_worker TEXT,
                    encrypted_bundle BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(profile, revision)
                );
                CREATE TABLE IF NOT EXISTS profile_provisionings (
                    id TEXT PRIMARY KEY,
                    profile TEXT NOT NULL,
                    actor_user_id INTEGER NOT NULL,
                    bootstrap_worker TEXT NOT NULL,
                    source TEXT NOT NULL,
                    method TEXT,
                    status TEXT NOT NULL,
                    telegram_user_id INTEGER,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS profile_distributions (
                    profile TEXT NOT NULL,
                    worker TEXT NOT NULL,
                    status TEXT NOT NULL,
                    provisioning_id TEXT,
                    error TEXT,
                    updated_at TEXT NOT NULL,
                    desired_revision INTEGER,
                    installed_revision INTEGER,
                    installed_sha256 TEXT,
                    installed_telegram_user_id INTEGER,
                    PRIMARY KEY(profile, worker)
                );
                CREATE TABLE IF NOT EXISTS profile_legacy_candidates (
                    profile TEXT NOT NULL,
                    telegram_user_id INTEGER NOT NULL,
                    source_worker TEXT NOT NULL,
                    discovered_at TEXT NOT NULL,
                    PRIMARY KEY(profile, telegram_user_id, source_worker)
                );
                CREATE TABLE IF NOT EXISTS profile_diagnostic_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL,
                    actor_user_id INTEGER NOT NULL,
                    operation_id TEXT,
                    profile TEXT,
                    worker TEXT,
                    event_type TEXT NOT NULL,
                    code TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_profile_diagnostic_logs_actor_category
                    ON profile_diagnostic_logs(actor_user_id,category,id DESC);
                CREATE INDEX IF NOT EXISTS idx_profile_diagnostic_logs_operation
                    ON profile_diagnostic_logs(operation_id,id);
                CREATE TABLE IF NOT EXISTS profile_install_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile TEXT NOT NULL,
                    worker TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    sequence INTEGER,
                    revision INTEGER,
                    phase TEXT NOT NULL,
                    status TEXT NOT NULL,
                    code TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_profile_install_events_target
                    ON profile_install_events(profile,worker,id DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_profile_install_events_event
                    ON profile_install_events(worker,run_id,sequence)
                    WHERE sequence IS NOT NULL;
                CREATE UNIQUE INDEX IF NOT EXISTS idx_profile_install_events_server_event
                    ON profile_install_events(worker,run_id,phase,status,code)
                    WHERE sequence IS NULL;
                CREATE INDEX IF NOT EXISTS idx_profile_provisionings_status
                    ON profile_provisionings(status, updated_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_profile_sessions_user_id
                    ON profile_sessions(telegram_user_id);
                DROP INDEX IF EXISTS idx_profile_provisionings_pending;
                CREATE UNIQUE INDEX idx_profile_provisionings_pending
                    ON profile_provisionings(profile)
                    WHERE status IN ('authenticating','validating','distributing');
                """
            )
            self._ensure_columns(
                db,
                "profile_sessions",
                {
                    "desired_revision": "INTEGER NOT NULL DEFAULT 0",
                    "format_version": "INTEGER NOT NULL DEFAULT 1",
                    "bundle_sha256": "TEXT",
                    "source_worker": "TEXT",
                },
            )
            self._ensure_columns(
                db,
                "profile_distributions",
                {
                    "desired_revision": "INTEGER",
                    "installed_revision": "INTEGER",
                    "installed_sha256": "TEXT",
                    "installed_telegram_user_id": "INTEGER",
                },
            )
            # Remove the retired worker-pull state on upgrade. Saved bundles
            # are installed through provisioning/distribution operations.
            db.execute("DROP TABLE IF EXISTS profile_sync_requests")
            db.execute("DROP TABLE IF EXISTS profile_sync_operation_events")
            legacy_columns = {
                str(row[1]) for row in db.execute("PRAGMA table_info(profile_distributions)")
            }
            if "sync_requested" in legacy_columns:
                try:
                    db.execute("ALTER TABLE profile_distributions DROP COLUMN sync_requested")
                except sqlite3.OperationalError:
                    # Older SQLite keeps the now-unused compatibility column;
                    # no query or gate reads it.
                    pass
            legacy_log_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profile_sync_logs'"
            ).fetchone()
            if legacy_log_table:
                db.execute(
                    "INSERT OR IGNORE INTO profile_install_events "
                    "(id,profile,worker,run_id,sequence,revision,phase,status,code,details_json,created_at) "
                    "SELECT id,profile,worker,run_id,sequence,revision,phase,status,"
                    "CASE code WHEN 'PROFILE_SYNC_QUEUED' THEN 'PROFILE_INSTALL_QUEUED' "
                    "WHEN 'PROFILE_SYNC_INSTALLED' THEN 'PROFILE_INSTALLED' ELSE code END,"
                    "details_json,created_at FROM profile_sync_logs"
                )
                db.execute("DROP TABLE profile_sync_logs")
            # Additive migration: make each pre-versioned vault row revision 1.
            legacy_rows = db.execute(
                "SELECT profile,telegram_user_id,encrypted_bundle,source,updated_at,desired_revision "
                "FROM profile_sessions WHERE desired_revision=0"
            ).fetchall()
            for row in legacy_rows:
                profile = str(row["profile"])
                plaintext = self._decrypt(profile, bytes(row["encrypted_bundle"]))
                digest = hashlib.sha256(plaintext).hexdigest()
                source_row = db.execute(
                    "SELECT bootstrap_worker FROM profile_provisionings WHERE profile=? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (profile,),
                ).fetchone()
                source_worker = str(source_row[0]) if source_row else None
                db.execute(
                    "INSERT OR IGNORE INTO profile_session_revisions "
                    "(profile,revision,format_version,bundle_sha256,telegram_user_id,source,source_worker,encrypted_bundle,created_at) "
                    "VALUES(?,1,1,?,?,?,?,?,?)",
                    (
                        profile,
                        digest,
                        int(row["telegram_user_id"]),
                        str(row["source"]),
                        source_worker,
                        bytes(row["encrypted_bundle"]),
                        str(row["updated_at"]),
                    ),
                )
                db.execute(
                    "UPDATE profile_sessions SET desired_revision=1,format_version=1,bundle_sha256=?,source_worker=? WHERE profile=?",
                    (digest, source_worker, profile),
                )
                db.execute(
                    "UPDATE profile_distributions SET desired_revision=1, "
                    "installed_revision=CASE WHEN status='ready' THEN 1 ELSE installed_revision END, "
                    "installed_sha256=CASE WHEN status='ready' THEN ? ELSE installed_sha256 END, "
                    "installed_telegram_user_id=CASE WHEN status='ready' THEN ? ELSE installed_telegram_user_id END "
                    "WHERE profile=?",
                    (digest, int(row["telegram_user_id"]), profile),
                )

    @staticmethod
    def _ensure_columns(db: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
        existing = {str(row[1]) for row in db.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    @staticmethod
    def _safe_log_details(category: str, details: dict[str, Any] | None) -> dict[str, Any]:
        details = details if isinstance(details, dict) else {}
        if category == "tts":
            allowed = {
                "ready", "reason_code", "helpers_ready", "capability_ready",
                "profile_session_ready", "helpers", "queued_jobs",
            }
            result = {key: details[key] for key in allowed if key in details}
            for key in ("ready", "helpers_ready", "capability_ready", "profile_session_ready"):
                if key in result:
                    result[key] = bool(result[key])
            if "queued_jobs" in result:
                value = result["queued_jobs"]
                result["queued_jobs"] = max(0, min(1_000_000, int(value))) if isinstance(value, int) else 0
            if "reason_code" in result:
                result["reason_code"] = re.sub(r"[^a-z0-9_-]", "", str(result["reason_code"]).lower())[:64]
            if isinstance(result.get("helpers"), list):
                result["helpers"] = [
                    {
                        "slot": item.get("slot"),
                        "status": item.get("status") if item.get("status") in {"ready", "bootstrapping", "tor_unreachable", "helper_unreachable"} else "helper_unreachable",
                        "bootstrap_percent": item.get("bootstrap_percent") if isinstance(item.get("bootstrap_percent"), int) and 0 <= item.get("bootstrap_percent") <= 100 else None,
                    }
                    for item in result["helpers"]
                    if isinstance(item, dict)
                ][:3]
        else:
            allowed = {"ready", "reason_code", "checks", "attempt", "bundle_size_bytes", "target_count"}
            result = {key: details[key] for key in allowed if key in details}
            if isinstance(result.get("checks"), list):
                result["checks"] = [
                    {
                        "name": re.sub(r"[^a-z0-9_-]", "", str(item.get("name") or "check").lower())[:48],
                        "ready": bool(item.get("ready")),
                        "code": re.sub(r"[^A-Z0-9_-]", "", str(item.get("code") or "").upper())[:64],
                    }
                    for item in result["checks"]
                    if isinstance(item, dict)
                ][:8]
            if "ready" in result:
                result["ready"] = bool(result["ready"])
            if "reason_code" in result:
                result["reason_code"] = re.sub(r"[^A-Z0-9_-]", "", str(result["reason_code"]).upper())[:64]
            for key in ("attempt", "bundle_size_bytes", "target_count"):
                if key in result:
                    value = result[key]
                    result[key] = max(0, min(2**31 - 1, int(value))) if isinstance(value, int) else 0
        # Log payloads are deliberately limited to scalar statuses and bounded lists.
        return result

    def append_diagnostic_log(
        self,
        *,
        category: str,
        actor_user_id: int,
        event_type: str,
        code: str,
        profile: str | None = None,
        worker: str | None = None,
        operation_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        category = str(category)
        if category not in {"tts", "profile_export", "profile_operation"}:
            raise ValueError("Kategori log diagnostik tidak valid.")
        safe_details = self._safe_log_details(category, details)
        event_type = re.sub(r"[^a-z0-9_]", "", str(event_type).lower())[:64] or "event"
        code = re.sub(r"[^A-Z0-9_-]", "", str(code).upper())[:64] or "UNKNOWN"
        created_at = _now()
        with self._lock, self._db() as db:
            db.execute(
                "INSERT INTO profile_diagnostic_logs(category,actor_user_id,operation_id,profile,worker,event_type,code,details_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    category, int(actor_user_id), str(operation_id) if operation_id else None,
                    str(profile)[:48] if profile else None, str(worker)[:253] if worker else None,
                    event_type, code, json.dumps(safe_details, separators=(",", ":")), created_at,
                ),
            )
            db.execute(
                "DELETE FROM profile_diagnostic_logs WHERE id NOT IN "
                "(SELECT id FROM profile_diagnostic_logs ORDER BY id DESC LIMIT 10000)"
            )

    def diagnostic_logs(
        self, actor_user_id: int, category: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        safe_limit = min(500, max(1, int(limit)))
        with self._db() as db:
            rows = db.execute(
                "SELECT id,category,operation_id,profile,worker,event_type,code,details_json,created_at "
                "FROM profile_diagnostic_logs WHERE actor_user_id=? AND category=? ORDER BY id DESC LIMIT ?",
                (int(actor_user_id), str(category), safe_limit),
            ).fetchall()
        return [self._diagnostic_log_row(row) for row in rows]

    def append_profile_install_event(
        self,
        *,
        profile: str,
        worker: str,
        run_id: str,
        phase: str,
        status: str,
        code: str = "",
        revision: int | None = None,
        sequence: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> int | None:
        safe_details = self._safe_profile_install_details(details)
        now = _now()
        with self._lock, self._db() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO profile_install_events "
                "(profile,worker,run_id,sequence,revision,phase,status,code,details_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    str(profile)[:48], str(worker)[:253], str(run_id)[:64],
                    int(sequence) if sequence is not None else None,
                    int(revision) if revision is not None else None,
                    re.sub(r"[^a-z0-9_-]", "", str(phase).lower())[:64] or "event",
                    str(status)[:24],
                    re.sub(r"[^A-Z0-9_-]", "", str(code).upper())[:64],
                    json.dumps(safe_details, separators=(",", ":")), now,
                ),
            )
            db.execute(
                "DELETE FROM profile_install_events WHERE id NOT IN "
                "(SELECT id FROM profile_install_events ORDER BY id DESC LIMIT 50000)"
            )
            return int(cursor.lastrowid) if cursor.rowcount else None

    def profile_install_events(
        self, profile: str, worker: str, *, after_id: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        safe_limit = min(500, max(1, int(limit)))
        with self._db() as db:
            latest = db.execute(
                "SELECT run_id,status FROM profile_install_events "
                "WHERE profile=? AND worker=? ORDER BY id DESC LIMIT 1",
                (str(profile), str(worker)),
            ).fetchone()
            if int(after_id) <= 0:
                rows = db.execute(
                    "SELECT id,profile,worker,run_id,sequence,revision,phase,status,code,details_json,created_at "
                    "FROM profile_install_events WHERE profile=? AND worker=? ORDER BY id DESC LIMIT ?",
                    (str(profile), str(worker), safe_limit),
                ).fetchall()[::-1]
            else:
                rows = db.execute(
                    "SELECT id,profile,worker,run_id,sequence,revision,phase,status,code,details_json,created_at "
                    "FROM profile_install_events WHERE profile=? AND worker=? AND id>? ORDER BY id LIMIT ?",
                    (str(profile), str(worker), int(after_id), safe_limit),
                ).fetchall()
        items = []
        for row in rows:
            try:
                details = json.loads(str(row["details_json"]))
            except (TypeError, ValueError, json.JSONDecodeError):
                details = {}
            items.append({
                "id": int(row["id"]),
                "profile": str(row["profile"]),
                "worker": str(row["worker"]),
                "run_id": str(row["run_id"]),
                "sequence": int(row["sequence"]) if row["sequence"] is not None else None,
                "revision": int(row["revision"]) if row["revision"] is not None else None,
                "phase": str(row["phase"]),
                "status": str(row["status"]),
                "code": str(row["code"]),
                "details": details if isinstance(details, dict) else {},
                "created_at": str(row["created_at"]),
            })
        last_id = items[-1]["id"] if items else max(0, int(after_id))
        latest_status = str(latest["status"]) if latest else ""
        return {
            "items": items,
            "next_after_id": last_id,
            "latest_run_id": str(latest["run_id"]) if latest else None,
            "latest_status": latest_status or None,
            "active": latest_status in {"queued", "running", "waiting"},
        }

    @staticmethod
    def _safe_profile_install_details(details: dict[str, Any] | None) -> dict[str, Any]:
        if not isinstance(details, dict):
            return {}
        allowed = {"desired_revision", "installed_revision", "bundle_bytes", "entry_count", "attempt"}
        result: dict[str, Any] = {}
        for key in allowed:
            value = details.get(key)
            if type(value) is int:
                result[key] = max(0, min(2**31 - 1, value))
        return result

    def operation_accepts_bundle(self, operation_id: str) -> bool:
        with self._db() as db:
            row = db.execute(
                "SELECT status,source FROM profile_provisionings WHERE id=?", (str(operation_id),)
            ).fetchone()
        return bool(row is not None and str(row["status"]) == "validating" and str(row["source"]) == "adoption")

    def provisioning_logs(self, operation_id: str, actor_user_id: int, limit: int = 500) -> list[dict[str, Any]] | None:
        safe_limit = min(500, max(1, int(limit)))
        with self._db() as db:
            owner = db.execute(
                "SELECT actor_user_id FROM profile_provisionings WHERE id=?", (str(operation_id),)
            ).fetchone()
            if owner is None or int(owner["actor_user_id"]) != int(actor_user_id):
                return None
            rows = db.execute(
                "SELECT id,category,operation_id,profile,worker,event_type,code,details_json,created_at "
                "FROM profile_diagnostic_logs WHERE operation_id=? ORDER BY id DESC LIMIT ?",
                (str(operation_id), safe_limit),
            ).fetchall()
        return [self._diagnostic_log_row(row) for row in rows]

    @staticmethod
    def _diagnostic_log_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            details = json.loads(str(row["details_json"]))
        except (TypeError, ValueError, json.JSONDecodeError):
            details = {}
        return {
            "id": int(row["id"]),
            "category": str(row["category"]),
            "operation_id": str(row["operation_id"]) if row["operation_id"] else None,
            "profile": str(row["profile"]) if row["profile"] else None,
            "worker": str(row["worker"]) if row["worker"] else None,
            "event": str(row["event_type"]),
            "code": str(row["code"]),
            "details": details if isinstance(details, dict) else {},
            "created_at": str(row["created_at"]),
        }

    def _encrypt(self, profile: str, data: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + AESGCM(self._key).encrypt(nonce, data, profile.encode("utf-8"))

    def _decrypt(self, profile: str, data: bytes) -> bytes:
        return AESGCM(self._key).decrypt(data[:12], data[12:], profile.encode("utf-8"))

    def begin(
        self,
        *,
        profile: str,
        actor_user_id: int,
        bootstrap_worker: str,
        source: str,
        method: str | None = None,
        target_workers: list[str],
        status: str = "authenticating",
    ) -> str:
        if status not in {"authenticating", "validating"}:
            raise ValueError("Status provisioning awal tidak valid.")
        operation_id = str(uuid.uuid4())
        now = _now()
        with self._lock, self._db() as db:
            try:
                db.execute(
                    "INSERT INTO profile_provisionings(id,profile,actor_user_id,bootstrap_worker,source,method,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (operation_id, profile, int(actor_user_id), bootstrap_worker, source, method, status, now, now),
                )
            except sqlite3.IntegrityError as exc:
                raise FileExistsError("Profil sedang menjalani provisioning lain.") from exc
            for worker in target_workers:
                db.execute(
                    "INSERT INTO profile_distributions(profile,worker,status,provisioning_id,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(profile,worker) DO UPDATE SET status='waiting',provisioning_id=excluded.provisioning_id,error=NULL,updated_at=excluded.updated_at",
                    (profile, worker, "waiting", operation_id, now),
                )
        return operation_id

    def store_bundle(self, operation_id: str, user_id: int, bundle: bytes) -> None:
        validate_profile_bundle(bundle)
        if profile_bundle_identity(bundle) != int(user_id):
            raise ValueError("Identity bundle tidak cocok dengan sesi TDL.")
        now = _now()
        bundle_sha256 = hashlib.sha256(bundle).hexdigest()
        with self._lock, self._db() as db:
            row = db.execute(
                "SELECT profile,source,status,bootstrap_worker FROM profile_provisionings WHERE id=?", (operation_id,)
            ).fetchone()
            if row is None:
                raise KeyError(operation_id)
            if str(row["status"]) not in {"authenticating", "validating"}:
                raise ValueError("Provisioning profil sudah tidak menerima sesi.")
            profile = str(row["profile"])
            latest = db.execute(
                "SELECT COALESCE(MAX(revision),0) FROM profile_session_revisions WHERE profile=?",
                (profile,),
            ).fetchone()
            revision = int(latest[0] or 0) + 1
            encrypted_bundle = self._encrypt(profile, bundle)
            db.execute(
                "INSERT INTO profile_session_revisions "
                "(profile,revision,format_version,bundle_sha256,telegram_user_id,source,source_worker,encrypted_bundle,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    profile,
                    revision,
                    1,
                    bundle_sha256,
                    int(user_id),
                    str(row["source"]),
                    str(row["bootstrap_worker"]),
                    encrypted_bundle,
                    now,
                ),
            )
            try:
                db.execute(
                    "INSERT INTO profile_sessions(profile,telegram_user_id,encrypted_bundle,active,source,updated_at,desired_revision,format_version,bundle_sha256,source_worker) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(profile) DO UPDATE SET telegram_user_id=excluded.telegram_user_id,encrypted_bundle=excluded.encrypted_bundle,active=0,source=excluded.source,updated_at=excluded.updated_at,desired_revision=excluded.desired_revision,format_version=excluded.format_version,bundle_sha256=excluded.bundle_sha256,source_worker=excluded.source_worker",
                    (
                        profile,
                        int(user_id),
                        encrypted_bundle,
                        0,
                        str(row["source"]),
                        now,
                        revision,
                        1,
                        bundle_sha256,
                        str(row["bootstrap_worker"]),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise FileExistsError("Akun Telegram tersebut sudah terdaftar pada profil lain.") from exc
            is_adoption = str(row["source"]) == "adoption"
            if not is_adoption:
                db.execute(
                    "UPDATE profile_distributions SET status='waiting',error=NULL,desired_revision=?,installed_revision=NULL,installed_sha256=NULL,installed_telegram_user_id=NULL,updated_at=? WHERE profile=?",
                    (revision, now, profile),
                )
            db.execute(
                "DELETE FROM profile_legacy_candidates WHERE profile=?", (profile,)
            )
            db.execute(
                "UPDATE profile_provisionings SET telegram_user_id=?,status=?,error=NULL,updated_at=? WHERE id=?",
                (int(user_id), "stored" if is_adoption else "distributing", now, operation_id),
            )

    def delete_bundle(self, profile: str) -> bool:
        """Remove only the encrypted Vault copy; worker-local sessions are untouched."""
        with self._lock, self._db() as db:
            exists = db.execute(
                "SELECT 1 FROM profile_sessions WHERE profile=?", (str(profile),)
            ).fetchone()
            if exists is None:
                return False
            active = db.execute(
                "SELECT 1 FROM profile_provisionings WHERE profile=? "
                "AND status IN ('authenticating','validating','distributing') LIMIT 1",
                (str(profile),),
            ).fetchone()
            installing = db.execute(
                "SELECT 1 FROM profile_distributions WHERE profile=? AND status='installing' LIMIT 1",
                (str(profile),),
            ).fetchone()
            if active or installing:
                raise ValueError("Operasi Vault profil masih berjalan.")
            db.execute("DELETE FROM profile_distributions WHERE profile=?", (str(profile),))
            db.execute("DELETE FROM profile_session_revisions WHERE profile=?", (str(profile),))
            db.execute("DELETE FROM profile_sessions WHERE profile=?", (str(profile),))
        return True

    def discard_local_provisioning_bundle(self, profile: str, operation_id: str) -> bool:
        """Discard temporary encrypted staging after a local-only install succeeds."""
        with self._lock, self._db() as db:
            operation = db.execute(
                "SELECT source,status,bootstrap_worker,updated_at FROM profile_provisionings WHERE id=? AND profile=?",
                (str(operation_id), str(profile)),
            ).fetchone()
            if operation is None or str(operation["source"]) not in LOCAL_ONLY_PROVISIONING_SOURCES:
                return False
            if str(operation["status"]) != "active":
                return False
            current_bundle = db.execute(
                "SELECT source,source_worker,updated_at FROM profile_sessions WHERE profile=?",
                (str(profile),),
            ).fetchone()
            # A completed local-only operation can remain in the operation log
            # indefinitely. Only discard the bundle that operation itself
            # staged; a later Vault adoption/upload for the same profile must
            # survive recovery of the older operation.
            if (
                current_bundle is None
                or str(current_bundle["source"] or "") != str(operation["source"])
                or str(current_bundle["source_worker"] or "") != str(operation["bootstrap_worker"] or "")
                or str(current_bundle["updated_at"] or "") != str(operation["updated_at"] or "")
            ):
                return False
            pending = db.execute(
                "SELECT 1 FROM profile_distributions WHERE profile=? AND provisioning_id=? AND status!='ready' LIMIT 1",
                (str(profile), str(operation_id)),
            ).fetchone()
            if pending is not None:
                return False
            db.execute("DELETE FROM profile_session_revisions WHERE profile=?", (str(profile),))
            db.execute("DELETE FROM profile_sessions WHERE profile=?", (str(profile),))
        return True

    def completed_local_provisioning_staging(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT p.id,p.profile,s.telegram_user_id FROM profile_provisionings p "
                "JOIN profile_sessions s ON s.profile=p.profile "
                "AND s.source=p.source AND COALESCE(s.source_worker,'')=p.bootstrap_worker "
                "AND s.updated_at=p.updated_at "
                "WHERE p.source IN ('local_upload','local_login') AND p.status='active' "
                "ORDER BY p.updated_at"
            ).fetchall()
        return [
            {"id": str(row["id"]), "profile": str(row["profile"]), "telegram_user_id": int(row["telegram_user_id"])}
            for row in rows
        ]

    def bundle(self, profile: str) -> tuple[int, bytes] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT telegram_user_id,encrypted_bundle FROM profile_session_revisions "
                "WHERE profile=? AND revision=(SELECT desired_revision FROM profile_sessions WHERE profile=?)",
                (profile, profile),
            ).fetchone()
            if row is None:
                row = db.execute(
                    "SELECT telegram_user_id,encrypted_bundle FROM profile_sessions WHERE profile=?",
                    (profile,),
                ).fetchone()
        if row is None:
            return None
        return int(row["telegram_user_id"]), self._decrypt(profile, bytes(row["encrypted_bundle"]))

    def bundle_for_revision(self, profile: str, revision: int) -> dict[str, Any] | None:
        """Read one immutable Vault revision without changing worker assignment."""
        with self._db() as db:
            row = db.execute(
                "SELECT profile,revision,bundle_sha256,telegram_user_id,encrypted_bundle "
                "FROM profile_session_revisions WHERE profile=? AND revision=?",
                (str(profile), int(revision)),
            ).fetchone()
        if row is None:
            return None
        bundle = self._decrypt(str(row["profile"]), bytes(row["encrypted_bundle"]))
        if hashlib.sha256(bundle).hexdigest() != str(row["bundle_sha256"]):
            raise ValueError("PROFILE_REVISION_CHECKSUM_INVALID")
        return {
            "profile": str(row["profile"]),
            "revision": int(row["revision"]),
            "bundle_sha256": str(row["bundle_sha256"]),
            "telegram_user_id": int(row["telegram_user_id"]),
            "bundle": bundle,
        }

    def desired_revision(self, profile: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT profile,desired_revision,format_version,bundle_sha256,telegram_user_id,source,source_worker "
                "FROM profile_sessions WHERE profile=?",
                (str(profile),),
            ).fetchone()
        if row is None or int(row["desired_revision"] or 0) < 1 or not row["bundle_sha256"]:
            return None
        return {
            "profile": str(row["profile"]),
            "revision": int(row["desired_revision"]),
            "format_version": int(row["format_version"]),
            "bundle_sha256": str(row["bundle_sha256"]),
            "telegram_user_id": int(row["telegram_user_id"]),
            "source": str(row["source"]),
            "source_worker": str(row["source_worker"] or ""),
        }

    def vaulted_identities(self) -> dict[str, int]:
        with self._db() as db:
            rows = db.execute(
                "SELECT profile,telegram_user_id FROM profile_sessions ORDER BY profile"
            ).fetchall()
        return {str(row["profile"]): int(row["telegram_user_id"]) for row in rows}

    def is_vaulted(self, profile: str) -> bool:
        with self._db() as db:
            return db.execute(
                "SELECT 1 FROM profile_sessions WHERE profile=?", (str(profile),)
            ).fetchone() is not None

    def record_legacy_discovery(
        self, profile: str, telegram_user_id: int, source_worker: str = "legacy-unattributed"
    ) -> bool:
        """Keep old worker identity reports as adoption candidates, never as vault data."""
        normalized = normalize_profile_name(profile)
        if not normalized:
            raise ValueError("Nama profile tidak valid.")
        with self._lock, self._db() as db:
            if db.execute(
                "SELECT 1 FROM profile_sessions WHERE profile=?", (normalized,)
            ).fetchone():
                return False
            db.execute(
                "INSERT INTO profile_legacy_candidates(profile,telegram_user_id,source_worker,discovered_at) "
                "VALUES(?,?,?,?) ON CONFLICT(profile,telegram_user_id,source_worker) "
                "DO UPDATE SET discovered_at=excluded.discovered_at",
                (normalized, int(telegram_user_id), str(source_worker)[:253], _now()),
            )
        return True

    def legacy_candidates(self, profile: str | None = None) -> list[dict[str, Any]]:
        with self._db() as db:
            if profile is None:
                rows = db.execute(
                    "SELECT profile,source_worker,discovered_at FROM profile_legacy_candidates ORDER BY profile,source_worker"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT profile,source_worker,discovered_at FROM profile_legacy_candidates WHERE profile=? ORDER BY source_worker",
                    (str(profile),),
                ).fetchall()
        return [
            {"profile": str(row["profile"]), "source_worker": str(row["source_worker"]), "discovered_at": str(row["discovered_at"])}
            for row in rows
        ]

    def distribution_provisioning_id(self, profile: str, worker: str) -> str | None:
        with self._db() as db:
            row = db.execute(
                "SELECT provisioning_id FROM profile_distributions WHERE profile=? AND worker=?",
                (str(profile), str(worker)),
            ).fetchone()
        return str(row[0]) if row and row[0] else None

    def active_profiles(self) -> list[str]:
        with self._db() as db:
            rows = db.execute(
                "SELECT profile FROM profile_sessions WHERE active=1 ORDER BY profile"
            ).fetchall()
        return [str(row["profile"]) for row in rows]

    def activate_profile(self, profile: str) -> int:
        """Activate the stored Vault profile independently of worker installs."""
        with self._lock, self._db() as db:
            cursor = db.execute(
                "UPDATE profile_sessions SET active=1,updated_at=? WHERE profile=?",
                (_now(), str(profile)),
            )
            if cursor.rowcount != 1:
                raise KeyError(profile)
            row = db.execute(
                "SELECT telegram_user_id FROM profile_sessions WHERE profile=?",
                (str(profile),),
            ).fetchone()
            db.execute(
                "UPDATE profile_provisionings SET status='active',updated_at=?,error=NULL "
                "WHERE profile=? AND status IN ('stored','distributing')",
                (_now(), str(profile)),
            )
        return int(row["telegram_user_id"])

    def mark_active(self, operation_id: str) -> tuple[str, int]:
        now = _now()
        with self._lock, self._db() as db:
            row = db.execute(
                "SELECT profile,telegram_user_id FROM profile_sessions WHERE profile=(SELECT profile FROM profile_provisionings WHERE id=?)",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise KeyError(operation_id)
            profile = str(row["profile"])
            user_id = int(row["telegram_user_id"])
            pending = db.execute(
                "SELECT COUNT(*) AS total FROM profile_distributions WHERE profile=? AND provisioning_id=? AND status!='ready'",
                (profile, operation_id),
            ).fetchone()
            if pending and int(pending["total"]):
                return profile, user_id
            db.execute("UPDATE profile_sessions SET active=1,updated_at=? WHERE profile=?", (now, profile))
            db.execute(
                "UPDATE profile_provisionings SET status='active',updated_at=?,error=NULL WHERE id=?",
                (now, operation_id),
            )
            return profile, user_id

    def update_distribution(
        self, profile: str, worker: str, status: str, error: str | None = None,
        provisioning_id: str | None = None,
    ) -> None:
        with self._lock, self._db() as db:
            db.execute(
                "INSERT INTO profile_distributions(profile,worker,status,provisioning_id,error,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(profile,worker) DO UPDATE SET status=excluded.status,provisioning_id=COALESCE(excluded.provisioning_id,profile_distributions.provisioning_id),error=excluded.error,updated_at=excluded.updated_at",
                (profile, worker, status, provisioning_id, error, _now()),
            )
            revision = db.execute(
                "SELECT desired_revision,bundle_sha256,telegram_user_id FROM profile_sessions WHERE profile=?",
                (str(profile),),
            ).fetchone()
            if revision is not None:
                if status == "ready":
                    db.execute(
                        "UPDATE profile_distributions SET desired_revision=?,installed_revision=?,installed_sha256=?,installed_telegram_user_id=? WHERE profile=? AND worker=?",
                        (
                            int(revision["desired_revision"]),
                            int(revision["desired_revision"]),
                            str(revision["bundle_sha256"] or ""),
                            int(revision["telegram_user_id"]),
                            str(profile),
                            str(worker),
                        ),
                    )
                else:
                    db.execute(
                        "UPDATE profile_distributions SET desired_revision=? WHERE profile=? AND worker=?",
                        (int(revision["desired_revision"]), str(profile), str(worker)),
                    )

    def provisioning(self, operation_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM profile_provisionings WHERE id=?", (operation_id,)
            ).fetchone()
            targets = db.execute(
                "SELECT worker,status,error,updated_at,desired_revision,installed_revision FROM profile_distributions WHERE provisioning_id=? ORDER BY worker",
                (operation_id,),
            ).fetchall()
        if row is None:
            return None
        return {
            "id": str(row["id"]),
            "profile": str(row["profile"]),
            "actor_user_id": int(row["actor_user_id"]),
            "source": str(row["source"]),
            "bootstrap_worker": str(row["bootstrap_worker"]),
            "status": str(row["status"]),
            "error": str(row["error"] or ""),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "workers": [
                {
                    "worker": str(item["worker"]),
                    "status": str(item["status"]),
                    "error": str(item["error"] or ""),
                    "updated_at": str(item["updated_at"]),
                    "desired_revision": int(item["desired_revision"]) if item["desired_revision"] is not None else None,
                    "installed_revision": int(item["installed_revision"]) if item["installed_revision"] is not None else None,
                }
                for item in targets
            ],
        }

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._db() as db:
            profiles = db.execute(
                "SELECT profile,active,source,updated_at,desired_revision,format_version,bundle_sha256,source_worker "
                "FROM profile_sessions ORDER BY profile"
            ).fetchall()
            results = []
            for profile in profiles:
                workers = db.execute(
                    "SELECT worker,status,error,updated_at,desired_revision,installed_revision,installed_sha256,installed_telegram_user_id "
                    "FROM profile_distributions WHERE profile=? ORDER BY worker",
                    (profile["profile"],),
                ).fetchall()
                results.append(
                    {
                        "name": str(profile["profile"]),
                        "active": bool(profile["active"]),
                        "source": str(profile["source"]),
                        "updated_at": str(profile["updated_at"]),
                        "desired_revision": int(profile["desired_revision"]),
                        "format_version": int(profile["format_version"]),
                        "bundle_sha256": str(profile["bundle_sha256"] or ""),
                        "source_worker": str(profile["source_worker"] or ""),
                        "workers": [
                            {
                                "worker": str(item["worker"]),
                                "status": str(item["status"]),
                                "error": str(item["error"] or ""),
                                "updated_at": str(item["updated_at"]),
                                "desired_revision": int(item["desired_revision"]) if item["desired_revision"] is not None else None,
                                "installed_revision": int(item["installed_revision"]) if item["installed_revision"] is not None else None,
                                "installed_sha256": str(item["installed_sha256"] or ""),
                            }
                            for item in workers
                        ],
                    }
                )
        return results

    def pending_operations(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT id,profile,bootstrap_worker,source,method,status,updated_at FROM profile_provisionings WHERE status IN ('validating','distributing')"
            ).fetchall()
        return [dict(row) for row in rows]

    def all_provisionings(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT id,profile,actor_user_id,source,method,status,updated_at FROM profile_provisionings WHERE status NOT IN ('cancelled') ORDER BY updated_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def fail(self, operation_id: str, error: str) -> None:
        with self._lock, self._db() as db:
            db.execute(
                "UPDATE profile_provisionings SET status='failed',error=?,updated_at=? WHERE id=? AND status!='cancelled'",
                (str(error)[:240], _now(), operation_id),
            )

    def mark_validating(self, operation_id: str) -> bool:
        with self._lock, self._db() as db:
            cursor = db.execute(
                "UPDATE profile_provisionings SET status='validating',error=NULL,updated_at=? WHERE id=? AND status='authenticating'",
                (_now(), operation_id),
            )
            return cursor.rowcount == 1

    def set_error(self, operation_id: str, error: str) -> None:
        with self._lock, self._db() as db:
            db.execute(
                "UPDATE profile_provisionings SET error=?,updated_at=? WHERE id=? AND status='validating'",
                (str(error)[:240], _now(), operation_id),
            )

    def waiting_distributions(self) -> list[tuple[str, str, str | None]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT profile,worker,provisioning_id FROM profile_distributions "
                "WHERE provisioning_id IS NOT NULL AND status IN ('waiting','failed') ORDER BY updated_at"
            ).fetchall()
        return [(str(row["profile"]), str(row["worker"]), row["provisioning_id"]) for row in rows]

    def begin_distribution_install(self, profile: str, worker: str) -> bool:
        """Claim one pending install so a concurrent local deletion can see it."""
        with self._lock, self._db() as db:
            cursor = db.execute(
                "UPDATE profile_distributions SET status='installing',error=NULL,updated_at=? "
                "WHERE profile=? AND worker=? AND status IN ('waiting','failed')",
                (_now(), str(profile), str(worker)),
            )
            return cursor.rowcount == 1

    def distribution_install_active(self, profile: str, worker: str) -> bool:
        with self._db() as db:
            row = db.execute(
                "SELECT 1 FROM profile_distributions WHERE profile=? AND worker=? AND status='installing'",
                (str(profile), str(worker)),
            ).fetchone()
        return row is not None

    def mark_local_profile_deleted(self, profile: str, worker: str) -> None:
        """Suspend prior automatic installs after an operator removes a local copy."""
        now = _now()
        with self._lock, self._db() as db:
            db.execute(
                "UPDATE profile_distributions SET status='removed_locally',error=NULL,updated_at=? "
                "WHERE profile=? AND worker=?",
                (now, str(profile), str(worker)),
            )

    def recover_interrupted_distributions(self) -> int:
        """Return installs left in-flight by a stopped backend to the retry queue."""
        with self._lock, self._db() as db:
            cursor = db.execute(
                "UPDATE profile_distributions SET status='waiting',error=NULL,updated_at=? WHERE status='installing'",
                (_now(),),
            )
            return int(cursor.rowcount)

    def cancel(self, operation_id: str) -> dict[str, Any]:
        info = self.provisioning(operation_id)
        if info is None:
            raise KeyError(operation_id)
        with self._lock, self._db() as db:
            if info["status"] in {"active", "stored"}:
                raise ValueError("Provisioning yang sudah selesai tidak dapat dibatalkan.")
            rows = db.execute(
                "SELECT profile,worker,status FROM profile_distributions WHERE provisioning_id=?",
                (operation_id,),
            ).fetchall()
            db.execute("UPDATE profile_provisionings SET status='cancelled',updated_at=? WHERE id=?", (_now(), operation_id))
            db.execute("DELETE FROM profile_sessions WHERE profile=? AND active=0", (info["profile"],))
            db.execute("DELETE FROM profile_session_revisions WHERE profile=? AND NOT EXISTS (SELECT 1 FROM profile_sessions WHERE profile=? )", (info["profile"], info["profile"]))
            db.execute("DELETE FROM profile_distributions WHERE profile=? AND provisioning_id=?", (info["profile"], operation_id))
        return {"profile": info["profile"], "workers": [(str(row["worker"]), str(row["status"])) for row in rows], "source": info["source"]}

    def retry(self, operation_id: str, source_worker: str | None = None) -> None:
        with self._lock, self._db() as db:
            row = db.execute("SELECT profile,status,source,bootstrap_worker FROM profile_provisionings WHERE id=?", (operation_id,)).fetchone()
            if row is None:
                raise KeyError(operation_id)
            if str(row["status"]) == "active":
                db.execute("UPDATE profile_distributions SET status='waiting',error=NULL,updated_at=? WHERE profile=? AND status IN ('waiting','failed','removed_locally')", (_now(), row["profile"]))
            elif row["status"] == "distributing":
                db.execute("UPDATE profile_distributions SET status='waiting',error=NULL,updated_at=? WHERE provisioning_id=?", (_now(), operation_id))
            elif str(row["source"]) == "adoption" and str(row["status"]) == "failed":
                worker = str(source_worker or row["bootstrap_worker"])
                db.execute(
                    "UPDATE profile_provisionings SET status='validating',bootstrap_worker=?,error=NULL,updated_at=? WHERE id=?",
                    (worker, _now(), operation_id),
                )
                db.execute(
                    "UPDATE profile_distributions SET status='waiting',error=NULL,provisioning_id=?,updated_at=? WHERE profile=?",
                    (operation_id, _now(), row["profile"]),
                )


class ProfileProvisioningService:
    def __init__(
        self, store: ProfileProvisioningStore, profile_manager, worker_registry,
        dispatcher, *, recovery_interval_seconds: float = 10,
        gateway_mode: str = "full", local_worker_urls=(), database_activity=None,
        include_local_in_lite: bool = False,
    ) -> None:
        self.store = store
        self.profile_manager = profile_manager
        self.worker_registry = worker_registry
        self.dispatcher = dispatcher
        self.gateway_mode = str(gateway_mode or "full").strip().lower()
        self.local_worker_urls = tuple(local_worker_urls)
        self.include_local_in_lite = bool(include_local_in_lite)
        self.database_activity = database_activity
        self.recovery_interval_seconds = max(0.1, float(recovery_interval_seconds))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._processing_lock = threading.Lock()

    def _eligible_worker_names(self, selected=None) -> list[str]:
        list_workers = getattr(self.worker_registry, "list", None)
        records = list_workers() if callable(list_workers) else None
        names = list(records) if isinstance(records, dict) else list(self.worker_registry.names())
        if selected is not None:
            selected_names = {str(name) for name in selected}
            names = [name for name in names if name in selected_names]
        if not isinstance(records, dict):
            records = {}
            for name in names:
                record = self.worker_registry.get(name)
                if isinstance(record, dict):
                    records[name] = record
        else:
            records = {name: records[name] for name in names if name in records}
        return worker_names_for_mode(
            records,
            self.gateway_mode,
            local_urls=self.local_worker_urls,
            include_local_in_lite=self.include_local_in_lite,
        )

    def start(self) -> None:
        if self._thread is not None:
            return
        self.store.recover_interrupted_distributions()
        self._recover_completed_local_provisioning()
        self._wake.set()
        self._thread = threading.Thread(target=self._loop, name="profile-provisioning", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        def process_waiting() -> None:
            try:
                self.process_once()
            except Exception:
                # The next pass retries durable waiting rows.
                pass

        run_event_driven_loop(
            self._stop,
            self._wake,
            recovery_seconds=self.recovery_interval_seconds,
            callback=process_waiting,
        )

    def process_once(self) -> None:
        if not self._processing_lock.acquire(blocking=False):
            return
        try:
            self._process_once()
        finally:
            self._processing_lock.release()

    def _recover_completed_local_provisioning(self) -> None:
        """Finish cleanup if a restart interrupted a confirmed local install."""
        database_activity = (
            self.database_activity()
            if callable(self.database_activity)
            else nullcontext()
        )
        with database_activity:
            operations = self.store.completed_local_provisioning_staging()
        for operation in operations:
            operation_id = str(operation["id"])
            profile = str(operation["profile"])
            database_activity = (
                self.database_activity()
                if callable(self.database_activity)
                else nullcontext()
            )
            with database_activity:
                info = self.store.provisioning(operation_id) or {}
            for item in info.get("workers", []):
                if str(item.get("status") or "") != "ready":
                    continue
                worker = str(item.get("worker") or "")
                if worker not in self._eligible_worker_names([worker]):
                    continue
                try:
                    self.dispatcher.commit_profile_bundle(
                        worker, profile, operation_id
                    )
                except Exception:
                    pass
            database_activity = (
                self.database_activity()
                if callable(self.database_activity)
                else nullcontext()
            )
            try:
                with database_activity:
                    self._register_local_profile(
                        profile,
                        int(operation["telegram_user_id"]),
                        str(info.get("bootstrap_worker") or ""),
                    )
                    self.store.discard_local_provisioning_bundle(profile, operation_id)
            except Exception:
                continue

    def _register_local_profile(self, profile: str, user_id: int, worker: str) -> None:
        """Register identity and default routing for a one-worker profile."""
        set_worker_route = getattr(self.profile_manager, "set_worker_route", None)
        if not callable(set_worker_route):
            raise RuntimeError("Profile manager tidak mendukung route worker per profil.")
        with self._lock:
            self.profile_manager.profile_registry.register(profile, user_id)
            set_worker_route(profile, worker)

    def _activate_vault_profile(self, profile: str, user_id: int) -> None:
        """Expose a validated Vault session before asynchronous worker installs finish."""
        self.profile_manager.profile_registry.register_vaulted(profile, user_id)
        self.store.activate_profile(profile)

    def _complete_login(self, operation_id: str) -> None:
        info = self.store.provisioning(operation_id)
        if info is None or info["status"] != "validating":
            return
        worker = str(info["bootstrap_worker"])
        try:
            bundle = self.dispatcher.profile_login_bundle(worker, operation_id)
            session = extract_single_session(bundle)
            user_id = int(self.dispatcher.validate_profile_session(worker, bundle))
            if self.profile_manager.profile_registry.profile_for_user(user_id) is not None:
                raise FileExistsError("Akun Telegram tersebut sudah terdaftar pada profil lain.")
            self.store.store_bundle(operation_id, user_id, build_profile_bundle(session, user_id))
            if str(info.get("source") or "") not in LOCAL_ONLY_PROVISIONING_SOURCES:
                self._activate_vault_profile(str(info["profile"]), user_id)
        except FileExistsError:
            self.store.fail(operation_id, "Akun Telegram tersebut sudah terdaftar pada profil lain.")
            try:
                self.dispatcher.cancel_profile_login(worker, operation_id)
            except Exception:
                pass
            return
        except ValueError as exc:
            self.store.fail(operation_id, str(exc) or "Sesi TDL tidak valid.")
            try:
                self.dispatcher.cancel_profile_login(worker, operation_id)
            except Exception:
                pass
            return
        except Exception as exc:
            if getattr(exc, "status", None) in {404, 422}:
                self.store.fail(operation_id, "Worker tidak dapat memvalidasi sesi TDL. Mulai login baru.")
                try:
                    self.dispatcher.cancel_profile_login(worker, operation_id)
                except Exception:
                    pass
                return
            # Network and worker timeouts are retried by the background loop.
            self.store.set_error(
                operation_id,
                "Worker belum dapat memvalidasi sesi; pemeriksaan akan dicoba ulang.",
            )
            return
        try:
            self.dispatcher.cancel_profile_login(worker, operation_id)
        except Exception:
            pass

    def _operation_log(
        self,
        operation_id: str,
        event_type: str,
        code: str,
        *,
        worker: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        info = self.store.provisioning(operation_id)
        if info is None:
            return
        self.store.append_diagnostic_log(
            category="profile_operation",
            actor_user_id=int(info["actor_user_id"]),
            operation_id=operation_id,
            profile=str(info["profile"]),
            worker=worker or str(info["bootstrap_worker"]),
            event_type=event_type,
            code=code,
            details=details,
        )

    @staticmethod
    def _export_error(code: str) -> tuple[str, str]:
        messages = {
            "PROFILE_IDENTITY_MISSING": "Worker sumber belum memiliki identity.json yang valid.",
            "PROFILE_IDENTITY_INVALID": "Identitas pada worker sumber tidak valid.",
            "PROFILE_IDENTITY_UNSAFE": "File identitas pada worker sumber tidak aman.",
            "PROFILE_ROOT_SESSION_MISSING": "Sesi root TDL belum tersedia pada worker sumber.",
            "PROFILE_USER1_SESSION_MISSING": "Sesi user1 TDL belum tersedia pada worker sumber.",
            "PROFILE_ROOT_SESSION_EMPTY": "Database sesi root TDL kosong pada worker sumber.",
            "PROFILE_USER1_SESSION_EMPTY": "Database sesi user1 TDL kosong pada worker sumber.",
            "PROFILE_SESSION_UNSAFE": "Sesi TDL worker sumber memiliki struktur file yang tidak aman.",
            "PROFILE_SESSION_UNREADABLE": "Sesi TDL worker sumber tidak dapat dibaca.",
            "PROFILE_SESSION_BUSY": "Sesi worker sedang dipakai job lain. Coba periksa atau adopsi lagi setelah job selesai.",
            "PROFILE_SESSION_UNAVAILABLE": "Struktur sesi worker sumber belum lengkap.",
            "WORKER_UPDATE_REQUIRED": "Perbarui worker sumber agar pemeriksaan dan ekspor sesi tersedia.",
            "WORKER_UNAVAILABLE": "Worker sumber tidak dapat dihubungi. Pilih worker lain atau coba lagi nanti.",
            "DUPLICATE_TELEGRAM_IDENTITY": "Akun Telegram ini sudah terdaftar pada profil lain.",
            "PROFILE_NAME_INVALID": "Nama profil tidak valid.",
        }
        if code not in messages:
            code = "SOURCE_EXPORT_FAILED"
            messages[code] = "Worker sumber gagal mengekspor sesi. Periksa log JSON untuk kode diagnosis."
        return code, messages[code]

    def _complete_adoption(self, operation_id: str) -> None:
        info = self.store.provisioning(operation_id)
        if info is None or info["status"] != "validating" or info["source"] != "adoption":
            return
        worker = str(info["bootstrap_worker"])
        profile = str(info["profile"])
        self._operation_log(operation_id, "source_export_started", "SOURCE_EXPORT_STARTED", worker=worker)
        try:
            diagnose = getattr(self.dispatcher, "profile_export_diagnostics", None)
            if callable(diagnose):
                result = diagnose(worker, profile)
                if not isinstance(result, dict):
                    raise RuntimeError("PROFILE_DIAGNOSTICS_UNAVAILABLE")
                checks = result.get("checks") if isinstance(result.get("checks"), list) else []
                reasons = result.get("reason_codes") if isinstance(result.get("reason_codes"), list) else []
                self._operation_log(
                    operation_id,
                    "source_preflight_completed",
                    "SOURCE_READY" if result.get("ready") else (str(reasons[0]) if reasons else "SOURCE_NOT_READY"),
                    worker=worker,
                    details={"ready": bool(result.get("ready")), "checks": checks},
                )
                if not result.get("ready"):
                    code, message = self._export_error(str(reasons[0]) if reasons else "SOURCE_EXPORT_FAILED")
                    self.store.fail(operation_id, message)
                    self._operation_log(operation_id, "source_export_failed", code, worker=worker, details={"reason_code": code})
                    return

            user_id, bundle = self.dispatcher.export_profile_bundle(worker, profile)
            if not self.store.operation_accepts_bundle(operation_id):
                self._operation_log(operation_id, "source_export_discarded", "OPERATION_CANCELLED", worker=worker)
                return
            validate_profile_bundle(bundle)
            registered_id = self.profile_manager.profile_registry.profile_for_user(user_id)
            if registered_id is not None and registered_id != profile:
                raise FileExistsError("DUPLICATE_TELEGRAM_IDENTITY")
            self.store.store_bundle(operation_id, int(user_id), bundle)
            self._activate_vault_profile(profile, int(user_id))
            self._operation_log(
                operation_id,
                "bundle_stored_without_distribution",
                "BUNDLE_STORED",
                worker=worker,
                details={"bundle_size_bytes": len(bundle), "target_count": 0},
            )
        except FileExistsError:
            code, message = self._export_error("DUPLICATE_TELEGRAM_IDENTITY")
            self.store.fail(operation_id, message)
            self._operation_log(operation_id, "source_export_failed", code, worker=worker, details={"reason_code": code})
        except Exception as exc:
            raw_code = ""
            payload = getattr(exc, "payload", None)
            if isinstance(payload, dict):
                error = payload.get("error")
                if isinstance(error, dict):
                    raw_code = str(error.get("code") or "")
            status = getattr(exc, "status", None)
            if not raw_code and status == 404:
                raw_code = "WORKER_UPDATE_REQUIRED"
            elif not raw_code and status in {409, 422}:
                raw_code = "PROFILE_SESSION_UNAVAILABLE"
            elif not raw_code and isinstance(status, int) and status >= 500:
                raw_code = "WORKER_UNAVAILABLE"
            if not raw_code and str(exc).startswith("PROFILE_"):
                raw_code = str(exc)
            code, message = self._export_error(raw_code or "SOURCE_EXPORT_FAILED")
            self.store.fail(operation_id, message)
            self._operation_log(
                operation_id,
                "source_export_failed",
                code,
                worker=worker,
                details={"reason_code": code},
            )

    def _process_once(self) -> None:
        self._recover_completed_local_provisioning()
        for operation in self.store.pending_operations():
            if operation["status"] == "validating":
                bootstrap_worker = str(operation.get("bootstrap_worker") or "")
                if bootstrap_worker not in self._eligible_worker_names([bootstrap_worker]):
                    continue
                try:
                    if str(operation.get("source") or "") == "adoption":
                        self._complete_adoption(str(operation["id"]))
                    else:
                        self._complete_login(str(operation["id"]))
                except Exception:
                    # A later background pass retries worker and TDL outages.
                    pass
        for profile, worker, operation_id in self.store.waiting_distributions():
            if worker not in self._eligible_worker_names([worker]):
                continue
            profile_registry = getattr(self.profile_manager, "profile_registry", None)
            deleting = getattr(profile_registry, "local_deletion_active", None)
            if callable(deleting) and deleting(profile, worker):
                continue
            # The queue can be snapshotted before a delete completes. Claiming
            # only a still-pending row prevents that stale snapshot from
            # reinstalling a profile marked removed_locally in the meantime.
            if not self.store.begin_distribution_install(profile, worker):
                continue
            pair = self.store.bundle(profile)
            if pair is None:
                self.store.update_distribution(profile, worker, "failed", "Vault revision tidak tersedia.", operation_id)
                continue
            user_id, bundle = pair
            desired = self.store.desired_revision(profile)
            if desired is None:
                self.store.update_distribution(
                    profile, worker, "failed", "Vault revision tidak tersedia.", operation_id
                )
                continue
            revision = int(desired["revision"])
            install_run_id = uuid.uuid4().hex
            worker_record = self.worker_registry.get(worker)
            if worker_record is not None and not profile_transfer_is_secure(
                str(worker_record.get("url") or "")
            ):
                self.store.append_profile_install_event(
                    profile=profile, worker=worker, run_id=install_run_id,
                    revision=revision, phase="worker_unreachable", status="failed",
                    code="PROFILE_TRANSFER_REQUIRES_HTTPS",
                )
                self.store.update_distribution(
                    profile,
                    worker,
                    "failed",
                    "Worker remote harus memakai URL HTTPS untuk menerima sesi.",
                    operation_id,
                )
                continue
            try:
                self.store.append_profile_install_event(
                    profile=profile, worker=worker, run_id=install_run_id,
                    revision=revision, phase="queued", status="queued",
                    code="PROFILE_INSTALL_QUEUED",
                    details={"desired_revision": revision},
                )
                installed = self.dispatcher.install_profile_bundle(
                    worker,
                    profile,
                    user_id,
                    bundle,
                    operation_id or f"install-{install_run_id}",
                    install_run_id=install_run_id,
                    revision=revision,
                )
                if not isinstance(installed, dict) or not installed.get("ready"):
                    raise RuntimeError("Worker tidak mengonfirmasi sesi siap.")
                self.store.update_distribution(profile, worker, "ready", provisioning_id=operation_id)
                if operation_id:
                    self._operation_log(
                        operation_id,
                        "target_install_ready",
                        "TARGET_INSTALL_READY",
                        worker=worker,
                    )
                if not operation_id:
                    self.dispatcher.commit_profile_bundle(
                        worker, profile, f"install-{install_run_id}",
                        install_run_id=install_run_id, revision=revision,
                    )
                    self.store.append_profile_install_event(
                        profile=profile, worker=worker, run_id=install_run_id,
                        revision=revision, phase="completed", status="succeeded",
                        code="PROFILE_INSTALLED",
                    )
                else:
                    current_operation = self.store.provisioning(operation_id)
                    if current_operation and current_operation["status"] == "active":
                        # An explicit retry of an already-active profile only
                        # refreshes the affected worker. Commit its replacement
                        # immediately so the previous session backup is removed.
                        self.dispatcher.commit_profile_bundle(
                            worker, profile, operation_id,
                            install_run_id=install_run_id, revision=revision,
                        )
                        self.store.append_profile_install_event(
                            profile=profile, worker=worker, run_id=install_run_id,
                            revision=revision, phase="completed", status="succeeded",
                            code="PROFILE_INSTALLED",
                        )
            except Exception as exc:
                raw_code = getattr(exc, "code", "WORKER_UNAVAILABLE")
                payload = getattr(exc, "payload", None)
                if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                    raw_code = payload["error"].get("code") or raw_code
                if str(exc).startswith("PROFILE_"):
                    raw_code = str(exc)
                install_code = re.sub(r"[^A-Z0-9_-]", "", str(raw_code).upper())[:64] or "WORKER_UNAVAILABLE"
                self.store.append_profile_install_event(
                    profile=profile, worker=worker, run_id=install_run_id,
                    revision=revision, phase="worker_unreachable", status="waiting",
                    code=install_code,
                )
                current = self.store.provisioning(operation_id) if operation_id else None
                previous = next(
                    (item for item in current["workers"] if item["worker"] == worker),
                    None,
                ) if current else None
                self.store.update_distribution(
                    profile,
                    worker,
                    "waiting",
                    "Worker belum menerima sesi; distribusi akan dicoba ulang.",
                    operation_id,
                )
                if operation_id and (not previous or previous["status"] != "waiting" or not previous["error"]):
                    self._operation_log(
                        operation_id,
                        "target_install_waiting",
                        "TARGET_INSTALL_RETRYING",
                        worker=worker,
                    )
            if operation_id:
                info = self.store.provisioning(operation_id)
                if info and info["status"] == "distributing" and all(
                    item["status"] == "ready" for item in info["workers"]
                ):
                    profile_name, user_id = self.store.mark_active(operation_id)
                    local_only = str(info.get("source") or "") in LOCAL_ONLY_PROVISIONING_SOURCES
                    self._operation_log(
                        operation_id,
                        "local_install_complete" if local_only else "distribution_complete",
                        "LOCAL_PROFILE_INSTALLED" if local_only else "PROFILE_DISTRIBUTED",
                        worker=str(info.get("bootstrap_worker") or "") if local_only else None,
                    )
                    with self._lock:
                        if local_only:
                            self._register_local_profile(
                                profile_name, user_id, str(info.get("bootstrap_worker") or "")
                            )
                        else:
                            self.profile_manager.profile_registry.register_vaulted(profile_name, user_id)
                    for item in info["workers"]:
                        commit_run_id = uuid.uuid4().hex
                        current_revision = self.store.desired_revision(profile_name)
                        revision_value = int(current_revision["revision"]) if current_revision else 0
                        self.store.append_profile_install_event(
                            profile=profile_name,
                            worker=str(item["worker"]),
                            run_id=commit_run_id,
                            revision=revision_value or None,
                            phase="session_commit",
                            status="queued",
                            code="PROFILE_COMMIT_QUEUED",
                        )
                        try:
                            self.dispatcher.commit_profile_bundle(
                                item["worker"],
                                profile_name,
                                operation_id,
                                **(
                            {"install_run_id": commit_run_id, "revision": revision_value}
                                    if revision_value > 0
                                    else {}
                                ),
                            )
                            self.store.append_profile_install_event(
                                profile=profile_name,
                                worker=str(item["worker"]),
                                run_id=commit_run_id,
                                revision=revision_value or None,
                                phase="completed",
                                status="succeeded",
                                code="PROFILE_INSTALLED",
                            )
                        except Exception:
                            self.store.append_profile_install_event(
                                profile=profile_name,
                                worker=str(item["worker"]),
                                run_id=commit_run_id,
                                revision=revision_value or None,
                                phase="session_commit",
                                status="failed",
                                code="PROFILE_INSTALL_COMMIT_FAILED",
                            )
                            # Installation was already confirmed. A later
                            # installation retry can clean up a stale backup.
                            pass
                    if local_only:
                        self.store.discard_local_provisioning_bundle(profile_name, operation_id)

    def profiles(self, actor_user_id: int | None = None) -> list[dict[str, Any]]:
        managed = {
            item["name"]: item
            for item in self.store.list_profiles()
            if str(item.get("source") or "") not in LOCAL_ONLY_PROVISIONING_SOURCES
        }
        operations = self.store.all_provisionings()
        latest_operations: list[dict[str, Any]] = []
        seen_operations: set[str] = set()
        for operation in operations:
            name = str(operation["profile"])
            if name not in seen_operations:
                latest_operations.append(operation)
                seen_operations.add(name)
        output = []
        for name in self.profile_manager.list_profiles():
            item = managed.get(name)
            if item is None:
                output.append({
                    "name": name,
                    "active": True,
                    "status": "legacy",
                    "vault": False,
                    "adoptable": True,
                    "adoption_candidates": self.store.legacy_candidates(name),
                    "workers": [],
                })
            else:
                is_stored_adoption = (
                    str(item.get("source") or "") == "adoption"
                    and not item.get("active")
                    and not item.get("workers")
                )
                output.append({
                    **item,
                    "status": "stored" if is_stored_adoption else ("active" if item["active"] else "distributing"),
                    "vault": True,
                })
        known = {item["name"] for item in output}
        for operation in latest_operations:
            name = str(operation["profile"])
            if name in known:
                current = next(item for item in output if item["name"] == name)
                if operation["updated_at"] >= current.get("updated_at", ""):
                    if actor_user_id is None or int(operation.get("actor_user_id", -1)) == int(actor_user_id):
                        if str(operation.get("source") or "") in LOCAL_ONLY_PROVISIONING_SOURCES:
                            details = self.store.provisioning(str(operation["id"])) or {}
                            current.update({
                                "source": str(operation["source"]),
                                "status": str(operation["status"]),
                                "vault": False,
                                "operation_id": str(operation["id"]),
                                "bootstrap_worker": str(details.get("bootstrap_worker") or ""),
                                "workers": details.get("workers", []),
                            })
                            continue
                        if (
                            str(operation.get("source")) == "adoption"
                            and str(operation.get("status")) == "stored"
                            and not current.get("vault")
                        ):
                            continue
                        current["operation_id"] = str(operation["id"])
                        if str(operation.get("source")) == "adoption" and str(operation.get("status")) == "stored" and current.get("vault"):
                            current["status"] = "stored"
                        if str(operation.get("source")) == "adoption" and not current.get("vault"):
                            details = self.store.provisioning(str(operation["id"])) or {}
                            current.update({
                                "source": "adoption",
                                "status": str(operation["status"]),
                                "error": str(details.get("error") or ""),
                                    "bootstrap_worker": str(details.get("bootstrap_worker") or ""),
                                "workers": details.get("workers", []),
                            })
                continue
            current = self.store.provisioning(str(operation["id"])) or {}
            owner_user_id = int(current.get("actor_user_id", -1))
            current.pop("actor_user_id", None)
            output.append({
                "name": name,
                "active": False,
                "status": str(operation["status"]),
                "source": str(operation["source"]),
                "vault": name in managed,
                "operation_id": (
                    str(operation["id"])
                    if actor_user_id is None
                    or owner_user_id == int(actor_user_id)
                    else None
                ),
                "updated_at": str(operation["updated_at"]),
                "workers": current.get("workers", []),
            })
            known.add(name)
        return output

    def _validate_new(self, name: str, bootstrap_worker: str, *, local_only: bool = False) -> str:
        requested = str(name or "").strip().lower()
        profile = normalize_profile_name(name)
        if not profile or profile != requested or profile == self.profile_manager.default_profile:
            raise ValueError("Nama profil tidak valid atau merupakan profil default.")
        if profile in self.profile_manager.list_profiles():
            raise FileExistsError("Nama profil sudah terdaftar.")
        worker = self.worker_registry.get(bootstrap_worker)
        if worker is None:
            raise KeyError(bootstrap_worker)
        if bootstrap_worker not in self._eligible_worker_names([bootstrap_worker]):
            raise ValueError(
                "Pilih worker yang tersedia; gateway Lite tidak mengalihkan operasi profil ke worker lain."
            )
        if local_only and not profile_transfer_is_secure(str(worker.get("url") or "")):
            raise ValueError("Worker remote harus memakai URL HTTPS untuk menerima sesi.")
        if not self._eligible_worker_names():
            raise RuntimeError("Belum ada worker terdaftar untuk menyiapkan profil.")
        return profile

    def _ensure_local_profile_absent(self, profile: str, worker: str) -> None:
        inventory_reader = getattr(self.dispatcher, "profile_local_inventory", None)
        if not callable(inventory_reader):
            raise RuntimeError("Worker belum dapat memastikan inventaris profil lokal.")
        inventory = inventory_reader(worker)
        items = inventory.get("items") if isinstance(inventory, dict) else None
        if not isinstance(items, list):
            raise RuntimeError("Inventaris profil lokal worker tidak dapat dipastikan.")
        if any(
            isinstance(item, dict)
            and str(item.get("name") or "").strip().lower() == profile
            for item in items
        ):
            raise FileExistsError("Nama profil sudah ada pada worker terpilih.")

    def upload(
        self, name: str, worker: str, data: bytes, actor_user_id: int, *, local_only: bool = False
    ) -> str:
        profile = self._validate_new(name, worker, local_only=local_only)
        session = extract_single_session(data)
        user_id = int(self.dispatcher.validate_profile_session(worker, data))
        if self.profile_manager.profile_registry.profile_for_user(user_id) is not None:
            raise ValueError("Akun Telegram tersebut sudah terdaftar pada profil lain.")
        with self._lock:
            profile = self._validate_new(profile, worker, local_only=local_only)
            if local_only:
                self._ensure_local_profile_absent(profile, worker)
            if self.profile_manager.profile_registry.profile_for_user(user_id) is not None:
                raise ValueError("Akun Telegram tersebut sudah terdaftar pada profil lain.")
            targets = [worker] if local_only else self._eligible_worker_names()
            if not targets:
                raise RuntimeError("Belum ada worker terdaftar untuk menyimpan profil.")
            source = "local_upload" if local_only else "upload"
            operation_id = self.store.begin(profile=profile, actor_user_id=actor_user_id, bootstrap_worker=worker, source=source, target_workers=targets)
            try:
                self.store.store_bundle(operation_id, user_id, build_profile_bundle(session, user_id))
                if not local_only:
                    self._activate_vault_profile(profile, user_id)
            except Exception:
                self.store.cancel(operation_id)
                raise
        self._wake.set()
        return operation_id

    def start_login(
        self, name: str, worker: str, method: str, phone: str | None, actor_user_id: int,
        *, local_only: bool = False,
    ) -> str:
        profile = self._validate_new(name, worker, local_only=local_only)
        selected_method = method.strip().lower()
        if selected_method not in {"qr", "code"}:
            raise ValueError("Metode login harus qr atau code.")
        if selected_method == "code":
            phone_value = str(phone or "").strip()
            if not _PHONE_RE.fullmatch(phone_value):
                raise ValueError("Nomor telepon tidak valid untuk login kode.")
        else:
            phone_value = ""
        with self._lock:
            profile = self._validate_new(profile, worker, local_only=local_only)
            if local_only:
                self._ensure_local_profile_absent(profile, worker)
            targets = [worker] if local_only else self._eligible_worker_names()
            if not targets:
                raise RuntimeError("Belum ada worker terdaftar untuk menyimpan profil.")
            source = "local_login" if local_only else "login"
            operation_id = self.store.begin(profile=profile, actor_user_id=actor_user_id, bootstrap_worker=worker, source=source, method=selected_method, target_workers=targets)
        try:
            self.dispatcher.start_profile_login(worker, operation_id, selected_method, phone_value)
        except Exception:
            self.store.cancel(operation_id)
            raise
        self._wake.set()
        return operation_id

    def login_state(self, operation_id: str) -> dict[str, Any]:
        info = self.store.provisioning(operation_id)
        if info is None:
            raise KeyError(operation_id)
        if info["status"] == "authenticating":
            worker = str(info["bootstrap_worker"])
            try:
                state = self.dispatcher.profile_login_state(worker, operation_id)
            except Exception as exc:
                if getattr(exc, "status", None) != 404:
                    raise
                message = "Proses login pada worker sudah berakhir. Mulai login baru."
                self.store.fail(operation_id, message)
                try:
                    self.dispatcher.cancel_profile_login(worker, operation_id)
                except Exception:
                    pass
                state = {"status": "failed", "error": message}
            if state.get("status") in {"failed", "expired"}:
                message = str(state.get("error") or "Login TDL gagal.")
                self.store.fail(operation_id, message)
                info = self.store.provisioning(operation_id) or info
                info.pop("actor_user_id", None)
                return {**info, "login": {"status": "failed", "error": message}}
            if state.get("status") == "ready":
                self.store.mark_validating(operation_id)
                self._wake.set()
                info = self.store.provisioning(operation_id) or info
                info.pop("actor_user_id", None)
                return {**info, "login": {"status": "validating"}}
            info.pop("actor_user_id", None)
            return {**info, "login": state}
        if info["status"] == "validating":
            info["login"] = {"status": "validating"}
        info.pop("actor_user_id", None)
        return info

    def login_input(self, operation_id: str, actor_user_id: int, field_name: str, value: str) -> dict[str, Any]:
        info = self.store.provisioning(operation_id)
        if info is None:
            raise KeyError(operation_id)
        if int(info["actor_user_id"]) != int(actor_user_id):
            raise PermissionError("Provisioning ini dimiliki actor lain.")
        if info["status"] != "authenticating":
            raise ValueError("Provisioning tidak sedang menunggu input login.")
        result = self.dispatcher.profile_login_input(
            info["bootstrap_worker"], operation_id, field_name, value
        )
        self._wake.set()
        return result

    def adopt(self, profile: str, worker: str, actor_user_id: int) -> str:
        profile = normalize_profile_name(profile)
        if not profile:
            raise ValueError("Nama profil tidak valid.")
        if profile not in self.profile_manager.list_profiles():
            raise KeyError(profile)
        if self.store.bundle(profile) is not None:
            raise FileExistsError("Profil sudah tersimpan di vault.")
        if self.worker_registry.get(worker) is None:
            raise KeyError(worker)
        if worker not in self._eligible_worker_names([worker]):
            raise ValueError(
                "Pilih worker yang tersedia; gateway Lite tidak mengalihkan operasi profil ke worker lain."
            )
        with self._lock:
            if self.store.bundle(profile) is not None:
                raise FileExistsError("Profil sudah tersimpan di vault.")
            operation_id = self.store.begin(
                profile=profile,
                actor_user_id=actor_user_id,
                bootstrap_worker=worker,
                source="adoption",
                target_workers=[],
                status="validating",
            )
        self._operation_log(operation_id, "adoption_queued", "ADOPTION_QUEUED", worker=worker)
        self._wake.set()
        return operation_id

    def delete_vault_bundle(self, profile: str, actor_user_id: int) -> dict[str, Any]:
        selected_profile = normalize_profile_name(profile)
        if not selected_profile:
            raise ValueError("Nama profil tidak valid.")
        if not self.store.delete_bundle(selected_profile):
            raise KeyError(selected_profile)
        self.store.append_diagnostic_log(
            category="profile_operation",
            actor_user_id=int(actor_user_id),
            profile=selected_profile,
            event_type="vault_bundle_deleted",
            code="VAULT_BUNDLE_DELETED",
            details={"local_copies_unchanged": True},
        )
        return {
            "deleted": True,
            "profile": selected_profile,
            "local_copies_unchanged": True,
        }

    def diagnose_adoption(self, profile: str, worker: str, actor_user_id: int) -> dict[str, Any]:
        selected_profile = normalize_profile_name(profile)
        if not selected_profile or selected_profile not in self.profile_manager.list_profiles():
            raise KeyError(profile)
        if self.store.bundle(selected_profile) is not None:
            raise FileExistsError("Profil sudah tersimpan di vault.")
        if self.worker_registry.get(worker) is None:
            raise KeyError(worker)
        diagnose = getattr(self.dispatcher, "profile_export_diagnostics", None)
        if not callable(diagnose):
            result = {
                "ready": False,
                "reason_codes": ["WORKER_UPDATE_REQUIRED"],
                "checks": [{"name": "worker_capability", "ready": False, "code": "WORKER_UPDATE_REQUIRED"}],
            }
        else:
            try:
                raw = diagnose(worker, selected_profile)
                reasons = raw.get("reason_codes") if isinstance(raw, dict) else None
                checks = raw.get("checks") if isinstance(raw, dict) else None
                safe_reasons = [
                    str(code)
                    for code in reasons[:8]
                    if isinstance(code, str) and re.fullmatch(r"(?:PROFILE|WORKER)_[A-Z0-9_]{1,56}", code)
                ] if isinstance(reasons, list) else []
                result = {
                    "ready": bool(isinstance(raw, dict) and raw.get("ready")),
                    "reason_codes": safe_reasons or ([] if isinstance(raw, dict) and raw.get("ready") else ["PROFILE_DIAGNOSTICS_UNAVAILABLE"]),
                    "checks": checks if isinstance(checks, list) else [],
                }
            except Exception:
                result = {
                    "ready": False,
                    "reason_codes": ["WORKER_UNAVAILABLE"],
                    "checks": [{"name": "worker_connection", "ready": False, "code": "WORKER_UNAVAILABLE"}],
                }
        reasons = result["reason_codes"] or ["PROFILE_DIAGNOSTICS_UNAVAILABLE"]
        code = reasons[0]
        self.store.append_diagnostic_log(
            category="profile_export",
            actor_user_id=int(actor_user_id),
            profile=selected_profile,
            worker=worker,
            event_type="source_check",
            code=code,
            details={"ready": result["ready"], "reason_code": code, "checks": result["checks"]},
        )
        return {
            "profile": selected_profile,
            "worker": worker,
            "ready": result["ready"],
            "reason_codes": reasons,
            "checks": ProfileProvisioningStore._safe_log_details("profile_export", {"checks": result["checks"]}).get("checks", []),
            "logs_url": "/api/v1/diagnostics/profile-exports/logs?limit=100",
        }

    def _require_owner(self, operation_id: str, actor_user_id: int) -> dict[str, Any]:
        info = self.store.provisioning(operation_id)
        if info is None:
            raise KeyError(operation_id)
        if int(info["actor_user_id"]) != int(actor_user_id):
            raise PermissionError("Provisioning ini dimiliki actor lain.")
        return info

    def operation(self, operation_id: str, actor_user_id: int) -> dict[str, Any]:
        info = self._require_owner(operation_id, actor_user_id)
        if info["status"] == "authenticating":
            return self.login_state(operation_id)
        info.pop("actor_user_id", None)
        return info

    def cancel(self, operation_id: str, actor_user_id: int) -> dict[str, Any]:
        with self._lock:
            info = self._require_owner(operation_id, actor_user_id)
            if info["source"] == "adoption" and info["status"] == "distributing":
                raise ValueError("Adopsi tidak dapat dibatalkan setelah distribusi dimulai.")
            result = self.store.cancel(operation_id)
        if info["source"] != "adoption":
            try:
                self.dispatcher.cancel_profile_login(info["bootstrap_worker"], operation_id)
            except Exception:
                pass
        if info["source"] != "adoption":
            for worker, _status in result["workers"]:
                try:
                    self.dispatcher.remove_profile_bundle(worker, info["profile"], operation_id)
                except Exception:
                    pass
        self._wake.set()
        return {"cancelled": True, "profile": info["profile"]}

    def retry(self, operation_id: str, actor_user_id: int, source_worker: str | None = None) -> None:
        with self._lock:
            info = self._require_owner(operation_id, actor_user_id)
            if info["source"] == "adoption":
                if info["status"] != "failed":
                    raise ValueError("Adopsi hanya dapat dicoba ulang setelah gagal.")
                selected_worker = str(source_worker or info["bootstrap_worker"])
                if self.worker_registry.get(selected_worker) is None:
                    raise KeyError(selected_worker)
                self.store.retry(operation_id, selected_worker)
            else:
                if source_worker:
                    raise ValueError("Worker sumber hanya berlaku untuk retry adopsi.")
                self.store.retry(operation_id)
        if info["source"] == "adoption":
            self._operation_log(
                operation_id,
                "adoption_retry_queued",
                "ADOPTION_RETRY_QUEUED",
                worker=str(source_worker or info["bootstrap_worker"]),
            )
        self._wake.set()
