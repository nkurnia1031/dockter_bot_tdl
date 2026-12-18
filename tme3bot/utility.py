from __future__ import annotations

import configparser
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from tme3bot.archive_formats import is_main_archive_path
from tme3bot.persistence import write_json_atomic, write_json_atomic_private
from tme3bot.tdl import (
    CommandCallback,
    ProcessStalledError,
    notify_command_completed,
    notify_command_started,
    preflight_command,
    pause_process_group,
    resume_process_group,
)
from tme3bot.tdl_output import (
    is_utility_progress_marker_line,
    parse_tdl_progress_line,
)
from tme3bot.utility_flatten import (
    UtilityFlattenPreviewStaleError,
    apply_flatten_batch,
    plan_flatten,
    validate_flatten_roots,
)
from tme3bot.utility_media import (
    MEDIA_UTILITIES,
    VIDEO_CONVERT,
    UtilityMediaProcessor,
    default_video_options,
    normalize_video_options,
)

LOGGER = logging.getLogger(__name__)
UTILITY_NAMES = (
    "extract", "compress", "export", "pindah", "flatten",
    "video_convert", "image_compress", "media_pipeline",
)
DEFAULT_UTILITY_FOLDERS = ("/workspace/biasa", "/workspace/berlabel", "/workspace/aria2")
PROTECTED_WORKSPACE_DIRS = frozenset({"tme3bot", ".tme3bot_transfer_staging"})


def is_protected_workspace_path(path: Path, workspace: Path) -> bool:
    try:
        relative = path.resolve().relative_to(workspace.resolve())
    except ValueError:
        return False
    return bool(relative.parts) and relative.parts[0] in PROTECTED_WORKSPACE_DIRS
DEFAULT_UTILITY_SETTINGS = {
    "move_size": "4g",
    "compress_size": "4g",
    "compress_password": "A1031@bokep@1031A",
    "rclone_destination": "googledrive:backup",
}
UTILITY_RUNTIME_SCRIPTS = (
    "extract/extract.py",
    "flatten/flatten.py",
    "compress/compress.sh",
    "export/telegram_messages_to_json.py",
    "export/organize_media_from_json.py",
    "pindah/pindah.sh",
    "pindah/pindah4.py",
    "pindah/pindah.py",
    "pindah/pindah2.py",
)
UTILITY_RUNTIME_COMMANDS = (
    "python3", "bash", "7z", "du", "cut", "ffmpeg", "ffprobe", "mogrify", "identify",
)
UTILITY_SETTING_SPECS = {
    "move_size": {
        "label": "Batas ukuran grup pindah",
        "description": "Ukuran maksimum setiap grup hasil operasi Pindah / group.",
        "format": "Angka positif dengan satuan B, K, M, G, atau T.",
        "examples": ("500m", "4g", "1.5g"),
        "secret": False,
    },
    "compress_size": {
        "label": "Ukuran volume arsip 7z",
        "description": "Ukuran maksimum setiap part arsip saat Compress 7z.",
        "format": "Angka positif dengan satuan B, K, M, G, atau T.",
        "examples": ("500m", "4g", "1.5g"),
        "secret": False,
    },
    "compress_password": {
        "label": "Password arsip dan backup",
        "description": "Dipakai untuk arsip 7z dan backup terenkripsi. Nilai lama tidak ditampilkan kembali.",
        "format": "8–128 karakter.",
        "examples": (),
        "secret": True,
    },
    "rclone_destination": {
        "label": "Tujuan Google Drive (rclone)",
        "description": "Remote dan path rclone untuk arsip Quick Mode atau upload Storage yang dicentang.",
        "format": "remote:path, misalnya googledrive:backup.",
        "examples": ("googledrive:backup",),
        "secret": False,
    },
}


class UtilityPathError(ValueError):
    pass


class UtilityRuntimeError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class UtilityCancelledError(RuntimeError):
    """Raised when the active Utility job was cancelled by its operator."""

    def __init__(self) -> None:
        super().__init__("Job Utility dibatalkan.")


def probe_utility_runtime(utility_root: Path, workspace_root: Path) -> dict[str, object]:
    """Inspect Utility dependencies without creating or changing workspace files."""
    utility_root = Path(utility_root)
    workspace_root = Path(workspace_root)
    workspace = workspace_root.resolve()
    if not workspace.is_dir() or not os.access(workspace, os.R_OK | os.W_OK | os.X_OK):
        return {"ready": False, "reason_code": "UTILITY_WORKSPACE_UNAVAILABLE", "fingerprint": ""}
    commands = {name: shutil.which(name) for name in UTILITY_RUNTIME_COMMANDS}
    if any(not resolved for resolved in commands.values()):
        return {"ready": False, "reason_code": "UTILITY_COMMAND_MISSING", "fingerprint": ""}

    script_hashes = []
    try:
        for relative in UTILITY_RUNTIME_SCRIPTS:
            path = utility_root / relative
            if not path.is_file() or not os.access(path, os.R_OK):
                return {"ready": False, "reason_code": "UTILITY_SCRIPT_MISSING", "fingerprint": ""}
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            script_hashes.append((relative, digest))
        flatten_module = Path(__file__).with_name("utility_flatten.py")
        script_hashes.append(
            (
                "tme3bot/utility_flatten.py",
                hashlib.sha256(flatten_module.read_bytes()).hexdigest(),
            )
        )
        media_module = Path(__file__).with_name("utility_media.py")
        script_hashes.append(
            (
                "tme3bot/utility_media.py",
                hashlib.sha256(media_module.read_bytes()).hexdigest(),
            )
        )
    except OSError:
        return {"ready": False, "reason_code": "UTILITY_SCRIPT_UNREADABLE", "fingerprint": ""}

    command_evidence = {}
    try:
        for name, resolved in commands.items():
            path = Path(resolved).resolve()
            if not path.is_file() or not os.access(path, os.X_OK):
                return {"ready": False, "reason_code": "UTILITY_COMMAND_MISSING", "fingerprint": ""}
            metadata = path.stat()
            command_evidence[name] = {
                "path": str(path),
                "size": metadata.st_size,
                "mtime_ns": metadata.st_mtime_ns,
            }
    except OSError:
        return {"ready": False, "reason_code": "UTILITY_COMMAND_MISSING", "fingerprint": ""}

    evidence = {
        "workspace": str(workspace),
        "commands": command_evidence,
        "scripts": script_hashes,
    }
    encoded = json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "ready": True,
        "reason_code": "",
        "fingerprint": hashlib.sha256(encoded).hexdigest(),
    }


def probe_quickmode_runtime(
    utility_root: Path,
    workspace_root: Path,
    rclone_config_path: Path,
    config_root: Path,
    rclone_destination: str,
) -> dict[str, object]:
    """Inspect only Quick Mode's local runtime dependencies without mutation.

    This deliberately does not call rclone against the remote. It confirms the
    configured remote exists in the local config and fingerprints the files
    and binaries Quick Mode will use.
    """
    utility_root = Path(utility_root)
    workspace = Path(workspace_root).resolve()
    if not workspace.is_dir() or not os.access(workspace, os.R_OK | os.W_OK | os.X_OK):
        return {"ready": False, "reason_code": "UTILITY_WORKSPACE_UNAVAILABLE", "fingerprint": ""}

    try:
        validate_rclone_destination(str(rclone_destination or "").strip())
    except ValueError:
        return {"ready": False, "reason_code": "RCLONE_RUNTIME_UNAVAILABLE", "fingerprint": ""}
    remote = str(rclone_destination).strip().split(":", 1)[0]

    commands = (
        "bash", "python3", "7z", "du", "cut", "ffmpeg", "ffprobe", "rclone"
    )
    resolved_commands = {name: shutil.which(name) for name in commands}
    if any(not path for path in resolved_commands.values()):
        return {"ready": False, "reason_code": "QUICK_MODE_RUNTIME_UNAVAILABLE", "fingerprint": ""}

    compress_script = utility_root / "compress" / "compress.sh"
    if not compress_script.is_file() or not os.access(compress_script, os.R_OK):
        return {"ready": False, "reason_code": "UTILITY_SCRIPT_MISSING", "fingerprint": ""}

    config = Path(rclone_config_path).resolve()
    allowed_root = Path(config_root).resolve()
    try:
        config.relative_to(allowed_root)
        if not config.is_file() or not os.access(config, os.R_OK):
            raise OSError("config unavailable")
        config_bytes = config.read_bytes()
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(config_bytes.decode("utf-8"))
        if remote not in parser:
            raise ValueError("remote missing")
    except (OSError, UnicodeDecodeError, configparser.Error, ValueError):
        return {"ready": False, "reason_code": "RCLONE_RUNTIME_UNAVAILABLE", "fingerprint": ""}

    try:
        command_evidence = {}
        for name, raw_path in resolved_commands.items():
            path = Path(str(raw_path)).resolve()
            if not path.is_file() or not os.access(path, os.X_OK):
                raise OSError("command unavailable")
            stat = path.stat()
            command_evidence[name] = {
                "path": str(path),
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
            }
        script_hash = hashlib.sha256(compress_script.read_bytes()).hexdigest()
    except OSError:
        return {"ready": False, "reason_code": "QUICK_MODE_RUNTIME_UNAVAILABLE", "fingerprint": ""}

    evidence = {
        "workspace": str(workspace),
        "commands": command_evidence,
        "compress_script": script_hash,
        "rclone_config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "rclone_remote": remote,
    }
    encoded = json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "ready": True,
        "reason_code": "",
        "fingerprint": hashlib.sha256(encoded).hexdigest(),
    }


class UtilitySettingsStore:
    def __init__(self, path: Path, desired_store=None) -> None:
        self.path = path
        self.desired_store = desired_store
        self._lock = threading.RLock()
        self._settings: dict[str, str] | None = None

    def get(self) -> dict[str, str]:
        with self._lock:
            if self.desired_store is not None:
                values = self.desired_store.get_values(
                    "backend", include_secrets=True
                )
                return {
                    key: str(values[key]) if key in values else str(default)
                    for key, default in DEFAULT_UTILITY_SETTINGS.items()
                }
            self._load()
            return dict(self._settings or DEFAULT_UTILITY_SETTINGS)

    def set(
        self, key: str, value: str, *, actor_user_id: int | None = None
    ) -> None:
        if key not in DEFAULT_UTILITY_SETTINGS:
            raise ValueError(f"Pengaturan utility tidak dikenal: {key}")
        value = value.strip()
        if not value:
            raise ValueError("Nilai pengaturan tidak boleh kosong.")
        if key == "compress_password":
            _validate_password(value)
        elif key == "rclone_destination":
            validate_rclone_destination(value)
        else:
            _validate_size(value)
        with self._lock:
            if self.desired_store is not None:
                snapshot = self.desired_store.snapshot("backend")
                self.desired_store.update(
                    "backend",
                    {key: value},
                    expected_version=int(snapshot["desired_version"]),
                    source="legacy-utility-adapter",
                    actor_user_id=actor_user_id,
                )
                self._settings = None
                return
            self._load()
            assert self._settings is not None
            self._settings[key] = value
            # This file contains the archive password as well as non-secret
            # utility values, so create it atomically with owner-only access.
            write_json_atomic_private(self.path, self._settings)

    def _load(self) -> None:
        if self._settings is not None:
            return
        values: object = None
        if self.path.exists():
            try:
                values = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                LOGGER.warning("Utility settings tidak valid: %s", self.path)
        raw = values if isinstance(values, dict) else {}
        self._settings = dict(DEFAULT_UTILITY_SETTINGS)
        for key in DEFAULT_UTILITY_SETTINGS:
            candidate = str(raw.get(key, "")).strip()
            if not candidate:
                continue
            if key == "rclone_destination":
                try:
                    validate_rclone_destination(candidate)
                except ValueError:
                    LOGGER.warning("Tujuan rclone pada settings tidak valid; memakai default.")
                    continue
            self._settings[key] = candidate
        write_json_atomic_private(self.path, self._settings)


def _validate_size(value: str) -> None:
    if not re.fullmatch(r"[1-9][0-9]{0,5}(?:\.[0-9]{1,2})?(?:[kmgt]i?b?|b)", value.lower()):
        raise ValueError(
            "Ukuran harus berupa angka positif dengan satuan, misalnya 500m, 4g, atau 1.5g."
        )


def _validate_password(value: str) -> None:
    if not 8 <= len(value) <= 128:
        raise ValueError("Password compress harus terdiri dari 8 sampai 128 karakter.")


def validate_rclone_destination(value: str) -> None:
    """Validate a remote destination before it reaches a worker command."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*:[^\x00-\x1f]*", value):
        raise ValueError(
            "Tujuan rclone harus berupa remote: atau remote:path, misalnya googledrive: atau googledrive:backup."
        )


def utility_setting_specs() -> list[dict[str, object]]:
    """Public metadata for clients; never contains a setting value or secret."""
    return [
        {"key": key, **spec, "examples": list(spec["examples"])}
        for key, spec in UTILITY_SETTING_SPECS.items()
    ]


class UtilityFolderStore:
    def __init__(self, path: Path, workspace: Path) -> None:
        self.path = path
        self.workspace = workspace.resolve()
        self._lock = threading.RLock()
        self._folders: list[str] | None = None

    def list(self) -> list[str]:
        with self._lock:
            self._load()
            return list(self._folders or [])

    def add(self, raw_path: str) -> str:
        path = self.validate(raw_path)
        with self._lock:
            self._load()
            assert self._folders is not None
            value = str(path)
            if value not in self._folders:
                self._folders.append(value)
                self._save()
            return value

    def remove(self, raw_path: str) -> bool:
        path = str(self.validate(raw_path))
        with self._lock:
            self._load()
            assert self._folders is not None
            if path not in self._folders:
                return False
            self._folders.remove(path)
            self._save()
            return True

    def validate(self, raw_path: str) -> Path:
        candidate = Path(str(raw_path).strip())
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        resolved = candidate.resolve()
        try:
            resolved.relative_to(self.workspace)
        except ValueError as exc:
            raise UtilityPathError("Folder harus berada di dalam workspace /workspace.") from exc
        if is_protected_workspace_path(resolved, self.workspace):
            raise UtilityPathError("Folder sistem /workspace/tme3bot tidak dapat diakses dari workspace.")
        if not resolved.exists() or not resolved.is_dir():
            raise UtilityPathError(f"Folder tidak ditemukan: {resolved}")
        return resolved

    def _load(self) -> None:
        if self._folders is not None:
            return
        values: object = None
        if self.path.exists():
            try:
                values = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                LOGGER.warning("Utility folder store tidak valid: %s", self.path)
        has_store = self.path.exists() and isinstance(values, dict)
        raw = values.get("folders", []) if has_store else list(DEFAULT_UTILITY_FOLDERS)
        folders: list[str] = []
        raw_items = raw if isinstance(raw, list) else []
        for item in raw_items:
            if str(item) in DEFAULT_UTILITY_FOLDERS:
                try:
                    Path(str(item)).mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            try:
                value = str(self.validate(str(item)))
            except UtilityPathError:
                continue
            if value not in folders:
                folders.append(value)
        self._folders = folders
        self._save()

    def _save(self) -> None:
        write_json_atomic(self.path, {"folders": self._folders or []})


@dataclass(frozen=True)
class UtilityResult:
    utility: str
    succeeded: list[str]
    failed: dict[str, str]
    details: list[dict[str, object]]
    summary: dict[str, object] = field(default_factory=dict)
    outcome: str | None = None
    archive_results: list[dict[str, object]] = field(default_factory=list)


class UtilityRunner:
    def __init__(
        self,
        utility_root: Path,
        log_callback: Callable[[str], None] | None = None,
        progress_callback: Callable[[dict[str, object]], None] | None = None,
        stall_timeout_seconds: int = 0,
        command_callback: CommandCallback | None = None,
        workspace_root: Path = Path("/workspace"),
        owner_job_id: str | None = None,
    ) -> None:
        self.root = utility_root
        self.workspace = Path(workspace_root).resolve()
        self.log_callback = log_callback
        self.progress_callback = progress_callback
        self.stall_timeout_seconds = max(0, int(stall_timeout_seconds))
        self.command_callback = command_callback
        self.owner_job_id = str(owner_job_id) if owner_job_id is not None else None
        self._process_lock = threading.RLock()
        self._pause_condition = threading.Condition(self._process_lock)
        self._pause_requested = False
        self._paused = False
        self._current_process: subprocess.Popen[str] | None = None
        self._current_owner: str | None = None
        self._folder_index: int | None = None
        self._folder_total: int | None = None
        self._running = False
        self._run_owner: str | None = None
        self._cancel_before_run = False
        self._cancel_requested = threading.Event()
        self._current_owner = self.owner_job_id

    def pause_current(self, owner_job_id: str | None = None) -> bool:
        del owner_job_id
        with self._pause_condition:
            if self._cancel_requested.is_set():
                return False
            self._pause_requested = True
            process = self._current_process
            if process is None or process.poll() is not None:
                return True
            self._paused = pause_process_group(process)
            return self._paused

    def resume_current(self, owner_job_id: str | None = None) -> bool:
        del owner_job_id
        with self._pause_condition:
            if self._cancel_requested.is_set():
                return False
            process = self._current_process
            resumed = process is None or process.poll() is not None
            if process is not None and process.poll() is None and self._paused:
                resumed = resume_process_group(process)
            self._paused = False
            self._pause_requested = False
            self._pause_condition.notify_all()
            return resumed

    def _wait_until_resumed(self) -> None:
        with self._pause_condition:
            while self._pause_requested:
                self._check_cancelled()
                self._pause_condition.wait(timeout=1.0)
            self._check_cancelled()

    def cancel_current(self, owner_job_id: str | None = None) -> bool:
        with self._pause_condition:
            process = self._current_process
            current_owner = self._current_owner
            process_active = process is not None and process.poll() is None
            if not self._running and not process_active:
                if (
                    owner_job_id is None
                    or current_owner is None
                    or current_owner != str(owner_job_id)
                ):
                    return False
                self._cancel_requested.set()
                self._cancel_before_run = True
                self._pause_condition.notify_all()
                return True
            if owner_job_id is not None and current_owner != str(owner_job_id):
                return False
            self._cancel_requested.set()
            self._pause_condition.notify_all()
            process = self._current_process
        if process is None or process.poll() is not None:
            return True
        if os.name != "nt":
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGCONT)
                os.killpg(os.getpgid(process.pid), signal.SIGINT)
            except ProcessLookupError:
                return True
        else:  # pragma: no cover - production workers run on Linux
            process.send_signal(signal.CTRL_BREAK_EVENT)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._terminate_process(process)
        return True

    def run(
        self,
        utility: str,
        folders: list[str],
        password: str | None = None,
        settings: dict[str, str] | None = None,
        *,
        flatten_action: str | None = None,
        flatten_fingerprints: dict[str, str] | None = None,
        video_options: dict[str, object] | None = None,
    ) -> UtilityResult:
        with self._process_lock:
            if self._running:
                raise RuntimeError("UtilityRunner tidak dapat menjalankan dua job bersamaan.")
            self._running = True
            self._run_owner = self.owner_job_id or (
                str(getattr(self.command_callback, "job_id", "") or "") or None
            )
            self._current_owner = self._run_owner
            if not self._cancel_before_run:
                self._cancel_requested.clear()
        try:
            return self._run(
                utility,
                folders,
                password,
                settings,
                flatten_action=flatten_action,
                flatten_fingerprints=flatten_fingerprints,
                video_options=video_options,
            )
        finally:
            with self._pause_condition:
                self._running = False
                self._current_owner = None
                self._run_owner = None
                self._cancel_before_run = False
                self._cancel_requested.clear()
                self._paused = False
                self._pause_requested = False
                self._pause_condition.notify_all()

    def _run(
        self,
        utility: str,
        folders: list[str],
        password: str | None = None,
        settings: dict[str, str] | None = None,
        *,
        flatten_action: str | None = None,
        flatten_fingerprints: dict[str, str] | None = None,
        video_options: dict[str, object] | None = None,
    ) -> UtilityResult:
        self._check_cancelled()
        if utility in MEDIA_UTILITIES:
            return self._run_media(utility, folders, video_options)
        if utility == "flatten":
            return self._run_flatten(
                folders, flatten_action, flatten_fingerprints or {}
            )
        succeeded: list[str] = []
        failed: dict[str, str] = {}
        details: list[dict[str, object]] = []
        archive_results: list[dict[str, object]] = []
        for folder_index, folder in enumerate(folders, start=1):
            self._folder_index = folder_index
            self._folder_total = len(folders)
            try:
                path = self._resolve_workspace_folder(folder)
                self._progress(
                    {
                        "phase": f"{utility}_starting",
                        "folder": str(path),
                        "folder_index": folder_index,
                        "folder_total": len(folders),
                        "indeterminate": True,
                    }
                )
                before = self._snapshot(path)
                command_result = self._run_folder(
                    utility, path, password, settings or DEFAULT_UTILITY_SETTINGS
                )
                temporary_json_removed = 0
                if utility == "pindah":
                    temporary_json_removed = self._cleanup_pindah_outputs(path)
                after = self._snapshot(path)
                detail: dict[str, object] = {
                    "folder": folder,
                    "files_before": before["files"],
                    "files_after": after["files"],
                    "bytes_before": before["bytes"],
                    "bytes_after": after["bytes"],
                    "groups": after["directories"],
                    "archives": after["archives"],
                }
                if utility == "pindah":
                    detail["temporary_json_removed"] = temporary_json_removed
                if utility == "export":
                    detail["organizer"] = self._organizer_log_summary(path)
                if utility == "extract":
                    extracted = command_result if isinstance(command_result, dict) else {}
                    folder_archives = extracted.get("archive_results")
                    if isinstance(folder_archives, list):
                        normalized_archives = [
                            {"folder": str(path), **item}
                            for item in folder_archives
                            if isinstance(item, dict)
                        ]
                    else:
                        normalized_archives = []
                    archive_results.extend(normalized_archives)
                    archive_failures = [
                        item for item in normalized_archives if item.get("status") == "failed"
                    ]
                    detail["archives_succeeded"] = sum(
                        item.get("status") == "succeeded" for item in normalized_archives
                    )
                    detail["archives_partial"] = sum(
                        item.get("status") == "succeeded" and item.get("partial")
                        for item in normalized_archives
                    )
                    detail["archives_failed"] = len(archive_failures)
                    details.append(detail)
                    if archive_failures:
                        failed[str(path)] = f"{len(archive_failures)} arsip gagal setelah retry."
                        self._progress(
                            {
                                "phase": "extract_folder_failed",
                                "folder": str(path),
                                "folder_index": folder_index,
                                "folder_total": len(folders),
                                "error": failed[str(path)],
                                "indeterminate": False,
                            }
                        )
                    else:
                        succeeded.append(str(path))
                        self._progress(
                            {
                                "phase": "extract_folder_completed",
                                "folder": str(path),
                                "folder_index": folder_index,
                                "folder_total": len(folders),
                                "percent": 100,
                                "indeterminate": False,
                            }
                        )
                    continue
                succeeded.append(str(path))
                details.append(detail)
                self._progress(
                    {
                        "phase": f"{utility}_folder_completed",
                        "folder": str(path),
                        "folder_index": folder_index,
                        "folder_total": len(folders),
                        "percent": 100,
                        "indeterminate": False,
                    }
                )
            except Exception as exc:
                failed[folder] = str(exc)
                self._progress(
                    {
                        "phase": f"{utility}_folder_failed",
                        "folder": folder,
                        "folder_index": folder_index,
                        "folder_total": len(folders),
                        "error": str(exc)[:500],
                        "indeterminate": False,
                    }
                )
                LOGGER.exception("Utility %s failed for %s", utility, folder)
                if isinstance(exc, UtilityRuntimeError):
                    raise
                if isinstance(exc, UtilityCancelledError):
                    raise
                if isinstance(exc, ProcessStalledError):
                    raise UtilityRuntimeError(
                        "UTILITY_PROCESS_STALLED",
                        "Proses Utility berhenti menghasilkan progres.",
                    ) from exc
                if re.search(
                    r"\b(?:7z|ffmpeg|ffprobe|rclone|du|cut|python3):\s*(?:command not found|not found)\b",
                    str(exc),
                    re.IGNORECASE,
                ):
                    raise UtilityRuntimeError(
                        "UTILITY_COMMAND_MISSING",
                        "Worker tidak memiliki command runtime yang diperlukan Utility.",
                    ) from exc
        summary: dict[str, object] = {
            "folders_processed": len(succeeded),
            "folders_failed": len(failed),
            "files_before": sum(int(item["files_before"]) for item in details),
            "files_after": sum(int(item["files_after"]) for item in details),
            "bytes_before": sum(int(item["bytes_before"]) for item in details),
            "bytes_after": sum(int(item["bytes_after"]) for item in details),
        }
        if utility == "export":
            organizer = [item.get("organizer", {}) for item in details]
            summary.update(
                {
                    "groups_created": sum(int(item.get("groups_created", 0)) for item in organizer),
                    "items_moved": sum(int(item.get("items_moved", 0)) for item in organizer),
                    "unresolved_groups": sum(int(item.get("unresolved_groups", 0)) for item in organizer),
                }
            )
        if utility == "pindah":
            summary["temporary_json_removed"] = sum(
                int(item.get("temporary_json_removed", 0)) for item in details
            )
        if utility == "extract":
            failed_archives = [
                item for item in archive_results if item.get("status") == "failed"
            ]
            summary.update(
                {
                    "archives_processed": len(archive_results),
                    "archives_succeeded": len(archive_results) - len(failed_archives),
                    "archives_partial": sum(
                        item.get("status") == "succeeded" and item.get("partial")
                        for item in archive_results
                    ),
                    "archives_failed": len(failed_archives),
                }
            )
            archive_successes = sum(
                item.get("status") == "succeeded" for item in archive_results
            )
            outcome = "succeeded" if not failed else (
                "partial_failure" if archive_successes or succeeded else "failed"
            )
            return UtilityResult(
                utility, succeeded, failed, details, summary, outcome=outcome,
                archive_results=archive_results,
            )
        return UtilityResult(utility, succeeded, failed, details, summary)

    def _check_cancelled(self) -> None:
        if self._cancel_requested.is_set():
            raise UtilityCancelledError()

    def _run_media(
        self,
        utility: str,
        folders: list[str],
        video_options: dict[str, object] | None,
    ) -> UtilityResult:
        resolved_folders = [self._resolve_workspace_folder(folder) for folder in folders]
        required = set()
        if utility in {"video_convert", "media_pipeline"}:
            required.update({"ffmpeg", "ffprobe"})
        if utility in {"image_compress", "media_pipeline"}:
            required.update({"mogrify", "identify"})
        missing = sorted(command for command in required if not shutil.which(command))
        if missing:
            raise UtilityRuntimeError(
                "UTILITY_MEDIA_RUNTIME_UNAVAILABLE",
                "Worker tidak memiliki runtime konversi media yang diperlukan.",
            )
        try:
            media_result = UtilityMediaProcessor(
                self.workspace,
                self._command,
                self._progress,
                self._check_cancelled,
            ).run(utility, resolved_folders, video_options)
        except ValueError as exc:
            raise UtilityRuntimeError(
                "UTILITY_VIDEO_OPTIONS_INVALID",
                "Pengaturan konversi video tidak valid.",
            ) from exc
        return UtilityResult(
            utility,
            list(media_result["succeeded"]),
            dict(media_result["failed"]),
            list(media_result["details"]),
            dict(media_result["summary"]),
            outcome=str(media_result["outcome"]),
            archive_results=list(media_result.get("summary", {}).get("archives", [])),
        )

    def _run_flatten(
        self,
        folders: list[str],
        action: str | None,
        fingerprints: dict[str, str],
    ) -> UtilityResult:
        if action not in {"preview", "apply"}:
            raise ValueError("Tindakan Flatten harus berupa preview atau apply.")
        roots: list[Path] = []
        for value in folders:
            roots.append(self._resolve_workspace_folder(value))
        roots = validate_flatten_roots(roots)

        if action == "preview":
            details: list[dict[str, object]] = []
            for index, root in enumerate(roots, start=1):
                self._folder_index = index
                self._folder_total = len(roots)
                self._progress(
                    {
                        "phase": "flatten_preview_started",
                        "folder": str(root),
                        "folder_index": index,
                        "folder_total": len(roots),
                        "indeterminate": True,
                    }
                )
                plan = plan_flatten(root)
                details.append({"folder": str(root), "flatten_preview": plan})
                self._progress(
                    {
                        "phase": "flatten_preview_completed",
                        "folder": str(root),
                        "folder_index": index,
                        "folder_total": len(roots),
                        "moves": plan["moves"],
                        "deleted": plan["deleted"],
                        "replaced": plan["replaced"],
                        "suffixed": plan["suffixed"],
                        "skipped": plan["skipped"],
                        "percent": 100,
                        "indeterminate": False,
                    }
                )
            summary = {
                "folders_processed": len(roots),
                "moves": sum(int(item["flatten_preview"]["moves"]) for item in details),
                "deleted": sum(int(item["flatten_preview"]["deleted"]) for item in details),
                "replaced": sum(int(item["flatten_preview"]["replaced"]) for item in details),
                "suffixed": sum(int(item["flatten_preview"]["suffixed"]) for item in details),
                "skipped": sum(int(item["flatten_preview"]["skipped"]) for item in details),
                "action_count": sum(
                    int(item["flatten_preview"]["action_count"]) for item in details
                ),
            }
            return UtilityResult("flatten", [str(root) for root in roots], [], details, summary)

        self._progress(
            {
                "phase": "flatten_preflight_started",
                "folder_index": 0,
                "folder_total": len(roots),
                "indeterminate": True,
            }
        )

        def action_progress(value: dict[str, Any]) -> None:
            index = int(value.get("folder_index") or 0)
            self._folder_index = index or None
            self._folder_total = len(roots)
            self._progress(
                {
                    "phase": "flatten_action_completed",
                    "folder": value.get("root"),
                    "folder_index": index,
                    "folder_total": len(roots),
                    "name": value.get("source") or value.get("folder"),
                    "action": value.get("type"),
                    "status": value.get("status"),
                    "indeterminate": True,
                }
            )

        applied = apply_flatten_batch(
            roots, fingerprints, progress_callback=action_progress
        )
        details = []
        for item in applied:
            self._progress(
                {
                    "phase": "flatten_folder_completed",
                    "folder": item["folder"],
                    "folder_index": len(details) + 1,
                    "folder_total": len(roots),
                    "percent": 100,
                    "indeterminate": False,
                }
            )
            details.append(item)
        summary = {
            "folders_processed": len(details),
            "moves": sum(int(item["moves"]) for item in details),
            "deleted": sum(int(item["deleted"]) for item in details),
            "replaced": sum(int(item["replaced"]) for item in details),
            "suffixed": sum(int(item["suffixed"]) for item in details),
            "skipped": sum(int(item["skipped"]) for item in details),
        }
        return UtilityResult("flatten", [str(root) for root in roots], [], details, summary)

    def _resolve_workspace_folder(self, raw_path: str) -> Path:
        path = Path(raw_path)
        if not path.is_absolute():
            raise UtilityPathError(
                "Path utility harus absolut dan berasal dari folder pilihan workspace."
            )
        try:
            resolved = path.resolve(strict=True)
            relative = resolved.relative_to(self.workspace)
        except (OSError, RuntimeError, ValueError) as exc:
            raise UtilityPathError(
                "Folder utility harus berada di dalam workspace yang dipilih."
            ) from exc
        if not relative.parts or not resolved.is_dir():
            raise UtilityPathError(
                "Folder utility harus berupa subfolder workspace yang tersedia."
            )
        return resolved

    def _progress(self, value: dict[str, object]) -> None:
        if self.progress_callback is not None:
            payload = dict(value)
            if self._folder_index is not None:
                payload.setdefault("folder_index", self._folder_index)
            if self._folder_total is not None:
                payload.setdefault("folder_total", self._folder_total)
            self.progress_callback(payload)

    @staticmethod
    def _organizer_log_summary(folder: Path) -> dict[str, int | str]:
        log_path = folder / "log.txt"
        if not log_path.is_file():
            return {"groups_created": 0, "items_moved": 0, "unresolved_groups": 0, "log_lines": 0}
        groups = moved = unresolved = lines_count = 0
        moved_pattern = re.compile(r"\|\s*moved\s+(\d+)\s+items?\s*$", re.IGNORECASE)
        for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            lines_count += 1
            if "| start |" in line:
                groups += 1
                if "unresolved-" in line.lower():
                    unresolved += 1
            match = moved_pattern.search(line)
            if match:
                moved += int(match.group(1))
        return {
            "groups_created": groups,
            "items_moved": moved,
            "unresolved_groups": unresolved,
            "log_lines": lines_count,
        }

    @staticmethod
    def _cleanup_pindah_outputs(folder: Path) -> int:
        """Remove the two intermediate JSON files produced by ``pindah``.

        ``pindah4.py`` creates ``output.json`` and ``pindah.py`` transforms it
        into ``new_output.json`` for ``pindah2.py``. They are implementation
        artifacts, not user deliverables, and are safe to remove only after
        the complete shell pipeline returned successfully.
        """
        removed = 0
        for name in ("output.json", "new_output.json"):
            path = folder / name
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                LOGGER.warning("Could not remove Pindah temporary JSON: %s", path)
                continue
            removed += 1
        return removed

    @staticmethod
    def _snapshot(folder: Path) -> dict[str, int]:
        files = [path for path in folder.rglob("*") if path.is_file()]
        return {
            "files": len(files),
            "bytes": sum(path.stat().st_size for path in files),
            "directories": sum(1 for path in folder.iterdir() if path.is_dir()),
            "archives": sum(
                1
                for path in files
                if not path.is_symlink() and is_main_archive_path(path)
            ),
        }

    def _run_folder(self, utility: str, folder: Path, password: str | None, settings: dict[str, str]) -> object:
        if utility == "extract":
            command = ["python3", str(self.root / "extract" / "extract.py"), str(folder)]
            if password:
                command.extend(["--password", password])
            return self._command(
                command,
                folder,
                "utility-extract",
                allow_result_on_failure=True,
                secrets=(password,) if password else (),
            )
        elif utility == "compress":
            self._command(["bash", str(self.root / "compress" / "compress.sh")], folder, "utility-compress", settings)
        elif utility == "export":
            self._command(
                [
                    "python3",
                    str(self.root / "export" / "telegram_messages_to_json.py"),
                    "--base-dir",
                    str(folder),
                ],
                folder,
                "utility-export-convert",
            )
            self._command(["python3", str(self.root / "export" / "organize_media_from_json.py"), "--base-dir", str(folder)], folder, "utility-export-organize")
        elif utility == "pindah":
            self._command(["bash", str(self.root / "pindah" / "pindah.sh"), str(folder)], folder, "utility-pindah", settings)
        else:
            raise ValueError(f"Utility tidak dikenal: {utility}")

    @staticmethod
    def _redact_secrets(text: str, secrets: tuple[str, ...]) -> str:
        redacted = text
        for secret in secrets:
            if secret:
                redacted = redacted.replace(secret, "***")
        return redacted

    def _command(
        self,
        command: list[str],
        cwd: Path,
        prefix: str,
        settings: dict[str, str] | None = None,
        *,
        allow_result_on_failure: bool = False,
        capture_output: bool = False,
        capture_log: bool = True,
        capture_job_log: bool = True,
        line_progress: Callable[[str], dict[str, object] | None] | None = None,
        cpu_quota_percent: int | None = None,
        cpu_threads: int = 1,
        lower_priority: bool = False,
        secrets: tuple[str, ...] = (),
    ) -> dict[str, object] | None:
        with self._process_lock:
            # Preserve the private single-command seam used by lightweight
            # callers and tests; normal Utility jobs reset this once in run().
            if not self._running and not self._cancel_before_run:
                self._cancel_requested.clear()
        LOGGER.info("%s start folder=%s", prefix, cwd)
        self._wait_until_resumed()
        self._check_cancelled()
        started_at = time.monotonic()
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        active_secrets = tuple(
            value
            for value in (
                *secrets,
                str(settings.get("compress_password") or "") if settings else "",
            )
            if value
        )
        if settings:
            env["UTILITY_MOVE_SIZE"] = settings.get("move_size", "4g")
            env["UTILITY_COMPRESS_SIZE"] = settings.get("compress_size", "4g")
            env["UTILITY_COMPRESS_PASSWORD"] = settings.get("compress_password", "")
        try:
            # cancel_current reads the process under this lock. Serialize its
            # final preflight with Popen and owner registration so a cancel
            # cannot be accepted while the subprocess is invisible to it.
            with self._process_lock:
                self._check_cancelled()
                preflight_command(self.command_callback)
                process = subprocess.Popen(
                    command,
                    cwd=str(cwd),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    env=env,
                    start_new_session=os.name != "nt",
                )
                owner_job_id = self._run_owner or (
                    str(getattr(self.command_callback, "job_id", "") or "") or None
                )
                self._current_process = process
                self._current_owner = owner_job_id
                if lower_priority and os.name != "nt" and hasattr(os, "setpriority"):
                    try:
                        os.setpriority(os.PRIO_PROCESS, process.pid, 15)
                    except OSError:
                        LOGGER.debug("Could not lower priority for %s", prefix, exc_info=True)
        except OSError as exc:
            if self.command_callback is not None:
                notify_command_completed(
                    self.command_callback,
                    command,
                    -1,
                    str(exc),
                    time.monotonic() - started_at,
                    prefix,
                )
            raise UtilityRuntimeError(
                "UTILITY_RUNTIME_UNAVAILABLE",
                "Worker tidak dapat memulai proses Utility.",
            ) from exc
        command_id = notify_command_started(self.command_callback, command, prefix)
        assert process.stdout is not None
        lines: list[str] = []
        marker: dict[str, object] = {}
        result_marker: dict[str, object] | None = None
        last_progress_at = time.monotonic()
        last_progress_signature: object = None
        stalled = threading.Event()
        watchdog_stop = threading.Event()

        def watchdog() -> None:
            nonlocal last_progress_at
            if self.stall_timeout_seconds <= 0:
                return
            while not watchdog_stop.wait(1.0):
                with self._process_lock:
                    if self._paused:
                        last_progress_at = time.monotonic()
                        continue
                if time.monotonic() - last_progress_at <= self.stall_timeout_seconds:
                    continue
                stalled.set()
                LOGGER.error(
                    "%s stalled for %ss; terminating process",
                    prefix,
                    self.stall_timeout_seconds,
                )
                self._terminate_process(process)
                return

        watchdog_thread = threading.Thread(
            target=watchdog,
            daemon=True,
            name=f"utility-watchdog-{prefix}",
        )
        watchdog_thread.start()

        cpu_limiter_stop = threading.Event()
        cpu_limiter_thread: threading.Thread | None = None
        if os.name != "nt" and cpu_quota_percent is not None:
            quota = max(1, min(100, int(cpu_quota_percent)))
            thread_count = max(1, int(cpu_threads))
            duty = min(1.0, quota / (100.0 * thread_count))
            if duty < 1.0:
                slice_seconds = 0.5

                def limit_cpu() -> None:
                    while not cpu_limiter_stop.wait(slice_seconds * duty):
                        if process.poll() is not None or self._cancel_requested.is_set():
                            return
                        with self._process_lock:
                            if self._paused:
                                continue
                        try:
                            os.killpg(os.getpgid(process.pid), signal.SIGSTOP)
                        except ProcessLookupError:
                            return
                        if cpu_limiter_stop.wait(slice_seconds * (1.0 - duty)):
                            return
                        if process.poll() is not None or self._cancel_requested.is_set():
                            return
                        with self._process_lock:
                            paused = self._paused
                        if not paused:
                            try:
                                os.killpg(os.getpgid(process.pid), signal.SIGCONT)
                            except ProcessLookupError:
                                return

                cpu_limiter_thread = threading.Thread(
                    target=limit_cpu,
                    daemon=True,
                    name=f"utility-cpu-limit-{prefix}",
                )
                cpu_limiter_thread.start()

        def consume_line(raw_line: str) -> None:
            nonlocal marker, result_marker, last_progress_at, last_progress_signature
            clean = raw_line.strip()
            if not clean:
                return
            if active_secrets:
                clean = self._redact_secrets(clean, active_secrets)
            if clean.startswith("TME3_RESULT "):
                try:
                    decoded_result = json.loads(clean.removeprefix("TME3_RESULT "))
                    if isinstance(decoded_result, dict):
                        result_marker = decoded_result
                except json.JSONDecodeError:
                    LOGGER.warning("Invalid utility result marker for %s", prefix)
                return
            if is_utility_progress_marker_line(clean):
                if clean.startswith("TME3_PROGRESS "):
                    try:
                        decoded = json.loads(clean.removeprefix("TME3_PROGRESS "))
                        if isinstance(decoded, dict):
                            marker = decoded
                            signature = json.dumps(decoded, sort_keys=True, default=str)
                            if signature != last_progress_signature:
                                last_progress_signature = signature
                                last_progress_at = time.monotonic()
                            self._progress({"command": prefix, **decoded})
                    except json.JSONDecodeError:
                        LOGGER.warning("Invalid utility progress marker: %s", clean)
                return
            if capture_output:
                lines.append(clean)
            if capture_log:
                if not capture_output:
                    lines.append(clean)
                LOGGER.info("%s | %s", prefix, clean)
                if self.log_callback and capture_job_log:
                    self.log_callback(clean)
            if line_progress is not None:
                progress = line_progress(clean)
                if isinstance(progress, dict):
                    signature = json.dumps(progress, sort_keys=True, default=str)
                    if signature != last_progress_signature:
                        last_progress_signature = signature
                        last_progress_at = time.monotonic()
                    self._progress({"command": prefix, **progress})
            parsed = parse_tdl_progress_line(clean, "stdout")
            if (
                parsed.percent is not None
                or parsed.speed_bps is not None
                or parsed.eta_seconds is not None
            ):
                signature = (
                    parsed.percent,
                    parsed.transferred_bytes,
                    parsed.file_name,
                )
                if signature != last_progress_signature:
                    last_progress_signature = signature
                    last_progress_at = time.monotonic()
                self._progress(
                    {
                        "command": prefix,
                        **marker,
                        "percent": parsed.percent,
                        "speed_bps": parsed.speed_bps,
                        "eta_seconds": parsed.eta_seconds,
                        "elapsed_seconds": parsed.elapsed_seconds,
                        "bytes_current": parsed.transferred_bytes,
                        "indeterminate": parsed.percent is None,
                    }
                )

        code = -1
        try:
            buffer: list[str] = []
            while True:
                char = process.stdout.read(1)
                if not char:
                    break
                if char in {"\r", "\n"}:
                    if buffer:
                        consume_line("".join(buffer))
                        buffer = []
                else:
                    buffer.append(char)
            if buffer:
                consume_line("".join(buffer))
            code = process.wait()
        finally:
            watchdog_stop.set()
            cpu_limiter_stop.set()
            watchdog_thread.join(timeout=2)
            if cpu_limiter_thread is not None:
                cpu_limiter_thread.join(timeout=2)
            process.stdout.close()
            with self._process_lock:
                if self._current_process is process:
                    self._current_process = None
                    self._current_owner = self._run_owner
                    self._paused = False
                    self._pause_requested = False
                    self._pause_condition.notify_all()
        if self.command_callback is not None:
            notify_command_completed(
                self.command_callback,
                command,
                int(code),
                "\n".join(lines),
                time.monotonic() - started_at,
                prefix,
                command_id,
            )
        if stalled.is_set():
            raise ProcessStalledError(
                f"{prefix} stalled for {self.stall_timeout_seconds}s",
                self.stall_timeout_seconds,
            )
        if self._running and self._cancel_requested.is_set():
            raise UtilityCancelledError()
        if code != 0:
            if allow_result_on_failure and result_marker is not None:
                return result_marker
            detail = lines[-5:] if capture_output or capture_log else []
            raise RuntimeError(
                f"{prefix} exit code {code}"
                + (f": {' | '.join(detail)}" if detail else "")
            )
        if capture_output:
            return {"stdout": "\n".join(lines), "returncode": int(code)}
        return result_marker

    @staticmethod
    def _terminate_process(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        if os.name != "nt":
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            except ProcessLookupError:
                return
        else:  # pragma: no cover - production workers run on Linux
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            if os.name != "nt":
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except ProcessLookupError:
                    return
            else:  # pragma: no cover - production workers run on Linux
                process.kill()
