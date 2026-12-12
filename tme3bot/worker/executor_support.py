from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import re
import shutil
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from tme3bot.backup_service import BackupService, sha256_file
from tme3bot.command_audit import bounded_output_tail, sanitize_command, sanitize_text
from tme3bot.domain.models import utc_now
from tme3bot.export_catalog import discard_export_without_media, inspect_export_json
from tme3bot.infrastructure.http_client import JsonHttpError, request_json
from tme3bot.profile_queue import ResourceAwareQueue
from tme3bot.progress_reporter import ProgressReporter
from tme3bot.profiles import build_profile_config
from tme3bot.rclone import RcloneRunner
from tme3bot.service import ExportJobResult
from tme3bot.storage_catalog import build_storage_caption
from tme3bot.tdl import ProcessStalledError, TDLStalledError
from tme3bot.tdl_output import is_tdl_telemetry_line, is_utility_progress_marker_line
from tme3bot.utility import DEFAULT_UTILITY_SETTINGS, UtilityRunner
from tme3bot.worker.quick_export import (
    QUICK_PHASES,
    QuickModeError,
    QuickThumbnailBuilder,
    migrate_legacy_quick_stage,
    quick_folder_name,
    quick_stage_root,
    quick_storage_caption,
    quick_year,
    read_quick_manifest,
    scan_quick_stages,
    ensure_quick_tdl_client,
    ensure_quick_stage_writable,
    visual_media,
    write_quick_manifest,
)


LOGGER = logging.getLogger(__name__)

JAKARTA_TZ = ZoneInfo("Asia/Jakarta")


def jakarta_timestamp() -> str:
    """Return human-facing worker log timestamps in the project timezone."""
    return datetime.now(JAKARTA_TZ).isoformat()


_PROGRESS_BAR_RE = re.compile(r"\[[ .#<>-]{8,}\]\s*\[[^\]]+\]")
BAR_ONLY_PROGRESS_KEY = "__bar_only__"
RUNTIME_STATS_KEY = "__runtime_stats__"


def _is_named_progress_key(value: str | None) -> bool:
    return value not in {None, BAR_ONLY_PROGRESS_KEY, RUNTIME_STATS_KEY}


def progress_line_key(value: str) -> str | None:
    """Return a stable key for a repeated TDL progress-bar line.

    TDL prints the same transfer state repeatedly, often with a separate
    full-width bar line.  The text before the first bar identifies the active
    transfer; a blank prefix is the bar-only companion line.
    """
    line = str(value).strip()
    if is_tdl_telemetry_line(line):
        return RUNTIME_STATS_KEY
    match = _PROGRESS_BAR_RE.search(line)
    if match is None:
        return None
    prefix = line[: match.start()].strip()
    # The percentage is part of the changing bar state, not its identity.
    prefix = re.sub(r"\s+\d+(?:\.\d+)?%\s*$", "", prefix)
    return prefix[:240] or BAR_ONLY_PROGRESS_KEY


def storage_relative_folders(root: Path) -> list[str]:
    """Return nested directories, including empty ones, as portable paths."""
    return [
        path.relative_to(root).as_posix()
        for path in sorted(candidate for candidate in root.rglob("*") if candidate.is_dir())
    ]


def storage_logical_folder(
    root: Path, path: Path, destination_path: str, preserve_structure: bool
) -> tuple[str, str]:
    relative = path.relative_to(root).parent.as_posix() if preserve_structure else "."
    relative = "" if relative == "." else relative
    logical = "/".join(
        part for part in (str(destination_path).strip("/"), relative) if part
    )
    return logical, relative


def _quick_message_matches(message: dict[str, Any], name: str, caption: str, message_id: int | None = None) -> bool:
    """Match a storage message without persisting or returning its contents."""
    if message_id is not None:
        try:
            if int(message.get("id")) != int(message_id):
                return False
        except (TypeError, ValueError):
            return False
        # The manifest stores the channel message ID immediately after the
        # physical upload. For photos, TDL may omit the original local name
        # from the exported message JSON, so an exact message ID is stronger
        # evidence than requiring the name to be repeated in the payload.
        return True
    haystack = json.dumps(message, ensure_ascii=False, default=str).casefold()
    caption_parts = [part.strip().casefold() for part in str(caption).splitlines() if part.strip()]
    return all(part in haystack for part in caption_parts) and str(name).casefold() in haystack


def _utility_progress_message(utility: str, phase: str, item: str) -> str:
    labels = {
        "compressing": "Mengompres",
        "extracting": "Mengekstrak",
        "archive_attempt": "Mencoba arsip",
        "archive_extracting": "Mengekstrak arsip",
        "archive_retrying": "Mencoba ulang arsip",
        "archive_completed": "Arsip selesai",
        "archive_failed": "Arsip gagal",
        "flatten_preview_started": "Meninjau Flatten",
        "flatten_preview_completed": "Preview Flatten selesai",
        "flatten_preflight_started": "Memeriksa preview Flatten",
        "flatten_action_completed": "Menerapkan Flatten",
        "flatten_folder_completed": "Folder Flatten selesai",
        "media_scanning": "Mencari file media",
        "media_preflight_started": "Memperkirakan penghematan",
        "item_started": "Memulai pemrosesan",
        "item_progress": "Mengonversi",
        "item_verifying": "Memverifikasi hasil",
        "item_skipped": "Melewati file",
        "media_archive_started": "Membuat ZIP gambar",
        "media_archive_completed": "ZIP gambar selesai",
        "media_archive_failed": "ZIP gambar gagal",
        "item_completed": "Selesai memproses",
        "item_failed": "Gagal memproses",
        "pindah_starting": "Menyiapkan pemindahan",
        "export_starting": "Menyiapkan organizer export",
    }
    action = labels.get(phase, f"Menjalankan {utility}")
    return f"{action} {item}".strip()


def _has_transfer_telemetry(progress) -> bool:
    return any(
        value is not None
        for value in (
            progress.percent,
            progress.speed_bps,
            progress.eta_seconds,
            progress.transferred_bytes,
        )
    )


class JobLogSnapshot:
    """Bounded raw command output retained with the persistent job history."""

    max_lines = 5_000
    max_characters = 1_000_000

    def __init__(self) -> None:
        self._lines: list[str] = []
        self._characters = 0
        self.truncated = False
        self._lock = threading.RLock()

    def add(self, value: str) -> None:
        with self._lock:
            for raw_line in str(value).splitlines() or [str(value)]:
                line = raw_line.rstrip()
                if not line:
                    continue
                if is_utility_progress_marker_line(line):
                    continue
                if line.startswith("$ "):
                    retained = [
                        existing
                        for existing in self._lines
                        if progress_line_key(existing) is None
                    ]
                    self._lines = retained
                    self._characters = sum(len(existing) + 1 for existing in retained)
                progress_key = progress_line_key(line)
                if progress_key == BAR_ONLY_PROGRESS_KEY and any(
                    _is_named_progress_key(progress_line_key(existing))
                    for existing in self._lines
                ):
                    # TDL emits a descriptive transfer line followed by a
                    # full-width companion bar. Keep the informative line;
                    # retaining both duplicates the same state in the UI.
                    continue
                if progress_key is not None:
                    if _is_named_progress_key(progress_key):
                        retained = [
                            existing
                            for existing in self._lines
                            if progress_line_key(existing) != BAR_ONLY_PROGRESS_KEY
                        ]
                        self._lines = retained
                        self._characters = sum(len(existing) + 1 for existing in retained)
                    # Keep one current bar per transfer instead of filling the
                    # bounded snapshot with identical TDL redraws.
                    for index in range(len(self._lines) - 1, -1, -1):
                        if progress_line_key(self._lines[index]) != progress_key:
                            continue
                        removed = self._lines.pop(index)
                        self._characters -= len(removed) + 1
                        break
                line_size = len(line) + 1
                while self._lines and (
                    len(self._lines) >= self.max_lines
                    or self._characters + line_size > self.max_characters
                ):
                    removed = self._lines.pop(0)
                    self._characters -= len(removed) + 1
                    self.truncated = True
                if line_size > self.max_characters:
                    line = line[-max(1, self.max_characters - 1) :]
                    line_size = len(line) + 1
                    self.truncated = True
                self._lines.append(line)
                self._characters += line_size

    def value(self) -> dict[str, Any]:
        with self._lock:
            return {
                "lines": list(reversed(self._lines)),
                "line_count": len(self._lines),
                "truncated": self.truncated,
                "order": "newest_first",
            }

    def tail_value(
        self,
        *,
        max_lines: int = 300,
        max_characters: int = 131_072,
    ) -> dict[str, Any]:
        with self._lock:
            bounded_lines: list[str] = []
            total_chars = 0
            trimmed = False
            for raw in reversed(self._lines):
                line = raw
                line_size = len(line) + 1
                if not bounded_lines and line_size > max_characters:
                    line = line[-max(1, max_characters - 1) :]
                    bounded_lines.append(line)
                    trimmed = True
                    break
                if len(bounded_lines) >= max_lines or total_chars + line_size > max_characters:
                    trimmed = True
                    break
                bounded_lines.append(line)
                total_chars += line_size
            return {
                "lines": bounded_lines,
                "line_count": len(bounded_lines),
                "truncated": bool(self.truncated or trimmed),
                "order": "newest_first",
            }


class CommandMilestoneRecorder:
    """Persist bounded command results without allowing telemetry to fail work."""

    def __init__(
        self,
        publisher: WorkerEventPublisher,
        job_id: str,
        secrets: list[str],
        before_command: Callable[[], None] | None = None,
    ):
        self.publisher = publisher
        self.job_id = job_id
        self.secrets = secrets
        self.before_command = before_command
        self._counter = 0
        self._lock = threading.Lock()

    def command_started(
        self, command: list[str], log_prefix: str,
        context: dict[str, str] | None = None,
    ) -> str:
        """Create the pending milestone before a subprocess begins work."""
        with self._lock:
            self._counter += 1
            command_id = f"{self.job_id}:command:{self._counter}"
        try:
            self.publisher.emit(
                self.job_id,
                "running",
                "command.started",
                result={
                    "command_id": command_id,
                    "command": sanitize_command(command, self.secrets),
                    "log_prefix": str(log_prefix),
                    "status": "running",
                    **(context or {}),
                },
            )
        except Exception:
            LOGGER.warning(
                "Command start milestone failed for job %s; physical command continues",
                self.job_id,
                exc_info=True,
            )
        return command_id

    def preflight(self) -> None:
        if self.before_command is not None:
            self.before_command()

    def command_completed(
        self,
        command: list[str],
        returncode: int,
        output: str,
        duration_seconds: float,
        log_prefix: str,
        command_id: object | None = None,
        context: dict[str, str] | None = None,
    ) -> None:
        """Complete the pending milestone with bounded, sanitized output."""
        try:
            filtered_output = "\n".join(
                raw_line
                for raw_line in str(output).splitlines()
                if not is_utility_progress_marker_line(raw_line)
            )
            tail, truncated = bounded_output_tail(sanitize_text(filtered_output, self.secrets))
            result = {
                "command": sanitize_command(command, self.secrets),
                "log_prefix": str(log_prefix),
                "returncode": int(returncode),
                "duration_seconds": round(max(0.0, float(duration_seconds)), 3),
                "output_tail": [
                    sanitize_text(line, self.secrets)
                    for line in tail
                ],
                "output_truncated": bool(truncated),
                **(context or {}),
            }
            if command_id is not None:
                result["command_id"] = str(command_id)
            self.publisher.emit(
                self.job_id,
                "running",
                "command.completed",
                result=result,
            )
        except Exception:
            LOGGER.warning(
                "Command milestone failed for job %s; physical command already finished",
                self.job_id,
                exc_info=True,
            )

    def __call__(
        self,
        command: list[str],
        returncode: int,
        output: str,
        duration_seconds: float,
        log_prefix: str,
    ) -> None:
        self.command_completed(
            command,
            returncode,
            output,
            duration_seconds,
            log_prefix,
        )


class ScopedCommandMilestoneRecorder:
    """Add feature identity to an existing command recorder for one callsite."""

    def __init__(self, recorder: CommandMilestoneRecorder, **context: str):
        self.recorder = recorder
        self.job_id = recorder.job_id
        self.context = {
            str(key): str(value)
            for key, value in context.items()
            if str(value).strip()
        }

    def command_started(self, command: list[str], log_prefix: str) -> str:
        return self.recorder.command_started(command, log_prefix, self.context)

    def preflight(self) -> None:
        callback = getattr(self.recorder, "preflight", None)
        if callable(callback):
            callback()

    def command_completed(
        self,
        command: list[str],
        returncode: int,
        output: str,
        duration_seconds: float,
        log_prefix: str,
        command_id: object | None = None,
    ) -> None:
        self.recorder.command_completed(
            command,
            returncode,
            output,
            duration_seconds,
            log_prefix,
            command_id,
            self.context,
        )

    def __call__(
        self,
        command: list[str],
        returncode: int,
        output: str,
        duration_seconds: float,
        log_prefix: str,
    ) -> None:
        self.command_completed(command, returncode, output, duration_seconds, log_prefix)


class JobOwnerCommandCallback:
    """No-op command observer that still binds subprocess ownership to a job."""

    def __init__(self, job_id: str) -> None:
        self.job_id = str(job_id)

    def command_started(self, command: list[str], log_prefix: str) -> None:
        del command, log_prefix
        return None

    def preflight(self) -> None:
        return None

    def command_completed(
        self,
        command: list[str],
        returncode: int,
        output: str,
        duration_seconds: float,
        log_prefix: str,
        command_id: object | None = None,
    ) -> None:
        del command, returncode, output, duration_seconds, log_prefix, command_id


def json_value(value: Any) -> Any:
    if is_dataclass(value):
        return json_value(asdict(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_value(item) for item in value]
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    return str(value)


class WorkerEventPublisher:
    def __init__(self, backend_url: str | Callable[[], str], token: str) -> None:
        self.backend_url = backend_url
        self.token = token
        self._sequences: dict[str, int] = {}
        self._workers: dict[str, str] = {}
        self._audit_callbacks: dict[str, Callable[[str], None]] = {}
        self._lock = threading.RLock()
        self._outbox = None
        self._command_bindings: dict[str, dict[str, Any]] = {}
        self._sender_stop = threading.Event()
        self._sender_ready = threading.Event()
        self._sender_thread: threading.Thread | None = None
        self._last_outbox_warning_at = time.monotonic()

    def _backend_origin(self) -> str:
        return self.backend_url() if callable(self.backend_url) else self.backend_url

    def attach_outbox(self, outbox) -> None:
        """Enable durable event delivery while retaining legacy test adapters."""
        self._outbox = outbox

    @property
    def sender_ready(self) -> bool:
        return bool(
            self._outbox is not None
            and self._sender_ready.is_set()
            and self._sender_thread is not None
            and self._sender_thread.is_alive()
        )

    def start_sender(self) -> None:
        if self.sender_ready:
            return
        if self._outbox is None:
            return
        self._sender_stop.clear()
        self._sender_thread = threading.Thread(
            target=self._send_outbox_loop,
            daemon=True,
            name="worker-event-outbox",
        )
        self._sender_thread.start()

    def stop_sender(self, timeout: float = 5.0) -> None:
        self._sender_stop.set()
        thread = self._sender_thread
        if thread is not None:
            thread.join(timeout=max(0.0, timeout))
        self._sender_ready.clear()

    def bind_command(
        self, job_id: str, command_id: str, attempt: int, dispatch_token: str
    ) -> None:
        with self._lock:
            self._command_bindings[str(job_id)] = {
                "command_id": str(command_id),
                "attempt": int(attempt),
                "dispatch_token": str(dispatch_token),
            }

    def _send_outbox_loop(self) -> None:
        self._sender_ready.set()
        while not self._sender_stop.is_set():
            try:
                item = self._outbox.claim_event()
            except Exception as exc:
                LOGGER.warning("Worker event outbox read failed (%s)", type(exc).__name__)
                self._sender_stop.wait(1.0)
                continue
            if item is None:
                self._log_outbox_backlog()
                self._sender_stop.wait(0.2)
                continue
            self._log_outbox_backlog()
            event_id, job_id, sequence, payload, lease_token = item
            started = time.monotonic()
            try:
                response = request_json(
                    self._backend_origin(),
                    self.token,
                    "POST",
                    f"/internal/v1/jobs/{job_id}/events",
                    payload,
                    timeout=8.0,
                )
                accepted = not (
                    isinstance(response, dict) and response.get("accepted") is False
                )
                reason = "backend_rejected" if not accepted else ""
                acknowledged = self._outbox.acknowledge_event(
                    event_id,
                    lease_token,
                    accepted=accepted,
                    reason=reason,
                )
                self._audit(
                    job_id,
                    "[telemetry] "
                    f"{'delivered' if accepted and acknowledged else 'ignored'} sequence={sequence} "
                    f"duration={time.monotonic() - started:.3f}s",
                )
            except JsonHttpError as exc:
                if exc.status in {404, 409, 410}:
                    drop_reason = "stale_terminal" if exc.status == 409 else "job_not_found"
                    try:
                        acknowledged = self._outbox.acknowledge_event(
                            event_id,
                            lease_token,
                            accepted=False,
                            reason=drop_reason,
                        )
                    except Exception as ack_exc:
                        # A local journal lock must not kill the sole sender
                        # thread. The claim lease will recover this event.
                        LOGGER.warning(
                            "Could not acknowledge stale worker event sequence=%s (%s)",
                            sequence,
                            type(ack_exc).__name__,
                        )
                        self._audit(
                            job_id,
                            f"[telemetry] ack_schedule_failed sequence={sequence} "
                            f"error_type={type(ack_exc).__name__}",
                        )
                        continue
                    self._audit(
                        job_id,
                        f"[telemetry] ignored sequence={sequence} status={exc.status} {drop_reason} "
                        f"claim_current={acknowledged}",
                    )
                else:
                    self._reschedule_outbox_event(
                        event_id,
                        lease_token,
                        job_id,
                        sequence,
                        type(exc).__name__,
                    )
            except Exception as exc:
                self._reschedule_outbox_event(
                    event_id,
                    lease_token,
                    job_id,
                    sequence,
                    type(exc).__name__,
                )

    def _reschedule_outbox_event(
        self,
        event_id: int,
        lease_token: str,
        job_id: str,
        sequence: int,
        error_type: str,
    ) -> None:
        try:
            rescheduled = self._outbox.retry_event(event_id, lease_token, error_type)
            self._audit(
                job_id,
                f"[telemetry] {'retry' if rescheduled else 'retry_skipped'} "
                f"sequence={sequence} error_type={error_type}",
            )
        except Exception as exc:
            # Keep the sender alive. The lease will make this event eligible
            # again even when SQLite could not persist this retry transition.
            LOGGER.warning(
                "Could not reschedule worker event sequence=%s (%s)",
                sequence,
                type(exc).__name__,
            )
            self._audit(
                job_id,
                f"[telemetry] retry_schedule_failed sequence={sequence} "
                f"error_type={type(exc).__name__}",
            )

    def _log_outbox_backlog(self) -> None:
        now = time.monotonic()
        if now - self._last_outbox_warning_at < 60:
            return
        self._last_outbox_warning_at = now
        try:
            stats = self._outbox.event_delivery_stats()
        except Exception as exc:
            LOGGER.warning(
                "Worker event outbox diagnostics unavailable (%s)",
                type(exc).__name__,
            )
            return
        if not (stats["pending"] or stats["sending"]):
            return
        if (
            stats["oldest_age_seconds"] < 30
            and stats["expired_leases"] == 0
            and not stats["last_error_type"]
        ):
            return
        LOGGER.warning(
            "Worker event outbox backlog pending=%s sending=%s expired_leases=%s "
            "oldest_age_seconds=%s retry_count=%s last_error_type=%s",
            stats["pending"],
            stats["sending"],
            stats["expired_leases"],
            stats["oldest_age_seconds"],
            stats["retry_count"],
            stats["last_error_type"] or "none",
        )

    def bind_job_worker(self, job_id: str, worker: str) -> None:
        with self._lock:
            self._workers[str(job_id)] = str(worker)

    def register_audit_callback(
        self, job_id: str, callback: Callable[[str], None]
    ) -> None:
        with self._lock:
            self._audit_callbacks[str(job_id)] = callback

    def unregister_audit_callback(self, job_id: str) -> None:
        with self._lock:
            self._audit_callbacks.pop(str(job_id), None)

    def _audit(self, job_id: str, message: str) -> None:
        with self._lock:
            callback = self._audit_callbacks.get(str(job_id))
        if callback is None:
            return
        try:
            callback(message)
        except Exception:
            # A diagnostic sink must never affect telemetry or physical work.
            LOGGER.debug("Worker telemetry audit callback failed", exc_info=True)

    def emit(
        self,
        job_id: str,
        status: str,
        event_type: str,
        *,
        transient: bool = False,
        progress: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        timeout_seconds: float = 5.0,
        max_attempts: int = 1,
    ) -> None:
        if self._outbox is not None:
            with self._lock:
                worker = self._workers.get(job_id)
                binding = dict(self._command_bindings.get(str(job_id)) or {})
            payload = {
                "status": status,
                "event_type": event_type,
                "sent_at": utc_now().isoformat(),
                "transient": transient,
                "progress": json_value(progress or {}),
                "result": json_value(result) if result is not None else None,
                "error": json_value(error) if error is not None else None,
            }
            if worker:
                payload["worker"] = worker
            payload.update(binding)
            sequence = self._outbox.append_event(
                str(job_id), payload, transient=bool(transient)
            )
            self._audit(
                job_id,
                f"[telemetry] queued sequence={sequence} event={event_type} transient={bool(transient)}",
            )
            return
        with self._lock:
            sequence = self._sequences.get(job_id, 1) + 1
            self._sequences[job_id] = sequence
            worker = self._workers.get(job_id)
        payload = {
            "sequence": sequence,
            "status": status,
            "event_type": event_type,
            "sent_at": utc_now().isoformat(),
            "transient": transient,
            "progress": json_value(progress or {}),
            "result": json_value(result) if result is not None else None,
            "error": json_value(error) if error is not None else None,
        }
        if worker:
            payload["worker"] = worker
        last_error: Exception | None = None
        attempts = max(1, int(max_attempts))
        timeout = max(0.5, float(timeout_seconds))
        started_monotonic = time.monotonic()
        self._audit(
            job_id,
            "[telemetry] send "
            f"sequence={sequence} event={event_type} transient={bool(transient)} "
            f"attempts={attempts} timeout={timeout:g}s",
        )
        for attempt in range(attempts):
            try:
                response = request_json(
                    self._backend_origin(),
                    self.token,
                    "POST",
                    f"/internal/v1/jobs/{job_id}/events",
                    payload,
                    timeout=timeout,
                )
                if isinstance(response, dict) and response.get("accepted") is False:
                    self._audit(
                        job_id,
                        "[telemetry] ignored "
                        f"sequence={sequence} event={event_type} reason=backend_rejected",
                    )
                    return
                self._audit(
                    job_id,
                    "[telemetry] delivered "
                    f"sequence={sequence} event={event_type} "
                    f"duration={time.monotonic() - started_monotonic:.3f}s",
                )
                return
            except Exception as exc:
                if isinstance(exc, JsonHttpError) and exc.status == 409:
                    # A terminate request or a replay can race with the
                    # worker's final event.  The backend's event endpoint is
                    # idempotent; once it has made the job terminal, late
                    # telemetry/final events must not make the worker fail.
                    LOGGER.info(
                        "Ignoring stale event %s for completed job %s",
                        event_type,
                        job_id,
                    )
                    self._audit(
                        job_id,
                        "[telemetry] ignored "
                        f"sequence={sequence} event={event_type} status=409 terminal",
                    )
                    return
                last_error = exc
                status = getattr(exc, "status", None)
                status_text = f" status={status}" if status is not None else ""
                self._audit(
                    job_id,
                    "[telemetry] failed "
                    f"sequence={sequence} event={event_type} attempt={attempt + 1}"
                    f" error_type={type(exc).__name__}{status_text}",
                )
                if attempt + 1 < attempts:
                    time.sleep(0.5 * (attempt + 1))
        assert last_error is not None
        raise last_error

    def emit_recovery_events_once(
        self,
        job_id: str,
        command_id: str,
        *,
        reported_phase: str,
        events: list[dict[str, Any]],
    ) -> bool:
        """Atomically enqueue restart outcomes with their command report fence."""
        append_once = getattr(self._outbox, "append_recovery_events_once", None)
        if not callable(append_once) or not events:
            return False
        selected_job = str(job_id)
        with self._lock:
            worker = self._workers.get(selected_job)
            binding = dict(self._command_bindings.get(selected_job) or {})
        payloads = []
        for event in events:
            payload = {
                "status": str(event["status"]),
                "event_type": str(event["event_type"]),
                "sent_at": utc_now().isoformat(),
                "transient": False,
                "progress": json_value(event.get("progress") or {}),
                "result": json_value(event.get("result")) if event.get("result") is not None else None,
                "error": json_value(event.get("error")) if event.get("error") is not None else None,
                **binding,
            }
            if worker:
                payload["worker"] = worker
            payloads.append(payload)
        sequences = append_once(
            str(command_id),
            selected_job,
            payloads,
            reported_phase=str(reported_phase),
        )
        if sequences is None:
            return False
        for sequence, event in zip(sequences, events):
            self._audit(
                selected_job,
                f"[telemetry] queued sequence={sequence} event={event['event_type']} transient=False",
            )
        return True

    def begin(self, job_id: str, sequence_start: int | None) -> None:
        """Seed event numbering for a reused job ID."""
        if sequence_start is None:
            return
        with self._lock:
            self._sequences[str(job_id)] = max(
                self._sequences.get(str(job_id), 0), int(sequence_start)
            )
        if self._outbox is not None:
            self._outbox.seed_sequence(str(job_id), int(sequence_start))

    def forget(self, job_id: str) -> None:
        with self._lock:
            self._sequences.pop(job_id, None)
            self._workers.pop(job_id, None)
            self._audit_callbacks.pop(job_id, None)
            self._command_bindings.pop(job_id, None)
