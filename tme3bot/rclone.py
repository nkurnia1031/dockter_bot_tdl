from __future__ import annotations

import configparser
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import quote, urlsplit

from tme3bot.command_audit import bounded_output_tail, sanitize_text
from tme3bot.database_paths import DatabasePaths, _contains_symlink
from tme3bot.tdl import CommandCallback, SubprocessRunner, TDLCommandError, TDLStalledError
from tme3bot.utility import validate_rclone_destination


_PERMANENT_DELETE_FLAGS = {
    "b2": "--b2-hard-delete",
    "drime": "--drime-hard-delete",
    "drive": "--drive-use-trash=false",
    "jottacloud": "--jottacloud-hard-delete",
    "mega": "--mega-hard-delete",
    "onedrive": "--onedrive-hard-delete",
    "pikpak": "--pikpak-use-trash=false",
    "quatrix": "--quatrix-hard-delete",
    "sugarsync": "--sugarsync-hard-delete",
    "terabox": "--terabox-delete-permanently",
    "yandex": "--yandex-hard-delete",
}
_PERMANENT_DELETE_DEFAULT_BACKENDS = frozenset({"ftp", "local", "sftp", "webdav"})
_MAX_RCLONE_PROGRESS_INTEGER = (1 << 63) - 1
RCLONE_RATE_LIMITED_CODE = "RCLONE_RATE_LIMITED"
_DRIVE_AUTH_ERROR_MARKERS = (
    "401 unauthorized",
    "401: unauthorized",
    "error 401",
    "invalid credentials",
    "autherror",
    "authentication failed",
    "authorization failed",
    "invalid_grant",
    "token expired",
    "failed to renew token",
    "accessdenied",
    "insufficient permission",
    "insufficientpermissions",
    "insufficientfilepermissions",
    "permission denied (publickey)",
    "invalid cookie",
    "failed to login",
    "verify your identity",
    "user name or password verification failed",
    "need verify",
    "please enter the verification code",
    "illegal user id",
    "unable to access or being banned",
    "terabox is not yet available in vm area",
)
_CONNECTIVITY_ERROR_MARKERS = (
    "connection refused",
    "network is unreachable",
    "no route to host",
    "no such host",
    "i/o timeout",
    "context deadline exceeded",
)
_TOR_PROXY_RETRY_MARKERS = (
    *_CONNECTIVITY_ERROR_MARKERS,
    "proxyconnect",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "unexpected eof",
    "connection reset by peer",
    "broken pipe",
    "tls handshake timeout",
    "socks",
)


@dataclass(frozen=True)
class _TorProxyTarget:
    host: str
    proxy_port: int
    readyz_port: int
    token: str

_RCLONE_SIZE = r"\d+(?:\.\d+)?\s*[KMGTPE]?i?B"
_RCLONE_TRANSFER_SUMMARY = re.compile(
    rf"^\s*Transferred:\s*(?P<current>{_RCLONE_SIZE})\s*/\s*"
    rf"(?P<total>{_RCLONE_SIZE})\s*,\s*(?P<percent>(?:\d+(?:\.\d+)?%|-))\s*,\s*"
    rf"(?P<speed>{_RCLONE_SIZE}/s)\s*,\s*ETA\s+(?P<eta>\S+)\s*$",
    re.IGNORECASE,
)
_RCLONE_TRANSFER_COUNT = re.compile(
    r"^\s*Transferred:\s*(?P<current>\d+)\s*/\s*(?P<total>\d+)\s*,\s*"
    r"(?P<percent>\d+(?:\.\d+)?)%\s*$",
    re.IGNORECASE,
)
_RCLONE_ACTIVE_PERCENT = re.compile(
    rf"^\s*\*\s*(?P<name>.+?):\s*(?P<percent>\d+(?:\.\d+)?)%\s*/\s*"
    rf"(?P<total>{_RCLONE_SIZE})\s*,\s*(?P<speed>{_RCLONE_SIZE}/s)\s*,\s*(?P<eta>\S+)\s*$",
    re.IGNORECASE,
)
_RCLONE_ACTIVE_BYTES = re.compile(
    rf"^\s*\*\s*(?P<name>.+?):\s*(?P<current>{_RCLONE_SIZE})\s*/\s*"
    rf"(?P<total>{_RCLONE_SIZE})\s*,\s*(?P<speed>{_RCLONE_SIZE}/s)\s*,\s*(?P<eta>\S+)\s*$",
    re.IGNORECASE,
)


def _rclone_quantity_bytes(value: str) -> int | None:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGTPE]?i?B)\s*", value, re.IGNORECASE)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2)
    prefix = unit[0].casefold() if len(unit) > 1 else ""
    power = {"k": 1, "m": 2, "g": 3, "t": 4, "p": 5, "e": 6}.get(prefix, 0)
    base = 1024 if "i" in unit.casefold() else 1000
    byte_count = number * base**power
    if not math.isfinite(byte_count) or byte_count > _MAX_RCLONE_PROGRESS_INTEGER:
        return None
    return max(0, int(round(byte_count)))


def _rclone_progress_count(value: str) -> int | None:
    digits = value.lstrip("0") or "0"
    if len(digits) > len(str(_MAX_RCLONE_PROGRESS_INTEGER)):
        return None
    count = int(digits)
    return count if count <= _MAX_RCLONE_PROGRESS_INTEGER else None


def _rclone_eta_seconds(value: str) -> int | None:
    raw = str(value or "").strip().casefold()
    if not raw or raw in {"-", "unknown", "infinite", "∞"}:
        return None
    compact = re.sub(r"\s+", "", raw)
    matches = list(re.finditer(r"(\d+(?:\.\d+)?)([hms])", compact))
    if not matches or "".join(match.group(0) for match in matches) != compact:
        return None
    factors = {"h": 3600, "m": 60, "s": 1}
    seconds = sum(
        float(item.group(1)) * factors[item.group(2)]
        for item in matches
    )
    if not math.isfinite(seconds) or seconds > _MAX_RCLONE_PROGRESS_INTEGER:
        return None
    return max(0, int(round(seconds)))


_RCLONE_HUMAN_SEGMENT_BOUNDARY = re.compile(
    r"(?=(?:Transferred|Checks|Elapsed time|Transferring):)",
    re.IGNORECASE,
)


def _parse_rclone_human_progress(line: str) -> dict[str, object] | None:
    """Normalize rclone's human `-P` progress lines for job monitoring."""
    parsed = _parse_rclone_human_progress_segment(line)
    if parsed is not None:
        return parsed
    segments = _RCLONE_HUMAN_SEGMENT_BOUNDARY.split(line)
    if len(segments) <= 1:
        return None
    merged: dict[str, object] = {}
    for segment in segments:
        candidate = segment.strip()
        if not candidate:
            continue
        if candidate.lower().startswith("transferring:"):
            candidate = candidate[len("transferring:"):].strip()
            if not candidate:
                continue
        item = _parse_rclone_human_progress_segment(candidate)
        if item is not None:
            merged.update(item)
    return merged or None


def _parse_rclone_human_progress_segment(line: str) -> dict[str, object] | None:
    summary = _RCLONE_TRANSFER_SUMMARY.match(line)
    if summary:
        current = _rclone_quantity_bytes(summary.group("current"))
        total = _rclone_quantity_bytes(summary.group("total"))
        speed = _rclone_quantity_bytes(summary.group("speed")[:-2])
        eta = _rclone_eta_seconds(summary.group("eta"))
        if current is None or total is None or speed is None:
            return None
        return {
            "batch_bytes_current": current,
            "batch_bytes_total": total,
            "batch_speed_bps": speed,
            "batch_eta_seconds": eta,
            "batch_percent": (
                min(100.0, max(0.0, float(summary.group("percent")[:-1])))
                if summary.group("percent").endswith("%")
                else None
            ),
        }

    transfer_count = _RCLONE_TRANSFER_COUNT.match(line)
    if transfer_count:
        current = _rclone_progress_count(transfer_count.group("current"))
        total = _rclone_progress_count(transfer_count.group("total"))
        if current is None or total is None:
            return None
        return {
            "batch_transfers_complete": current,
            "batch_transfers_total": total,
            "batch_percent": min(100.0, max(0.0, float(transfer_count.group("percent")))),
        }

    active = _RCLONE_ACTIVE_PERCENT.match(line)
    if active:
        total = _rclone_quantity_bytes(active.group("total"))
        percent = min(100.0, max(0.0, float(active.group("percent"))))
        current = round(total * percent / 100) if total is not None else None
    else:
        active = _RCLONE_ACTIVE_BYTES.match(line)
        if not active:
            return None
        total = _rclone_quantity_bytes(active.group("total"))
        current = _rclone_quantity_bytes(active.group("current"))
        percent = min(100.0, max(0.0, current * 100 / total)) if total else None

    speed = _rclone_quantity_bytes(active.group("speed")[:-2])
    eta = _rclone_eta_seconds(active.group("eta"))
    if current is None or total is None or speed is None:
        return None
    return {
        "name": active.group("name").strip()[:512],
        "bytes_current": current,
        "bytes_total": total,
        "speed_bps": speed,
        "eta_seconds": eta,
        "percent": percent,
    }


class RcloneError(RuntimeError):
    """Raised when an rclone transfer cannot be completed."""

    def __init__(self, message: str, *, code: str = "") -> None:
        self.code = str(code or "").strip().upper()
        super().__init__(message)


_RCLONE_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def list_rclone_remotes(
    config_path: Path,
    *,
    config_root: Path | None = None,
) -> list[dict[str, str]]:
    """Return configured rclone remote names and backend types without secrets."""
    config = Path(config_path).resolve()
    if config_root is not None:
        try:
            config.relative_to(Path(config_root).resolve())
        except ValueError as exc:
            raise RcloneError(
                "Konfigurasi rclone tidak tersedia untuk worker ini.",
                code="RCLONE_RUNTIME_UNAVAILABLE",
            ) from exc
    if not config.is_file():
        return []
    parser = configparser.RawConfigParser(interpolation=None)
    try:
        parser.read(config, encoding="utf-8")
    except (configparser.Error, UnicodeError, OSError):
        return []
    remotes: list[dict[str, str]] = []
    for section in parser.sections():
        name = str(section or "").strip()
        if not _RCLONE_REMOTE_NAME_RE.fullmatch(name):
            continue
        backend_type = str(parser.get(section, "type", fallback="") or "").strip().casefold()
        remotes.append({"name": name, "type": backend_type})
    return remotes


class RcloneRunner:
    """Small, cancellable rclone adapter for files already in the workspace."""

    def __init__(
        self,
        runner: SubprocessRunner | None = None,
        *,
        log_callback: Callable[[str], None] | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        transfer_callback: Callable[[dict[str, object]], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        stall_timeout_seconds: int = 0,
        command_callback: CommandCallback | None = None,
    ) -> None:
        self.runner = runner or SubprocessRunner()
        self.log_callback = log_callback
        self.progress_callback = progress_callback
        self.transfer_callback = transfer_callback
        self.cancel_check = cancel_check
        self.stall_timeout_seconds = max(0, int(stall_timeout_seconds))
        self.command_callback = command_callback

    def cancel_current(self, owner_job_id: str | None = None) -> bool:
        if owner_job_id is None:
            return self.runner.interrupt_current()
        return self.runner.interrupt_current(owner_job_id)

    def pause_current(self, owner_job_id: str | None = None) -> bool:
        return self.runner.pause_current(owner_job_id)

    def resume_current(self, owner_job_id: str | None = None) -> bool:
        return self.runner.resume_current(owner_job_id)

    def probe_access(
        self,
        destination: str,
        config_path: Path,
        *,
        config_root: Path,
    ) -> dict[str, object]:
        """Check read-only access to one configured remote root."""
        def not_ready(reason_code: str) -> dict[str, object]:
            return {
                "ready": False,
                "reason_code": reason_code,
                "fingerprint": "",
                "destination_fingerprint": "",
            }

        destination = str(destination or "").strip()
        try:
            validate_rclone_destination(destination)
        except ValueError:
            return not_ready("RCLONE_RUNTIME_UNAVAILABLE")

        config = Path(config_path).resolve()
        allowed_root = Path(config_root).resolve()
        try:
            config.relative_to(allowed_root)
        except ValueError:
            return not_ready("RCLONE_RUNTIME_UNAVAILABLE")
        if not config.is_file():
            return not_ready("RCLONE_RUNTIME_UNAVAILABLE")

        binary = shutil.which("rclone")
        if binary is None:
            return not_ready("RCLONE_RUNTIME_UNAVAILABLE")

        try:
            config_bytes = config.read_bytes()
            binary_path = Path(binary).resolve()
            binary_stat = binary_path.stat()
        except OSError:
            return not_ready("RCLONE_RUNTIME_UNAVAILABLE")

        command = [
            "rclone",
            "lsf",
            destination,
            "--max-depth",
            "1",
            "--config",
            str(config),
            "--log-level",
            "ERROR",
        ]
        try:
            result = self.runner.run(
                command,
                log_prefix="rclone-storage-readiness",
                output_callback=self.log_callback,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )
        except (TDLStalledError, TDLCommandError):
            return not_ready("RCLONE_ACCESS_FAILED")
        except OSError:
            return not_ready("RCLONE_RUNTIME_UNAVAILABLE")
        if result.returncode != 0:
            return not_ready(
                self._access_error_code(result) or "RCLONE_ACCESS_FAILED"
            )

        evidence = {
            "runtime": "rclone-storage-readiness-v1",
            "destination": destination,
            "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
            "binary_path": str(binary_path),
            "binary_size": binary_stat.st_size,
            "binary_mtime_ns": binary_stat.st_mtime_ns,
        }
        encoded = json.dumps(
            evidence, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return {
            "ready": True,
            "reason_code": "",
            "fingerprint": hashlib.sha256(encoded).hexdigest(),
            "destination_fingerprint": hashlib.sha256(
                destination.encode("utf-8")
            ).hexdigest(),
        }

    @staticmethod
    def _remote_path(root: str, relative_path: str = "") -> tuple[str, str]:
        """Join a browser path below a configured root and reject traversal."""
        root = str(root or "").strip().rstrip("/")
        relative = str(relative_path or "")
        if relative.startswith("/"):
            raise RcloneError(
                "Path rclone harus berada di bawah root yang dikonfigurasi.",
                code="RCLONE_BROWSER_PATH_INVALID",
            )
        relative = relative.strip("/")
        parts = relative.split("/") if relative else []
        if (
            not root
            or relative.startswith("/")
            or len(relative) > 2048
            or "\0" in relative
            or any(not part or part in {".", ".."} for part in parts)
        ):
            raise RcloneError(
                "Path rclone harus berada di bawah root yang dikonfigurasi.",
                code="RCLONE_BROWSER_PATH_INVALID",
            )
        if not parts:
            return root, relative
        joined = "/".join(parts)
        return (root + joined if root.endswith(":") else f"{root}/{joined}"), relative

    def list_directory(
        self,
        destination: str,
        relative_path: str,
        config_path: Path,
        *,
        config_root: Path,
        query: str = "",
        sort: str = "name",
        order: str = "asc",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, object]:
        """Return a read-only, paginated listing below the configured root."""
        try:
            validate_rclone_destination(destination)
            remote, normalized = self._remote_path(destination, relative_path)
        except ValueError as exc:
            raise RcloneError("Root rclone tidak valid.") from exc
        config = Path(config_path).resolve()
        try:
            config.relative_to(Path(config_root).resolve())
        except ValueError as exc:
            raise RcloneError("Konfigurasi rclone tidak tersedia untuk worker ini.") from exc
        if not config.is_file() or shutil.which("rclone") is None:
            raise RcloneError("Runtime rclone belum tersedia pada worker.", code="RCLONE_RUNTIME_UNAVAILABLE")
        if sort not in {"name", "updated_at", "size", "type"} or order not in {"asc", "desc"}:
            raise RcloneError("Opsi pengurutan listing rclone tidak valid.")
        limit = max(1, min(200, int(limit)))
        offset = max(0, int(offset))
        command = ["rclone", "lsjson", remote, "--max-depth", "1", "--config", str(config), "--log-level", "ERROR"]
        try:
            result = self.runner.run(
                command, log_prefix="rclone-storage-browser", output_callback=self.log_callback,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )
        except (TDLStalledError, TDLCommandError, OSError) as exc:
            raise RcloneError("Worker tidak dapat membaca folder rclone.", code="RCLONE_ACCESS_FAILED") from exc
        if result.returncode != 0:
            raise RcloneError("Worker tidak dapat membaca folder rclone.", code="RCLONE_ACCESS_FAILED")
        try:
            raw_entries = json.loads(getattr(result, "stdout", "") or "[]")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RcloneError("Worker menerima listing rclone yang tidak valid.") from exc
        if not isinstance(raw_entries, list):
            raise RcloneError("Worker menerima listing rclone yang tidak valid.")
        needle = str(query or "").strip().casefold()
        entries: list[dict[str, object]] = []
        for raw in raw_entries:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("Name") or "")
            if not name or name in {".", ".."} or "/" in name:
                continue
            is_dir = raw.get("IsDir") is True
            try:
                size = max(0, int(raw.get("Size") or 0))
            except (TypeError, ValueError):
                size = 0
            modified = str(raw.get("ModTime") or "")[:64]
            if needle and needle not in name.casefold():
                continue
            entries.append({"name": name, "path": "/".join(part for part in (normalized, name) if part),
                            "is_dir": is_dir, "size": size, "updated_at": modified})
        def key(item: dict[str, object]):
            if sort == "size":
                return (not bool(item["is_dir"]), int(item["size"]), str(item["name"]).casefold())
            if sort == "updated_at":
                return (not bool(item["is_dir"]), str(item["updated_at"]), str(item["name"]).casefold())
            if sort == "type":
                return (not bool(item["is_dir"]), Path(str(item["name"])).suffix.casefold(), str(item["name"]).casefold())
            return (not bool(item["is_dir"]), str(item["name"]).casefold())
        entries.sort(key=key, reverse=order == "desc")
        backend_type = self._remote_backend_type(destination, config)
        return {"path": normalized, "breadcrumbs": normalized.split("/") if normalized else [],
                "items": entries[offset:offset + limit], "total": len(entries),
                "backend_type": backend_type,
                "trash_supported": backend_type == "drive",
                "permanent_delete_supported": self._permanent_delete_flags(backend_type) is not None,
                "limit": limit, "offset": offset}

    def list_directory_summaries(
        self,
        destination: str,
        relative_path: str,
        config_path: Path,
        *,
        config_root: Path,
    ) -> dict[str, object]:
        """Aggregate immediate-child folders from one recursive metadata listing."""
        try:
            validate_rclone_destination(destination)
            remote, normalized = self._remote_path(destination, relative_path)
        except ValueError as exc:
            raise RcloneError("Root rclone tidak valid.") from exc
        config = Path(config_path).resolve()
        try:
            config.relative_to(Path(config_root).resolve())
        except ValueError as exc:
            raise RcloneError("Konfigurasi rclone tidak tersedia untuk worker ini.") from exc
        if not config.is_file() or shutil.which("rclone") is None:
            raise RcloneError(
                "Runtime rclone belum tersedia pada worker.",
                code="RCLONE_RUNTIME_UNAVAILABLE",
            )
        command = [
            "rclone", "lsjson", remote, "--recursive", "--no-modtime",
            "--no-mimetype", "--config", str(config), "--log-level", "ERROR",
        ]
        try:
            result = self.runner.run(
                command,
                log_prefix="rclone-storage-folder-summary",
                output_callback=self.log_callback,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )
        except (TDLStalledError, TDLCommandError, OSError) as exc:
            raise RcloneError(
                "Worker tidak dapat menghitung isi folder rclone.",
                code="RCLONE_ACCESS_FAILED",
            ) from exc
        if result.returncode != 0:
            raise RcloneError(
                "Worker tidak dapat menghitung isi folder rclone.",
                code=self._access_error_code(result) or "RCLONE_ACCESS_FAILED",
            )
        try:
            raw_entries = json.loads(getattr(result, "stdout", "") or "[]")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RcloneError("Worker menerima inventaris rclone yang tidak valid.") from exc
        if not isinstance(raw_entries, list):
            raise RcloneError("Worker menerima inventaris rclone yang tidak valid.")

        summaries: dict[str, dict[str, object]] = {}
        directories: dict[str, set[str]] = {}
        for raw in raw_entries:
            if not isinstance(raw, dict):
                continue
            raw_path = str(raw.get("Path") or raw.get("Name") or "")
            parts = raw_path.split("/")
            if not raw_path or raw_path.startswith("/") or any(
                not part or part in {".", ".."} for part in parts
            ):
                continue
            top = parts[0]
            if len(parts) < 2 and raw.get("IsDir") is not True:
                continue
            summary = summaries.setdefault(
                top,
                {"file_count": 0, "folder_count": 0, "size_bytes": 0, "size_complete": True},
            )
            directory_set = directories.setdefault(top, set())
            if raw.get("IsDir") is True:
                directory_set.add("/".join(parts))
                continue
            summary["file_count"] = int(summary["file_count"]) + 1
            # Infer implicit object-store folders from file paths as well as
            # counting explicit directory entries returned by the backend.
            directory_set.update(
                "/".join(parts[:index]) for index in range(2, len(parts))
            )
            size = raw.get("Size")
            if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                summary["size_bytes"] = int(summary["size_bytes"]) + size
            else:
                summary["size_complete"] = False
        for top, summary in summaries.items():
            summary["folder_count"] = len(directories.get(top, set()) - {top})
        return {
            "path": normalized,
            "summaries": [
                {"path": "/".join(part for part in (normalized, name) if part), **summary}
                for name, summary in sorted(summaries.items())
            ],
        }

    @staticmethod
    def _parse_json_transfer_bytes(line: str) -> tuple[str, int] | None:
        if not line or not line.startswith("{"):
            return None
        try:
            raw_obj = json.loads(line)
        except (TypeError, ValueError):
            return None
        if not isinstance(raw_obj, dict):
            return None
        stats = raw_obj.get("stats")
        if not isinstance(stats, dict):
            return None
        raw_bytes = stats.get("bytes")
        if isinstance(raw_bytes, (int, float)) and not isinstance(raw_bytes, bool):
            return ("rclone:__total__", max(0, int(raw_bytes)))
        return None

    @staticmethod
    def _transfer_log_callback(
        callback: Callable[[dict[str, object]], None] | None,
        *,
        file_name: str,
        file_size: int | None,
        log_callback: Callable[[str], None] | None,
        object_callback: Callable[[dict[str, object]], None] | None = None,
    ) -> Callable[[str], None] | None:
        if callback is None and log_callback is None and object_callback is None:
            return None

        human_progress_state: dict[str, object] = {}

        def on_line(line: str) -> None:
            stats: object = None
            try:
                payload = json.loads(line)
                if isinstance(payload, dict):
                    stats = payload.get("stats")
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = None
            if isinstance(stats, dict):
                if callback is not None:
                    active_items = stats.get("transferring")
                    active = active_items[0] if isinstance(active_items, list) and active_items and isinstance(active_items[0], dict) else {}
                    current = active.get("bytes", stats.get("bytes"))
                    total = active.get("size", file_size)
                    percent = active.get("percentage")
                    if percent is None and isinstance(current, (int, float)) and isinstance(total, (int, float)) and total > 0:
                        percent = min(100.0, max(0.0, float(current) * 100 / float(total)))
                    speed = active.get("speed", active.get("speedAvg", stats.get("speed")))
                    eta = active.get("eta", stats.get("eta"))
                    try:
                        current_value = max(0, int(current))
                    except (TypeError, ValueError):
                        current_value = 0
                    try:
                        total_value = max(0, int(total)) if total is not None else None
                    except (TypeError, ValueError):
                        total_value = None
                    try:
                        speed_value = max(0, int(float(speed))) if speed is not None else None
                    except (TypeError, ValueError):
                        speed_value = None
                    try:
                        eta_value = max(0, int(float(eta))) if eta is not None else None
                    except (TypeError, ValueError):
                        eta_value = None
                    try:
                        percent_value = min(100.0, max(0.0, float(percent))) if percent is not None else None
                    except (TypeError, ValueError):
                        percent_value = None
                    try:
                        batch_bytes = max(0, int(stats.get("bytes") or 0))
                    except (TypeError, ValueError):
                        batch_bytes = None
                    try:
                        batch_speed = max(0, int(float(stats.get("speed") or 0)))
                    except (TypeError, ValueError):
                        batch_speed = None
                    try:
                        batch_eta = max(0, int(float(stats.get("eta")))) if stats.get("eta") is not None else None
                    except (TypeError, ValueError):
                        batch_eta = None
                    try:
                        completed_transfers = max(0, int(stats.get("transfers") or 0))
                    except (TypeError, ValueError):
                        completed_transfers = None
                try:
                    if callback is not None:
                        callback({
                            "name": str(active.get("name") or file_name)[:512],
                            "bytes_current": current_value,
                            "bytes_total": total_value,
                            "speed_bps": speed_value,
                            "eta_seconds": eta_value,
                            "percent": percent_value,
                            "batch_bytes_current": batch_bytes,
                            "batch_speed_bps": batch_speed,
                            "batch_eta_seconds": batch_eta,
                            "batch_transfers_complete": completed_transfers,
                        })
                except Exception:
                    # Telemetry must never change the outcome of a transfer.
                    pass
                # Never copy raw rclone progress output into the worker log or
                # job event; only the normalized fields above are user-facing.
                return
            if isinstance(payload, dict) and object_callback is not None:
                try:
                    object_callback(payload)
                except Exception:
                    # Transfer accounting must never change the outcome of a transfer.
                    pass
            progress_text = (
                str(payload.get("msg") or "")
                if isinstance(payload, dict)
                else line
            )
            try:
                human_progress = _parse_rclone_human_progress(progress_text)
            except (ArithmeticError, TypeError, ValueError):
                # Bad telemetry must not interrupt an otherwise healthy transfer.
                human_progress = None
            if human_progress is not None:
                # rclone emits batch totals, transfer counts, and active-file
                # details on separate lines. Keep the latest values together so
                # a file update does not erase the most recent batch speed/count.
                human_progress_state.update(human_progress)
                try:
                    if callback is not None:
                        callback(dict(human_progress_state))
                except Exception:
                    # Telemetry must never change the outcome of a transfer.
                    pass
                return
            if log_callback is not None:
                log_callback(line)

        return on_line

    @staticmethod
    def _keep_non_stats_output_line(line: str) -> bool:
        try:
            value = json.loads(line)
        except (TypeError, ValueError, json.JSONDecodeError):
            return _parse_rclone_human_progress(line) is None
        if isinstance(value, dict) and isinstance(value.get("stats"), dict):
            return False
        message = str(value.get("msg") or "") if isinstance(value, dict) else ""
        return _parse_rclone_human_progress(message) is None

    @staticmethod
    def _remote_entry_name(value: str) -> str:
        name = str(value or "")
        if (
            not name
            or len(name) > 120
            or name in {".", ".."}
            or "/" in name
            or any(ord(char) < 32 for char in name)
        ):
            raise RcloneError(
                "Nama file atau folder rclone tidak valid.",
                code="RCLONE_BROWSER_PATH_INVALID",
            )
        return name

    def _storage_config(self, config_path: Path, config_root: Path) -> Path:
        config = Path(config_path).resolve()
        try:
            config.relative_to(Path(config_root).resolve())
        except ValueError as exc:
            raise RcloneError(
                "Konfigurasi rclone tidak tersedia untuk worker ini.",
                code="RCLONE_RUNTIME_UNAVAILABLE",
            ) from exc
        if not config.is_file() or shutil.which("rclone") is None:
            raise RcloneError(
                "Runtime rclone belum tersedia pada worker.",
                code="RCLONE_RUNTIME_UNAVAILABLE",
            )
        return config

    def _run_storage_command(
        self,
        command: list[str],
        *,
        log_prefix: str,
        error_code: str = "RCLONE_ACCESS_FAILED",
    ):
        try:
            result = self.runner.run(
                command,
                log_prefix=log_prefix,
                output_callback=self.log_callback,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )
        except TDLCommandError as exc:
            raise RcloneError(
                "Worker tidak dapat menjalankan operasi rclone.",
                code=self._upload_error_code(exc, default=error_code),
            ) from exc
        except (TDLStalledError, OSError) as exc:
            raise RcloneError(
                "Worker tidak dapat menjalankan operasi rclone.",
                code=error_code,
            ) from exc
        if result.returncode != 0:
            raise RcloneError(
                "Worker tidak dapat menjalankan operasi rclone.",
                code=self._upload_error_code(result, default=error_code),
            )
        return result

    def _list_storage_children(
        self, remote_parent: str, config: Path, *, log_prefix: str
    ) -> list[dict[str, object]]:
        result = self._run_storage_command(
            [
                "rclone",
                "lsjson",
                remote_parent,
                "--max-depth",
                "1",
                "--no-modtime",
                "--no-mimetype",
                "--config",
                str(config),
                "--log-level",
                "ERROR",
            ],
            log_prefix=log_prefix,
        )
        try:
            entries = json.loads(getattr(result, "stdout", "") or "[]")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RcloneError("Worker menerima listing rclone yang tidak valid.") from exc
        if not isinstance(entries, list):
            raise RcloneError("Worker menerima listing rclone yang tidak valid.")
        return [entry for entry in entries if isinstance(entry, dict)]

    @staticmethod
    def _remote_backend_type(destination: str, config: Path) -> str:
        """Read only the configured backend type; never expose config values."""
        remote_name = str(destination or "").split(":", 1)[0].strip()
        if not remote_name:
            return ""
        parser = configparser.RawConfigParser(interpolation=None)
        try:
            try:
                parser.read(config, encoding="utf-8")
            except (configparser.Error, UnicodeError):
                # Encrypted rclone configs are not INI until rclone decrypts
                # and redacts them below.
                parser = configparser.RawConfigParser(interpolation=None)
            for _ in range(8):
                if parser.has_section(remote_name):
                    section = parser[remote_name]
                else:
                    # rclone supports encrypted configuration files. Ask its
                    # redaction command for this one section so capability
                    # detection can still work without exposing config values
                    # to logs or callers. An unavailable config passphrase
                    # simply makes destructive capability unknown.
                    try:
                        result = subprocess.run(
                            [
                                "rclone", "config", "redacted", remote_name,
                                "--config", str(config),
                            ],
                            check=False,
                            capture_output=True,
                            text=True,
                            timeout=5,
                            input="",
                        )
                    except (OSError, subprocess.SubprocessError):
                        return ""
                    if result.returncode != 0 or len(result.stdout or "") > 65536:
                        return ""
                    redacted = configparser.RawConfigParser(interpolation=None)
                    try:
                        redacted.read_string(result.stdout or "")
                    except (configparser.Error, UnicodeError):
                        return ""
                    if not redacted.has_section(remote_name):
                        return ""
                    section = redacted[remote_name]
                backend = str(section.get("type") or "").strip().lower()
                if backend != "alias":
                    return backend
                alias_target = str(section.get("remote") or "").strip()
                remote_name = alias_target.split(":", 1)[0].strip()
                if not remote_name:
                    return ""
        except (OSError, configparser.Error, UnicodeError):
            return ""
        return ""

    @staticmethod
    def _permanent_delete_flags(backend_type: str, *, trashed: bool = False) -> list[str] | None:
        """Return a known permanent-delete strategy or None for unknown semantics."""
        backend = str(backend_type or "").strip().lower()
        if trashed:
            if backend != "drive":
                return None
            return ["--drive-use-trash=false", "--drive-trashed-only"]
        flag = _PERMANENT_DELETE_FLAGS.get(backend)
        if flag:
            return [flag]
        if backend in _PERMANENT_DELETE_DEFAULT_BACKENDS:
            return []
        return None

    _TOR_NEWNYM_REBUILD_DELAY_SECONDS = 2.0

    @staticmethod
    def _parse_drive_size_bytes(raw: str, *, allow_terabytes: bool = False) -> int | None:
        unit_pattern = r"([KkMmGgTt])" if allow_terabytes else r"([KkMmGg])"
        match = re.fullmatch(rf"([1-9]\d{{0,4}}){unit_pattern}i?", raw)
        if match is None:
            return None
        unit_scale = {
            "k": 1024,
            "m": 1024**2,
            "g": 1024**3,
            "t": 1024**4,
        }[match.group(2).lower()]
        return int(match.group(1)) * unit_scale

    @classmethod
    def _valid_drive_chunk_size(cls, raw: str) -> bool:
        size_bytes = cls._parse_drive_size_bytes(raw, allow_terabytes=False)
        return (
            size_bytes is not None
            and 256 * 1024 <= size_bytes <= 1024 * 1024 * 1024
            and (size_bytes & (size_bytes - 1)) == 0
        )

    @classmethod
    def _valid_drive_upload_cutoff(cls, raw: str) -> bool:
        size_bytes = cls._parse_drive_size_bytes(raw, allow_terabytes=True)
        return size_bytes is not None and size_bytes >= 256 * 1024

    @classmethod
    def _drive_upload_flags(cls, destination: str, config: Path) -> list[str]:
        """Return conservative Google Drive upload flags; empty for non-Drive remotes."""
        if cls._remote_backend_type(destination, config) != "drive":
            return []

        def env_value(name: str, default: str, validator) -> str:
            raw = str(os.getenv(name) or "").strip()
            if not raw:
                return default
            if isinstance(validator, str):
                return raw if re.fullmatch(validator, raw) else default
            return raw if validator(raw) else default

        def valid_tpslimit(raw: str) -> bool:
            if not re.fullmatch(r"\d{1,4}(?:\.\d{1,4})?", raw):
                return False
            return 0 < float(raw) <= 1000

        positive_int = r"[1-9]\d{0,3}"
        duration = (
            r"(?:[1-9]\d{0,4}(?:\.\d{1,3})?(?:ms|s|m)|"
            r"0\.(?:[1-9]\d{0,2}|0[1-9]\d?|00[1-9])(?:s|m))"
            r"(?:\d{1,4}(?:ms|s|m))*"
        )
        return [
            "--transfers", env_value("RCLONE_DRIVE_TRANSFERS", "1", positive_int),
            "--checkers", env_value("RCLONE_DRIVE_CHECKERS", "2", positive_int),
            "--drive-chunk-size", env_value("RCLONE_DRIVE_CHUNK_SIZE", "64M", cls._valid_drive_chunk_size),
            "--drive-upload-cutoff", env_value("RCLONE_DRIVE_UPLOAD_CUTOFF", "1000T", cls._valid_drive_upload_cutoff),
            "--tpslimit", env_value("RCLONE_DRIVE_TPSLIMIT", "2", valid_tpslimit),
            "--tpslimit-burst", env_value("RCLONE_DRIVE_TPSLIMIT_BURST", "2", positive_int),
            "--drive-pacer-min-sleep", env_value("RCLONE_DRIVE_PACER_MIN_SLEEP", "100ms", duration),
            "--no-update-dir-modtime",
            "--retries", env_value("RCLONE_DRIVE_RETRIES", "2", positive_int),
            "--retries-sleep", env_value("RCLONE_DRIVE_RETRIES_SLEEP", "30s", duration),
            "--low-level-retries", env_value("RCLONE_DRIVE_LOW_LEVEL_RETRIES", "5", positive_int),
        ]

    @classmethod
    def _terabox_upload_flags(cls, destination: str, config: Path) -> list[str]:
        """Return conservative TeraBox upload flags suitable for 1 GB RAM workers."""
        if cls._remote_backend_type(destination, config) != "terabox":
            return []

        def env_value(name: str, default: str, pattern: str) -> str:
            raw = str(os.getenv(name) or "").strip()
            return raw if raw and re.fullmatch(pattern, raw) else default

        positive_int = r"[1-9]\d{0,3}"
        duration = (
            r"(?:[1-9]\d{0,4}(?:\.\d{1,3})?(?:ms|s|m)|"
            r"0\.(?:[1-9]\d{0,2}|0[1-9]\d?|00[1-9])(?:s|m))"
            r"(?:\d{1,4}(?:ms|s|m))*"
        )
        return [
            "--transfers", env_value("RCLONE_TERABOX_TRANSFERS", "1", positive_int),
            "--multi-thread-streams", env_value("RCLONE_TERABOX_MULTI_THREAD_STREAMS", "1", positive_int),
            "--checkers", env_value("RCLONE_TERABOX_CHECKERS", "2", positive_int),
            "--retries", env_value("RCLONE_TERABOX_RETRIES", "2", positive_int),
            "--retries-sleep", env_value("RCLONE_TERABOX_RETRIES_SLEEP", "15s", duration),
            "--low-level-retries", env_value("RCLONE_TERABOX_LOW_LEVEL_RETRIES", "3", positive_int),
        ]

    @classmethod
    def _backend_upload_flags(cls, destination: str, config: Path) -> list[str]:
        backend = cls._remote_backend_type(destination, config)
        if backend == "drive":
            return cls._drive_upload_flags(destination, config)
        if backend == "terabox":
            return cls._terabox_upload_flags(destination, config)
        return []

    @staticmethod
    def _drive_tor_fallback_enabled() -> bool:
        raw = str(os.getenv("RCLONE_DRIVE_TOR_FALLBACK") or "").strip().casefold()
        return raw not in {"0", "false", "no", "off"}

    @staticmethod
    def _drive_tor_proxy_max_attempts() -> int:
        raw = str(os.getenv("RCLONE_DRIVE_TOR_FALLBACK_MAX_ATTEMPTS") or "").strip()
        if not raw:
            return 3
        try:
            value = int(raw)
        except ValueError:
            return 3
        return max(1, min(6, value))

    @staticmethod
    def _drive_tor_port(env_name: str, default: int) -> int:
        raw = str(os.getenv(env_name) or "").strip()
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            return default
        return value if 1 <= value <= 65535 else default

    @classmethod
    def _drive_tor_proxy_port(cls) -> int:
        return cls._drive_tor_port("RCLONE_DRIVE_TOR_PROXY_PORT", 8118)

    @classmethod
    def _drive_tor_readyz_port(cls) -> int:
        return cls._drive_tor_port("RCLONE_DRIVE_TOR_READYZ_PORT", 8090)

    @staticmethod
    def _drive_tor_proxy_token() -> str:
        explicit_path = (
            str(os.getenv("RCLONE_TOR_PROXY_TOKEN_FILE") or "").strip()
            or str(os.getenv("ARIA2_TOR_PROXY_TOKEN_FILE") or "").strip()
        )
        try:
            if explicit_path:
                path = Path(os.path.abspath(explicit_path))
            else:
                database_root = str(os.getenv("DATABASE_ROOT") or "").strip() or "/database"
                path = DatabasePaths(database_root).aria2_proxy_token()
            if _contains_symlink(path) or not path.is_file():
                return ""
            return path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            return ""

    @staticmethod
    def _drive_tor_proxy_hosts() -> list[str]:
        host_re = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")

        def clean_hosts(items: Iterable[str]) -> list[str]:
            seen: list[str] = []
            for raw in items:
                candidate = str(raw or "").strip()
                if candidate and host_re.fullmatch(candidate) and candidate not in seen:
                    seen.append(candidate)
            return seen

        override = str(os.getenv("RCLONE_DRIVE_TOR_PROXY_HOSTS") or "").strip()
        if override:
            hosts = clean_hosts(override.split(","))
            if hosts:
                return hosts

        control_hosts = str(os.getenv("TTS_TOR_CONTROL_HOSTS") or "").strip()
        if control_hosts:
            hosts = clean_hosts(control_hosts.split(","))
            if hosts:
                return hosts

        helper_urls = str(os.getenv("TTS_HELPER_URLS") or "").strip()
        if helper_urls:
            parsed_hosts = [
                (urlsplit(item.strip()).hostname or "").strip()
                for item in helper_urls.split(",")
                if item.strip()
            ]
            hosts = clean_hosts(parsed_hosts)
            if hosts:
                return hosts

        return ["tts-1", "tts-2", "tts-3"]

    @staticmethod
    def _probe_tor_proxy_ready(host: str, readyz_port: int) -> bool:
        url = f"http://{host}:{readyz_port}/aria2-proxy-readyz"
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=3) as response:
                return int(getattr(response, "status", 0) or 0) == 200
        except (OSError, urllib.error.URLError, ValueError):
            return False

    @staticmethod
    def _request_tor_newnym(host: str, readyz_port: int) -> bool:
        url = f"http://{host}:{readyz_port}/newnym"
        request = urllib.request.Request(url, data=b"", method="POST")
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(request, timeout=2) as response:
                return int(getattr(response, "status", 0) or 0) == 200
        except (OSError, urllib.error.URLError, ValueError):
            return False

    @staticmethod
    def _build_tor_proxy_env(
        host: str,
        proxy_port: int,
        token: str,
        all_hosts: list[str],
    ) -> dict[str, str]:
        proxy_url = f"http://aria2:{quote(token, safe='')}@{host}:{proxy_port}"
        no_proxy_items: list[str] = []
        for raw_list in (os.environ.get("NO_PROXY", ""), os.environ.get("no_proxy", "")):
            for entry in raw_list.split(","):
                cleaned = entry.strip()
                if cleaned and cleaned not in no_proxy_items:
                    no_proxy_items.append(cleaned)
        for internal in ("127.0.0.1", "localhost", "backend", "aria2", *all_hosts):
            cleaned = str(internal or "").strip()
            if cleaned and cleaned not in no_proxy_items:
                no_proxy_items.append(cleaned)
        no_proxy = ",".join(no_proxy_items)
        return {
            **os.environ,
            "HTTP_PROXY": proxy_url,
            "HTTPS_PROXY": proxy_url,
            "http_proxy": proxy_url,
            "https_proxy": proxy_url,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
        }

    @classmethod
    def _ready_tor_proxy_targets(
        cls,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[list[_TorProxyTarget], list[str]]:
        if not cls._drive_tor_fallback_enabled():
            return [], []
        token = cls._drive_tor_proxy_token()
        if not token:
            return [], []
        hosts = cls._drive_tor_proxy_hosts()
        proxy_port = cls._drive_tor_proxy_port()
        readyz_port = cls._drive_tor_readyz_port()
        max_attempts = cls._drive_tor_proxy_max_attempts()
        ready_hosts: list[str] = []
        for host in hosts:
            if cancel_check is not None and cancel_check():
                return [], hosts
            if cls._probe_tor_proxy_ready(host, readyz_port):
                ready_hosts.append(host)
        if not ready_hosts:
            return [], hosts
        targets = [
            _TorProxyTarget(
                host=ready_hosts[idx % len(ready_hosts)],
                proxy_port=proxy_port,
                readyz_port=readyz_port,
                token=token,
            )
            for idx in range(max_attempts)
        ]
        return targets, hosts

    def _emit_log(self, message: str) -> None:
        if self.log_callback is not None:
            self.log_callback(message)

    def _redact_log_callback(
        self, secrets: tuple[str, ...]
    ) -> Callable[[str], None] | None:
        if self.log_callback is None:
            return None
        callback = self.log_callback

        def wrapped(line: str) -> None:
            callback(sanitize_text(line, secrets))

        return wrapped

    def _sleep_with_cancel(self, seconds: float) -> None:
        remaining = max(0.0, float(seconds))
        while remaining > 0.0:
            if self.cancel_check is not None and self.cancel_check():
                raise RcloneError("Upload rclone dibatalkan oleh user.")
            step = min(0.2, remaining)
            time.sleep(step)
            remaining -= step

    def _execute_upload_once(
        self,
        command: list[str],
        *,
        log_prefix: str,
        output_callback: Callable[[str], None],
        env: dict[str, str] | None = None,
    ) -> tuple[object | None, int, BaseException | None]:
        run_kwargs: dict[str, object] = {
            "log_prefix": log_prefix,
            "output_callback": output_callback,
            "output_filter": self._keep_non_stats_output_line,
            "stall_timeout_seconds": self.stall_timeout_seconds,
            "command_callback": self.command_callback,
        }
        if env is not None:
            run_kwargs["env"] = env
        try:
            result = self.runner.run(command, **run_kwargs)
        except TDLStalledError:
            raise
        except TDLCommandError as exc:
            return exc, int(exc.returncode), exc
        except OSError as exc:
            raise RcloneError(
                "Worker tidak dapat memulai proses rclone.",
                code="RCLONE_RUNTIME_UNAVAILABLE",
            ) from exc
        if result.returncode == 0:
            return None, 0, None
        return result, int(result.returncode), None

    def _run_upload_command_with_drive_tor_fallback(
        self,
        command: list[str],
        *,
        destination: str,
        config: Path,
        log_prefix: str,
        make_output_callback: Callable[[Callable[[str], None] | None], Callable[[str], None]],
        error_prefix: str,
        default_error_code: str,
    ) -> None:
        outcome, direct_rc, direct_cause = self._execute_upload_once(
            command,
            log_prefix=log_prefix,
            output_callback=make_output_callback(self._redact_log_callback(())),
        )
        if outcome is None:
            return

        if self.cancel_check is not None and self.cancel_check():
            raise RcloneError("Upload rclone dibatalkan oleh user.") from direct_cause

        code = self._upload_error_code(outcome, default=default_error_code)
        direct_error = RcloneError(
            f"{error_prefix} (exit code {direct_rc}).",
            code=code,
        )
        if (
            code != RCLONE_RATE_LIMITED_CODE
            or self._remote_backend_type(destination, config) != "drive"
        ):
            raise direct_error from direct_cause

        targets, all_hosts = self._ready_tor_proxy_targets(cancel_check=self.cancel_check)
        if self.cancel_check is not None and self.cancel_check():
            raise RcloneError("Upload rclone dibatalkan oleh user.") from direct_cause
        if not targets:
            raise direct_error from direct_cause

        last_returncode = direct_rc
        last_cause: BaseException | None = direct_cause
        total_targets = len(targets)
        for idx, target in enumerate(targets, start=1):
            if self.cancel_check is not None and self.cancel_check():
                raise RcloneError("Upload rclone dibatalkan oleh user.") from last_cause
            self._emit_log(
                f"Google Drive dibatasi (HTTP 429); mencoba fallback via Tor TTS {target.host}:{target.proxy_port} (percobaan {idx}/{total_targets})."
            )
            proxy_env = self._build_tor_proxy_env(
                target.host, target.proxy_port, target.token, all_hosts
            )
            scrubbed_log = self._redact_log_callback(
                (target.token, quote(target.token, safe=""))
            )
            outcome, last_returncode, last_cause = self._execute_upload_once(
                command,
                log_prefix=f"{log_prefix}-tor",
                output_callback=make_output_callback(scrubbed_log),
                env=proxy_env,
            )
            if outcome is None:
                self._emit_log(
                    f"Fallback upload via Tor TTS {target.host}:{target.proxy_port} berhasil."
                )
                return

            if self.cancel_check is not None and self.cancel_check():
                raise RcloneError("Upload rclone dibatalkan oleh user.") from last_cause

            if self._is_drive_auth_error(outcome):
                raise RcloneError(
                    f"{error_prefix} (exit code {last_returncode}).",
                    code="RCLONE_ACCESS_FAILED",
                ) from last_cause

            if not self._is_tor_fallback_retryable(outcome):
                raise RcloneError(
                    f"{error_prefix} (exit code {last_returncode}).",
                    code=self._upload_error_code(outcome, default=default_error_code),
                ) from last_cause

            self._request_tor_newnym(target.host, target.readyz_port)
            self._emit_log(
                f"Fallback Tor TTS {target.host}:{target.proxy_port} gagal (HTTP 429/jaringan); meminta sirkuit baru (/newnym)."
            )
            if idx < total_targets and targets[idx].host == target.host:
                self._sleep_with_cancel(self._TOR_NEWNYM_REBUILD_DELAY_SECONDS)

        raise RcloneError(
            f"{error_prefix} (exit code {last_returncode}).",
            code=RCLONE_RATE_LIMITED_CODE,
        ) from last_cause

    def _list_recursive_entries(
        self,
        remote: str,
        config: Path,
        *,
        log_prefix: str,
        trashed_only: bool = False,
    ) -> list[dict[str, object]]:
        command = [
            "rclone", "lsjson", remote, "--recursive", "--config", str(config),
            "--log-level", "ERROR",
        ]
        if trashed_only:
            command.append("--drive-trashed-only")
        result = self._run_storage_command(
            command, log_prefix=log_prefix, error_code="RCLONE_LIST_FAILED"
        )
        try:
            entries = json.loads(getattr(result, "stdout", "") or "[]")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RcloneError(
                "Worker menerima listing rclone yang tidak valid.",
                code="RCLONE_LIST_FAILED",
            ) from exc
        if not isinstance(entries, list):
            raise RcloneError(
                "Worker menerima listing rclone yang tidak valid.",
                code="RCLONE_LIST_FAILED",
            )
        normalized: list[dict[str, object]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            relative = str(entry.get("Path") or entry.get("Name") or "")
            parts = relative.split("/")
            if (
                not relative
                or relative.startswith("/")
                or any(not part or part in {".", ".."} for part in parts)
                or any(ord(char) < 32 for char in relative)
            ):
                raise RcloneError(
                    "Remote memiliki path yang tidak aman untuk operasi ini.",
                    code="RCLONE_REMOTE_ENTRY_INVALID",
                )
            item = dict(entry)
            item["_relative_path"] = "/".join(parts)
            normalized.append(item)
        return normalized

    def list_trash(
        self,
        destination: str,
        config_path: Path,
        *,
        config_root: Path,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, object]:
        """List trashed Drive items below the configured Storage root."""
        try:
            validate_rclone_destination(destination)
        except ValueError as exc:
            raise RcloneError("Root rclone tidak valid.", code="RCLONE_BROWSER_PATH_INVALID") from exc
        config = self._storage_config(config_path, config_root)
        backend_type = self._remote_backend_type(destination, config)
        supported = backend_type == "drive"
        if not supported:
            return {
                "supported": False,
                "permanent_delete_supported": self._permanent_delete_flags(backend_type) is not None,
                "items": [],
                "total": 0,
                "limit": limit,
                "offset": offset,
            }
        remote, _ = self._remote_path(destination, "")
        entries = self._list_recursive_entries(
            remote, config, log_prefix="rclone-storage-trash-list", trashed_only=True
        )
        items: list[dict[str, object]] = []
        for entry in entries:
            relative = str(entry.get("_relative_path") or "")
            name = relative.rsplit("/", 1)[-1]
            if not name:
                continue
            raw_size = entry.get("Size")
            try:
                size = max(0, int(raw_size)) if raw_size is not None else None
            except (TypeError, ValueError):
                size = None
            items.append({
                "id": str(entry.get("ID") or "")[:256],
                "name": name,
                "path": relative,
                "is_dir": entry.get("IsDir") is True,
                "size": size,
                "updated_at": str(entry.get("ModTime") or "")[:64],
            })
        counts: dict[str, int] = {}
        for item in items:
            item_path = str(item["path"])
            counts[item_path] = counts.get(item_path, 0) + 1
        for item in items:
            item["ambiguous"] = counts[str(item["path"])] > 1
        items.sort(key=lambda item: (
            not bool(item["is_dir"]),
            str(item["path"]).casefold(),
            str(item["id"]),
        ))
        limit = max(1, min(200, int(limit)))
        offset = max(0, int(offset))
        return {
            "supported": True,
            "permanent_delete_supported": True,
            "items": items[offset:offset + limit],
            "total": len(items),
            "limit": limit,
            "offset": offset,
        }

    @staticmethod
    def _entry_metadata(entry: dict[str, object]) -> tuple[object, ...]:
        return (
            str(entry.get("_relative_path") or ""),
            entry.get("IsDir") is True,
            str(entry.get("ID") or ""),
            str(entry.get("Size") if entry.get("Size") is not None else ""),
            str(entry.get("ModTime") or ""),
        )

    def _verify_unique_source(
        self,
        destination: str,
        relative_path: str,
        *,
        is_dir: bool,
        config: Path,
    ) -> dict[str, object]:
        """Confirm the selected entry exists unambiguously in its parent folder."""
        parent_relative = relative_path.rpartition("/")[0]
        leaf = relative_path.rsplit("/", 1)[-1]
        parent_remote, _ = self._remote_path(destination, parent_relative)
        entries = self._list_storage_children(
            parent_remote, config, log_prefix="rclone-storage-manage-source"
        )
        matches = [
            entry for entry in entries
            if str(entry.get("Name") or "") == leaf
            and (entry.get("IsDir") is True) == is_dir
        ]
        if not matches:
            raise RcloneError(
                "File atau folder sumber tidak ditemukan.", code="RCLONE_SOURCE_NOT_FOUND"
            )
        if len(matches) != 1:
            raise RcloneError(
                "Nama sumber tidak unik pada remote; operasi dibatalkan.",
                code="RCLONE_SOURCE_AMBIGUOUS",
            )
        return dict(matches[0])

    def _run_storage_transfer_command(
        self,
        command: list[str],
        *,
        config: Path,
        file_name: str,
        progress_callback: Callable[[dict[str, object]], None] | None,
        log_prefix: str,
        failure_message: str,
    ) -> None:
        full_command = [
            *command,
            "--config", str(config),
            "--log-level", "NOTICE",
            "--stats", "1s",
            "--stats-log-level", "NOTICE",
            "--use-json-log",
        ]
        transfer_output = self._transfer_log_callback(
            progress_callback,
            file_name=file_name,
            file_size=None,
            log_callback=self.log_callback,
        )
        try:
            result = self.runner.run(
                full_command,
                log_prefix=log_prefix,
                output_callback=transfer_output,
                output_filter=self._keep_non_stats_output_line,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )
        except TDLCommandError as exc:
            raise RcloneError(
                failure_message,
                code=self._upload_error_code(exc, default="RCLONE_OPERATION_FAILED"),
            ) from exc
        except (TDLStalledError, OSError) as exc:
            raise RcloneError(failure_message, code="RCLONE_OPERATION_FAILED") from exc
        if result.returncode != 0:
            raise RcloneError(
                failure_message,
                code=self._upload_error_code(result, default="RCLONE_OPERATION_FAILED"),
            )

    def manage_storage_item(
        self,
        destination: str,
        *,
        action: str,
        path: str,
        is_dir: bool,
        config_path: Path,
        config_root: Path,
        destination_path: str = "",
        trashed: bool = False,
        item_id: str = "",
        selected_restore_sources: list[dict[str, object]] | None = None,
        progress_callback: Callable[[dict[str, object]], None] | None = None,
    ) -> dict[str, object]:
        """Safely mutate one item, keeping every command below the configured root."""
        try:
            validate_rclone_destination(destination)
            source_remote, source_relative = self._remote_path(destination, path)
        except ValueError as exc:
            raise RcloneError(
                "Path rclone harus berada di bawah root yang dikonfigurasi.",
                code="RCLONE_BROWSER_PATH_INVALID",
            ) from exc
        if not source_relative:
            raise RcloneError(
                "Root rclone tidak dapat diubah.", code="RCLONE_BROWSER_PATH_INVALID"
            )
        config = self._storage_config(config_path, config_root)
        if action in {"copy", "move"}:
            destination_remote, normalized_parent = self._remote_path(
                destination, destination_path
            )
            source_name = source_relative.rsplit("/", 1)[-1]
            target_relative = "/".join(
                part for part in (normalized_parent, source_name) if part
            )
            target_remote, target_relative = self._remote_path(destination, target_relative)
            if target_relative == source_relative or (
                is_dir and target_relative.startswith(source_relative + "/")
            ):
                raise RcloneError(
                    "Item tidak dapat dipindahkan ke lokasi asalnya sendiri."
                    if action == "move"
                    else "Item tidak dapat disalin ke lokasi asalnya sendiri.",
                    code="RCLONE_TARGET_INVALID",
                )
            parent_entries = self._list_storage_children(
                destination_remote, config, log_prefix="rclone-storage-manage-target"
            )
            if any(str(item.get("Name") or "") == source_name for item in parent_entries):
                raise RcloneError(
                    "Nama tujuan rclone sudah ada.", code="RCLONE_TARGET_EXISTS"
                )

            self._verify_unique_source(
                destination, source_relative, is_dir=is_dir, config=config
            )

            if action == "move":
                self._run_storage_transfer_command(
                    ["rclone", "moveto", source_remote, target_remote, "--ignore-existing"],
                    config=config,
                    file_name=source_name,
                    progress_callback=progress_callback,
                    log_prefix="rclone-storage-manage-move",
                    failure_message="rclone gagal memindahkan item.",
                )
                committed = self._list_storage_children(
                    destination_remote, config, log_prefix="rclone-storage-manage-verify"
                )
                if not any(
                    str(item.get("Name") or "") == source_name
                    and (item.get("IsDir") is True) == is_dir
                    for item in committed
                ):
                    raise RcloneError(
                        "Hasil pemindahan remote belum dapat dipastikan.",
                        code="RCLONE_OPERATION_AMBIGUOUS",
                    )
                source_parent_remote, _ = self._remote_path(
                    destination, source_relative.rpartition("/")[0]
                )
                remaining_sources = self._list_storage_children(
                    source_parent_remote,
                    config,
                    log_prefix="rclone-storage-manage-verify-source",
                )
                if any(
                    str(item.get("Name") or "") == source_name
                    and (item.get("IsDir") is True) == is_dir
                    for item in remaining_sources
                ):
                    raise RcloneError(
                        "Nama tujuan dibuat bersamaan; pemindahan dibatalkan.",
                        code="RCLONE_TARGET_EXISTS",
                    )
                return {
                    "action": "move",
                    "path": source_relative,
                    "target_path": target_relative,
                    "status": "succeeded",
                    "cleanup_status": "deleted",
                }

            stage_name = f".tme3bot-stage-{uuid.uuid4().hex}"
            stage_relative = "/".join(
                part for part in (normalized_parent, stage_name) if part
            )
            stage_remote, _ = self._remote_path(destination, stage_relative)
            transfer_command = [
                "rclone", "copy" if is_dir else "copyto", source_remote, stage_remote,
            ]
            if is_dir:
                transfer_command.append("--create-empty-src-dirs")
                if self._remote_backend_type(destination, config) == "terabox":
                    transfer_command.extend(["--transfers", "1", "--checkers", "1"])
            try:
                self._run_storage_transfer_command(
                    transfer_command,
                    config=config,
                    file_name=source_name,
                    progress_callback=progress_callback,
                    log_prefix="rclone-storage-manage-copy",
                    failure_message="rclone gagal menyalin item.",
                )
                self._run_storage_command(
                    [
                        "rclone", "moveto", stage_remote, target_remote,
                        "--ignore-existing", "--config", str(config), "--log-level", "ERROR",
                    ],
                    log_prefix="rclone-storage-manage-commit",
                    error_code="RCLONE_OPERATION_FAILED",
                )
                target_parent, _ = self._remote_path(destination, normalized_parent)
                committed = self._list_storage_children(
                    target_parent, config, log_prefix="rclone-storage-manage-verify"
                )
                stage_name_still_exists = any(
                    str(item.get("Name") or "") == stage_name for item in committed
                )
                if stage_name_still_exists:
                    raise RcloneError(
                        "Nama tujuan dibuat bersamaan; sumber remote tetap dipertahankan.",
                        code="RCLONE_TARGET_EXISTS",
                    )
                if not any(str(item.get("Name") or "") == source_name for item in committed):
                    raise RcloneError(
                        "Hasil salinan remote belum dapat dipastikan.",
                        code="RCLONE_OPERATION_AMBIGUOUS",
                    )
            except Exception:
                # The stage path is unique to this operation; cleanup cannot
                # target an operator-owned item.
                try:
                    self._run_storage_command(
                        [
                            "rclone", "purge" if is_dir else "deletefile", stage_remote,
                            "--config", str(config),
                            "--log-level", "ERROR",
                        ],
                        log_prefix="rclone-storage-manage-stage-cleanup",
                        error_code="RCLONE_STAGE_CLEANUP_FAILED",
                    )
                except Exception:
                    pass
                raise

            return {
                "action": "copy",
                "path": source_relative,
                "target_path": target_relative,
                "status": "succeeded",
                "cleanup_status": "not_requested",
            }

        if action in {"trash", "restore", "purge"}:
            trash_supported = self._remote_backend_type(destination, config) == "drive"
            if action == "trash" and not trash_supported:
                raise RcloneError(
                    "Remote ini tidak menyediakan Trash melalui adapter rclone.",
                    code="RCLONE_TRASH_UNSUPPORTED",
                )
            if action == "restore":
                if not trash_supported or not trashed:
                    raise RcloneError(
                        "Restore hanya tersedia untuk item Trash Google Drive.",
                        code="RCLONE_TRASH_UNSUPPORTED",
                    )
                trash_entries = self._list_recursive_entries(
                    self._remote_path(destination, "")[0], config,
                    log_prefix="rclone-storage-restore-scope", trashed_only=True,
                )
                selected_entries = [
                    entry for entry in trash_entries
                    if str(entry.get("_relative_path") or "") == source_relative
                    or (is_dir and str(entry.get("_relative_path") or "").startswith(source_relative + "/"))
                ]
                exact_matches = [
                    entry for entry in selected_entries
                    if str(entry.get("_relative_path") or "") == source_relative
                ]
                if not exact_matches:
                    parent_relative = source_relative.rpartition("/")[0]
                    parent_remote, _ = self._remote_path(destination, parent_relative)
                    active_children = self._list_storage_children(
                        parent_remote, config, log_prefix="rclone-storage-restore-check"
                    )
                    already_restored = [
                        entry for entry in active_children
                        if str(entry.get("Name") or "") == source_relative.rsplit("/", 1)[-1]
                        and (entry.get("IsDir") is True) == is_dir
                        and item_id
                        and str(entry.get("ID") or "") == item_id
                    ]
                    if len(already_restored) == 1:
                        return {
                            "action": action,
                            "path": source_relative,
                            "status": "succeeded",
                            "cleanup_status": "not_requested",
                        }
                    raise RcloneError(
                        "Item Trash tidak ditemukan.", code="RCLONE_SOURCE_NOT_FOUND"
                    )
                if len(exact_matches) != 1 or (
                    item_id and str(exact_matches[0].get("ID") or "") != item_id
                ):
                    raise RcloneError(
                        "Item Trash tidak unik atau sudah berubah; refresh daftar Trash.",
                        code="RCLONE_SOURCE_AMBIGUOUS",
                    )
                if (exact_matches[0].get("IsDir") is True) != is_dir:
                    raise RcloneError(
                        "Jenis item Trash berubah; refresh daftar Trash.",
                        code="RCLONE_SOURCE_CHANGED",
                    )
                parent_relative = source_relative.rpartition("/")[0]
                affected_entries = [
                    entry for entry in trash_entries
                    if not parent_relative
                    or str(entry.get("_relative_path") or "") == parent_relative
                    or str(entry.get("_relative_path") or "").startswith(parent_relative + "/")
                ]
                selected_scopes = selected_restore_sources or [
                    {"path": source_relative, "is_dir": is_dir, "id": item_id}
                ]
                selected_paths: list[tuple[str, bool, str]] = []
                for selected in selected_scopes:
                    selected_path = str(selected.get("path") or "").strip("/")
                    selected_is_dir = selected.get("is_dir") is True
                    if not selected_path or selected_path.rpartition("/")[0] != parent_relative:
                        continue
                    selected_id = str(selected.get("id") or "")
                    selected_exact = [
                        entry for entry in trash_entries
                        if str(entry.get("_relative_path") or "") == selected_path
                    ]
                    if len(selected_exact) != 1 or (
                        selected_id and str(selected_exact[0].get("ID") or "") != selected_id
                    ) or (selected_exact[0].get("IsDir") is True) != selected_is_dir:
                        raise RcloneError(
                            "Pilihan Trash berubah; refresh daftar Trash.",
                            code="RCLONE_SOURCE_CHANGED",
                        )
                    selected_paths.append((selected_path, selected_is_dir, selected_id))
                selected_entries = [
                    entry for entry in trash_entries
                    if any(
                        str(entry.get("_relative_path") or "") == selected_path
                        or (selected_is_dir and str(entry.get("_relative_path") or "").startswith(selected_path + "/"))
                        for selected_path, selected_is_dir, _ in selected_paths
                    )
                ]
                selected_snapshot = sorted(self._entry_metadata(entry) for entry in selected_entries)
                affected_snapshot = sorted(self._entry_metadata(entry) for entry in affected_entries)
                if affected_snapshot != selected_snapshot:
                    raise RcloneError(
                        "Ada item Trash lain di folder induk yang sama. Pilih semua item Trash pada folder induk itu dalam satu batch agar item lain tidak ikut berubah.",
                        code="RCLONE_RESTORE_SCOPE_AMBIGUOUS",
                    )
                parent_remote, _ = self._remote_path(destination, parent_relative)
                active_children = self._list_storage_children(
                    parent_remote, config, log_prefix="rclone-storage-restore-check"
                )
                active_names = {
                    str(item.get("Name") or "")
                    for item in active_children
                    if isinstance(item, dict)
                }
                conflicting_paths = [
                    selected_path
                    for selected_path, _selected_is_dir, _selected_id in selected_paths
                    if selected_path.rsplit("/", 1)[-1] in active_names
                ]
                if conflicting_paths:
                    raise RcloneError(
                        "Item aktif sudah memakai nama tujuan. Seluruh grup restore pada folder induk ini dibatalkan; "
                        "tidak ada item dalam grup yang dipulihkan. Ubah nama item aktif lalu coba lagi.",
                        code="RCLONE_TARGET_EXISTS",
                    )
                # rclone's Drive untrash command works at directory scope. The
                # preflight above ensures this parent contains no other trashed
                # items, so the command cannot restore an unrelated sibling.
                command = ["rclone", "backend", "untrash", parent_remote]
            elif action == "trash":
                parent_relative = source_relative.rpartition("/")[0]
                parent_remote, _ = self._remote_path(destination, parent_relative)
                active_children = self._list_storage_children(
                    parent_remote, config, log_prefix="rclone-storage-trash-check"
                )
                matches = [
                    entry for entry in active_children
                    if str(entry.get("Name") or "") == source_relative.rsplit("/", 1)[-1]
                    and (entry.get("IsDir") is True) == is_dir
                ]
                if not matches:
                    raise RcloneError(
                        "File atau folder sumber tidak ditemukan.", code="RCLONE_SOURCE_NOT_FOUND"
                    )
                if len(matches) != 1:
                    raise RcloneError(
                        "Nama sumber tidak unik pada remote; operasi dibatalkan.",
                        code="RCLONE_SOURCE_AMBIGUOUS",
                    )
                command = ["rclone", "purge" if is_dir else "deletefile", source_remote]
                command.append("--drive-use-trash=true")
            else:
                if trashed:
                    if not trash_supported:
                        raise RcloneError(
                            "Remote ini tidak menyediakan Trash melalui adapter rclone.",
                            code="RCLONE_TRASH_UNSUPPORTED",
                        )
                    trash_entries = self._list_recursive_entries(
                        self._remote_path(destination, "")[0], config,
                        log_prefix="rclone-storage-purge-check", trashed_only=True,
                    )
                    matches = [
                        entry for entry in trash_entries
                        if str(entry.get("_relative_path") or "") == source_relative
                    ]
                    if not matches:
                        raise RcloneError(
                            "Item Trash tidak ditemukan.", code="RCLONE_SOURCE_NOT_FOUND"
                        )
                    if len(matches) != 1 or (
                        item_id and str(matches[0].get("ID") or "") != item_id
                    ):
                        raise RcloneError(
                            "Item Trash tidak unik atau sudah berubah; refresh daftar Trash.",
                            code="RCLONE_SOURCE_AMBIGUOUS",
                        )
                    if (matches[0].get("IsDir") is True) != is_dir:
                        raise RcloneError(
                            "Jenis item Trash berubah; refresh daftar Trash.",
                            code="RCLONE_SOURCE_CHANGED",
                        )
                else:
                    parent_relative = source_relative.rpartition("/")[0]
                    parent_remote, _ = self._remote_path(destination, parent_relative)
                    active_children = self._list_storage_children(
                        parent_remote, config, log_prefix="rclone-storage-purge-check"
                    )
                    matches = [
                        entry for entry in active_children
                        if str(entry.get("Name") or "") == source_relative.rsplit("/", 1)[-1]
                        and (entry.get("IsDir") is True) == is_dir
                    ]
                    if len(matches) != 1:
                        raise RcloneError(
                            "File atau folder sumber tidak ditemukan atau tidak unik.",
                            code="RCLONE_SOURCE_AMBIGUOUS" if matches else "RCLONE_SOURCE_NOT_FOUND",
                        )
                backend_type = self._remote_backend_type(destination, config)
                delete_flags = self._permanent_delete_flags(backend_type, trashed=trashed)
                if delete_flags is None:
                    raise RcloneError(
                        "Semantik hapus permanen backend ini tidak dapat dipastikan; aksi dibatalkan.",
                        code="RCLONE_PERMANENT_DELETE_UNSUPPORTED",
                    )
                command = ["rclone", "purge" if is_dir else "deletefile", source_remote]
                command.extend(delete_flags)
            command.extend(["--config", str(config), "--log-level", "ERROR"])
            self._run_storage_command(
                command,
                log_prefix=f"rclone-storage-{action}",
                error_code="RCLONE_OPERATION_FAILED",
            )
            if action == "restore":
                restored_children = self._list_storage_children(
                    parent_remote, config, log_prefix="rclone-storage-restore-verify"
                )
                restored = [
                    entry for entry in restored_children
                    if str(entry.get("Name") or "") == source_relative.rsplit("/", 1)[-1]
                ]
                if len(restored) != 1 or (item_id and str(restored[0].get("ID") or "") != item_id):
                    raise RcloneError(
                        "Hasil pemulihan belum dapat dipastikan.",
                        code="RCLONE_OPERATION_AMBIGUOUS",
                    )
            return {
                "action": action,
                "path": source_relative,
                "status": "succeeded",
                "cleanup_status": "not_requested",
            }

        raise RcloneError("Operasi Storage rclone tidak didukung.", code="RCLONE_ACTION_INVALID")

    def create_directory(
        self,
        destination: str,
        parent_path: str,
        name: str,
        config_path: Path,
        *,
        config_root: Path,
    ) -> dict[str, object]:
        """Create one folder below the configured Storage root."""
        try:
            validate_rclone_destination(destination)
            remote_parent, normalized_parent = self._remote_path(
                destination, parent_path
            )
        except ValueError as exc:
            raise RcloneError(
                "Path rclone harus berada di bawah root yang dikonfigurasi.",
                code="RCLONE_BROWSER_PATH_INVALID",
            ) from exc
        folder_name = self._remote_entry_name(name)
        normalized_path = "/".join(
            part for part in (normalized_parent, folder_name) if part
        )
        remote_folder, normalized_path = self._remote_path(
            destination, normalized_path
        )
        config = self._storage_config(config_path, config_root)
        children = self._list_storage_children(
            remote_parent, config, log_prefix="rclone-storage-mkdir-check"
        )
        if any(str(item.get("Name") or "") == folder_name for item in children):
            raise RcloneError(
                "Nama folder rclone sudah ada.",
                code="RCLONE_TARGET_EXISTS",
            )
        self._run_storage_command(
            [
                "rclone",
                "mkdir",
                remote_folder,
                "--config",
                str(config),
                "--log-level",
                "ERROR",
            ],
            log_prefix="rclone-storage-mkdir",
        )
        return {"action": "create_folder", "path": normalized_path}

    def rename_path(
        self,
        destination: str,
        source_path: str,
        new_name: str,
        config_path: Path,
        *,
        config_root: Path,
    ) -> dict[str, object]:
        """Rename one file or folder without replacing an existing sibling."""
        try:
            validate_rclone_destination(destination)
            source, normalized_source = self._remote_path(
                destination, source_path
            )
        except ValueError as exc:
            raise RcloneError(
                "Path rclone harus berada di bawah root yang dikonfigurasi.",
                code="RCLONE_BROWSER_PATH_INVALID",
            ) from exc
        source_parts = normalized_source.split("/") if normalized_source else []
        if not source_parts:
            raise RcloneError(
                "Root rclone tidak dapat di-rename.",
                code="RCLONE_BROWSER_PATH_INVALID",
            )
        source_name = source_parts[-1]
        parent_path = "/".join(source_parts[:-1])
        new_entry_name = self._remote_entry_name(new_name)
        if new_entry_name == source_name:
            return {"action": "rename", "path": normalized_source, "unchanged": True}
        target_relative = "/".join(
            part for part in (parent_path, new_entry_name) if part
        )
        target, normalized_target = self._remote_path(destination, target_relative)
        remote_parent, _ = self._remote_path(destination, parent_path)
        config = self._storage_config(config_path, config_root)
        children = self._list_storage_children(
            remote_parent, config, log_prefix="rclone-storage-rename-check"
        )
        sources = [item for item in children if str(item.get("Name") or "") == source_name]
        if not sources:
            raise RcloneError(
                "File atau folder yang akan di-rename tidak ditemukan.",
                code="RCLONE_SOURCE_NOT_FOUND",
            )
        if len(sources) != 1:
            raise RcloneError(
                "Nama sumber tidak unik pada remote; operasi dibatalkan.",
                code="RCLONE_SOURCE_AMBIGUOUS",
            )
        source_is_dir = sources[0].get("IsDir") is True
        if any(str(item.get("Name") or "") == new_entry_name for item in children):
            raise RcloneError(
                "Nama tujuan rclone sudah ada.",
                code="RCLONE_TARGET_EXISTS",
            )
        self._run_storage_command(
            [
                "rclone",
                "moveto",
                source,
                target,
                "--ignore-existing",
                "--config",
                str(config),
                "--log-level",
                "ERROR",
            ],
            log_prefix="rclone-storage-rename",
        )
        remaining = self._list_storage_children(
            remote_parent, config, log_prefix="rclone-storage-rename-verify"
        )
        renamed = [item for item in remaining if str(item.get("Name") or "") == new_entry_name]
        source_remains = any(str(item.get("Name") or "") == source_name for item in remaining)
        if source_remains:
            raise RcloneError(
                "Hasil rename belum dapat dipastikan; sumber masih tersedia.",
                code="RCLONE_OPERATION_AMBIGUOUS",
            )
        if len(renamed) != 1 or (renamed[0].get("IsDir") is True) != source_is_dir:
            raise RcloneError(
                "Hasil rename belum dapat dipastikan pada remote.",
                code="RCLONE_OPERATION_AMBIGUOUS",
            )
        return {"action": "rename", "path": normalized_target}

    def ensure_directory(
        self,
        destination: str,
        relative_path: str,
        config_path: Path,
        *,
        config_root: Path,
        create_new: bool,
        created_by_job: bool = False,
    ) -> str:
        """Resolve an existing folder or safely create a job-owned child folder."""
        try:
            validate_rclone_destination(destination)
            remote, normalized = RcloneRunner._remote_path(destination, relative_path)
        except ValueError as exc:
            raise RcloneError("Path tujuan Quick Mode tidak valid.", code="RCLONE_BROWSER_PATH_INVALID") from exc
        config = Path(config_path).resolve()
        try:
            config.relative_to(Path(config_root).resolve())
        except ValueError as exc:
            raise RcloneError("Konfigurasi rclone tidak tersedia untuk worker ini.") from exc
        if not config.is_file() or shutil.which("rclone") is None:
            raise RcloneError("Runtime rclone belum tersedia pada worker.", code="RCLONE_RUNTIME_UNAVAILABLE")
        if not normalized:
            if create_new:
                raise RcloneError("Nama subfolder Quick Mode wajib diisi.", code="RCLONE_TARGET_INVALID")
            return remote

        def run(command: list[str], log_prefix: str):
            try:
                result = self.runner.run(
                    command,
                    log_prefix=log_prefix,
                    output_callback=self.log_callback,
                    stall_timeout_seconds=self.stall_timeout_seconds,
                    command_callback=self.command_callback,
                )
            except (TDLStalledError, TDLCommandError, OSError) as exc:
                raise RcloneError("Worker tidak dapat memeriksa folder tujuan Quick Mode.", code="RCLONE_ACCESS_FAILED") from exc
            if result.returncode != 0:
                raise RcloneError("Worker tidak dapat memeriksa folder tujuan Quick Mode.", code="RCLONE_ACCESS_FAILED")
            return result

        def list_children(parent_name: str) -> list[object]:
            parent, _ = self._remote_path(destination, parent_name)
            listing = run(
                [
                    "rclone", "lsjson", parent, "--max-depth", "1", "--no-modtime",
                    "--no-mimetype", "--config", str(config), "--log-level", "ERROR",
                ],
                "rclone-quickmode-target-check",
            )
            try:
                entries = json.loads(getattr(listing, "stdout", "") or "[]")
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise RcloneError("Worker menerima listing rclone yang tidak valid.") from exc
            if not isinstance(entries, list):
                raise RcloneError("Worker menerima listing rclone yang tidak valid.")
            return entries

        if create_new and not created_by_job:
            parent_name, _, child_name = normalized.rpartition("/")
            entries = list_children(parent_name)
            if any(
                isinstance(entry, dict) and str(entry.get("Name") or "") == child_name
                for entry in entries
            ):
                raise RcloneError(
                    "Nama folder tujuan Quick Mode sudah ada. Pilih folder lain.",
                    code="RCLONE_TARGET_EXISTS",
                )
            run(
                ["rclone", "mkdir", remote, "--config", str(config), "--log-level", "ERROR"],
                "rclone-quickmode-target-create",
            )
        elif not create_new and not created_by_job:
            # A selected existing folder must still be present when execution
            # starts; don't silently create a missing path during upload.
            parent_name, _, child_name = normalized.rpartition("/")
            entries = list_children(parent_name)
            if not any(
                isinstance(entry, dict)
                and str(entry.get("Name") or "") == child_name
                and entry.get("IsDir") is True
                for entry in entries
            ):
                raise RcloneError(
                    "Folder tujuan Quick Mode tidak lagi tersedia.",
                    code="RCLONE_TARGET_NOT_FOUND",
                )
        elif created_by_job:
            # Recovery after an interrupted mkdir/upload reuses the original
            # path. The manifest is the durable proof this stage owns it.
            run(
                ["rclone", "mkdir", remote, "--config", str(config), "--log-level", "ERROR"],
                "rclone-quickmode-target-recovery",
            )
        return remote

    def list_download_files(
        self,
        destination: str,
        selections: Iterable[dict[str, object]],
        config_path: Path,
        *,
        config_root: Path,
    ) -> list[dict[str, object]]:
        """Expand selected rclone files and folders below the configured root."""
        try:
            validate_rclone_destination(destination)
        except ValueError as exc:
            raise RcloneError("Root rclone tidak valid.") from exc
        config = Path(config_path).resolve()
        try:
            config.relative_to(Path(config_root).resolve())
        except ValueError as exc:
            raise RcloneError("Konfigurasi rclone tidak tersedia untuk worker ini.") from exc
        if not config.is_file() or shutil.which("rclone") is None:
            raise RcloneError("Runtime rclone belum tersedia pada worker.", code="RCLONE_RUNTIME_UNAVAILABLE")

        files: dict[str, dict[str, object]] = {}
        for selected in selections:
            if not isinstance(selected, dict):
                raise RcloneError("Pilihan sumber rclone tidak valid.")
            raw_path = str(selected.get("path") or "")
            is_dir = selected.get("is_dir") is True
            remote, normalized = self._remote_path(destination, raw_path)
            if not normalized:
                raise RcloneError("Path sumber rclone tidak valid.")
            if not is_dir:
                name = normalized.rsplit("/", 1)[-1]
                candidate = {
                    "remote_path": remote,
                    "relative_path": name,
                    "name": name,
                    "size": (
                        max(0, int(selected["size"]))
                        if isinstance(selected.get("size"), int)
                        and not isinstance(selected.get("size"), bool)
                        and int(selected["size"]) >= 0
                        else None
                    ),
                }
                previous = files.get(remote)
                if previous is None or len(str(candidate["relative_path"])) > len(str(previous["relative_path"])):
                    files[remote] = candidate
                continue

            command = ["rclone", "lsjson", remote, "--recursive", "--config", str(config), "--log-level", "ERROR"]
            try:
                result = self.runner.run(
                    command,
                    log_prefix="rclone-storage-download-list",
                    output_callback=self.log_callback,
                    stall_timeout_seconds=self.stall_timeout_seconds,
                    command_callback=self.command_callback,
                )
            except (TDLStalledError, TDLCommandError, OSError) as exc:
                raise RcloneError("Worker tidak dapat membaca folder rclone.", code="RCLONE_ACCESS_FAILED") from exc
            if result.returncode != 0:
                raise RcloneError("Worker tidak dapat membaca folder rclone.", code=self._access_error_code(result) or "RCLONE_ACCESS_FAILED")
            try:
                entries = json.loads(getattr(result, "stdout", "") or "[]")
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise RcloneError("Worker menerima listing rclone yang tidak valid.") from exc
            if not isinstance(entries, list):
                raise RcloneError("Worker menerima listing rclone yang tidak valid.")
            if len(entries) > 2000:
                raise RcloneError(
                    "Pilihan melebihi batas 2000 file.", code="STORAGE_SELECTION_TOO_LARGE"
                )
            folder_name = normalized.rsplit("/", 1)[-1]
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("IsDir") is True:
                    continue
                relative = str(entry.get("Path") or entry.get("Name") or "")
                parts = relative.split("/")
                if not relative or relative.startswith("/") or any(
                    not part or part in {".", ".."} for part in parts
                ):
                    raise RcloneError("Pilihan folder rclone berisi path file yang tidak valid.")
                child_remote, _ = self._remote_path(
                    destination, f"{normalized}/{relative}"
                )
                try:
                    size = max(0, int(entry.get("Size") or 0))
                except (TypeError, ValueError):
                    size = None
                relative_target = "/".join((folder_name, relative))
                candidate = {
                    "remote_path": child_remote,
                    "relative_path": relative_target,
                    "name": parts[-1],
                    "size": size,
                }
                previous = files.get(child_remote)
                if previous is None or len(relative_target) > len(str(previous["relative_path"])):
                    files[child_remote] = candidate
                if len(files) > 2000:
                    raise RcloneError(
                        "Pilihan melebihi batas 2000 file.", code="STORAGE_SELECTION_TOO_LARGE"
                    )
        return [files[key] for key in sorted(files)]

    def download_file(
        self,
        remote_path: str,
        destination_path: Path,
        config_path: Path,
        *,
        config_root: Path,
        file_name: str = "",
        total_bytes: int | None = None,
    ) -> None:
        """Download one remote file to an isolated temporary path."""
        config = Path(config_path).resolve()
        try:
            config.relative_to(Path(config_root).resolve())
        except ValueError as exc:
            raise RcloneError("Konfigurasi rclone tidak tersedia untuk worker ini.") from exc
        if not config.is_file() or shutil.which("rclone") is None:
            raise RcloneError("Runtime rclone belum tersedia pada worker.", code="RCLONE_RUNTIME_UNAVAILABLE")
        command = [
            "rclone", "copyto", str(remote_path), str(destination_path),
            "--config", str(config), "--log-level", "NOTICE",
            "--stats", "1s", "--stats-log-level", "NOTICE", "--use-json-log",
        ]
        try:
            result = self.runner.run(
                command,
                log_prefix="rclone-storage-download",
                output_callback=self._transfer_log_callback(
                    self.transfer_callback,
                    file_name=file_name or Path(destination_path).name,
                    file_size=total_bytes,
                    log_callback=self.log_callback,
                ),
                output_filter=self._keep_non_stats_output_line,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )
        except TDLStalledError as exc:
            raise RcloneError(
                "rclone download berhenti merespons.", code="RCLONE_DOWNLOAD_FAILED"
            ) from exc
        except TDLCommandError as exc:
            raise RcloneError("rclone gagal mengunduh file.", code=self._access_error_code(exc) or "RCLONE_DOWNLOAD_FAILED") from exc
        except OSError as exc:
            raise RcloneError("Worker tidak dapat memulai proses rclone.", code="RCLONE_RUNTIME_UNAVAILABLE") from exc
        if result.returncode != 0:
            raise RcloneError("rclone gagal mengunduh file.", code=self._access_error_code(result) or "RCLONE_DOWNLOAD_FAILED")

    def target_file_exists(
        self, destination: str, remote_name: str, config_path: Path, *, config_root: Path
    ) -> bool:
        """Check one exact target path without changing the remote."""
        _, normalized = self._remote_path(destination, remote_name)
        if not normalized:
            raise RcloneError("Path target rclone tidak valid.")
        parent_name, _, file_name = normalized.rpartition("/")
        parent, _ = self._remote_path(destination, parent_name)
        config = Path(config_path).resolve()
        try:
            config.relative_to(Path(config_root).resolve())
        except ValueError as exc:
            raise RcloneError("Konfigurasi rclone tidak tersedia untuk worker ini.") from exc
        command = ["rclone", "lsjson", parent, "--max-depth", "1", "--config", str(config), "--log-level", "ERROR"]
        try:
            result = self.runner.run(command, log_prefix="rclone-storage-conflict-check",
                                     output_callback=self.log_callback,
                                     stall_timeout_seconds=self.stall_timeout_seconds,
                                     command_callback=self.command_callback)
        except (TDLStalledError, TDLCommandError, OSError) as exc:
            raise RcloneError("Worker tidak dapat memeriksa benturan target rclone.", code="RCLONE_ACCESS_FAILED") from exc
        if result.returncode != 0:
            detail = self._command_output(result).casefold()
            if any(marker in detail for marker in ("directory not found", "object not found", "not found", "doesn't exist", "does not exist")):
                return False
            raise RcloneError("Worker tidak dapat memeriksa benturan target rclone.", code="RCLONE_ACCESS_FAILED")
        try:
            entries = json.loads(getattr(result, "stdout", "") or "[]")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RcloneError("Worker menerima listing rclone yang tidak valid.") from exc
        return isinstance(entries, list) and any(
            isinstance(item, dict) and str(item.get("Name") or "") == file_name
            for item in entries
        )

    def list_remote_inventory(
        self,
        destination: str,
        relative_path: str,
        config_path: Path,
        *,
        config_root: Path,
        recursive: bool = True,
    ):
        """Return an InventorySnapshot for remote entries relative to destination/relative_path."""
        from tme3bot.storage_preflight import InventoryItem, InventorySnapshot

        remote, _ = self._remote_path(destination, relative_path)
        config = self._storage_config(config_path, config_root)
        command = ["rclone", "lsjson", remote]
        if recursive:
            command.append("--recursive")
        else:
            command.extend(["--max-depth", "1"])
        command.extend(["--config", str(config), "--log-level", "ERROR"])
        try:
            result = self.runner.run(
                command,
                log_prefix="rclone-storage-preflight-list",
                output_callback=self.log_callback,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )
        except (TDLStalledError, TDLCommandError, OSError) as exc:
            return InventorySnapshot(items=[], complete=False, error=str(exc))

        if result.returncode != 0:
            detail = self._command_output(result).casefold()
            if any(
                marker in detail
                for marker in ("directory not found", "object not found", "not found", "doesn't exist", "does not exist")
            ):
                return InventorySnapshot(items=[], complete=True)
            return InventorySnapshot(items=[], complete=False, error=self._command_output(result)[:300])

        try:
            entries = json.loads(getattr(result, "stdout", "") or "[]")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            return InventorySnapshot(items=[], complete=False, error=str(exc))
        if not isinstance(entries, list):
            return InventorySnapshot(items=[], complete=False, error="Invalid rclone lsjson output")

        items: list[InventoryItem] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            rel = str(entry.get("Path") or entry.get("Name") or "").strip("/")
            parts = rel.split("/")
            if not rel or any(not p or p in {".", ".."} for p in parts) or any(ord(c) < 32 for c in rel):
                continue
            is_dir = entry.get("IsDir") is True
            raw_size = entry.get("Size")
            size = int(raw_size) if not is_dir and isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
            items.append(
                InventoryItem(
                    rel_path="/".join(parts),
                    name=str(entry.get("Name") or parts[-1]),
                    kind="dir" if is_dir else "file",
                    size=size,
                    metadata={"remote_entry": dict(entry)},
                )
            )
        return InventorySnapshot(items=items, complete=True)

    def stat_remote_file(
        self,
        destination: str,
        base_relative_path: str,
        item_relative_path: str,
        config_path: Path,
        *,
        config_root: Path,
    ):
        """Check one exact remote path relative to base_relative_path; raise on access failure."""
        from tme3bot.storage_preflight import InventoryItem

        combined = "/".join(part for part in (base_relative_path.strip("/"), item_relative_path.strip("/")) if part)
        _, normalized = self._remote_path(destination, combined)
        if not normalized:
            raise RcloneError("Path target rclone tidak valid.")
        parent_name, _, file_name = normalized.rpartition("/")
        parent, _ = self._remote_path(destination, parent_name)
        config = self._storage_config(config_path, config_root)
        command = ["rclone", "lsjson", parent, "--max-depth", "1", "--config", str(config), "--log-level", "ERROR"]
        try:
            result = self.runner.run(
                command,
                log_prefix="rclone-storage-preflight-stat",
                output_callback=self.log_callback,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )
        except (TDLStalledError, TDLCommandError, OSError) as exc:
            raise RcloneError("Worker tidak dapat memeriksa target rclone.", code="RCLONE_ACCESS_FAILED") from exc
        if result.returncode != 0:
            detail = self._command_output(result).casefold()
            if any(
                marker in detail
                for marker in ("directory not found", "object not found", "not found", "doesn't exist", "does not exist")
            ):
                return None
            raise RcloneError("Worker tidak dapat memeriksa target rclone.", code="RCLONE_ACCESS_FAILED")
        try:
            entries = json.loads(getattr(result, "stdout", "") or "[]")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RcloneError("Worker menerima listing rclone yang tidak valid.") from exc
        if not isinstance(entries, list):
            raise RcloneError("Worker menerima listing rclone yang tidak valid.")
        for entry in entries:
            if not isinstance(entry, dict) or str(entry.get("Name") or "") != file_name:
                continue
            is_dir = entry.get("IsDir") is True
            raw_size = entry.get("Size")
            size = int(raw_size) if not is_dir and isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
            return InventoryItem(
                rel_path=item_relative_path.strip("/"),
                name=file_name,
                kind="dir" if is_dir else "file",
                size=size,
            )
        return None

    def copy_file_to_remote(
        self,
        local_path: Path,
        destination: str,
        target_relative_path: str,
        config_path: Path,
        *,
        config_root: Path,
    ) -> None:
        """Upload one local file to an exact remote relative path without overwriting existing targets."""
        target_remote, _ = self._remote_path(destination, target_relative_path)
        config = self._storage_config(config_path, config_root)
        self._run_storage_transfer_command(
            ["rclone", "copyto", str(local_path), target_remote, "--ignore-existing"],
            config=config,
            file_name=local_path.name,
            log_prefix="rclone-storage-copyto",
            failure_message="rclone gagal mengunggah file ke tujuan.",
        )

    def copy_remote_file(
        self,
        destination: str,
        src_relative_path: str,
        dst_relative_path: str,
        config_path: Path,
        *,
        config_root: Path,
        progress_callback: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        """Copy one remote file to another path on the same remote without overwriting existing targets."""
        src_remote, _ = self._remote_path(destination, src_relative_path)
        dst_remote, _ = self._remote_path(destination, dst_relative_path)
        config = self._storage_config(config_path, config_root)
        self._run_storage_transfer_command(
            ["rclone", "copyto", src_remote, dst_remote, "--ignore-existing"],
            config=config,
            file_name=src_relative_path.rsplit("/", 1)[-1],
            progress_callback=progress_callback,
            log_prefix="rclone-storage-remote-copy",
            failure_message="rclone gagal menyalin file.",
        )

    def delete_remote_file(
        self,
        destination: str,
        relative_path: str,
        config_path: Path,
        *,
        config_root: Path,
    ) -> None:
        """Delete one remote file after destination safety is confirmed."""
        target_remote, _ = self._remote_path(destination, relative_path)
        config = self._storage_config(config_path, config_root)
        self._run_storage_command(
            ["rclone", "deletefile", target_remote, "--config", str(config), "--log-level", "ERROR"],
            log_prefix="rclone-storage-delete-source",
            error_code="RCLONE_DELETE_FAILED",
        )

    def copy_folder(
        self,
        source: Path,
        destination: str,
        config_path: Path,
        *,
        workspace_root: Path,
        config_root: Path,
        files_from0: Path,
        expected_paths: Iterable[str],
        completed_paths: set[str] | None = None,
    ) -> set[str]:
        """Copy one workspace folder in one cancellable rclone process."""
        destination = str(destination or "").strip()
        try:
            validate_rclone_destination(destination)
        except ValueError as exc:
            raise RcloneError(str(exc)) from exc
        workspace = Path(workspace_root).resolve()
        source_path = Path(source).resolve()
        try:
            source_path.relative_to(workspace)
        except ValueError as exc:
            raise RcloneError("Folder sumber rclone harus berada di dalam workspace.") from exc
        if not source_path.is_dir():
            raise RcloneError("Folder sumber rclone tidak ditemukan.", code="RCLONE_SOURCE_INVALID")
        config = self._storage_config(config_path, config_root)
        file_list = Path(files_from0).resolve()
        if not file_list.is_file():
            raise RcloneError("Daftar file rclone tidak tersedia.", code="RCLONE_SOURCE_INVALID")
        expected = {str(item) for item in expected_paths if str(item)}
        if any(
            item.startswith("/")
            or "\0" in item
            or any(not part or part in {".", ".."} for part in item.split("/"))
            for item in expected
        ):
            raise RcloneError("Daftar file rclone berisi path yang tidak aman.", code="RCLONE_SOURCE_INVALID")
        transferred = completed_paths if completed_paths is not None else set()

        def record_transfer(payload: dict[str, object]) -> None:
            if str(payload.get("level") or "").casefold() != "info":
                return
            message = str(payload.get("msg") or "")
            if not message.startswith("Copied (new)"):
                return
            object_path = payload.get("object")
            if isinstance(object_path, str) and object_path in expected:
                transferred.add(object_path)

        if self._remote_backend_type(destination, config) == "terabox":
            for rel in sorted(expected):
                candidate = (source_path / rel).resolve()
                try:
                    candidate.relative_to(source_path)
                except ValueError as exc:
                    raise RcloneError("Daftar file rclone berisi path yang tidak aman.", code="RCLONE_SOURCE_INVALID") from exc
                if candidate.is_file() and candidate.stat().st_size == 0:
                    raise RcloneError(
                        f"TeraBox (bclone) tidak mendukung upload file kosong (0 byte): {rel}",
                        code="RCLONE_EMPTY_FILE_UNSUPPORTED",
                    )

        command = [
            "rclone", "copy", str(source_path), destination,
            "-P", "--ignore-existing", "--fast-list",
            "--files-from0", str(file_list), "--config", str(config),
            "--log-level", "INFO", "--stats", "1s",
            "--stats-log-level", "NOTICE", "--use-json-log",
            *self._backend_upload_flags(destination, config),
        ]
        self._run_upload_command_with_drive_tor_fallback(
            command,
            destination=destination,
            config=config,
            log_prefix="rclone-storage-upload",
            make_output_callback=lambda log_cb: self._transfer_log_callback(
                self.transfer_callback,
                file_name="",
                file_size=None,
                log_callback=log_cb,
                object_callback=record_transfer,
            ),
            error_prefix="rclone gagal mengirim folder",
            default_error_code="RCLONE_UPLOAD_FAILED",
        )
        return transferred

    def verify_folder_files(
        self,
        source: Path,
        destination: str,
        config_path: Path,
        *,
        workspace_root: Path,
        config_root: Path,
        files_from0: Path,
        expected_paths: Iterable[str],
    ) -> dict[str, object]:
        """Verify one upload batch by relative path and size, without content reads."""
        destination = str(destination or "").strip()
        try:
            validate_rclone_destination(destination)
            source_path = Path(source).resolve()
            source_path.relative_to(Path(workspace_root).resolve())
            remote, _ = self._remote_path(destination)
        except (ValueError, RcloneError) as exc:
            raise RcloneError("Root verifikasi rclone tidak valid.", code="RCLONE_VERIFY_UNAVAILABLE") from exc
        if not source_path.is_dir():
            raise RcloneError("Folder sumber verifikasi tidak tersedia.", code="RCLONE_VERIFY_UNAVAILABLE")
        config = self._storage_config(config_path, config_root)
        file_list = Path(files_from0).resolve()
        if not file_list.is_file():
            raise RcloneError("Daftar file verifikasi tidak tersedia.", code="RCLONE_VERIFY_UNAVAILABLE")
        expected = {str(item) for item in expected_paths if str(item)}
        if any("\n" in item or "\r" in item for item in expected):
            return {
                "complete": False, "verified": [], "missing": [], "different": [],
                "errors": sorted(expected), "reason_code": "RCLONE_VERIFY_UNAVAILABLE",
            }
        with tempfile.TemporaryDirectory(prefix="tme3bot-rclone-check-") as temp_dir:
            combined = Path(temp_dir) / "combined.txt"
            command = [
                "rclone", "check", str(source_path), remote, "--one-way",
                "--size-only", "--fast-list", "--files-from0", str(file_list),
                "--combined", str(combined), "--config", str(config),
                "--log-level", "ERROR",
            ]
            try:
                result = self.runner.run(
                    command,
                    log_prefix="rclone-storage-upload-verify",
                    output_callback=self.log_callback,
                    stall_timeout_seconds=self.stall_timeout_seconds,
                    command_callback=self.command_callback,
                )
            except (TDLStalledError, TDLCommandError, OSError) as exc:
                raise RcloneError(
                    "Verifikasi batch rclone tidak dapat dijalankan.",
                    code="RCLONE_VERIFY_UNAVAILABLE",
                ) from exc
            if result.returncode not in {0, 1}:
                raise RcloneError(
                    "Verifikasi batch rclone gagal.",
                    code=self._access_error_code(result) or "RCLONE_VERIFY_UNAVAILABLE",
                )
            try:
                lines = combined.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
            except OSError as exc:
                raise RcloneError(
                    "Laporan verifikasi batch rclone tidak tersedia.",
                    code="RCLONE_VERIFY_UNAVAILABLE",
                ) from exc
        states: dict[str, str] = {}
        for line in lines:
            if len(line) < 3 or line[1] != " " or line[0] not in "=+*!-":
                continue
            relative = line[2:]
            if relative:
                states[relative] = line[0]
        if any(path not in states for path in expected):
            return {
                "complete": False,
                "verified": sorted(path for path in expected if states.get(path) == "="),
                "missing": sorted(path for path in expected if states.get(path) == "+"),
                "different": sorted(path for path in expected if states.get(path) == "*"),
                "errors": sorted(path for path in expected if states.get(path) == "!"),
                "reason_code": "RCLONE_VERIFY_INCOMPLETE",
            }
        verified = sorted(path for path in expected if states.get(path) == "=")
        missing = sorted(path for path in expected if states.get(path) == "+")
        different = sorted(path for path in expected if states.get(path) == "*")
        errors = sorted(path for path in expected if states.get(path) == "!")
        complete = len(verified) == len(expected)
        return {
            "complete": complete,
            "verified": verified,
            "missing": missing,
            "different": different,
            "errors": errors,
            "reason_code": "" if complete else "RCLONE_SIZE_MISMATCH",
        }

    def _check_single_file(
        self,
        path: Path,
        target: str,
        config: Path,
        *,
        log_prefix: str,
    ):
        """Compare an exact file's name and size without reading file contents.

        `rclone check` treats its two operands as filesystem roots. Passing a
        single Google Drive object as the destination root fails with
        `is a file not a directory`; scope the directory check to one filename
        instead. The raw list also avoids interpreting glob characters in names.
        """
        file_name = path.name
        if "\n" in file_name or "\r" in file_name:
            raise RcloneError(
                "Nama file tidak dapat diverifikasi dengan aman oleh rclone.",
                code="RCLONE_VERIFY_UNAVAILABLE",
            )
        remote_relative = target.split(":", 1)[-1].rstrip("/")
        remote_file_name = remote_relative.rsplit("/", 1)[-1]
        if remote_file_name != file_name:
            raise RcloneError(
                "Nama file sumber dan tujuan rclone berbeda; verifikasi dibatalkan.",
                code="RCLONE_VERIFY_UNAVAILABLE",
            )
        if "/" not in target:
            remote_name, separator, _ = target.partition(":")
            remote_parent = f"{remote_name}:" if separator else "."
        else:
            remote_parent = target.rsplit("/", 1)[0]

        with tempfile.TemporaryDirectory(prefix="tme3bot-rclone-check-") as temp_dir:
            files_from = Path(temp_dir) / "files-from-raw.txt"
            files_from.write_text(file_name + "\n", encoding="utf-8")
            command = [
                "rclone",
                "check",
                str(path.parent),
                remote_parent,
                "--one-way",
                "--files-from-raw",
                str(files_from),
                "--size-only",
                "--config",
                str(config),
                "--log-level",
                "ERROR",
            ]
            return self.runner.run(
                command,
                log_prefix=log_prefix,
                output_callback=self.log_callback,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )

    @staticmethod
    def _command_output(result) -> str:
        output = "\n".join(
            value
            for value in (
                getattr(result, "stdout", "") or "",
                getattr(result, "stderr", "") or "",
            )
            if value
        )
        lines, _ = bounded_output_tail(output, max_lines=12, max_bytes=2048)
        return "\n".join(sanitize_text(line) for line in lines)

    @staticmethod
    def _error_text(outcome: object) -> str:
        sources = [str(outcome)]
        for name in ("stdout", "stderr"):
            value = getattr(outcome, name, None)
            if isinstance(value, str):
                sources.append(value)
        return "\n".join(sources).casefold()

    @classmethod
    def _rate_limit_error_code(cls, outcome: object) -> str:
        """Classify remote HTTP 429 / Drive rate-limit throttling separately from auth failures."""
        text = cls._error_text(outcome)
        markers = (
            "got http response code 429",
            "error 429",
            "429 too many requests",
            "429: too many requests",
            "ratelimitexceeded",
            "userratelimitexceeded",
            "rate limit exceeded",
            "automated queries",
            "the frequency of operation is too soon",
            "the frequency of complaint is too fast",
            "the frequency of exchanging the code",
            "network busy",
        )
        return RCLONE_RATE_LIMITED_CODE if any(marker in text for marker in markers) else ""

    @classmethod
    def _upload_error_code(cls, outcome: object, *, default: str = "") -> str:
        return cls._access_error_code(outcome) or cls._rate_limit_error_code(outcome) or default

    @classmethod
    def _is_drive_auth_error(cls, outcome: object) -> bool:
        """Return True only for genuine remote auth/permission errors."""
        text = cls._error_text(outcome)
        if any(marker in text for marker in _DRIVE_AUTH_ERROR_MARKERS):
            return True
        if cls._rate_limit_error_code(outcome):
            return False
        return "403 forbidden" in text or "403: forbidden" in text

    @classmethod
    def _access_error_code(cls, outcome: object) -> str:
        """Classify only explicit remote authentication/connectivity failures."""
        if cls._is_drive_auth_error(outcome):
            return "RCLONE_ACCESS_FAILED"
        text = cls._error_text(outcome)
        if any(marker in text for marker in _CONNECTIVITY_ERROR_MARKERS):
            return "RCLONE_ACCESS_FAILED"
        return ""

    @classmethod
    def _is_tor_fallback_retryable(cls, outcome: object) -> bool:
        """Retry over Tor only for rate limits or transient proxy/network failures."""
        if cls._is_drive_auth_error(outcome):
            return False
        if cls._rate_limit_error_code(outcome) == RCLONE_RATE_LIMITED_CODE:
            return True
        text = cls._error_text(outcome)
        return any(marker in text for marker in _TOR_PROXY_RETRY_MARKERS)

    def copy_files(
        self,
        files: Iterable[Path],
        destination: str,
        config_path: Path,
        *,
        workspace_root: Path,
        config_root: Path | None = None,
        remote_names: Iterable[str] | None = None,
        ignore_existing: bool = False,
    ) -> dict[str, object]:
        destination = str(destination or "").strip()
        try:
            validate_rclone_destination(destination)
        except ValueError as exc:
            raise RcloneError(str(exc)) from exc

        workspace = Path(workspace_root).resolve()
        config = Path(config_path).resolve()
        allowed_config_root = Path(config_root or workspace).resolve()
        try:
            config.relative_to(allowed_config_root)
        except ValueError as exc:
            raise RcloneError(
                "Konfigurasi rclone harus berada di dalam direktori data yang diizinkan."
            ) from exc
        if not config.is_file():
            raise RcloneError(
                f"Konfigurasi rclone tidak ditemukan: {config}",
                code="RCLONE_RUNTIME_UNAVAILABLE",
            )
        if shutil.which("rclone") is None:
            raise RcloneError(
                "Binary rclone belum tersedia pada worker.",
                code="RCLONE_RUNTIME_UNAVAILABLE",
            )

        paths = [Path(item).resolve() for item in files]
        names = list(remote_names) if remote_names is not None else [path.name for path in paths]
        if len(names) != len(paths):
            raise RcloneError("Jumlah nama tujuan rclone tidak sesuai dengan file.")
        for path in paths:
            try:
                path.relative_to(workspace)
            except ValueError as exc:
                raise RcloneError("File rclone harus berada di dalam workspace.") from exc
            if not path.is_file():
                raise RcloneError(f"File rclone tidak ditemukan: {path.name}")

        if self._remote_backend_type(destination, config) == "terabox":
            for path in paths:
                if path.stat().st_size == 0:
                    raise RcloneError(
                        f"TeraBox (bclone) tidak mendukung upload file kosong (0 byte): {path.name}",
                        code="RCLONE_EMPTY_FILE_UNSUPPORTED",
                    )

        uploaded: list[str] = []
        upload_flags = self._backend_upload_flags(destination, config)
        for index, (path, remote_name) in enumerate(zip(paths, names), start=1):
            if self.cancel_check is not None and self.cancel_check():
                raise RcloneError("Upload rclone dibatalkan oleh user.")
            try:
                target, normalized_name = self._remote_path(destination, str(remote_name))
            except RcloneError as exc:
                raise RcloneError(f"Nama tujuan rclone tidak valid untuk {path.name}.") from exc
            remote_parts = normalized_name.split("/") if normalized_name else []
            if not remote_parts:
                raise RcloneError(f"Nama tujuan rclone tidak valid untuk {path.name}.")
            file_size = path.stat().st_size

            def on_transfer(value: dict[str, object]) -> None:
                if self.transfer_callback is not None:
                    self.transfer_callback({**value, "index": index, "total": len(paths)})

            command = [
                "rclone",
                "copyto",
                str(path),
                target,
                "--config",
                str(config),
                "--log-level",
                "NOTICE",
                "--stats",
                "1s",
                "--stats-log-level",
                "NOTICE",
                "--use-json-log",
                *upload_flags,
            ]
            if ignore_existing:
                command.extend(["--ignore-existing"])
            self._run_upload_command_with_drive_tor_fallback(
                command,
                destination=destination,
                config=config,
                log_prefix="rclone-upload",
                make_output_callback=lambda log_cb: self._transfer_log_callback(
                    on_transfer,
                    file_name=normalized_name,
                    file_size=file_size,
                    log_callback=log_cb,
                ),
                error_prefix=f"rclone gagal untuk {path.name}",
                default_error_code="",
            )
            uploaded.append(normalized_name)
            if self.progress_callback is not None:
                self.progress_callback(index, len(paths), "/".join(remote_parts))
        return {
            "destination": destination,
            "total": len(paths),
            "succeeded": len(uploaded),
            "files": uploaded,
        }

    def verify_files(
        self,
        files: Iterable[Path],
        destination: str,
        config_path: Path,
        *,
        workspace_root: Path,
        config_root: Path | None = None,
        remote_names: Iterable[str] | None = None,
    ) -> dict[str, object]:
        """Verify exact remote files without downloading or mutating them."""
        destination = str(destination or "").strip()
        try:
            validate_rclone_destination(destination)
        except ValueError as exc:
            raise RcloneError(str(exc)) from exc
        workspace = Path(workspace_root).resolve()
        config = Path(config_path).resolve()
        allowed_config_root = Path(config_root or workspace).resolve()
        try:
            config.relative_to(allowed_config_root)
        except ValueError as exc:
            raise RcloneError(
                "Konfigurasi rclone harus berada di dalam direktori data yang diizinkan."
            ) from exc
        if not config.is_file():
            raise RcloneError(f"Konfigurasi rclone tidak ditemukan: {config}")
        if shutil.which("rclone") is None:
            raise RcloneError("Binary rclone belum tersedia pada worker.")

        paths = [Path(item).resolve() for item in files]
        names = list(remote_names) if remote_names is not None else [path.name for path in paths]
        if len(names) != len(paths):
            raise RcloneError("Jumlah nama tujuan rclone tidak sesuai dengan file.")
        for path in paths:
            try:
                path.relative_to(workspace)
            except ValueError as exc:
                raise RcloneError("File rclone harus berada di dalam workspace.") from exc
            if not path.is_file():
                raise RcloneError(f"File rclone tidak ditemukan: {path.name}")

        self._verify_destination_access(
            destination,
            config,
            log_prefix="rclone-verify-preflight",
        )

        found: list[str] = []
        missing: list[dict[str, str]] = []
        errors: list[dict[str, str]] = []
        inventory: list[dict[str, object]] | None = None
        inventory_error: str | None = None

        def remote_inventory() -> list[dict[str, object]] | None:
            nonlocal inventory, inventory_error
            if inventory is not None or inventory_error is not None:
                return inventory
            command = [
                "rclone",
                "lsjson",
                destination,
                "--files-only",
                "--recursive",
                "--config",
                str(config),
                "--log-level",
                "ERROR",
            ]
            try:
                result = self.runner.run(
                    command,
                    log_prefix="rclone-verify-inventory",
                    output_callback=self.log_callback,
                    stall_timeout_seconds=self.stall_timeout_seconds,
                    command_callback=self.command_callback,
                )
            except (TDLStalledError, TDLCommandError, OSError) as exc:
                inventory_error = str(exc)[:400]
                return None
            if result.returncode != 0:
                inventory_error = (
                    f"exit code {result.returncode}: "
                    f"{self._command_output(result) or 'detail tidak tersedia'}"
                )[:500]
                return None
            try:
                value = json.loads(getattr(result, "stdout", "") or "")
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                inventory_error = f"output lsjson tidak valid: {exc}"[:500]
                return None
            if not isinstance(value, list):
                inventory_error = "output lsjson bukan daftar file."[:500]
                return None
            inventory = [item for item in value if isinstance(item, dict)]
            return inventory

        def inventory_matches(remote_name: str, local_size: int) -> tuple[bool, bool]:
            entries = remote_inventory()
            if entries is None:
                return False, False
            normalized_name = remote_name.strip("/")
            has_name = False
            for entry in entries:
                candidate = str(entry.get("Path") or entry.get("Name") or "")
                candidate = candidate.strip("/")
                if candidate != normalized_name:
                    continue
                has_name = True
                try:
                    if int(entry.get("Size")) == int(local_size):
                        return True, True
                except (TypeError, ValueError):
                    continue
            return False, has_name

        for path, raw_name in zip(paths, names):
            remote_name = str(raw_name).strip("/")
            remote_parts = [part for part in remote_name.split("/") if part]
            if not remote_parts or any(part in {".", ".."} for part in remote_parts):
                raise RcloneError(f"Nama tujuan rclone tidak valid untuk {path.name}.")
            try:
                target, normalized_name = self._remote_path(destination, remote_name)
                result = self._check_single_file(
                    path,
                    target,
                    config,
                    log_prefix="rclone-verify",
                )
            except (RcloneError, TDLStalledError, TDLCommandError, OSError) as exc:
                errors.append({"name": remote_name, "error": str(exc)[:300]})
                continue
            if result.returncode == 0:
                found.append(normalized_name)
            elif int(result.returncode) == 1:
                recovered, has_name = inventory_matches(remote_name, path.stat().st_size)
                if recovered:
                    found.append(remote_name)
                elif inventory_error:
                    errors.append(
                        {
                            "name": remote_name,
                            "error": (
                                "Rclone gagal mengambil daftar file Google Drive: "
                                f"{inventory_error}"
                            )[:500],
                        }
                    )
                else:
                    missing.append(
                        {
                            "name": remote_name,
                            "error": (
                                "File Google Drive ditemukan tetapi ukuran berbeda."
                                if has_name
                                else "File belum ditemukan di lokasi Google Drive yang diharapkan."
                            ),
                        }
                    )
            else:
                errors.append(
                    {
                        "name": remote_name,
                        "error": (
                            f"Rclone gagal memeriksa file (exit code {result.returncode}): "
                            f"{self._command_output(result) or 'detail tidak tersedia'}"
                        )[:500],
                    }
                )
        return {
            "destination": destination,
            "expected": len(paths),
            "found": len(found),
            "files": found,
            "missing": missing,
            "errors": errors,
            "status": "error" if errors else ("complete" if not missing else "incomplete"),
        }

    def _verify_destination_access(
        self,
        destination: str,
        config: Path,
        *,
        log_prefix: str,
    ) -> None:
        """Check remote/config access separately from per-file differences."""
        command = [
            "rclone",
            "lsf",
            destination,
            "--max-depth",
            "1",
            "--config",
            str(config),
            "--log-level",
            "ERROR",
        ]
        try:
            result = self.runner.run(
                command,
                log_prefix=log_prefix,
                output_callback=self.log_callback,
                stall_timeout_seconds=self.stall_timeout_seconds,
                command_callback=self.command_callback,
            )
        except (TDLStalledError, TDLCommandError, OSError) as exc:
            raise RcloneError(
                "Rclone tidak dapat mengakses Google Drive. "
                f"Periksa file konfigurasi {config} dan koneksi remote '{destination}'. "
                f"Detail: {str(exc)[:400]}"
            ) from exc
        if result.returncode != 0:
            detail = self._command_output(result) or "detail tidak tersedia"
            raise RcloneError(
                "Rclone tidak dapat mengakses Google Drive. "
                f"Periksa file konfigurasi {config} dan koneksi remote '{destination}'. "
                f"Detail: {detail[:400]}"
            )
