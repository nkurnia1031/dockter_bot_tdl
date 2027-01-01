from __future__ import annotations

import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

from tme3bot.infrastructure.secret_store import AesGcmSecretStore

MAX_VIRTUAVIXEN_COOKIE_BYTES = 16 * 1024


def normalize_virtuavixen_cookie(raw: object) -> str:
    """Validate and normalize a VirtuaVixen Cookie header value."""
    if not isinstance(raw, str):
        raise ValueError("Cookie VirtuaVixen tidak valid.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("Cookie VirtuaVixen tidak boleh mengandung karakter kontrol.")
    value = raw.strip()
    if value.lower().startswith("cookie:"):
        value = value[7:].strip()
    if not value:
        raise ValueError("Cookie VirtuaVixen wajib diisi.")
    if len(value.encode("utf-8")) > MAX_VIRTUAVIXEN_COOKIE_BYTES:
        raise ValueError("Cookie VirtuaVixen melebihi batas maksimum 16 KiB.")
    return value


class SqliteVirtuaVixenSessionStore:
    """Store one Gateway-owned VirtuaVixen cookie encrypted at rest."""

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
            with closing(sqlite3.connect(str(self.database), timeout=30)) as connection:
                table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='virtuavixen_session'"
                ).fetchone()
                if table is None:
                    return False
                return (
                    connection.execute(
                        "SELECT 1 FROM virtuavixen_session WHERE cookie_ciphertext IS NOT NULL LIMIT 1"
                    ).fetchone()
                    is not None
                )
        except sqlite3.DatabaseError as exc:
            raise RuntimeError("Database sesi VirtuaVixen tidak dapat dibuka.") from exc

    @staticmethod
    def _aad() -> bytes:
        return b"virtuavixen-session:v1:singleton"

    def _initialize(self) -> None:
        with self._db() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS virtuavixen_session (
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    cookie_ciphertext BLOB NOT NULL,
                    needs_replacement INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )

    def save(self, cookie: str) -> None:
        normalized = normalize_virtuavixen_cookie(cookie)
        ciphertext = self._secrets.encrypt(normalized, self._aad())
        with self._db() as connection:
            connection.execute(
                """INSERT INTO virtuavixen_session(id,cookie_ciphertext,needs_replacement)
                   VALUES(1,?,0)
                   ON CONFLICT(id) DO UPDATE SET cookie_ciphertext=excluded.cookie_ciphertext,
                     needs_replacement=0, updated_at=CURRENT_TIMESTAMP""",
                (ciphertext,),
            )

    def get_cookie(self) -> str | None:
        with self._db() as connection:
            row = connection.execute(
                "SELECT cookie_ciphertext FROM virtuavixen_session WHERE id=1"
            ).fetchone()
        if row is None:
            return None
        return self._secrets.decrypt(bytes(row["cookie_ciphertext"]), self._aad())

    def status(self) -> dict[str, bool]:
        with self._db() as connection:
            row = connection.execute(
                "SELECT needs_replacement FROM virtuavixen_session WHERE id=1"
            ).fetchone()
        return {
            "configured": row is not None,
            "needs_replacement": bool(row["needs_replacement"]) if row else False,
        }

    def mark_needs_replacement(self) -> None:
        with self._db() as connection:
            connection.execute(
                "UPDATE virtuavixen_session SET needs_replacement=1, updated_at=CURRENT_TIMESTAMP WHERE id=1"
            )

    def delete(self) -> None:
        with self._db() as connection:
            connection.execute("DELETE FROM virtuavixen_session WHERE id=1")
