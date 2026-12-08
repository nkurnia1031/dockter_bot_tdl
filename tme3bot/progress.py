from __future__ import annotations

import threading
import time
import logging
from dataclasses import dataclass, replace
from typing import Any, Callable

from tme3bot.tdl_output import CommandProgress

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class DownloadProgressSnapshot:
    active: bool = False
    phase: str = "idle"
    mode: str | None = None
    started_at: float | None = None
    updated_at: float | None = None
    total_json: int = 0
    current_json_index: int = 0
    current_json_name: str | None = None
    current_media_total: int = 0
    success_count: int = 0
    failed_count: int = 0
    last_error: str | None = None
    tdl_line: str | None = None
    tdl_percent: float | None = None
    tdl_speed: str | None = None
    tdl_speed_bps: float | None = None
    tdl_eta_seconds: int | None = None
    tdl_elapsed_seconds: float | None = None
    tdl_bytes_current: int | None = None
    tdl_fraction_current: int | None = None
    tdl_fraction_total: int | None = None
    tdl_file_name: str | None = None
    active_items: tuple[dict[str, Any], ...] = ()


class DownloadProgressTracker:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._snapshot = DownloadProgressSnapshot()
        self._current_media_positions: dict[int, int] = {}
        self._file_states: dict[str, dict[str, Any]] = {}
        self._speed_ewma: float | None = None
        self._event_callback: (
            Callable[[str, DownloadProgressSnapshot], None] | None
        ) = None

    def start_batch(self, mode: str, total_json: int) -> None:
        now = time.time()
        with self._lock:
            self._snapshot = DownloadProgressSnapshot(
                active=True,
                phase="starting",
                mode=mode,
                started_at=now,
                updated_at=now,
                total_json=total_json,
            )
            self._current_media_positions = {}
            self._file_states = {}
            self._speed_ewma = None
            snapshot = self._snapshot
        self._notify("batch_started", snapshot)

    def start_json(
        self, index: int, total_json: int, json_name: str, media_ids: list[int]
    ) -> None:
        with self._lock:
            ordered_media_ids = sorted(media_ids, reverse=True)
            self._current_media_positions = {
                message_id: position
                for position, message_id in enumerate(ordered_media_ids, start=1)
            }
            self._file_states = {}
            self._speed_ewma = None
        snapshot = self._replace(
            phase="processing_json",
            total_json=total_json,
            current_json_index=index,
            current_json_name=json_name,
            current_media_total=len(media_ids),
            tdl_line=None,
            tdl_percent=None,
            tdl_speed=None,
            tdl_speed_bps=None,
            tdl_eta_seconds=None,
            tdl_elapsed_seconds=None,
            tdl_bytes_current=None,
            tdl_fraction_current=None,
            tdl_fraction_total=None,
            tdl_file_name=None,
            active_items=(),
            last_error=None,
        )
        self._notify("json_started", snapshot)

    def set_phase(self, phase: str) -> None:
        self._notify("phase_changed", self._replace(phase=phase))

    def update_tdl_progress(self, progress: CommandProgress) -> None:
        snapshot = self.snapshot()
        media_current = progress.fraction_current
        media_total = progress.fraction_total
        if progress.message_id is not None:
            with self._lock:
                media_current = self._current_media_positions.get(
                    progress.message_id, media_current
                )
                media_total = len(self._current_media_positions) or media_total
        elif media_current is not None and snapshot.current_media_total:
            media_total = snapshot.current_media_total

        if progress.speed_bps is not None and progress.speed_bps > 0:
            self._speed_ewma = (
                progress.speed_bps
                if self._speed_ewma is None
                else 0.3 * progress.speed_bps + 0.7 * self._speed_ewma
            )
        changes = {"tdl_line": progress.line}
        for key, value in (
            ("tdl_percent", progress.percent),
            ("tdl_speed", progress.speed),
            ("tdl_eta_seconds", progress.eta_seconds),
            ("tdl_elapsed_seconds", progress.elapsed_seconds),
            ("tdl_bytes_current", progress.transferred_bytes),
            ("tdl_fraction_current", media_current),
            ("tdl_fraction_total", media_total),
            ("tdl_file_name", progress.file_name),
        ):
            if value is not None:
                changes[key] = value
        if self._speed_ewma is not None:
            changes["tdl_speed_bps"] = self._speed_ewma

        active_items = self._update_file_state(
            progress,
            media_current=media_current,
            media_total=media_total,
        )
        if active_items is not None:
            changes["active_items"] = active_items
        self._notify("progress", self._replace(**changes))

    def mark_items_retrying(self, message_ids: list[int]) -> None:
        if not message_ids:
            return
        now = time.time()
        with self._lock:
            for mid in message_ids:
                key = f"msg:{mid}"
                entry = self._file_states.get(key)
                if entry is None:
                    entry = {
                        "key": key,
                        "message_id": mid,
                        "name": f"ID {mid}",
                        "index": self._current_media_positions.get(mid),
                        "total": len(self._current_media_positions) or None,
                        "percent": 0.0,
                        "bytes_current": 0,
                        "speed_bps": 0.0,
                        "last_byte_advance_at": now,
                        "updated_at": now,
                    }
                    self._file_states[key] = entry
                entry["status"] = "retrying"
                entry["speed_bps"] = 0.0
                entry["last_byte_advance_at"] = now
                entry["updated_at"] = now
            active_items = self._build_active_items_locked(now)
        self._notify("progress", self._replace(active_items=active_items))

    def mark_items_skipped(self, message_ids: list[int]) -> None:
        if not message_ids:
            return
        now = time.time()
        with self._lock:
            for mid in message_ids:
                key = f"msg:{mid}"
                entry = self._file_states.get(key)
                if entry is None:
                    entry = {
                        "key": key,
                        "message_id": mid,
                        "name": f"ID {mid}",
                        "index": self._current_media_positions.get(mid),
                        "total": len(self._current_media_positions) or None,
                        "percent": 0.0,
                        "bytes_current": 0,
                        "speed_bps": 0.0,
                        "last_byte_advance_at": now,
                        "updated_at": now,
                    }
                    self._file_states[key] = entry
                entry["status"] = "skipped"
                entry["speed_bps"] = 0.0
                entry["stalled_seconds"] = 0
                entry["updated_at"] = now
            active_items = self._build_active_items_locked(now)
        self._notify("progress", self._replace(active_items=active_items))

    def _update_file_state(
        self,
        progress: CommandProgress,
        *,
        media_current: int | None,
        media_total: int | None,
    ) -> tuple[dict[str, Any], ...] | None:
        if progress.message_id is None and not progress.file_name:
            return None
        key = (
            f"msg:{progress.message_id}"
            if progress.message_id is not None
            else f"file:{progress.file_name}"
        )
        now = progress.updated_at or time.time()
        line_lower = progress.line.lower()
        is_done = "... done!" in line_lower
        is_skip = "... skip" in line_lower

        with self._lock:
            entry = self._file_states.get(key)
            if entry is None:
                entry = {
                    "key": key,
                    "message_id": progress.message_id,
                    "name": progress.file_name or (f"ID {progress.message_id}" if progress.message_id is not None else "file"),
                    "index": media_current,
                    "total": media_total,
                    "percent": progress.percent if progress.percent is not None else 0.0,
                    "bytes_current": progress.transferred_bytes or 0,
                    "speed_bps": progress.speed_bps or 0.0,
                    "status": "downloading",
                    "last_byte_advance_at": now,
                    "updated_at": now,
                }
                self._file_states[key] = entry
            else:
                if progress.file_name:
                    entry["name"] = progress.file_name
                if media_current is not None:
                    entry["index"] = media_current
                if media_total is not None:
                    entry["total"] = media_total
                if progress.percent is not None:
                    entry["percent"] = progress.percent

                prev_bytes = int(entry.get("bytes_current") or 0)
                new_bytes = progress.transferred_bytes
                if new_bytes is not None and new_bytes > prev_bytes:
                    entry["bytes_current"] = new_bytes
                    entry["last_byte_advance_at"] = now
                    if entry.get("status") in {"stalled", "retrying"}:
                        entry["status"] = "downloading"
                elif new_bytes is not None:
                    entry["bytes_current"] = max(prev_bytes, new_bytes)

                if progress.speed_bps is not None:
                    entry["speed_bps"] = progress.speed_bps
                entry["updated_at"] = now

            if is_done:
                entry["status"] = "done"
                entry["percent"] = 100.0
                entry["stalled_seconds"] = 0
            elif is_skip:
                entry["status"] = "skipped"
                entry["speed_bps"] = 0.0
                entry["stalled_seconds"] = 0
            else:
                stalled_seconds = max(0, int(now - float(entry.get("last_byte_advance_at") or now)))
                entry["stalled_seconds"] = stalled_seconds
                if stalled_seconds >= 30:
                    entry["status"] = "stalled"
                    entry["speed_bps"] = 0.0
                elif entry.get("status") != "retrying":
                    entry["status"] = "downloading"

            return self._build_active_items_locked(now)

    def _build_active_items_locked(self, now: float) -> tuple[dict[str, Any], ...]:
        priority = {
            "stalled": 0,
            "retrying": 1,
            "downloading": 2,
            "skipped": 3,
            "done": 4,
        }
        items: list[dict[str, Any]] = []
        for entry in self._file_states.values():
            status = str(entry.get("status") or "downloading")
            stalled_seconds = 0
            if status in {"downloading", "stalled", "retrying"}:
                stalled_seconds = max(
                    0, int(now - float(entry.get("last_byte_advance_at") or now))
                )
                if status == "downloading" and stalled_seconds >= 30:
                    status = "stalled"
            items.append(
                {
                    "message_id": entry.get("message_id"),
                    "name": entry.get("name"),
                    "index": entry.get("index"),
                    "total": entry.get("total"),
                    "percent": entry.get("percent"),
                    "bytes_current": entry.get("bytes_current"),
                    "speed_bps": 0.0 if status in {"stalled", "skipped"} else entry.get("speed_bps"),
                    "status": status,
                    "stalled_seconds": stalled_seconds,
                    "_updated_at": float(entry.get("updated_at") or 0.0),
                }
            )
        items.sort(key=lambda item: (priority.get(item["status"], 9), -item["_updated_at"]))
        return tuple(
            {k: v for k, v in item.items() if k != "_updated_at"}
            for item in items[:20]
        )

    def finish_json(self, success: bool, error: str | None = None) -> None:
        snapshot = self.snapshot()
        updated = self._replace(
            phase="json_done" if success else "json_failed",
            success_count=snapshot.success_count + int(success),
            failed_count=snapshot.failed_count + int(not success),
            last_error=error,
        )
        self._notify("json_completed" if success else "json_failed", updated)

    def finish_batch(self) -> None:
        self._notify("batch_completed", self._replace(active=False, phase="done"))

    def set_event_callback(
        self,
        callback: Callable[[str, DownloadProgressSnapshot], None] | None,
    ) -> Callable[[str, DownloadProgressSnapshot], None] | None:
        with self._lock:
            previous = self._event_callback
            self._event_callback = callback
        return previous

    def snapshot(self) -> DownloadProgressSnapshot:
        with self._lock:
            return self._snapshot

    def _replace(self, **changes: object) -> DownloadProgressSnapshot:
        with self._lock:
            self._snapshot = replace(self._snapshot, updated_at=time.time(), **changes)
            return self._snapshot

    def _notify(self, event: str, snapshot: DownloadProgressSnapshot) -> None:
        with self._lock:
            callback = self._event_callback
        if callback is None:
            return
        try:
            callback(event, snapshot)
        except Exception:
            LOGGER.exception("Download progress callback failed for %s", event)
