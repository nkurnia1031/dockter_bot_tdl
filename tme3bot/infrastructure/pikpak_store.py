from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from tme3bot.infrastructure.secret_store import AesGcmSecretStore


class SqlitePikpakAccountStore:
    """PikPak accounts keyed by PikPak user id; the personal token is encrypted.

    The AES-GCM key lives in its own file (``/data/pikpak/pikpak.key``) and the
    ciphertext is bound to the account id through the AAD.
    """

    def __init__(self, database: Path, key_path: Path) -> None:
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._secrets = AesGcmSecretStore(
            key_path, require_existing_key=self._has_encrypted_accounts()
        )
        self._initialize()

    def _has_encrypted_accounts(self) -> bool:
        if not self.database.exists():
            return False
        db = self._connect()
        try:
            table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pikpak_accounts'"
            ).fetchone()
            if table is None:
                return False
            return (
                db.execute(
                    "SELECT 1 FROM pikpak_accounts WHERE token_ciphertext IS NOT NULL LIMIT 1"
                ).fetchone()
                is not None
            )
        except sqlite3.DatabaseError as exc:
            raise RuntimeError("Database akun PikPak tidak dapat dibuka.") from exc
        finally:
            db.close()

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
                CREATE TABLE IF NOT EXISTS pikpak_accounts (
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    token_ciphertext BLOB NOT NULL,
                    device_id TEXT NOT NULL,
                    scope TEXT NOT NULL DEFAULT '',
                    expires_at INTEGER,
                    status TEXT NOT NULL DEFAULT 'valid',
                    user_type INTEGER,
                    quota_json TEXT NOT NULL DEFAULT '{}',
                    last_error_code TEXT NOT NULL DEFAULT '',
                    last_validated_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pikpak_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _aad(account_id: str) -> bytes:
        return f"pikpak-account:v1:{account_id}".encode("utf-8")

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="microseconds")

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "label": str(row["label"]),
            "scope": str(row["scope"]).split(),
            "expires_at": row["expires_at"],
            "status": str(row["status"]),
            "user_type": row["user_type"],
            "quota": json.loads(row["quota_json"] or "{}"),
            "last_error_code": str(row["last_error_code"]),
            "last_validated_at": row["last_validated_at"],
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def upsert(
        self,
        account_id: str,
        *,
        label: str,
        token: str,
        device_id: str,
        scope: list[str],
        expires_at: int | None,
        user_type: int | None,
        quota: dict[str, Any],
    ) -> None:
        ciphertext = self._secrets.encrypt(token, self._aad(account_id))
        now = self._now()
        with self._db() as db:
            db.execute(
                """
                INSERT INTO pikpak_accounts(id,label,token_ciphertext,device_id,scope,
                    expires_at,status,user_type,quota_json,last_error_code,
                    last_validated_at,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'valid',?,?,'',?,?,?)
                ON CONFLICT(id) DO UPDATE SET label=excluded.label,
                    token_ciphertext=excluded.token_ciphertext,
                    scope=excluded.scope, expires_at=excluded.expires_at,
                    status='valid', user_type=excluded.user_type,
                    quota_json=excluded.quota_json, last_error_code='',
                    last_validated_at=excluded.last_validated_at,
                    updated_at=excluded.updated_at
                """,
                (
                    account_id,
                    label,
                    ciphertext,
                    device_id,
                    " ".join(scope),
                    expires_at,
                    user_type,
                    json.dumps(quota, sort_keys=True),
                    now,
                    now,
                    now,
                ),
            )
            current = db.execute(
                "SELECT value FROM pikpak_settings WHERE key='active_account_id'"
            ).fetchone()
            has_valid_active = False
            if current is not None and str(current["value"]):
                exists = db.execute(
                    "SELECT 1 FROM pikpak_accounts WHERE id=?", (str(current["value"]),)
                ).fetchone()
                has_valid_active = exists is not None
            if not has_valid_active:
                db.execute(
                    "INSERT INTO pikpak_settings(key, value) VALUES('active_account_id', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (account_id,),
                )

    def mark_needs_new_token(self, account_id: str, code: str) -> None:
        with self._db() as db:
            db.execute(
                "UPDATE pikpak_accounts SET status='needs_new_token',last_error_code=?,"
                "updated_at=? WHERE id=?",
                (code, self._now(), account_id),
            )

    def get_token(self, account_id: str) -> str:
        with self._db() as db:
            row = db.execute(
                "SELECT token_ciphertext FROM pikpak_accounts WHERE id=?", (account_id,)
            ).fetchone()
        if row is None:
            raise KeyError(account_id)
        return self._secrets.decrypt(bytes(row["token_ciphertext"]), self._aad(account_id))

    def get_device_id(self, account_id: str) -> str | None:
        with self._db() as db:
            row = db.execute(
                "SELECT device_id FROM pikpak_accounts WHERE id=?", (account_id,)
            ).fetchone()
        return str(row["device_id"]) if row else None

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT id,label,scope,expires_at,status,user_type,quota_json,"
                "last_error_code,last_validated_at,created_at,updated_at "
                "FROM pikpak_accounts WHERE id=?",
                (account_id,),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def get_active_account_id(self) -> str | None:
        with self._db() as db:
            row = db.execute(
                "SELECT value FROM pikpak_settings WHERE key='active_account_id'"
            ).fetchone()
            if row is not None and str(row["value"]):
                active_id = str(row["value"])
                exists = db.execute(
                    "SELECT 1 FROM pikpak_accounts WHERE id=?", (active_id,)
                ).fetchone()
                if exists is not None:
                    return active_id
            fallback = db.execute(
                "SELECT id FROM pikpak_accounts ORDER BY created_at,id LIMIT 1"
            ).fetchone()
            return str(fallback["id"]) if fallback else None

    def set_active_account_id(self, account_id: str) -> bool:
        with self._db() as db:
            exists = db.execute(
                "SELECT 1 FROM pikpak_accounts WHERE id=?", (account_id,)
            ).fetchone()
            if exists is None:
                return False
            db.execute(
                "INSERT INTO pikpak_settings(key, value) VALUES('active_account_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (account_id,),
            )
            return True

    def rename(self, account_id: str, label: str) -> bool:
        with self._db() as db:
            cursor = db.execute(
                "UPDATE pikpak_accounts SET label=?, updated_at=? WHERE id=?",
                (label, self._now(), account_id),
            )
            return cursor.rowcount > 0

    def delete(self, account_id: str) -> bool:
        with self._db() as db:
            cursor = db.execute(
                "DELETE FROM pikpak_accounts WHERE id=?", (account_id,)
            )
            if cursor.rowcount == 0:
                return False
            active = db.execute(
                "SELECT value FROM pikpak_settings WHERE key='active_account_id'"
            ).fetchone()
            if active is not None and str(active["value"]) == account_id:
                replacement = db.execute(
                    "SELECT id FROM pikpak_accounts ORDER BY created_at,id LIMIT 1"
                ).fetchone()
                if replacement is not None:
                    db.execute(
                        "UPDATE pikpak_settings SET value=? WHERE key='active_account_id'",
                        (str(replacement["id"]),),
                    )
                else:
                    db.execute(
                        "DELETE FROM pikpak_settings WHERE key='active_account_id'"
                    )
            return True

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT id,label,scope,expires_at,status,user_type,quota_json,"
                "last_error_code,last_validated_at,created_at,updated_at "
                "FROM pikpak_accounts ORDER BY created_at,id"
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]
