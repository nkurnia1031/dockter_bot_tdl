from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

from tme3bot.infrastructure.secret_store import AesGcmSecretStore


class SqliteYandexSessionStore:
    """Store optional Gateway-owned Yandex cookie & batch contexts encrypted at rest."""

    def __init__(self, database: Path, key_path: Path) -> None:
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._secrets = AesGcmSecretStore(
            key_path, require_existing_key=self._has_encrypted_session()
        )
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.database), timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self._connect()
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def _has_encrypted_session(self) -> bool:
        if not self.database.exists():
            return False
        try:
            with closing(sqlite3.connect(str(self.database))) as connection:
                has_session = (
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='yandex_session'"
                    ).fetchone()
                    is not None
                    and connection.execute(
                        "SELECT 1 FROM yandex_session WHERE cookie_ciphertext IS NOT NULL LIMIT 1"
                    ).fetchone()
                    is not None
                )
                has_context = (
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='yandex_download_context'"
                    ).fetchone()
                    is not None
                    and connection.execute(
                        "SELECT 1 FROM yandex_download_context WHERE context_ciphertext IS NOT NULL LIMIT 1"
                    ).fetchone()
                    is not None
                )
                return has_session or has_context
        except sqlite3.DatabaseError as exc:
            raise RuntimeError("Database sesi Yandex Disk tidak dapat dibuka.") from exc

    @staticmethod
    def _aad() -> bytes:
        return b"yandex-session:v1:singleton"

    @staticmethod
    def _context_aad(batch_id: str) -> bytes:
        return f"yandex-download-context:v1:{batch_id}".encode("ascii")

    def _initialize(self) -> None:
        with self._db() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS yandex_session (
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    cookie_ciphertext BLOB NOT NULL,
                    needs_replacement INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS yandex_download_context (
                    batch_id TEXT PRIMARY KEY,
                    context_ciphertext BLOB NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )

    def save_download_context(self, batch_id: str, context: dict) -> None:
        key = str(batch_id or "").strip()
        if not re.fullmatch(r"[a-f0-9]{32}", key) or not isinstance(context, dict):
            raise ValueError("Konteks unduhan Yandex Disk tidak valid.")
        serialized = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        if len(serialized.encode("utf-8")) > 2_000_000:
            raise ValueError("Konteks unduhan Yandex Disk melebihi batas.")
        ciphertext = self._secrets.encrypt(serialized, self._context_aad(key))
        with self._db() as connection:
            connection.execute(
                """INSERT INTO yandex_download_context(batch_id,context_ciphertext)
                   VALUES(?,?) ON CONFLICT(batch_id) DO UPDATE SET
                     context_ciphertext=excluded.context_ciphertext,
                     created_at=CURRENT_TIMESTAMP""",
                (key, ciphertext),
            )

    def get_download_context(self, batch_id: str) -> dict | None:
        key = str(batch_id or "").strip()
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            return None
        with self._db() as connection:
            row = connection.execute(
                "SELECT context_ciphertext FROM yandex_download_context WHERE batch_id=?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        try:
            decoded = self._secrets.decrypt(bytes(row["context_ciphertext"]), self._context_aad(key))
            value = json.loads(decoded)
        except Exception as exc:
            raise RuntimeError("Konteks unduhan Yandex Disk terenkripsi tidak dapat dibuka.") from exc
        return value if isinstance(value, dict) else None

    def delete_download_context(self, batch_id: str) -> None:
        key = str(batch_id or "").strip()
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            return
        with self._db() as connection:
            connection.execute("DELETE FROM yandex_download_context WHERE batch_id=?", (key,))

    def save(self, cookie: str) -> None:
        ciphertext = self._secrets.encrypt(cookie, self._aad())
        with self._db() as connection:
            connection.execute(
                """INSERT INTO yandex_session(id,cookie_ciphertext,needs_replacement)
                   VALUES(1,?,0)
                   ON CONFLICT(id) DO UPDATE SET cookie_ciphertext=excluded.cookie_ciphertext,
                     needs_replacement=0, updated_at=CURRENT_TIMESTAMP""",
                (ciphertext,),
            )

    def get_cookie(self) -> str | None:
        with self._db() as connection:
            row = connection.execute(
                "SELECT cookie_ciphertext FROM yandex_session WHERE id=1"
            ).fetchone()
        if row is None:
            return None
        return self._secrets.decrypt(bytes(row["cookie_ciphertext"]), self._aad())

    def status(self) -> dict[str, bool]:
        with self._db() as connection:
            row = connection.execute(
                "SELECT needs_replacement FROM yandex_session WHERE id=1"
            ).fetchone()
        return {
            "configured": row is not None,
            "needs_replacement": bool(row["needs_replacement"]) if row else False,
        }

    def mark_needs_replacement(self) -> None:
        with self._db() as connection:
            connection.execute(
                "UPDATE yandex_session SET needs_replacement=1, updated_at=CURRENT_TIMESTAMP WHERE id=1"
            )

    def delete(self) -> None:
        with self._db() as connection:
            connection.execute("DELETE FROM yandex_session WHERE id=1")
