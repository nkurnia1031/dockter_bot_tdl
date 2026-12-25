from __future__ import annotations

import csv
import io
import json
import logging
import os
import queue
import shlex
import signal
import subprocess
import threading
import time
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from tme3bot.chat_refs import normalize_tdl_chat_ref
from tme3bot.command_audit import sanitize_text
from tme3bot.media import has_downloadable_media
from tme3bot.tdl_output import (
    CommandProgress,
    clean_tdl_output_line,
    is_nonsemantic_tdl_output_line,
    parse_tdl_progress_line,
    parse_upload_message_id,
)

LOGGER = logging.getLogger(__name__)


def _encode_string_slice_argument(value: str) -> str:
    """Encode one value for TDL's pflag StringSlice options.

    pflag parses StringSlice values as CSV, so an unquoted path containing a
    comma is interpreted as multiple paths even when passed as one argv item.
    """
    output = io.StringIO(newline="")
    csv.writer(output, quoting=csv.QUOTE_ALL, lineterminator="").writerow([value])
    return output.getvalue()


class ProcessStalledError(RuntimeError):
    """Raised when a worker subprocess stops making meaningful progress."""

    def __init__(self, message: str, timeout_seconds: int) -> None:
        self.code = "JOB_STALLED"
        self.timeout_seconds = timeout_seconds
        super().__init__(message)


class TDLCommandError(RuntimeError):
    def __init__(
        self, command: list[str], returncode: int, stdout: str, stderr: str
    ) -> None:
        self.command = command
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        detail = stderr.strip() or stdout.strip() or "unknown error"
        super().__init__(f"TDL command failed ({returncode}): {detail}")


_TDL_WRITE_DENIAL_CODES = (
    "CHAT_WRITE_FORBIDDEN",
    "CHAT_ADMIN_REQUIRED",
    "USER_BANNED_IN_CHANNEL",
    "CHANNEL_PRIVATE",
    "CHAT_RESTRICTED",
    "USER_RESTRICTED",
)
_TDL_SESSION_DENIAL_MARKERS = (
    "NOT AUTHORIZED",
    "PLEASE LOGIN FIRST",
    "AUTH_KEY_UNREGISTERED",
    "AUTH_KEY_INVALID",
    "SESSION_REVOKED",
)
_TDL_ACCESS_DENIAL_CODES = (
    "CHAT_FORBIDDEN",
    "USER_NOT_PARTICIPANT",
    "CHANNEL_INVALID",
)
_TDL_SESSION_DENIAL_MARKERS = (
    "NOT AUTHORIZED",
    "PLEASE LOGIN FIRST",
    "AUTH_KEY_UNREGISTERED",
    "AUTH_KEY_INVALID",
    "SESSION_REVOKED",
)


def tdl_write_denial_code(exc: BaseException) -> str | None:
    """Return a Telegram error code only for an explicit send-permission denial."""
    sources = [str(exc)]
    for name in ("stdout", "stderr"):
        value = getattr(exc, name, None)
        if isinstance(value, str):
            sources.append(value)
    text = "\n".join(sources).upper()
    for code in _TDL_WRITE_DENIAL_CODES:
        if code in text:
            return code
    return None


def tdl_session_denial_code(exc: BaseException) -> str | None:
    """Return a stable code only for explicit TDL authentication failures."""
    sources = [str(exc)]
    for name in ("stdout", "stderr"):
        value = getattr(exc, name, None)
        if isinstance(value, str):
            sources.append(value)
    text = "\n".join(sources).upper()
    if any(marker in text for marker in _TDL_SESSION_DENIAL_MARKERS):
        return "TDL_SESSION_UNAUTHORIZED"
    return None


def tdl_access_denial_code(exc: BaseException) -> str | None:
    """Return a stable code only when TDL explicitly denies chat access."""
    denial = tdl_session_denial_code(exc) or tdl_write_denial_code(exc)
    if denial:
        return denial
    sources = [str(exc)]
    sources.extend(
        value
        for name in ("stdout", "stderr")
        if isinstance((value := getattr(exc, name, None)), str)
    )
    text = "\n".join(sources).upper()
    return next((code for code in _TDL_ACCESS_DENIAL_CODES if code in text), None)


def tdl_upload_no_progress_bytes(exc: BaseException) -> int | None:
    """Return transferred bytes for the TDL upload-progress timeout only."""
    if getattr(exc, "code", None) != "TDL_UPLOAD_NO_PROGRESS":
        return None
    try:
        return max(0, int(getattr(exc, "transferred_bytes", 0) or 0))
    except (TypeError, ValueError):
        return 0


def tdl_session_denial_code(exc: BaseException) -> str | None:
    """Return a stable code only for explicit TDL authentication failures."""
    sources = [str(exc)]
    for name in ("stdout", "stderr"):
        value = getattr(exc, name, None)
        if isinstance(value, str):
            sources.append(value)
    text = "\n".join(sources).upper()
    if any(marker in text for marker in _TDL_SESSION_DENIAL_MARKERS):
        return "TDL_SESSION_UNAUTHORIZED"
    return None


def pause_process_group(process: subprocess.Popen[Any]) -> bool:
    if process.poll() is not None or os.name == "nt":  # pragma: no cover - workers run on Linux
        return False
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGSTOP)
        return True
    except (OSError, ProcessLookupError):
        return False


def resume_process_group(process: subprocess.Popen[Any]) -> bool:
    if process.poll() is not None or os.name == "nt":  # pragma: no cover - workers run on Linux
        return False
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGCONT)
        return True
    except (OSError, ProcessLookupError):
        return False


class TDLStalledError(TDLCommandError):
    """Raised when a TDL subprocess stops making semantic progress."""

    def __init__(
        self,
        command: list[str],
        returncode: int,
        stdout: str,
        stderr: str,
        timeout_seconds: int,
    ) -> None:
        self.code = "JOB_STALLED"
        self.timeout_seconds = timeout_seconds
        super().__init__(command, returncode, stdout, stderr)
        self.args = (
            f"TDL command stalled for {timeout_seconds}s: {' '.join(command)}",
        )


class TDLTransferStalledError(TDLCommandError):
    """Raised when an upload stops increasing its transferred byte count."""

    def __init__(
        self,
        command: list[str],
        returncode: int,
        stdout: str,
        stderr: str,
        timeout_seconds: int,
        transferred_bytes: int,
    ) -> None:
        self.code = "TDL_UPLOAD_NO_PROGRESS"
        self.timeout_seconds = timeout_seconds
        self.transferred_bytes = max(0, int(transferred_bytes))
        super().__init__(command, returncode, stdout, stderr)
        self.args = (f"TDL upload made no byte progress for {timeout_seconds}s",)


class TDLDataError(RuntimeError):
    """Raised when TDL returns unusable or malformed export data."""


@dataclass
class ExportResult:
    export_path: Path
    messages: list[dict[str, Any]]
    exported_count: int
    max_message_id: int | None
    has_media: bool
    peer_id: int | None = None


@dataclass(frozen=True)
class StorageHistoryExport:
    channel_id: int
    peer_id: int
    messages: list[dict[str, Any]]
    latest_message_id: int
    history_complete: bool
    coverage: dict[str, Any]
    confirmed_missing_message_ids: list[int]
    verification_failed_message_ids: list[int]


@dataclass
class UploadResult:
    message_id: int | None
    output: str


ProgressCallback = Callable[[CommandProgress], None]
OutputCallback = Callable[[str], None]
RawOutputCallback = Callable[[dict[str, Any]], None]
OutputFilter = Callable[[str], bool]
CommandCallback = Callable[[list[str], int, str, float, str], None]


def notify_command_started(
    callback: CommandCallback | None,
    command: list[str],
    log_prefix: str,
) -> object | None:
    """Notify an observer without making telemetry a process dependency.

    New observers may expose ``command_started`` and return an opaque command
    id which is passed back to ``notify_command_completed``.  The callable
    callback form remains supported for older integrations.
    """
    if callback is None:
        return None
    observer = getattr(callback, "command_started", None)
    declared = getattr(type(callback), "command_started", None)
    if callable(observer) and callable(declared):
        try:
            return observer(command, log_prefix)
        except Exception:
            LOGGER.warning("Command start callback failed for %s", log_prefix, exc_info=True)
            return None
    return None


def preflight_command(callback: CommandCallback | None) -> None:
    """Run an optional cancellation/pause checkpoint before spawning a process."""
    preflight = getattr(callback, "preflight", None)
    declared = getattr(type(callback), "preflight", None) if callback is not None else None
    if callable(preflight) and callable(declared):
        preflight()


def notify_command_completed(
    callback: CommandCallback | None,
    command: list[str],
    returncode: int,
    output: str,
    duration_seconds: float,
    log_prefix: str,
    command_id: object | None = None,
) -> None:
    """Notify completion, supporting both new and legacy command observers."""
    if callback is None:
        return
    observer = getattr(callback, "command_completed", None)
    declared = getattr(type(callback), "command_completed", None)
    try:
        if callable(observer) and callable(declared):
            observer(
                command,
                returncode,
                output,
                duration_seconds,
                log_prefix,
                command_id,
            )
        else:
            callback(command, returncode, output, duration_seconds, log_prefix)
    except Exception:
        LOGGER.warning("Command callback failed for %s", log_prefix, exc_info=True)


class SubprocessRunner:
    def __init__(self, *, clock: Any = time) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._pause_condition = threading.Condition(self._lock)
        self._pause_requested = False
        self._paused = False
        self._pause_owner: str | None = None
        self._current_process: subprocess.Popen[bytes] | None = None
        self._current_command: list[str] | None = None
        self._current_owner: str | None = None
        self._cancelled_owner: str | None = None
        self._last_output_at: float | None = None
        self._last_progress_signature: tuple[Any, ...] | None = None
        self._last_transfer_progress_at: float | None = None
        self._last_transferred_bytes = 0
        self._transferred_by_item: dict[str, int] = {}

    def _reset_transfer_tracking(self, started_monotonic: float | None = None) -> None:
        now = self._clock.monotonic() if started_monotonic is None else started_monotonic
        with self._lock:
            self._last_transfer_progress_at = now
            self._last_transferred_bytes = 0
            self._transferred_by_item = {}

    def _record_transfer_progress(self, progress: CommandProgress) -> None:
        line_lower = progress.line.lower()
        is_terminal = "... done!" in line_lower or "... skip" in line_lower
        item_key = (
            f"msg:{progress.message_id}"
            if progress.message_id is not None
            else (f"file:{progress.file_name}" if progress.file_name else "__default__")
        )
        transferred_bytes = progress.transferred_bytes
        if transferred_bytes is None and progress.line.startswith("{"):
            try:
                raw_obj = json.loads(progress.line)
            except (TypeError, ValueError):
                raw_obj = None
            if isinstance(raw_obj, dict) and isinstance(raw_obj.get("stats"), dict):
                stats = raw_obj["stats"]
                raw_bytes = stats.get("bytes")
                active_list = stats.get("transferring")
                if (
                    isinstance(active_list, list)
                    and active_list
                    and isinstance(active_list[0], dict)
                ):
                    active_name = str(active_list[0].get("name") or "").strip()
                    if active_name:
                        item_key = f"rclone:{active_name}"
                    if active_list[0].get("bytes") is not None:
                        raw_bytes = active_list[0].get("bytes")
                elif item_key == "__default__":
                    item_key = "rclone:__global__"
                if isinstance(raw_bytes, (int, float)) and not isinstance(raw_bytes, bool):
                    transferred_bytes = max(0, int(raw_bytes))
        with self._lock:
            if is_terminal:
                if transferred_bytes is not None:
                    prev = self._transferred_by_item.get(item_key, -1)
                    if transferred_bytes > prev:
                        self._transferred_by_item[item_key] = transferred_bytes
                    if transferred_bytes > self._last_transferred_bytes:
                        self._last_transferred_bytes = transferred_bytes
                self._last_transfer_progress_at = self._clock.monotonic()
                return
            if transferred_bytes is None:
                return
            prev = self._transferred_by_item.get(item_key, -1)
            if transferred_bytes > prev:
                self._transferred_by_item[item_key] = transferred_bytes
                if transferred_bytes > self._last_transferred_bytes:
                    self._last_transferred_bytes = transferred_bytes
                # Only count positive byte advancement (or advancement beyond an
                # initial 0 B registration) so a file stuck at 0 B cannot keep
                # resetting the stall timer while other files are stalled.
                if transferred_bytes > 0 or prev >= 0:
                    self._last_transfer_progress_at = self._clock.monotonic()

    @staticmethod
    def _emit_raw_output(
        callback: RawOutputCallback | None, event: dict[str, Any]
    ) -> None:
        if callback is None:
            return
        try:
            callback(event)
        except Exception:
            LOGGER.warning("Raw subprocess log callback failed", exc_info=True)

    def run(
        self,
        command: list[str],
        env: dict[str, str] | None = None,
        log_prefix: str = "tdl",
        stall_timeout_seconds: int = 0,
        progress_callback: ProgressCallback | None = None,
        output_callback: OutputCallback | None = None,
        raw_output_callback: RawOutputCallback | None = None,
        command_callback: CommandCallback | None = None,
        process_started_callback: Callable[[], None] | None = None,
        quiet_output: bool = False,
        output_filter: OutputFilter | None = None,
        transfer_stall_timeout_seconds: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        command_owner = str(getattr(command_callback, "job_id", "") or "") or None
        with self._pause_condition:
            while self._pause_requested and self._pause_owner in {None, command_owner}:
                self._pause_condition.wait(timeout=1.0)
        process_command = prepare_subprocess_command(command, env)
        self._emit_raw_output(
            raw_output_callback,
            {
                "type": "command",
                "stream": "system",
                "text": shlex.join(command),
            },
        )
        if not quiet_output:
            if process_command == command:
                LOGGER.info("%s start: %s", log_prefix, " ".join(command))
            else:
                LOGGER.info("%s start via pseudo-tty: %s", log_prefix, " ".join(command))
        if output_callback is not None:
            output_callback(f"$ {' '.join(command)}")
        started_at = time.time()
        started_monotonic = self._clock.monotonic()
        output_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        stalled = False
        transfer_stalled = False
        transfer_bytes_at_exit = 0

        try:
            # Cancellation uses the same lock to inspect/interrupt the active
            # process. Keep the final cooperative check, spawn, and owner
            # registration atomic with respect to that interrupt so a cancel
            # cannot slip into the Popen-to-registration gap.
            with self._lock:
                preflight_command(command_callback)
                if self._pause_requested and self._pause_owner not in {None, command_owner}:
                    # A late pause for a previously cancelled job must not
                    # leave this shared lane carrying stale pause state.
                    self._pause_requested = False
                    self._paused = False
                    self._pause_owner = None
                    self._pause_condition.notify_all()
                process = subprocess.Popen(
                    process_command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=False,
                    bufsize=0,
                    env=env,
                    start_new_session=os.name != "nt",
                )
                if self._cancelled_owner != command_owner:
                    self._cancelled_owner = None
                self._current_process = process
                self._current_command = command
                self._current_owner = command_owner
                self._last_output_at = started_at
                self._last_progress_signature = None
                self._reset_transfer_tracking(started_monotonic)
        except OSError as exc:
            self._emit_raw_output(
                raw_output_callback,
                {
                    "type": "error",
                    "stream": "stderr",
                    "text": str(exc),
                    "exit_code": -1,
                },
            )
            if command_callback is not None:
                notify_command_completed(
                    command_callback,
                    command,
                    -1,
                    str(exc),
                    max(0.0, self._clock.monotonic() - started_monotonic),
                    log_prefix,
                )
            raise TDLCommandError(command, -1, "", str(exc)) from exc

        if process_started_callback is not None:
            try:
                process_started_callback()
            except Exception:
                LOGGER.warning("Process-start callback failed for %s", log_prefix, exc_info=True)
        command_id = notify_command_started(command_callback, command, log_prefix)

        stdout_thread = threading.Thread(
            target=self._read_stream,
            args=(process.stdout, "stdout", output_queue),
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=self._read_stream,
            args=(process.stderr, "stderr", output_queue),
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()

        try:
            while process.poll() is None:
                self._drain_output(
                    output_queue,
                    stdout_lines,
                    stderr_lines,
                    log_prefix,
                    progress_callback,
                    output_callback,
                    raw_output_callback,
                    output_filter,
                    quiet_output=quiet_output,
                    max_duration_seconds=0.5,
                )
                if stall_timeout_seconds > 0 and self._is_stalled(
                    stall_timeout_seconds
                ):
                    LOGGER.error(
                        "%s stalled for %ss; terminating process",
                        log_prefix,
                        stall_timeout_seconds,
                    )
                    self._terminate_process(process)
                    stalled = True
                    break
                if (
                    transfer_stall_timeout_seconds > 0
                    and self._is_transfer_stalled(transfer_stall_timeout_seconds)
                ):
                    LOGGER.error(
                        "%s transfer made no byte progress for %ss; terminating process",
                        log_prefix,
                        transfer_stall_timeout_seconds,
                    )
                    self._terminate_process(process)
                    transfer_stalled = True
                    break
                self._clock.sleep(0.2)

            stdout_thread.join(timeout=2)
            stderr_thread.join(timeout=2)
            self._drain_output(
                output_queue,
                stdout_lines,
                stderr_lines,
                log_prefix,
                progress_callback,
                output_callback,
                raw_output_callback,
                output_filter,
                quiet_output=quiet_output,
                emit_progress=not (stalled or transfer_stalled),
            )
            returncode = process.poll()
            if returncode is None:
                returncode = process.wait(timeout=5)
        finally:
            with self._lock:
                if self._current_process is process:
                    transfer_bytes_at_exit = self._last_transferred_bytes
                    self._current_process = None
                    self._current_command = None
                    self._current_owner = None
                    self._last_output_at = None
                    self._last_progress_signature = None
                    self._last_transfer_progress_at = None
                    self._last_transferred_bytes = 0
                    self._transferred_by_item = {}
                    self._paused = False
                    self._pause_requested = False
                    self._pause_owner = None
                    self._pause_condition.notify_all()

        stdout = "".join(stdout_lines)
        stderr = "".join(stderr_lines)
        if returncode != 0:
            self._log_failure_output(
                log_prefix, returncode, stdout, stderr, quiet_output=quiet_output
            )
        LOGGER.info("%s finished with exit code %s", log_prefix, returncode)
        self._emit_raw_output(
            raw_output_callback,
            {
                "type": "exit",
                "stream": "system",
                "text": f"process exited with code {returncode}",
                "exit_code": int(returncode),
            },
        )
        if output_callback is not None:
            output_callback(f"[process exited with code {returncode}]")
        if command_callback is not None:
            notify_command_completed(
                command_callback,
                command,
                int(returncode),
                f"{stdout}\n{stderr}",
                max(0.0, self._clock.monotonic() - started_monotonic),
                log_prefix,
                command_id,
            )
        if transfer_stalled:
            raise TDLTransferStalledError(
                command,
                returncode,
                stdout,
                stderr,
                transfer_stall_timeout_seconds,
                transfer_bytes_at_exit,
            )
        if stalled:
            raise TDLStalledError(
                command,
                returncode,
                stdout,
                stderr,
                stall_timeout_seconds,
            )
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    def cancel_current(self) -> bool:
        return self.interrupt_current()

    def pause_current(self, owner_job_id: str | None = None) -> bool:
        with self._pause_condition:
            owner = str(owner_job_id) if owner_job_id is not None else None
            process = self._current_process
            effective_owner = owner or self._current_owner
            if effective_owner is not None and effective_owner == self._cancelled_owner:
                return False
            if process is not None and owner is not None and self._current_owner != owner:
                return False
            self._pause_requested = True
            self._pause_owner = owner
            if process is None or process.poll() is not None:
                return True
            try:
                if os.name == "nt":  # pragma: no cover - production workers run on Linux
                    return False
                os.killpg(os.getpgid(process.pid), signal.SIGSTOP)
                self._paused = True
                return True
            except (OSError, ProcessLookupError):
                return False

    def resume_current(self, owner_job_id: str | None = None) -> bool:
        with self._pause_condition:
            process = self._current_process
            owner = str(owner_job_id) if owner_job_id is not None else None
            effective_owner = owner or self._current_owner
            if effective_owner is not None and effective_owner == self._cancelled_owner:
                return False
            if owner is not None and self._pause_owner not in {None, owner}:
                return False
            if process is not None and owner is not None and self._current_owner != owner:
                return False
            resumed = process is None or process.poll() is not None
            if process is not None and process.poll() is None and self._paused:
                try:
                    if os.name == "nt":  # pragma: no cover - production workers run on Linux
                        return False
                    os.killpg(os.getpgid(process.pid), signal.SIGCONT)
                    resumed = True
                except (OSError, ProcessLookupError):
                    resumed = False
            self._paused = False
            self._pause_requested = False
            self._pause_owner = None
            if process is not None:
                self._last_output_at = time.time()
                self._last_transfer_progress_at = self._clock.monotonic()
            self._pause_condition.notify_all()
            return resumed

    def interrupt_current(self, owner_job_id: str | None = None) -> bool:
        with self._pause_condition:
            process = self._current_process
            command = self._current_command
            current_owner = self._current_owner
            requested_owner = str(owner_job_id) if owner_job_id is not None else None
            if (
                requested_owner is not None
                and current_owner is not None
                and current_owner != requested_owner
            ):
                return False
            owner = requested_owner or current_owner
            if owner is not None:
                self._cancelled_owner = owner
                if self._pause_owner in {None, owner}:
                    self._pause_requested = False
                    self._paused = False
                    self._pause_owner = None
                    self._pause_condition.notify_all()
        if process is None or process.poll() is not None:
            return False

        LOGGER.warning("Interrupting running TDL command: %s", " ".join(command or []))
        self._interrupt_process(process)
        return True

    @staticmethod
    def _interrupt_process(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        if os.name != "nt":
            try:
                # SIGINT remains pending for a SIGSTOPped process. Resume it
                # first so the graceful interrupt can be handled immediately.
                os.killpg(os.getpgid(process.pid), signal.SIGCONT)
                os.killpg(os.getpgid(process.pid), signal.SIGINT)
            except ProcessLookupError:
                return
        else:  # pragma: no cover - production workers run on Linux
            process.send_signal(signal.CTRL_BREAK_EVENT)
        try:
            process.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            SubprocessRunner._terminate_process(process)

    @staticmethod
    def _read_stream(
        stream: Any,
        stream_name: str,
        output_queue: queue.Queue[tuple[str, str]],
    ) -> None:
        if stream is None:
            return
        try:
            for raw_line in iter(stream.readline, b""):
                output_queue.put(
                    (stream_name, decode_process_output(raw_line))
                )
        except Exception as exc:  # pragma: no cover - defensive pipe reader guard
            output_queue.put(
                (
                    "stderr",
                    f"tdl {stream_name} reader failed: {exc!r}\n",
                )
            )
        finally:
            stream.close()

    def _drain_output(
        self,
        output_queue: queue.Queue[tuple[str, str]],
        stdout_lines: list[str],
        stderr_lines: list[str],
        log_prefix: str,
        progress_callback: ProgressCallback | None,
        output_callback: OutputCallback | None,
        raw_output_callback: RawOutputCallback | None,
        output_filter: OutputFilter | None,
        *,
        quiet_output: bool = False,
        max_duration_seconds: float | None = None,
        emit_progress: bool = True,
    ) -> None:
        drain_started = self._clock.monotonic()
        pending_progress: CommandProgress | None = None

        def _flush_progress(item: CommandProgress) -> None:
            if not emit_progress or progress_callback is None:
                return
            try:
                progress_callback(item)
            except Exception:  # pragma: no cover - progress UI should never kill tdl
                LOGGER.exception("Progress callback failed")

        try:
            while True:
                try:
                    stream_name, line = output_queue.get_nowait()
                except queue.Empty:
                    return

                has_backlog = not output_queue.empty()
                self._emit_raw_output(
                    raw_output_callback,
                    {
                        "type": "output",
                        "stream": stream_name,
                        "text": line,
                    },
                )

                clean_line = clean_tdl_output_line(line)
                if not clean_line:
                    continue

                if output_callback is not None and not quiet_output:
                    output_callback(clean_line)

                if output_filter is not None:
                    try:
                        if not output_filter(clean_line):
                            continue
                    except Exception:
                        LOGGER.exception(
                            "Output filter failed; retaining subprocess line"
                        )

                target_lines = stderr_lines if stream_name == "stderr" else stdout_lines
                target_lines.append(clean_line + "\n")
                if quiet_output:
                    continue
                if is_nonsemantic_tdl_output_line(clean_line):
                    LOGGER.debug(
                        "%s %s skipped nonsemantic tdl line | %s",
                        log_prefix,
                        stream_name,
                        sanitize_text(clean_line),
                    )
                    continue

                progress = parse_tdl_progress_line(clean_line, stream_name)
                signature = self._progress_signature(progress)
                with self._lock:
                    if signature != self._last_progress_signature:
                        self._last_progress_signature = signature
                        self._last_output_at = progress.updated_at

                self._record_transfer_progress(progress)

                line_lower = clean_line.lower()
                is_terminal = "... done!" in line_lower or "... skip" in line_lower
                if is_terminal or not has_backlog:
                    pending_progress = None
                    _flush_progress(progress)
                else:
                    # Coalesce intermediate progress callbacks while draining a burst
                    # so slow HTTP progress reporters cannot starve the stall watchdog.
                    pending_progress = progress

                if stream_name == "stderr":
                    LOGGER.warning("%s stderr | %s", log_prefix, sanitize_text(clean_line))
                elif is_terminal or not has_backlog:
                    LOGGER.info("%s stdout | %s", log_prefix, sanitize_text(clean_line))

                if (
                    max_duration_seconds is not None
                    and self._clock.monotonic() - drain_started >= max_duration_seconds
                ):
                    return
        finally:
            if pending_progress is not None:
                _flush_progress(pending_progress)

    @staticmethod
    def _log_failure_output(
        log_prefix: str,
        returncode: int,
        stdout: str,
        stderr: str,
        *,
        quiet_output: bool = False,
    ) -> None:
        if quiet_output:
            LOGGER.error("%s failed with exit code %s", log_prefix, returncode)
            return
        LOGGER.error(
            "%s failed with exit code %s; complete captured output follows",
            log_prefix,
            returncode,
        )
        for stream_name, output in (("stdout", stdout), ("stderr", stderr)):
            lines = output.rstrip("\n").splitlines() or ["<empty>"]
            for index, line in enumerate(lines, start=1):
                LOGGER.error(
                    "%s failure %s[%s] | %s",
                    log_prefix,
                    stream_name,
                    index,
                    sanitize_text(line),
                )

    def _is_stalled(self, stall_timeout_seconds: int) -> bool:
        with self._lock:
            last_output_at = self._last_output_at
            paused = self._paused
        if paused:
            return False
        if last_output_at is None:
            return False
        return time.time() - last_output_at > stall_timeout_seconds

    def _is_transfer_stalled(self, timeout_seconds: int) -> bool:
        with self._lock:
            last_progress_at = self._last_transfer_progress_at
            paused = self._paused
        if paused or last_progress_at is None:
            return False
        return self._clock.monotonic() - last_progress_at > timeout_seconds

    @staticmethod
    def _terminate_process(process: subprocess.Popen[bytes]) -> None:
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
            process.wait(timeout=15)
            return
        except subprocess.TimeoutExpired:
            if os.name != "nt":
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except ProcessLookupError:
                    return
            else:  # pragma: no cover - production workers run on Linux
                process.kill()
            process.wait(timeout=15)

    @staticmethod
    def _progress_signature(progress: CommandProgress) -> tuple[Any, ...]:
        values = (
            progress.message_id,
            progress.fraction_current,
            progress.fraction_total,
            progress.percent,
            progress.transferred_bytes,
            progress.file_name,
        )
        if any(value is not None for value in values):
            return ("progress", *values)
        return ("line", progress.line)


def prepare_subprocess_command(
    command: list[str], env: dict[str, str] | None
) -> list[str]:
    if os.name == "nt":
        return command

    effective_env = env or os.environ
    force_pty = effective_env.get("TDL_FORCE_PTY", "1").strip().lower()
    if force_pty in {"0", "false", "no", "off"}:
        return command

    columns = parse_terminal_size(
        effective_env.get("TDL_TERMINAL_COLUMNS"), default=300, minimum=120
    )
    rows = parse_terminal_size(
        effective_env.get("TDL_TERMINAL_ROWS"), default=40, minimum=20
    )
    shell_command = f"stty cols {columns} rows {rows}; exec {shlex.join(command)}"
    return ["script", "-q", "-e", "-c", shell_command, "/dev/null"]


def decode_process_output(raw_line: bytes | str) -> str:
    if isinstance(raw_line, str):
        return raw_line
    return raw_line.decode("utf-8", errors="backslashreplace")


def parse_terminal_size(value: str | None, default: int, minimum: int) -> int:
    try:
        parsed = int(str(value or "").strip())
    except ValueError:
        parsed = default
    return max(parsed, minimum)


def _normalize_upload_caption(value: str) -> str:
    return " ".join(str(value).split()).strip().casefold()


def _message_contains_caption(message: dict[str, Any], normalized_caption: str) -> bool:
    """Match captions across the different JSON shapes emitted by TDL."""
    if not normalized_caption:
        return False

    def visit(value: Any) -> bool:
        if isinstance(value, str):
            return normalized_caption in _normalize_upload_caption(value)
        if isinstance(value, dict):
            return any(visit(item) for item in value.values())
        if isinstance(value, list):
            return any(visit(item) for item in value)
        return False

    return visit(message)


def _timestamp_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return float(text)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


class TDLClient:
    def __init__(
        self,
        storage_root: Path,
        namespace: str,
        runner: SubprocessRunner | None = None,
        debug: bool = False,
        home: Path | None = None,
        log_prefix: str = "tdl",
        stall_timeout_seconds: int = 0,
        upload_progress_stall_timeout_seconds: int = 0,
        progress_callback: ProgressCallback | None = None,
        output_callback: OutputCallback | None = None,
        raw_output_callback: RawOutputCallback | None = None,
        command_callback: CommandCallback | None = None,
    ) -> None:
        self.storage_root = storage_root
        self.namespace = namespace
        self.runner = runner or SubprocessRunner()
        self.debug = debug
        self.home = home
        self.log_prefix = log_prefix
        self.stall_timeout_seconds = stall_timeout_seconds
        self.upload_progress_stall_timeout_seconds = max(
            0, int(upload_progress_stall_timeout_seconds)
        )
        self.progress_callback = progress_callback
        self.output_callback = output_callback
        self.raw_output_callback = raw_output_callback
        self.command_callback = command_callback

    def interrupt_current(self, owner_job_id: str | None = None) -> bool:
        """Interrupt this client's currently running TDL subprocess, if any."""
        interrupt = getattr(self.runner, "interrupt_current", None)
        if not callable(interrupt):
            return False
        return bool(interrupt(owner_job_id) if owner_job_id is not None else interrupt())

    def export_messages(
        self,
        chat_ref: str,
        start_id: int,
        export_path: Path,
        *,
        with_content: bool = False,
        last_count: int | None = None,
        end_id: int | None = None,
        raw: bool = False,
        all_messages: bool = False,
    ) -> ExportResult:
        export_path.parent.mkdir(parents=True, exist_ok=True)

        export_args = ["chat", "export", "-c", chat_ref]
        if last_count is not None:
            export_args.extend(["-T", "last", "-i", str(max(1, last_count))])
        else:
            end = 999999999 if end_id is None else max(start_id, int(end_id))
            export_args.extend(["-T", "id", "-i", f"{start_id},{end}"])
        export_args.extend(["-o", str(export_path)])
        if with_content:
            export_args.append("--with-content")
        if raw:
            export_args.append("--raw")
        if all_messages:
            export_args.append("--all")
        return self._export_messages(
            export_path, export_args, require_content=with_content, require_peer_id=raw
        )

    def export_all_messages(
        self,
        chat_ref: str,
        export_path: Path,
        *,
        with_content: bool = False,
        raw: bool = False,
        all_messages: bool = False,
    ) -> ExportResult:
        """Export every message without applying a time, ID, or count bound."""
        export_path = Path(export_path)
        export_path.parent.mkdir(parents=True, exist_ok=True)
        export_args = ["chat", "export", "-c", chat_ref, "-o", str(export_path)]
        if with_content:
            export_args.append("--with-content")
        if raw:
            export_args.append("--raw")
        if all_messages:
            export_args.append("--all")
        return self._export_messages(
            export_path,
            export_args,
            require_content=with_content,
            require_peer_id=raw,
        )

    @staticmethod
    def _expected_channel_peer_id(channel_id: int) -> int:
        value = str(int(channel_id))
        if value.startswith("-100") and value[4:].isdigit():
            return int(value[4:])
        if value.isdigit():
            return int(value)
        raise ValueError("Storage channel ID must be numeric")

    @staticmethod
    def _strict_export_message_ids(messages: list[dict[str, Any]]) -> list[int]:
        ids: list[int] = []
        seen: set[int] = set()
        for message in messages:
            value = message.get("id")
            if isinstance(value, bool) or not isinstance(value, int) or value < 1 or value in seen:
                raise TDLDataError("TDL export has invalid or duplicate message IDs.")
            seen.add(value)
            ids.append(value)
        return ids

    def export_storage_history(
        self,
        chat_ref: str,
        export_path: Path,
        *,
        expected_channel_id: int,
        candidate_message_ids: list[int] | None = None,
        verification_callback: Callable[[int, int, int], None] | None = None,
    ) -> StorageHistoryExport:
        """Export the entire channel in one unbounded TDL command.

        Stable last-message reads bracket the unbounded export. Existing
        catalog IDs absent from that result are re-exported as exact ID ranges;
        only successful, valid lookups returning no message confirm absence.
        No media bytes are downloaded.
        """
        expected_peer_id = self._expected_channel_peer_id(expected_channel_id)
        export_path = Path(export_path)
        export_path.parent.mkdir(parents=True, exist_ok=True)
        candidates: list[int] = []
        seen_candidates: set[int] = set()
        for raw_id in candidate_message_ids or []:
            if isinstance(raw_id, bool):
                raise TDLDataError("Storage sync candidate message ID is invalid.")
            message_id = int(raw_id)
            if message_id < 1 or message_id in seen_candidates:
                raise TDLDataError("Storage sync candidate message IDs must be unique and positive.")
            seen_candidates.add(message_id)
            candidates.append(message_id)
        latest_path = export_path.with_name(f"{export_path.stem}-latest-before.json")
        before = self.export_messages(
            chat_ref, 1, latest_path, with_content=True, last_count=1,
            raw=True, all_messages=True,
        )
        if before.peer_id != expected_peer_id:
            raise TDLDataError("TDL export peer does not match configured Storage channel.")
        before_ids = self._strict_export_message_ids(before.messages)
        if len(before_ids) > 1:
            raise TDLDataError("TDL latest-message export returned an invalid message count.")
        latest_before = max(before_ids, default=0)

        history = self.export_all_messages(
            chat_ref,
            export_path,
            with_content=True,
            raw=True,
            all_messages=True,
        )
        if history.peer_id != expected_peer_id:
            raise TDLDataError("TDL export peer does not match configured Storage channel.")
        message_ids = self._strict_export_message_ids(history.messages)
        if any(message_id > latest_before for message_id in message_ids):
            raise TDLDataError("TDL all-message export exceeded its observed high-water mark.")
        range_max = max(message_ids, default=0)

        messages_by_id = {
            message_id: message
            for message_id, message in zip(message_ids, history.messages)
        }
        confirmed_missing: list[int] = []
        verification_failed: list[int] = []
        missing_candidates = [
            message_id for message_id in candidates if message_id not in messages_by_id
        ]
        for index, message_id in enumerate(missing_candidates, start=1):
            if verification_callback is not None:
                verification_callback(index, len(missing_candidates), message_id)
            verification_path = export_path.with_name(
                f"{export_path.stem}-verify-{message_id}{export_path.suffix}"
            )
            try:
                verified = self.export_messages(
                    chat_ref,
                    message_id,
                    verification_path,
                    with_content=True,
                    end_id=message_id,
                    raw=True,
                    all_messages=True,
                )
                if verified.peer_id != expected_peer_id:
                    raise TDLDataError(
                        "TDL targeted export peer does not match configured Storage channel."
                    )
                verified_ids = self._strict_export_message_ids(verified.messages)
                if any(verified_id != message_id for verified_id in verified_ids):
                    raise TDLDataError("TDL targeted export returned an unexpected message ID.")
                if verified_ids:
                    messages_by_id[message_id] = verified.messages[verified_ids.index(message_id)]
                else:
                    confirmed_missing.append(message_id)
            except (TDLCommandError, OSError, TDLDataError):
                # A failed or malformed lookup is not proof of absence.
                verification_failed.append(message_id)

        latest_after = -1
        try:
            after = self.export_messages(
                chat_ref, 1, export_path.with_name(f"{export_path.stem}-latest-after.json"),
                with_content=True, last_count=1, raw=True, all_messages=True,
            )
            if after.peer_id != expected_peer_id:
                raise TDLDataError("TDL export peer does not match configured Storage channel.")
            after_ids = self._strict_export_message_ids(after.messages)
            if len(after_ids) > 1:
                raise TDLDataError("TDL latest-message export returned an invalid message count.")
            latest_after = max(after_ids, default=0)
        except (TDLCommandError, OSError):
            # The all-message export remains useful, but an unavailable end marker
            # cannot authorize permanent deletion of missing catalog rows.
            latest_after = -1

        high_water_matches = bool(
            latest_before == latest_after == range_max
            and (latest_before == 0 or range_max == latest_before)
        )
        # TDL's JSON export has no page/count receipt. A successful unbounded
        # command plus a matching final ID cannot prove that an interior page
        # was not skipped, so it must not authorize deleting absent catalog rows.
        pagination_verified = latest_before == 0 and high_water_matches
        history_complete = high_water_matches and pagination_verified
        return StorageHistoryExport(
            channel_id=int(expected_channel_id),
            peer_id=expected_peer_id,
            messages=[messages_by_id[message_id] for message_id in sorted(messages_by_id)],
            latest_message_id=latest_before,
            history_complete=history_complete,
            coverage={
                "strategy": "tdl_unbounded_export_v1",
                "export_mode": "all_messages",
                "range_max_id": range_max,
                "latest_before_id": latest_before,
                "latest_after_id": latest_after,
                "export_succeeded": True,
                "iterator_completed": True,
                "high_water_matches": high_water_matches,
                "pagination_verified": pagination_verified,
                "targeted_candidate_count": len(candidates),
                "targeted_missing_count": len(confirmed_missing),
                "targeted_failure_count": len(verification_failed),
                "complete": history_complete,
            },
            confirmed_missing_message_ids=confirmed_missing,
            verification_failed_message_ids=verification_failed,
        )

    def export_messages_by_time(
        self,
        chat_ref: str,
        start_timestamp: int,
        end_timestamp: int,
        export_path: Path,
        *,
        with_content: bool = True,
    ) -> ExportResult:
        """Export a chat in a Unix-time range, including message filenames.

        Storage upload reconciliation uses this read-only export to compare
        filenames with the upload job's time range. A successful but
        structurally incomplete export must not make an ambiguous file retryable.
        """
        try:
            start = int(start_timestamp)
            end = int(end_timestamp)
        except (TypeError, ValueError):
            raise ValueError("TDL export timestamps must be integers") from None
        if start < 0 or end < start:
            raise ValueError("TDL export time range is invalid")
        if not with_content:
            raise ValueError("Time-range reconciliation exports require message content")
        export_args = [
            "chat", "export", "-c", chat_ref,
            "-T", "time", "-i", f"{start},{end}",
            "-o", str(export_path), "--with-content",
        ]
        return self._export_messages(export_path, export_args, require_content=True)

    def export_messages_by_time_raw(
        self,
        chat_ref: str,
        start_timestamp: int,
        end_timestamp: int,
        export_path: Path,
        *,
        include_all: bool = False,
        with_content: bool = False,
    ) -> ExportResult:
        """Export messages in a Unix-time range with exact media sizes (--raw)."""
        start = int(start_timestamp)
        end = int(end_timestamp)
        if start < 0 or end < start:
            raise ValueError("TDL export time range is invalid")
        export_args = [
            "chat", "export", "-c", chat_ref,
            "-T", "time", "-i", f"{start},{end}",
            "-o", str(export_path), "--raw",
        ]
        if include_all:
            export_args.append("--all")
        if with_content:
            export_args.append("--with-content")
        return self._export_messages(export_path, export_args, require_content=with_content)

    def export_reply_messages(
        self,
        chat_ref: str,
        post_id: int,
        export_path: Path,
    ) -> ExportResult:
        """Export discussion replies for one channel post via --reply with exact sizes."""
        pid = int(post_id)
        if pid < 1:
            raise ValueError("Channel post ID must be positive")
        export_args = [
            "chat", "export", "-c", chat_ref,
            "--reply", str(pid),
            "-o", str(export_path), "--raw",
        ]
        return self._export_messages(export_path, export_args, require_content=False)

    def find_message_id_by_caption(
        self,
        chat_ref: str,
        caption: str,
        *,
        after_timestamp: str,
    ) -> int | None:
        """Find a recent message whose exported content contains ``caption``.

        TTS retries use the delivery row's creation time as a lower bound. The
        time-range export keeps this check bounded to messages around the
        original send attempt instead of exporting the entire chat history.
        """
        cutoff = _timestamp_seconds(after_timestamp)
        if cutoff is None:
            raise TDLDataError("TTS delivery timestamp is missing or invalid.")
        normalized_caption = _normalize_upload_caption(caption)
        if not normalized_caption:
            raise TDLDataError("TTS delivery caption is empty.")

        export_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", prefix="tme3bot-tts-reconcile-", delete=False
            ) as handle:
                export_path = Path(handle.name)
            exported = self.export_messages_by_time(
                chat_ref,
                int(cutoff),
                int(time.time()) + 60,
                export_path,
                with_content=True,
            )
            matches: list[tuple[float, int]] = []
            for message in exported.messages:
                message_id = message.get("id")
                if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id < 1:
                    continue
                if not _message_contains_caption(message, normalized_caption):
                    continue
                message_time = _timestamp_seconds(
                    message.get("date", message.get("timestamp"))
                )
                # Older TDL JSON variants omit dates. Caption matching still
                # works for those variants; its ambiguity is surfaced by the
                # product behavior the operator accepted.
                if message_time is not None and message_time < cutoff:
                    continue
                matches.append(
                    (message_time if message_time is not None else float("-inf"), message_id)
                )
            if not matches:
                return None
            return max(matches, key=lambda item: (item[0], item[1]))[1]
        finally:
            if export_path is not None:
                export_path.unlink(missing_ok=True)

    def _export_messages(
        self,
        export_path: Path,
        export_args: list[str],
        *,
        require_content: bool = False,
        require_peer_id: bool = False,
    ) -> ExportResult:
        export_path.parent.mkdir(parents=True, exist_ok=True)
        command = self._base_command() + export_args
        result = self.runner.run(
            command,
            env=self._command_env(),
            log_prefix=f"{self.log_prefix}:export",
            stall_timeout_seconds=self.stall_timeout_seconds,
            progress_callback=self.progress_callback,
            output_callback=self.output_callback,
            **({"raw_output_callback": self.raw_output_callback} if self.raw_output_callback is not None else {}),
            **({"command_callback": self.command_callback} if self.command_callback is not None else {}),
        )
        self._ensure_success(command, result)

        if not export_path.exists():
            raise TDLDataError(f"TDL tidak membuat file export: {export_path}")

        payload = json.loads(export_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise TDLDataError("Format export TDL harus berupa object.")
        messages_raw = payload.get("messages", [])
        if require_content and "messages" not in payload:
            raise TDLDataError("TDL export does not contain a messages array.")
        if not isinstance(messages_raw, list):
            raise TDLDataError(
                "Format export tidak valid: 'messages' harus berupa array."
            )

        raw_peer_id = payload.get("id")
        peer_id = (
            int(raw_peer_id)
            if isinstance(raw_peer_id, int) and not isinstance(raw_peer_id, bool)
            else None
        )
        if require_peer_id and (peer_id is None or peer_id <= 0):
            raise TDLDataError("TDL export does not contain a valid Telegram peer ID.")

        messages = [message for message in messages_raw if isinstance(message, dict)]
        detail_keys = {
            "caption", "content", "file_name", "filename", "original_name",
            "message", "text",
        }

        def has_message_details(message: dict[str, Any]) -> bool:
            pending: list[Any] = [message]
            while pending:
                value = pending.pop()
                if isinstance(value, dict):
                    if any(str(key).lower() in detail_keys for key in value):
                        return True
                    pending.extend(
                        child
                        for child in value.values()
                        if isinstance(child, (dict, list))
                    )
                elif isinstance(value, list):
                    pending.extend(value)
            return False

        if require_content and (
            len(messages) != len(messages_raw)
            or any(not has_message_details(message) for message in messages)
        ):
            raise TDLDataError("TDL export does not contain complete message content.")
        max_message_id = max(
            (
                message.get("id")
                for message in messages
                if isinstance(message.get("id"), int)
            ),
            default=None,
        )
        has_media = any(has_downloadable_media(message) for message in messages)

        return ExportResult(
            export_path=export_path,
            messages=messages,
            exported_count=len(messages),
            max_message_id=max_message_id,
            has_media=has_media,
            peer_id=peer_id,
        )

    def resolve_chat_peer(self, chat_ref: str) -> dict[str, str]:
        """Resolve a selector using this authenticated TDL session.

        The chat listing contains account metadata, so its output is captured
        privately and the subprocess logger is silenced for this command.
        """
        requested = normalize_tdl_chat_ref(chat_ref)
        command = self._base_command() + ["chat", "ls", "-o", "json"]
        try:
            result = self.runner.run(
                command,
                env=self._command_env(),
                log_prefix=f"{self.log_prefix}:resolve-peer",
                stall_timeout_seconds=self.stall_timeout_seconds,
                quiet_output=True,
            )
            self._ensure_success(command, result)
            rows = self._parse_chat_rows(str(result.stdout or ""))
        except Exception:
            raise TDLDataError("TDL tidak dapat membaca identitas chat.") from None

        matches = [row for row in rows if self._chat_row_matches(row, requested)]
        if len(matches) != 1:
            raise TDLDataError("Referensi chat tidak menghasilkan satu peer Telegram yang pasti.")
        row = matches[0]
        peer_type = str(self._chat_field(row, "Type", "type") or "").strip().casefold()
        peer_id = str(self._chat_field(row, "ID", "Id", "id") or "").strip()
        if not peer_type or not peer_id:
            raise TDLDataError("TDL mengembalikan identitas peer yang tidak lengkap.")
        return {"peer_type": peer_type, "peer_id": peer_id}

    @staticmethod
    def _parse_chat_rows(output: str) -> list[dict[str, Any]]:
        decoder = json.JSONDecoder()
        parsed: Any = None
        for index, char in enumerate(output):
            if char not in "[{":
                continue
            try:
                parsed, _end = decoder.raw_decode(output[index:])
                break
            except json.JSONDecodeError:
                continue
        if isinstance(parsed, dict):
            parsed = next(
                (
                    parsed[key]
                    for key in ("dialogs", "chats", "items", "data")
                    if isinstance(parsed.get(key), list)
                ),
                None,
            )
        if not isinstance(parsed, list) or any(not isinstance(item, dict) for item in parsed):
            raise TDLDataError("Format daftar chat TDL tidak valid.")
        return parsed

    @staticmethod
    def _chat_field(row: dict[str, Any], *names: str) -> Any:
        folded = {str(key).casefold(): value for key, value in row.items()}
        for name in names:
            if name.casefold() in folded:
                return folded[name.casefold()]
        return None

    @classmethod
    def _chat_row_matches(cls, row: dict[str, Any], requested: str) -> bool:
        if requested.startswith("+"):
            phone = str(
                cls._chat_field(row, "Phone", "PhoneNumber", "phone_number") or ""
            )
            try:
                return normalize_tdl_chat_ref(phone) == requested if phone else False
            except ValueError:
                return False
        username = str(cls._chat_field(row, "Username", "username") or "")
        username = username.strip().lstrip("@").casefold()
        if not requested.lstrip("-").isdigit():
            return username == requested.casefold()

        peer_id = str(cls._chat_field(row, "ID", "Id", "id") or "").strip()
        if not peer_id.lstrip("-").isdigit():
            return False
        if peer_id == requested:
            return True
        # TDL represents a public /c/<id> channel as -100<id>.
        return requested.isdigit() and peer_id == f"-100{requested}"

    def download(
        self,
        export_path: Path,
        download_dir: Path,
        *,
        process_started_callback: Callable[[], None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        download_dir.mkdir(parents=True, exist_ok=True)
        command = self._base_command() + [
            "dl",
            "-f",
            str(export_path),
            "-d",
            str(download_dir),
            "--template",
            "{{ .MessageID }}_{{.FileName}}",
            "--continue",
            "--skip-same",
        ]
        result = self.runner.run(
            command,
            env=self._command_env(),
            log_prefix=f"{self.log_prefix}:download",
            stall_timeout_seconds=self.stall_timeout_seconds,
            transfer_stall_timeout_seconds=self.stall_timeout_seconds,
            progress_callback=self.progress_callback,
            output_callback=self.output_callback,
            **({"raw_output_callback": self.raw_output_callback} if self.raw_output_callback is not None else {}),
            **({"command_callback": self.command_callback} if self.command_callback is not None else {}),
            **({"process_started_callback": process_started_callback} if process_started_callback is not None else {}),
        )
        self._ensure_success(command, result)
        return result

    def download_url(
        self, url: str, download_dir: Path
    ) -> subprocess.CompletedProcess[str]:
        download_dir.mkdir(parents=True, exist_ok=True)
        command = self._base_command() + [
            "dl",
            "-u",
            url,
            "-d",
            str(download_dir),
            "--template",
            "{{.FileName}}",
            "--continue",
            "--skip-same",
        ]
        result = self.runner.run(
            command,
            env=self._command_env(),
            log_prefix=f"{self.log_prefix}:download-url",
            stall_timeout_seconds=self.stall_timeout_seconds,
            transfer_stall_timeout_seconds=self.stall_timeout_seconds,
            progress_callback=self.progress_callback,
            output_callback=self.output_callback,
            **({"raw_output_callback": self.raw_output_callback} if self.raw_output_callback is not None else {}),
            **({"command_callback": self.command_callback} if self.command_callback is not None else {}),
        )
        self._ensure_success(command, result)
        return result

    def upload(
        self,
        file_path: Path,
        chat_ref: str,
        caption: str,
        status_callback: Callable[[str], None] | None = None,
        as_photo: bool = False,
    ) -> UploadResult:
        """Upload one file and optionally force it to Telegram photo media.

        If TDL omits the message ID, higher-level job verification uses the
        profile's Export lane and a bounded time range. This command does not
        poll chat history while holding the upload lane.
        """
        if not file_path.is_file():
            raise TDLDataError(f"File upload tidak ditemukan: {file_path}")
        # tdl parses --caption as an expression. Passing raw text makes values
        # such as `#backup` or `node=local` fail during expression parsing.
        # Store a JSON-quoted constant expression in a temporary caption file,
        # following the documented `--caption caption.txt` form.
        caption_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="tme3bot-caption-",
                suffix=".txt",
                delete=False,
            ) as handle:
                handle.write(json.dumps(str(caption), ensure_ascii=False))
                handle.write("\n")
                caption_path = Path(handle.name)
            upload_args = [
                "up",
                "-p",
                _encode_string_slice_argument(str(file_path)),
                "-c",
                chat_ref,
            ]
            if as_photo:
                upload_args.append("--photo")
            upload_args.extend(["--caption", str(caption_path)])
            command = self._base_command() + upload_args
            if status_callback is not None:
                status_callback("uploading")
            result = self.runner.run(
                command,
                env=self._command_env(),
                log_prefix=f"{self.log_prefix}:upload",
                stall_timeout_seconds=self.stall_timeout_seconds,
                transfer_stall_timeout_seconds=self.upload_progress_stall_timeout_seconds,
                progress_callback=self.progress_callback,
                output_callback=self.output_callback,
                **({"raw_output_callback": self.raw_output_callback} if self.raw_output_callback is not None else {}),
                **({"command_callback": self.command_callback} if self.command_callback is not None else {}),
            )
            self._ensure_success(command, result)
            message_id = parse_upload_message_id(f"{result.stdout}\n{result.stderr}")
            if status_callback is not None:
                status_callback("uploaded")
            return UploadResult(message_id=message_id, output=f"{result.stdout}\n{result.stderr}")
        finally:
            if caption_path is not None:
                caption_path.unlink(missing_ok=True)

    def cancel_current(self) -> bool:
        return self.runner.cancel_current()

    def pause_current(self, owner_job_id: str | None = None) -> bool:
        return self.runner.pause_current(owner_job_id)

    def resume_current(self, owner_job_id: str | None = None) -> bool:
        return self.runner.resume_current(owner_job_id)

    def _base_command(self) -> list[str]:
        command = [
            "tdl",
            "--storage",
            f"type=bolt,path={self.storage_root / 'data'}",
            "-n",
            self.namespace,
        ]
        if self.debug:
            command.append("--debug")
        return command

    def _command_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.home is not None:
            env["HOME"] = str(self.home)
        env.setdefault("TERM", "xterm-256color")
        env.setdefault("COLUMNS", env.get("TDL_TERMINAL_COLUMNS", "300"))
        env.setdefault("LINES", env.get("TDL_TERMINAL_ROWS", "40"))
        env.setdefault("TDL_FORCE_PTY", "1")
        env.setdefault("TDL_TERMINAL_COLUMNS", "300")
        env.setdefault("TDL_TERMINAL_ROWS", "40")
        return env

    @staticmethod
    def _ensure_success(
        command: list[str],
        result: subprocess.CompletedProcess[str],
    ) -> None:
        if result.returncode != 0:
            raise TDLCommandError(
                command, result.returncode, result.stdout, result.stderr
            )
