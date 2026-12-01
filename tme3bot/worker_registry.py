from __future__ import annotations

import ipaddress
import json
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from tme3bot.persistence import write_json_atomic_private


WORKER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_GATEWAY_LOCAL_ENDPOINT_HOSTS = frozenset({
    "worker-local", "local", "localhost", "127.0.0.1", "::1",
})


def normalize_worker_name(value: str) -> str:
    return value.strip().lower()

_FQDN_RE = re.compile(r"^(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def normalize_worker_identity(value: str) -> str:
    """Normalize and validate a worker API FQDN used as canonical identity."""
    identity = str(value or "").strip().lower().removesuffix(".")
    try:
        ipaddress.ip_address(identity)
    except ValueError:
        pass
    else:
        raise ValueError("Worker identity must not be an IP address.")
    if not _FQDN_RE.fullmatch(identity):
        raise ValueError("Worker identity must be a valid FQDN without scheme, path, or port.")
    return identity


def valid_worker_name(value: str) -> bool:
    if WORKER_NAME_RE.fullmatch(value):
        return True
    try:
        return normalize_worker_identity(value) == value
    except ValueError:
        return False


def canonical_worker_identity(url: str) -> str:
    """Return the hostname of an HTTPS worker origin as its canonical identity."""
    raw = str(url or "").strip()
    parsed = urlsplit(raw)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Worker canonical endpoint must be HTTPS.")
    if (
        parsed.port is not None
        or parsed.netloc.endswith(":")
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or "?" in raw
        or "#" in raw
    ):
        raise ValueError("Worker canonical endpoint must not contain a port, path, query, or fragment.")
    return normalize_worker_identity(parsed.hostname)


def _validate_canonical_worker_endpoint(name: str, url: str) -> None:
    if WORKER_NAME_RE.fullmatch(name):
        return
    if normalize_worker_identity(name) != name:
        raise ValueError("Canonical worker identity must be a normalized FQDN.")
    # A worker identity names the route/job target. A tunnel can expose that
    # worker through a different HTTPS hostname, so validate the transport
    # endpoint independently from the target identity.
    canonical_worker_identity(url)


def _endpoint_host(value: str) -> str:
    try:
        return str(urlsplit(value).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""


def _is_gateway_local_endpoint(value: str) -> bool:
    return _endpoint_host(value) in _GATEWAY_LOCAL_ENDPOINT_HOSTS


def worker_local_urls(config) -> frozenset[str]:
    """Return configured endpoints that identify this gateway's local worker."""
    urls: set[str] = set()
    configured = str(getattr(config, "worker_local_url", "") or "").strip().rstrip("/")
    if configured:
        urls.add(configured.lower())
    endpoints = getattr(config, "worker_endpoints", None)
    if isinstance(endpoints, Mapping):
        for name, url in endpoints.items():
            normalized_name = normalize_worker_name(str(name))
            value = str(url or "").strip().rstrip("/")
            if not value:
                continue
            if normalized_name == "worker-local" or (
                normalized_name == "local" and _is_gateway_local_endpoint(value)
            ):
                urls.add(value.lower())
    return frozenset(urls)


def worker_names_for_config(workers, config, *, gateway_mode: str | None = None) -> list[str]:
    mode = gateway_mode
    if mode is None:
        mode = getattr(config, "gateway_mode", "full")
    return worker_names_for_mode(
        workers,
        mode,
        local_urls=worker_local_urls(config),
        include_local_in_lite=bool(
            getattr(config, "gateway_lite_local_stack_enabled", False)
        ),
    )


def worker_names_for_mode(
    workers,
    gateway_mode: str,
    *,
    local_urls=(),
    include_local_in_lite: bool = False,
) -> list[str]:
    """Return worker targets usable in this mode, including endpoint aliases."""
    normalized_mode = str(gateway_mode or "full").strip().lower()
    records = workers if isinstance(workers, Mapping) else None
    names = records.keys() if records is not None else workers
    normalized_local_urls = {
        str(url or "").strip().rstrip("/").lower()
        for url in local_urls
        if str(url or "").strip()
    }

    def targets_local_endpoint(name: object) -> bool:
        if records is None:
            return False
        record = records[name]
        endpoint = (
            str(record.get("url") or "").strip().rstrip("/")
            if isinstance(record, Mapping)
            else ""
        )
        return (
            endpoint.lower() in normalized_local_urls
            or _is_gateway_local_endpoint(endpoint)
        )

    def is_gateway_local_worker(name: object) -> bool:
        normalized_name = normalize_worker_name(str(name))
        if normalized_name == "worker-local":
            return True
        if normalized_name == "local":
            # `local` is a conventional external worker identity too. Only
            # hide it when its endpoint actually points back into this gateway.
            return records is None or targets_local_endpoint(name)
        return False

    return [
        str(name)
        for name in names
        if normalized_mode != "lite" or include_local_in_lite or (
            not is_gateway_local_worker(name)
            and not targets_local_endpoint(name)
        )
    ]


def _as_enabled(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off", "disabled"}
    return bool(value)


class WorkerRegistry:
    """Persistent gateway-owned worker endpoints, editable without a rebuild."""

    def __init__(self, path: Path, bootstrap_endpoints=None, bootstrap_tokens=None) -> None:
        self.path = path
        self.bootstrap_endpoints = bootstrap_endpoints or {}
        self.bootstrap_tokens = bootstrap_tokens or {}
        self._retired_names: set[str] = set()
        self._lock = threading.RLock()

    def list(self) -> dict[str, dict[str, object]]:
        with self._lock:
            workers = self._read_locked()
            for name, value in workers.items():
                _validate_canonical_worker_endpoint(name, str(value.get("url") or ""))
            return {name: dict(value) for name, value in workers.items()}

    def names(self) -> list[str]:
        return list(self.list())

    def enabled_names(self) -> list[str]:
        """Return workers that may receive new jobs.

        A disabled worker remains in ``names()`` and in the registry UI so an
        operator can turn it back on.  Keeping the two concepts separate also
        means existing jobs can continue to use their pinned worker while
        admission of new jobs is blocked.
        """
        return [
            name
            for name, value in self.list().items()
            if bool(value.get("enabled", True))
        ]

    @staticmethod
    def _resolve(workers, name):
        requested = normalize_worker_name(name)
        if requested in workers:
            return requested
        matches = [key for key, record in workers.items() if requested in record.get("aliases", [])]
        if len(matches) > 1:
            raise ValueError("Ambiguous worker alias")
        return matches[0] if matches else requested

    def resolve_name(self, name: str) -> str:
        """Resolve legacy names without rewriting stored job targets."""
        return self._resolve(self.list(), name)

    def get(self, name: str) -> dict[str, object] | None:
        workers = self.list()
        return workers.get(self._resolve(workers, name))

    def migrate_identity(
        self,
        name: str,
        fqdn: str,
        endpoint_url: str | None = None,
    ) -> str:
        """Rename a registry entry and remove aliases from its previous identity."""
        canonical = normalize_worker_identity(fqdn)
        with self._lock:
            workers = self._read_locked()
            previous = self._resolve(workers, name)
            if previous not in workers:
                raise ValueError("Unknown worker")
            record = workers[previous]
            target_url = str(
                endpoint_url if endpoint_url is not None else record.get("url") or ""
            ).strip().rstrip("/")
            if (
                previous != canonical
                and endpoint_url is None
                and canonical_worker_identity(target_url) != canonical
            ):
                raise ValueError(
                    "Explicit endpoint URL required when the worker identity changes."
                )
            _validate_canonical_worker_endpoint(canonical, target_url)
            self._retired_names.update(
                old_name
                for old_name in [previous, *record.get("aliases", [])]
                if old_name != canonical
            )
            self._retired_names.discard(canonical)
            if previous == canonical:
                changed = False
                if record.get("url") != target_url:
                    record["url"] = target_url
                    changed = True
                if record.get("aliases"):
                    record["aliases"] = []
                    changed = True
                if changed:
                    self._write_locked(workers)
                return canonical
            canonical_owner = self._resolve(workers, canonical)
            if canonical in workers or (
                canonical_owner != canonical and canonical_owner != previous
            ):
                raise ValueError("Worker identity already exists")
            record = workers.pop(previous)
            record["url"] = target_url
            record["aliases"] = []
            workers[canonical] = record
            self._write_locked(workers)
        return canonical

    def record_gateway_origin_update(self, name: str, update: dict[str, object]) -> bool:
        name = normalize_worker_name(name)
        with self._lock:
            workers = self._read_locked()
            name = self._resolve(workers, name)
            if name not in workers:
                return False
            workers[name]["gateway_origin_update"] = dict(update)
            self._write_locked(workers)
        return True

    def upsert(
        self, name: str, url: str, token: str, enabled: bool | None = None,
        public_url: str | None = None,
    ) -> str:
        name = normalize_worker_name(name)
        url, token = url.strip().rstrip("/"), token.strip()
        if not WORKER_NAME_RE.fullmatch(name):
            name = normalize_worker_identity(name)
        if not url.startswith(("http://", "https://")):
            raise ValueError("URL worker harus dimulai http:// atau https://.")
        if not token:
            raise ValueError("Token worker wajib diisi.")
        current_public_url = self._normalize_public_url(
            str(public_url if public_url is not None else "").strip()
        ) if public_url is not None else None
        with self._lock:
            workers = self._read_locked()
            name = self._resolve(workers, name)
            _validate_canonical_worker_endpoint(name, url)
            self._retired_names.discard(name)
            current = workers.get(name, {})
            workers[name] = {
                "url": url,
                "token": token,
                "enabled": bool(
                    current.get("enabled", True) if enabled is None else enabled
                ),
                "public_url": (
                    current_public_url
                    if current_public_url is not None
                    else str(current.get("public_url") or "")
                ),
                "aliases": list(current.get("aliases", [])) if isinstance(current.get("aliases", []), list) else [],
            }
            if isinstance(current.get("gateway_origin_update"), dict):
                workers[name]["gateway_origin_update"] = dict(current["gateway_origin_update"])
            self._write_locked(workers)
        return name

    def set_enabled(self, name: str, enabled: bool) -> bool:
        name = normalize_worker_name(name)
        with self._lock:
            workers = self._read_locked()
            name = self._resolve(workers, name)
            if name not in workers:
                return False
            workers[name]["enabled"] = bool(enabled)
            self._write_locked(workers)
        return True

    def remove(self, name: str) -> bool:
        name = normalize_worker_name(name)
        with self._lock:
            workers = self._read_locked()
            name = self._resolve(workers, name)
            if name not in workers:
                return False
            del workers[name]
            self._write_locked(workers)
            return True

    def _read_locked(self) -> dict[str, dict[str, object]]:
        if not self.path.exists():
            self._retired_names = set()
            workers = {
                normalize_worker_name(name): {
                    "url": str(url).rstrip("/"),
                    "token": str(self.bootstrap_tokens.get(name, "")),
                    "enabled": True,
                    "public_url": "",
                }
                for name, url in self.bootstrap_endpoints.items()
                if str(url).strip()
            }
            for name, value in workers.items():
                _validate_canonical_worker_endpoint(name, str(value["url"]))
            if workers:
                self._write_locked(workers)
            return workers
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._retired_names = set()
            return {}
        raw_retired = (
            payload.get("retired_worker_names", [])
            if isinstance(payload, dict)
            else []
        )
        self._retired_names = (
            {
                normalize_worker_name(str(name))
                for name in raw_retired
                if str(name).strip()
            }
            if isinstance(raw_retired, list)
            else set()
        )
        raw = payload.get("workers", {}) if isinstance(payload, dict) else {}
        if not isinstance(raw, dict):
            return {}
        workers = {}
        for name, value in raw.items():
            if not isinstance(value, dict) or not str(value.get("url", "")).strip():
                continue
            normalized_name = normalize_worker_name(str(name))
            if normalized_name in self._retired_names:
                continue
            worker = {
                "url": str(value.get("url", "")).strip().rstrip("/"),
                "token": str(value.get("token", "")).strip(),
                "enabled": _as_enabled(value.get("enabled", True)),
                "public_url": str(value.get("public_url", "")).strip().rstrip("/"),
                "aliases": [normalize_worker_name(str(alias)) for alias in value.get("aliases", []) if str(alias).strip()] if isinstance(value.get("aliases", []), list) else [],
            }
            if isinstance(value.get("gateway_origin_update"), dict):
                worker["gateway_origin_update"] = dict(value["gateway_origin_update"])
            workers[normalized_name] = worker
        changed = False
        for name, url in self.bootstrap_endpoints.items():
            normalized = normalize_worker_name(name)
            if (
                normalized not in self._retired_names
                and self._resolve(workers, normalized) not in workers
                and str(url).strip()
            ):
                endpoint = str(url).strip().rstrip("/")
                _validate_canonical_worker_endpoint(normalized, endpoint)
                workers[normalized] = {
                    "url": endpoint,
                    "token": str(self.bootstrap_tokens.get(name, "")),
                    "enabled": True,
                    "public_url": "",
                }
                changed = True
        if changed:
            self._write_locked(workers)
        return workers

    def _write_locked(self, workers: dict[str, dict[str, object]]) -> None:
        write_json_atomic_private(
            self.path,
            {
                "workers": workers,
                "retired_worker_names": sorted(self._retired_names),
            },
        )

    @staticmethod
    def _normalize_public_url(value: str) -> str:
        if not value:
            return ""
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("URL publik worker harus berupa origin HTTPS.") from exc
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or port == 0
            or any(char.isspace() or ord(char) < 32 for char in value)
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("URL publik worker harus berupa origin HTTPS.")
        return f"https://{parsed.netloc}"
