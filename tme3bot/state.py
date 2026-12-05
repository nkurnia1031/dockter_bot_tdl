from __future__ import annotations

import json
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from tme3bot.chat_refs import canonical_chat_key
from tme3bot.infrastructure.http_client import WORKER_CLIENT_USER_AGENT, gateway_client_ssl_context
from tme3bot.persistence import utc_now_iso, write_json_atomic


class StateApiError(RuntimeError):
    """Sanitized error returned by the authenticated backend state client."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(message)


def normalize_chat_ref(chat_ref: str) -> str:
    """Canonical source key for usernames, links, phones, and numeric IDs."""
    return canonical_chat_key(chat_ref)


@dataclass
class SourceState:
    last_id: int
    label: str | None
    updated_at: str
    warmup_url: str | None = None
    warmup_done: bool = False
    warmup_done_at: str | None = None
    # Internal compare-and-swap revision. Kept out of to_dict() so the
    # existing public and worker state payloads remain unchanged.
    revision: int = 0

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SourceState":
        last_id = int(payload["last_id"])
        label = payload.get("label")
        updated_at = str(payload.get("updated_at") or utc_now_iso())
        return cls(
            last_id=last_id,
            label=label,
            updated_at=updated_at,
            warmup_url=payload.get("warmup_url"),
            warmup_done=bool(payload.get("warmup_done", True)),
            warmup_done_at=payload.get("warmup_done_at"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_id": self.last_id,
            "label": self.label,
            "updated_at": self.updated_at,
            "warmup_url": self.warmup_url,
            "warmup_done": self.warmup_done,
            "warmup_done_at": self.warmup_done_at,
        }


@dataclass
class StateSnapshot:
    sources: dict[str, SourceState]
    migration: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sources": {
                key: value.to_dict() for key, value in sorted(self.sources.items())
            },
            "migration": self.migration,
        }


class StateStore:
    def __init__(self, state_file: Path, legacy_max_json: Path) -> None:
        self.state_file = state_file
        self.legacy_max_json = legacy_max_json
        self._lock = threading.RLock()
        self._state: StateSnapshot | None = None

    def load(self) -> StateSnapshot:
        with self._lock:
            if self._state is not None:
                return self._state

            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            if self.state_file.exists():
                self._state = self._load_state_file()
            elif self.legacy_max_json.exists():
                self._state = self._migrate_legacy_state()
                self._save_locked()
            else:
                self._state = StateSnapshot(sources={}, migration={"skipped_keys": []})
            return self._state

    def get_source(self, chat_ref: str) -> SourceState | None:
        with self._lock:
            source = self.load().sources.get(normalize_chat_ref(chat_ref))
            return replace(source) if source is not None else None

    def list_sources(self) -> list[tuple[str, SourceState]]:
        with self._lock:
            return [
                (chat_ref, replace(source))
                for chat_ref, source in sorted(self.load().sources.items())
            ]

    def upsert_source(
        self,
        chat_ref: str,
        label: str | None,
        last_id: int,
        warmup_url: str | None = None,
        warmup_done: bool | None = None,
    ) -> SourceState:
        with self._lock:
            chat_ref = normalize_chat_ref(chat_ref)
            if not chat_ref:
                raise ValueError("chat_ref tidak boleh kosong.")
            state = self.load()
            current = state.sources.get(chat_ref)
            next_label = (
                label if label is not None else (current.label if current else None)
            )
            next_warmup_url = (
                current.warmup_url if current and current.warmup_url else warmup_url
            )
            next_warmup_done = current.warmup_done if current else True
            next_warmup_done_at = current.warmup_done_at if current else None

            if warmup_done is not None:
                next_warmup_done = warmup_done
                next_warmup_done_at = utc_now_iso() if warmup_done else None

            updated = SourceState(
                # Several workers may finish exports for one source in a
                # different order.  The gateway is authoritative, so never
                # allow an older worker snapshot to move last_id backwards.
                last_id=max(int(last_id), current.last_id if current else int(last_id)),
                label=next_label,
                updated_at=utc_now_iso(),
                warmup_url=next_warmup_url,
                warmup_done=next_warmup_done,
                warmup_done_at=next_warmup_done_at,
            )
            state.sources[chat_ref] = updated
            self._save_locked()
            return updated

    def mark_warmup_done(self, chat_ref: str) -> None:
        with self._lock:
            state = self.load()
            current = state.sources.get(normalize_chat_ref(chat_ref))
            if current is None:
                return
            current.warmup_done = True
            current.warmup_done_at = utc_now_iso()
            current.updated_at = utc_now_iso()
            self._save_locked()

    def delete_source(self, chat_ref: str) -> bool:
        return bool(self.delete_sources([chat_ref]))

    def delete_sources(self, chat_refs: Iterable[str]) -> list[str]:
        with self._lock:
            state = self.load()
            requested = {normalize_chat_ref(chat_ref) for chat_ref in chat_refs}
            requested.discard("")
            deleted = sorted(requested.intersection(state.sources))
            if not deleted:
                return []
            for chat_ref in deleted:
                del state.sources[chat_ref]
            self._save_locked()
            return deleted

    def _load_state_file(self) -> StateSnapshot:
        payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        sources_payload = payload.get("sources", {})
        migration_payload = payload.get("migration", {"skipped_keys": []})
        sources: dict[str, SourceState] = {}
        for raw_key, value in sources_payload.items():
            if not isinstance(value, dict) or "last_id" not in value:
                continue
            key = normalize_chat_ref(str(raw_key))
            if not key:
                continue
            candidate = SourceState.from_dict(value)
            current = sources.get(key)
            if current is None or candidate.last_id >= current.last_id:
                sources[key] = candidate
        return StateSnapshot(sources=sources, migration=migration_payload)

    def _migrate_legacy_state(self) -> StateSnapshot:
        payload = json.loads(self.legacy_max_json.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Legacy max.json harus berupa object JSON.")

        sources: dict[str, SourceState] = {}
        skipped_keys: list[dict[str, str]] = []
        migrated_at = utc_now_iso()

        for raw_key, raw_value in payload.items():
            key = normalize_chat_ref(str(raw_key))
            value = str(raw_value).strip()

            if not key:
                skipped_keys.append(
                    {
                        "key": key,
                        "value": value,
                        "reason": "empty_key",
                    }
                )
                continue

            if value.isdigit():
                sources[key] = SourceState(
                    last_id=int(value),
                    label=None,
                    updated_at=migrated_at,
                    warmup_done=True,
                    warmup_done_at=migrated_at,
                )
                continue

            skipped_keys.append(
                {
                    "key": key,
                    "value": value,
                    "reason": "non_numeric_last_id",
                }
            )

        migration = {
            "source_file": str(self.legacy_max_json),
            "migrated_at": migrated_at,
            "migrated_count": len(sources),
            "skipped_keys": skipped_keys,
        }
        return StateSnapshot(sources=sources, migration=migration)

    def _save_locked(self) -> None:
        if self._state is None:
            return

        write_json_atomic(self.state_file, self._state.to_dict())


class HttpStateStore:
    """StateStore-compatible client used by a worker without a local state file."""

    def __init__(self, base_url: str | Callable[[], str], token: str, profile_name: str) -> None:
        self.base_url = base_url if callable(base_url) else base_url.rstrip("/")
        self.token = token
        self.profile_name = profile_name

    def get_source(self, chat_ref: str) -> SourceState | None:
        payload = self._request("GET", f"/internal/v1/profiles/{self.profile_name}/state/source", {"chat_ref": normalize_chat_ref(chat_ref)})
        raw = payload.get("source")
        return SourceState.from_dict(raw) if isinstance(raw, dict) else None

    def load(self) -> StateSnapshot:
        return StateSnapshot(
            sources={chat_ref: source for chat_ref, source in self.list_sources()},
            migration={"remote": True},
        )

    def list_sources(self) -> list[tuple[str, SourceState]]:
        payload = self._request("GET", f"/internal/v1/profiles/{self.profile_name}/state/sources")
        result: list[tuple[str, SourceState]] = []
        for chat_ref, raw in (payload.get("sources") or {}).items():
            if isinstance(raw, dict):
                result.append((str(chat_ref), SourceState.from_dict(raw)))
        return sorted(result)

    def upsert_source(self, chat_ref: str, label: str | None, last_id: int,
                      warmup_url: str | None = None, warmup_done: bool | None = None) -> SourceState:
        payload = self._request("POST", f"/internal/v1/profiles/{self.profile_name}/state/source", {
            "chat_ref": normalize_chat_ref(chat_ref), "label": label, "last_id": last_id,
            "warmup_url": warmup_url, "warmup_done": warmup_done,
        })
        return SourceState.from_dict(payload["source"])

    def mark_warmup_done(self, chat_ref: str) -> None:
        self._request("POST", f"/internal/v1/profiles/{self.profile_name}/state/warmup", {"chat_ref": normalize_chat_ref(chat_ref)})

    def delete_sources(self, chat_refs: Iterable[str]) -> list[str]:
        payload = self._request("POST", f"/internal/v1/profiles/{self.profile_name}/state/delete", {"chat_refs": [normalize_chat_ref(item) for item in chat_refs]})
        return [str(item) for item in payload.get("deleted", [])]

    def delete_source(self, chat_ref: str) -> bool:
        return bool(self.delete_sources([chat_ref]))

    def resolve_export_peer(
        self,
        *,
        job_id: str,
        worker: str,
        attempt: int,
        requested_ref: str,
        peer_type: str,
        peer_id: str | int,
    ) -> dict[str, Any]:
        return self._request("POST", "/internal/v1/export-cursor/resolve", {
            "job_id": str(job_id),
            "worker": str(worker),
            "profile": self.profile_name,
            "attempt": int(attempt),
            "requested_ref": normalize_chat_ref(requested_ref),
            "peer_type": str(peer_type),
            "peer_id": str(peer_id),
        })

    def acquire_export_cursor(
        self, *, job_id: str, worker: str, attempt: int, requested_ref: str
    ) -> dict[str, Any]:
        return self._request("POST", "/internal/v1/export-cursor/lease", {
            "job_id": str(job_id),
            "worker": str(worker),
            "profile": self.profile_name,
            "attempt": int(attempt),
            "requested_ref": normalize_chat_ref(requested_ref),
        })

    def heartbeat_export_cursor(
        self, *, job_id: str, worker: str, attempt: int, fencing_token: int
    ) -> dict[str, Any]:
        return self._request("POST", "/internal/v1/export-cursor/heartbeat", {
            "job_id": str(job_id),
            "worker": str(worker),
            "attempt": int(attempt),
            "fencing_token": int(fencing_token),
        })

    def commit_export_cursor(
        self,
        *,
        job_id: str,
        worker: str,
        attempt: int,
        fencing_token: int,
        expected_revision: int,
        last_id: int,
        artifact: dict[str, Any],
    ) -> dict[str, Any]:
        return self._request("POST", "/internal/v1/export-cursor/commit", {
            "job_id": str(job_id),
            "worker": str(worker),
            "profile": self.profile_name,
            "attempt": int(attempt),
            "fencing_token": int(fencing_token),
            "expected_revision": int(expected_revision),
            "last_id": int(last_id),
            "artifact": dict(artifact),
        })

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        origin = self.base_url() if callable(self.base_url) else self.base_url
        if not origin:
            raise RuntimeError("BACKEND_API_URL wajib diisi untuk APP_ROLE=worker.")
        data = json.dumps(payload or {}).encode("utf-8") if method != "GET" else None
        url = origin + path
        if method == "GET" and payload:
            from urllib.parse import urlencode
            url += "?" + urlencode(payload)
        request = urllib.request.Request(url, data=data, method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": WORKER_CLIENT_USER_AGENT,
            })
        ssl_context = gateway_client_ssl_context()
        urlopen_kwargs: dict[str, Any] = {"timeout": 30}
        if ssl_context is not None:
            urlopen_kwargs["context"] = ssl_context
        try:
            with urllib.request.urlopen(request, **urlopen_kwargs) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise StateApiError(
                f"Backend state API mengembalikan HTTP {int(exc.code)}.",
                status_code=int(exc.code),
            ) from None
        except (urllib.error.URLError, ssl.SSLError, json.JSONDecodeError):
            raise StateApiError("Backend state API tidak dapat dijangkau atau memberi respons tidak valid.") from None
