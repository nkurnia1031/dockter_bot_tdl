from __future__ import annotations

import inspect
import json
import logging
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from tme3bot.config import AppConfig
from tme3bot.media import has_downloadable_media, is_image_message
from tme3bot.progress import DownloadProgressTracker
from tme3bot.state import SourceState, StateStore
from tme3bot.tdl import (
    ExportResult,
    TDLClient,
    TDLCommandError,
    TDLStalledError,
    TDLTransferStalledError,
)
from tme3bot.tdl_output import parse_speed_bps
from tme3bot.url_parser import ParsedTme3Url, parse_tme3_url, slugify_label
from tme3bot.workspace_permissions import ensure_workspace_permissions

LOGGER = logging.getLogger(__name__)
_STALLED_ITEM_RE = re.compile(r":(\d+)\s*->\s*")
MAX_AUTOSKIP_IDS_PER_JSON = 20
SOFT_THROTTLE_DISTINCT_ID_THRESHOLD = 10
SOFT_THROTTLE_COOLDOWN_SECONDS: tuple[int, ...] = (180, 360, 720)
SOFT_THROTTLE_HEALTHY_SPEED_BPS = 50_000.0


@dataclass(frozen=True)
class ExportJobResult:
    status: str
    chat_ref: str
    requested_label: str | None
    export_path: Path
    start_id: int
    latest_id: int | None
    exported_count: int
    has_media: bool
    warmup_required: bool
    warning: str | None = None
    # The actual upper bound is retained so a later retry can reproduce the
    # same TDL range even after the JSON has been consumed or removed.
    end_id: int | None = None


@dataclass(frozen=True)
class DownloadedJsonResult:
    json_path: Path
    download_dir: Path
    status: str
    error: str | None = None
    skipped_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class BatchDownloadResult:
    moved_count: int
    success_count: int
    failed_count: int
    results: list[DownloadedJsonResult]


class ExportService:
    def __init__(
        self, config: AppConfig, state_store: StateStore, tdl_client: TDLClient
    ) -> None:
        self.config = config
        self.state_store = state_store
        self.tdl_client = tdl_client

    def validate_url(self, url: str) -> ParsedTme3Url:
        return parse_tme3_url(url, self.config.tme3_host)

    def export_from_url(
        self,
        url: str,
        use_url_message_id: bool = False,
        save_source: bool | None = None,
        export_start_id: int | None = None,
        export_end_id: int | None = None,
        *,
        tdl_client: TDLClient | None = None,
        output_dir: Path | None = None,
        read_source: bool = True,
        source_last_id: int | None = None,
        source_exists: bool | None = None,
    ) -> ExportJobResult:
        parsed = self.validate_url(url)
        source = self.state_store.get_source(parsed.chat_ref) if read_source else None
        known_last_id = (
            max(0, int(source_last_id))
            if source_last_id is not None
            else (source.last_id if source is not None else None)
        )
        is_new_source = (
            source is None if source_exists is None else not bool(source_exists)
        )
        # Numeric Telegram references are often one-off private/channel IDs.
        # Do not create persistent state for those unless the caller explicitly
        # opts in. Existing saved numeric sources remain persistent so their
        # monotonic last_id continues to work as before.
        is_numeric_source = parsed.chat_ref.strip().lstrip("-").isdigit()
        persist_source = (
            bool(save_source)
            if save_source is not None
            else (source is not None or not is_numeric_source)
        )
        start_id = (
            max(1, int(export_start_id))
            if export_start_id is not None
            else self._resolve_start_id(parsed, source, use_url_message_id)
        )
        client = tdl_client or self.tdl_client
        export_path = self._next_export_path(parsed, output_dir=output_dir)
        temp_path = (
            unique_path(Path(output_dir).resolve() / f".{export_path.name}.tmp")
            if output_dir is not None
            else self._next_temp_path(export_path.name)
        )

        export_kwargs: dict[str, Any] = {}
        if export_end_id is not None:
            export_kwargs["end_id"] = max(start_id, int(export_end_id))
        try:
            params = inspect.signature(client.export_messages).parameters
            if "raw" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                export_kwargs["raw"] = True
        except (TypeError, ValueError):
            pass

        export_result = client.export_messages(
            parsed.chat_ref, start_id, temp_path, **export_kwargs
        )
        warmup_url = (
            self._select_warmup_url(parsed, export_result) if is_new_source else None
        )
        warmup_required = warmup_url is not None
        self._write_export_metadata(temp_path, parsed, warmup_required, warmup_url)

        export_path.parent.mkdir(parents=True, exist_ok=True)
        export_path = unique_path(export_path)
        shutil.move(str(temp_path), str(export_path))

        latest_id = known_last_id
        if export_result.max_message_id is not None:
            next_last_id = max(
                export_result.max_message_id,
                known_last_id
                if known_last_id is not None
                else export_result.max_message_id,
            )
            latest_id = next_last_id
            if persist_source:
                self.state_store.upsert_source(
                    parsed.chat_ref,
                    parsed.canonical_label if parsed.requested_label else None,
                    next_last_id,
                    warmup_url=warmup_url,
                    warmup_done=False if warmup_required else None,
                )
        elif persist_source and source is not None and parsed.requested_label:
            self.state_store.upsert_source(
                parsed.chat_ref, parsed.canonical_label, source.last_id
            )

        return ExportJobResult(
            status="exported" if export_result.exported_count else "empty_export",
            chat_ref=parsed.chat_ref,
            requested_label=parsed.requested_label,
            export_path=export_path,
            start_id=start_id,
            latest_id=latest_id,
            exported_count=export_result.exported_count,
            has_media=export_result.has_media,
            warmup_required=warmup_required,
            end_id=export_result.max_message_id,
        )

    def _resolve_start_id(
        self,
        parsed: ParsedTme3Url,
        source: SourceState | None,
        use_url_message_id: bool,
    ) -> int:
        if source is None or use_url_message_id:
            return parsed.bootstrap_message_id
        return source.last_id + 1

    def _next_export_path(
        self, parsed: ParsedTme3Url, *, output_dir: Path | None = None
    ) -> Path:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        chat_component = slugify_label(parsed.chat_ref.lstrip("@") or parsed.chat_ref)
        parts = [timestamp, chat_component]
        label = parsed.canonical_label if parsed.requested_label else None
        if label:
            parts.insert(0, label)
        root = Path(output_dir) if output_dir is not None else self.config.export_pending_dir
        return root / ("_".join(parts) + ".json")

    def _next_temp_path(self, filename: str) -> Path:
        self.config.temp_root.mkdir(parents=True, exist_ok=True)
        return unique_path(self.config.temp_root / filename)

    def _select_warmup_url(
        self, parsed: ParsedTme3Url, export_result: ExportResult
    ) -> str | None:
        # Telegram phone references are valid TDL peers but do not have a
        # public t.me/<phone>/<message> URL for the warm-up fallback.
        if parsed.chat_ref.strip().startswith("+"):
            return None
        message = self._select_warmup_message(export_result.messages)
        if message is None:
            return None

        message_id = message.get("id")
        if not isinstance(message_id, int):
            return None
        return build_telegram_message_url(parsed.chat_ref, message_id)

    @staticmethod
    def _select_warmup_message(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
        media_messages = [
            message
            for message in messages
            if isinstance(message.get("id"), int) and has_downloadable_media(message)
        ]
        if not media_messages:
            return None

        image_messages = [
            message for message in media_messages if is_image_message(message)
        ]
        if image_messages:
            return min(image_messages, key=lambda message: int(message.get("id", 0)))
        return min(media_messages, key=lambda message: int(message.get("id", 0)))

    @staticmethod
    def _extract_raw_media_size(raw: Any) -> int | None:
        if not isinstance(raw, dict):
            return None
        media = raw.get("Media")
        if not isinstance(media, dict):
            return None
        doc = media.get("Document")
        if isinstance(doc, dict):
            raw_size = doc.get("Size")
            if isinstance(raw_size, (int, float)) and not isinstance(raw_size, bool) and raw_size > 0:
                return int(raw_size)
        photo = media.get("Photo")
        if isinstance(photo, dict):
            sizes = photo.get("Sizes")
            if isinstance(sizes, list):
                best = 0
                for entry in sizes:
                    if not isinstance(entry, dict):
                        continue
                    direct = entry.get("Size")
                    if isinstance(direct, (int, float)) and not isinstance(direct, bool) and direct > best:
                        best = int(direct)
                    progressive = entry.get("Sizes")
                    if isinstance(progressive, list):
                        for item in progressive:
                            if isinstance(item, (int, float)) and not isinstance(item, bool) and item > best:
                                best = int(item)
                if best > 0:
                    return best
        return None

    @classmethod
    def _write_export_metadata(
        cls,
        export_path: Path,
        parsed: ParsedTme3Url,
        warmup_required: bool,
        warmup_url: str | None,
    ) -> None:
        payload = json.loads(export_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            messages = payload.get("messages")
            if isinstance(messages, list):
                for message in messages:
                    if not isinstance(message, dict) or "raw" not in message:
                        continue
                    raw_blob = message.pop("raw", None)
                    if message.get("size") is None:
                        extracted = cls._extract_raw_media_size(raw_blob)
                        if extracted is not None:
                            message["size"] = extracted
            payload["tme3bot"] = {
                "chat_ref": parsed.chat_ref,
                "label": parsed.canonical_label if parsed.requested_label else None,
                "warmup_url": warmup_url,
                "warmup_required": warmup_required,
            }
            export_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8"
            )


class BatchDownloadService:
    def __init__(
        self,
        config: AppConfig,
        state_store: StateStore,
        tdl_client: TDLClient,
        progress_tracker: DownloadProgressTracker | None = None,
        *,
        cooldown_sleep: Callable[[float], None] | None = None,
        export_tdl_client: TDLClient | None = None,
        export_operation_lock: threading.RLock | None = None,
    ) -> None:
        self.config = config
        self.state_store = state_store
        self.tdl_client = tdl_client
        self.progress_tracker = progress_tracker or DownloadProgressTracker()
        self._cooldown_sleep = cooldown_sleep or time.sleep
        self._export_tdl_client = export_tdl_client
        self._export_operation_lock = export_operation_lock

    def download_pending_exports(self) -> BatchDownloadResult:
        pending_files = sorted(self.config.export_pending_dir.glob("*.json"))
        moved_files = [self._move_to_processing(path) for path in pending_files]
        return self._download_files(moved_files, mode="download")

    def download_selected_exports(
        self, artifact_keys: list[str]
    ) -> BatchDownloadResult:
        """Download selected opaque filenames after strict directory validation."""
        return self.download_selected_artifacts(
            [{"key": key, "status": "pending"} for key in artifact_keys]
        )

    def download_selected_artifacts(
        self, artifacts: list[dict[str, str]]
    ) -> BatchDownloadResult:
        """Download selected pending/failed JSON files from validated roots."""
        selected: list[Path] = []
        roots = {
            "pending": self.config.export_pending_dir.resolve(),
            "failed": self.config.export_failed_dir.resolve(),
        }
        for artifact in artifacts:
            key = str(artifact.get("key") or "")
            if Path(key).name != key or not key.lower().endswith(".json"):
                raise ValueError("Artifact key tidak valid.")
            source_root = roots.get(str(artifact.get("status") or "pending"))
            if source_root is None:
                raise ValueError("Status artifact tidak dapat dijalankan.")
            path = (source_root / key).resolve()
            try:
                path.relative_to(source_root)
            except ValueError as exc:
                raise ValueError("Artifact key keluar dari direktori export.") from exc
            if not path.is_file():
                raise FileNotFoundError(f"Artifact tidak ditemukan: {key}")
            selected.append(path)
        moved_files = [self._move_to_processing(path) for path in selected]
        return self._download_files(moved_files, mode="selected")

    def retry_failed_exports(self) -> BatchDownloadResult:
        failed_files = sorted(self.config.export_failed_dir.glob("*.json"))
        moved_files = [self._move_to_processing(path) for path in failed_files]
        return self._download_files(moved_files, mode="retry_failed")

    def download_export_to(
        self,
        export_json: Path,
        download_dir: Path,
        *,
        delete_json_on_success: bool = True,
        workspace_root: Path | None = None,
        tdl_client: TDLClient | None = None,
    ) -> DownloadedJsonResult:
        """Download one export into a caller-owned staging directory.

        Quick Mode owns the downloaded tree and must not publish the JSON to
        the normal Download Manager.  The JSON is still moved through
        ``processing`` so a failed TDL command follows the regular failed
        artifact path.
        """
        candidate = Path(export_json).resolve()
        target_dir = Path(download_dir).resolve()
        if workspace_root is not None:
            workspace = Path(workspace_root).resolve()
            if not _is_relative_to(target_dir, workspace):
                raise ValueError(
                    "Direktori download Quick Mode harus berada di dalam workspace."
                )
        roots = {
            "pending": self.config.export_pending_dir.resolve(),
            "failed": self.config.export_failed_dir.resolve(),
            "processing": self.config.export_processing_dir.resolve(),
        }
        workspace_source = False
        source_root = next(
            (root for root in roots.values() if _is_relative_to(candidate, root)),
            None,
        )
        # Quick Mode can keep its recovery JSON entirely inside its workspace
        # staging tree.  It must not be copied into the normal export
        # processing directory, where a failed job could leave an orphan that
        # is invisible from the Quick Mode manager.
        if source_root is None and workspace_root is not None:
            workspace = Path(workspace_root).resolve()
            if _is_relative_to(candidate, workspace):
                source_root = workspace
                workspace_source = True
        if source_root is None or not candidate.is_file():
            raise ValueError("Export JSON Quick Mode tidak berada di direktori yang valid.")
        moved = (
            self._move_to_processing(candidate)
            if source_root != roots["processing"] and not workspace_source
            else candidate
        )
        batch = self._download_files(
            [moved],
            mode="quick",
            download_dir_overrides={moved: target_dir},
            delete_json_on_success=delete_json_on_success,
            tdl_client=tdl_client,
            retain_json_on_failure=workspace_source,
        )
        return batch.results[0]

    def clear_failed_exports(self, on_item=None) -> int:
        failed_files = sorted(self.config.export_failed_dir.glob("*.json"))
        deleted = 0
        for path in failed_files:
            if on_item is not None:
                on_item("started", path.name)
            try:
                path.unlink()
            except FileNotFoundError:
                if on_item is not None:
                    on_item("missing", path.name)
                continue
            deleted += 1
            if on_item is not None:
                on_item("deleted", path.name)
        return deleted

    def _download_files(
        self,
        moved_files: list[Path],
        mode: str,
        *,
        download_dir_overrides: dict[Path, Path] | None = None,
        delete_json_on_success: bool = False,
        tdl_client: TDLClient | None = None,
        retain_json_on_failure: bool = False,
    ) -> BatchDownloadResult:
        results: list[DownloadedJsonResult] = []
        self.progress_tracker.start_batch(mode=mode, total_json=len(moved_files))

        try:
            for index, export_json in enumerate(moved_files, start=1):
                media_ids = media_ids_in_export(export_json)
                self.progress_tracker.start_json(
                    index, len(moved_files), export_json.name, media_ids
                )
                download_dir = (download_dir_overrides or {}).get(
                    export_json, self._download_dir_for_export(export_json)
                )
                skipped_ids: list[int] = []
                try:
                    download_dir.mkdir(parents=True, exist_ok=True)
                    self.progress_tracker.set_phase("warmup")
                    client = tdl_client or self.tdl_client
                    self._warmup_if_needed(export_json, download_dir, client=client)
                    self.progress_tracker.set_phase("downloading")
                    skipped_ids = self._download_with_stall_recovery(
                        client, export_json, download_dir
                    )
                except Exception as exc:
                    if retain_json_on_failure:
                        failed_path = export_json
                    else:
                        failed_path = unique_path(
                            self.config.export_failed_dir / export_json.name
                        )
                        failed_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(export_json), str(failed_path))
                    error = (
                        str(getattr(exc, "stderr", "") or "").strip()
                        or str(getattr(exc, "stdout", "") or "").strip()
                        or str(exc)
                    )
                    self.progress_tracker.finish_json(False, error=error[:500])
                    results.append(
                        DownloadedJsonResult(
                            json_path=failed_path,
                            download_dir=download_dir,
                            status="failed",
                            error=error,
                        )
                    )
                    if isinstance(exc, (TDLStalledError, TDLTransferStalledError)):
                        # A stalled TDL process must stop the batch so the
                        # worker can publish a cancelled/stalled terminal
                        # event instead of silently moving on to another JSON.
                        raise
                    continue
                finally:
                    ensure_workspace_permissions(
                        download_dir, workspace_root=self.config.download_root
                    )

                if delete_json_on_success:
                    export_json.unlink()
                    done_path = export_json
                    result_status = "success_deleted"
                else:
                    done_path = unique_path(self.config.export_done_dir / export_json.name)
                    done_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(export_json), str(done_path))
                    result_status = "success"
                self.progress_tracker.finish_json(True)
                results.append(
                    DownloadedJsonResult(
                        json_path=done_path,
                        download_dir=download_dir,
                        status=result_status,
                        skipped_message_ids=tuple(skipped_ids),
                    )
                )
        finally:
            self.progress_tracker.finish_batch()

        success_count = sum(
            1 for result in results if result.status in {"success", "success_deleted"}
        )
        failed_count = sum(1 for result in results if result.status == "failed")
        return BatchDownloadResult(
            moved_count=len(moved_files),
            success_count=success_count,
            failed_count=failed_count,
            results=results,
        )

    def _download_with_stall_recovery(
        self,
        client: TDLClient,
        export_json: Path,
        download_dir: Path,
    ) -> list[int]:
        """Run ``tdl dl`` with retry-once + auto-skip for repeatedly stalled items.

        When a transfer stalls on specific message ID(s):
        1. First stall on an ID retries once (fresh connection, ``--continue --skip-same``).
        2. Second stall on the same ID auto-skips that ID by writing a filtered
           temporary export JSON without it and continuing the remaining messages.
        """
        retried_ids: set[int] = set()
        skipped_ids: set[int] = set()
        throttle_streak_ids: set[int] = set()
        cooldown_attempts = 0
        blind_retried = False
        warmup_retried = False
        export_storage_fallback_used = False
        export_lock_held = False
        discussion_source = self._read_discussion_source(export_json)
        temp_filtered_path: Path | None = None
        active_json = export_json
        active_client = client

        try:
            while True:
                try:
                    active_client.download(active_json, download_dir)
                    return sorted(skipped_ids)
                except (TDLTransferStalledError, TDLStalledError) as exc:
                    stdout = getattr(exc, "stdout", "") or ""
                    stderr = getattr(exc, "stderr", "") or ""
                    stalled_ids = extract_stalled_message_ids(stdout, stderr)
                    if not stalled_ids:
                        if isinstance(exc, TDLTransferStalledError) and not blind_retried:
                            blind_retried = True
                            LOGGER.warning(
                                "Download transfer stalled in %s without identifiable message ID; retrying once",
                                export_json.name,
                            )
                            continue
                        raise

                    if has_healthy_completions(stdout):
                        throttle_streak_ids.clear()
                    else:
                        throttle_streak_ids.update(stalled_ids)

                    if len(throttle_streak_ids) >= SOFT_THROTTLE_DISTINCT_ID_THRESHOLD:
                        if cooldown_attempts >= len(SOFT_THROTTLE_COOLDOWN_SECONDS):
                            LOGGER.error(
                                "Soft speed throttling persisted after %d cooldowns (%d distinct stalled files) in %s; aborting",
                                cooldown_attempts,
                                len(throttle_streak_ids),
                                export_json.name,
                            )
                            raise
                        wait_seconds = SOFT_THROTTLE_COOLDOWN_SECONDS[cooldown_attempts]
                        cooldown_attempts += 1
                        restored_count = len(throttle_streak_ids)
                        skipped_ids.difference_update(throttle_streak_ids)
                        retried_ids.difference_update(throttle_streak_ids)
                        throttle_streak_ids.clear()
                        if not skipped_ids:
                            active_json = export_json
                        elif temp_filtered_path is not None:
                            filter_export_json_excluding_ids(
                                export_json, temp_filtered_path, skipped_ids
                            )
                            active_json = temp_filtered_path
                        LOGGER.warning(
                            "Soft speed throttling detected across %d distinct files in %s; cooling down for %ds (attempt %d/%d)",
                            restored_count,
                            export_json.name,
                            wait_seconds,
                            cooldown_attempts,
                            len(SOFT_THROTTLE_COOLDOWN_SECONDS),
                        )
                        self.progress_tracker.set_phase("throttled_cooldown")
                        self._cooldown_sleep(wait_seconds)
                        self.progress_tracker.set_phase("downloading")
                        continue

                    newly_skipped = [
                        mid for mid in stalled_ids if mid in retried_ids and mid not in skipped_ids
                    ]
                    to_retry = [mid for mid in stalled_ids if mid not in retried_ids]

                    if to_retry and not newly_skipped:
                        retried_ids.update(to_retry)
                        self.progress_tracker.mark_items_retrying(to_retry)
                        LOGGER.warning(
                            "Download stalled on message ID(s) %s in %s; retrying once",
                            to_retry,
                            export_json.name,
                        )
                        continue

                    ids_to_skip = newly_skipped or to_retry
                    skipped_ids.update(ids_to_skip)
                    self.progress_tracker.mark_items_skipped(sorted(ids_to_skip))
                    if len(skipped_ids) > MAX_AUTOSKIP_IDS_PER_JSON:
                        LOGGER.error(
                            "Too many stalled message IDs (%d > %d) in %s; aborting auto-skip",
                            len(skipped_ids),
                            MAX_AUTOSKIP_IDS_PER_JSON,
                            export_json.name,
                        )
                        raise

                    if temp_filtered_path is None:
                        with tempfile.NamedTemporaryFile(
                            mode="w",
                            encoding="utf-8",
                            prefix=f".{export_json.stem}.autoskip-",
                            suffix=".json",
                            dir=str(export_json.parent),
                            delete=False,
                        ) as handle:
                            temp_filtered_path = Path(handle.name)

                    remaining = filter_export_json_excluding_ids(
                        export_json, temp_filtered_path, skipped_ids
                    )
                    LOGGER.warning(
                        "Auto-skipping repeatedly stalled message ID(s) %s in %s (%d messages remaining)",
                        sorted(ids_to_skip),
                        export_json.name,
                        remaining,
                    )
                    if remaining <= 0:
                        return sorted(skipped_ids)
                    active_json = temp_filtered_path
                except TDLCommandError as exc:
                    if not self._is_chat_id_invalid(exc):
                        raise
                    if not warmup_retried:
                        warmup_retried = True
                        self.progress_tracker.set_phase("warmup")
                        if discussion_source is not None:
                            chat_ref, post_id = discussion_source
                            LOGGER.warning(
                                "CHAT_ID_INVALID pada %s; menjalankan warm-up peer discussion (chat=%s, post=%s)",
                                export_json.name,
                                chat_ref,
                                post_id,
                            )
                            try:
                                if self._warmup_discussion_peer(
                                    active_client, chat_ref, post_id, download_dir, export_json.name
                                ):
                                    self.progress_tracker.set_phase("downloading")
                                    continue
                            except TDLCommandError as warm_exc:
                                if not self._is_chat_id_invalid(warm_exc):
                                    self.progress_tracker.set_phase("downloading")
                                    raise
                                LOGGER.warning(
                                    "Warm-up discussion gagal (CHAT_ID_INVALID) untuk %s: %s",
                                    export_json.name,
                                    warm_exc,
                                )
                        else:
                            try:
                                self._force_warmup(export_json, download_dir, exc, client=client)
                                self.progress_tracker.set_phase("downloading")
                                continue
                            except TDLCommandError as warm_exc:
                                if not self._is_chat_id_invalid(warm_exc):
                                    self.progress_tracker.set_phase("downloading")
                                    raise
                        self.progress_tracker.set_phase("downloading")
                    if (
                        discussion_source is not None
                        and not export_storage_fallback_used
                        and self._export_tdl_client is not None
                    ):
                        export_storage_fallback_used = True
                        if self._acquire_export_lock_nonblocking():
                            export_lock_held = self._export_operation_lock is not None
                            LOGGER.warning(
                                "CHAT_ID_INVALID persisten pada %s; fallback download memakai sesi export ber-lock (%s)",
                                export_json.name,
                                getattr(self._export_tdl_client, "storage_root", ""),
                            )
                            active_client = self._build_export_fallback_client(client)
                            continue
                        LOGGER.warning(
                            "CHAT_ID_INVALID persisten pada %s; export_operation_lock sedang sibuk, melewati fallback",
                            export_json.name,
                        )
                    raise
        finally:
            if export_lock_held and self._export_operation_lock is not None:
                try:
                    self._export_operation_lock.release()
                except RuntimeError:
                    LOGGER.warning("export_operation_lock sudah dilepas sebelumnya untuk %s", export_json.name)
            if temp_filtered_path is not None:
                try:
                    temp_filtered_path.unlink(missing_ok=True)
                except OSError:
                    LOGGER.warning(
                        "Failed to remove temporary filtered export %s",
                        temp_filtered_path,
                    )

    def _warmup_discussion_peer(
        self,
        client: TDLClient,
        chat_ref: str,
        post_id: int,
        download_dir: Path,
        export_name: str,
    ) -> bool:
        warmup_url = build_telegram_message_url(chat_ref, post_id)
        warmup_dir = download_dir / "__warmup"
        with tempfile.TemporaryDirectory(prefix="tme3bot-warmup-") as wdir:
            warmup_json = Path(wdir) / "warmup.json"
            try:
                client.export_reply_messages(chat_ref, post_id, warmup_json)
                return True
            except TDLCommandError as reply_exc:
                if not self._is_chat_id_invalid(reply_exc):
                    raise
                LOGGER.warning(
                    "Warm-up reply %s gagal (CHAT_ID_INVALID); resolve parent channel dulu (%s)",
                    export_name,
                    warmup_url,
                )
            try:
                client.download_url(warmup_url, warmup_dir)
            finally:
                shutil.rmtree(warmup_dir, ignore_errors=True)
            client.export_reply_messages(chat_ref, post_id, warmup_json)
            return True

    def _acquire_export_lock_nonblocking(self) -> bool:
        lock = self._export_operation_lock
        if lock is None:
            return True
        for attempt in range(3):
            if lock.acquire(blocking=False):
                return True
            if attempt < 2:
                self._cooldown_sleep(0.2)
        return False

    def _build_export_fallback_client(self, download_client: TDLClient) -> TDLClient:
        export_client = self._export_tdl_client
        if not isinstance(export_client, TDLClient):
            return export_client  # type: ignore[return-value]
        return TDLClient(
            storage_root=export_client.storage_root,
            namespace=export_client.namespace,
            runner=export_client.runner,
            debug=export_client.debug,
            home=export_client.home,
            log_prefix=f"{export_client.log_prefix}:download-fallback",
            stall_timeout_seconds=download_client.stall_timeout_seconds,
            upload_progress_stall_timeout_seconds=download_client.upload_progress_stall_timeout_seconds,
            progress_callback=download_client.progress_callback,
            output_callback=download_client.output_callback,
            raw_output_callback=download_client.raw_output_callback,
            command_callback=download_client.command_callback,
        )

    @staticmethod
    def _read_discussion_source(export_json: Path) -> tuple[str, int] | None:
        try:
            meta = json.loads(export_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return None
        if not isinstance(meta, dict):
            return None
        disc_src = meta.get("discussion_source")
        if not isinstance(disc_src, dict):
            return None
        chat_ref = str(disc_src.get("chat_ref") or "").strip()
        raw_post_id = disc_src.get("post_id")
        if (
            not chat_ref
            or isinstance(raw_post_id, bool)
            or not isinstance(raw_post_id, (int, str))
        ):
            return None
        try:
            post_id = int(raw_post_id)
        except (TypeError, ValueError):
            return None
        if post_id < 1:
            return None
        return chat_ref, post_id

    def _download_dir_for_export(self, export_json: Path) -> Path:
        metadata = self._read_export_metadata(export_json)
        raw_label = metadata.get("label")
        if raw_label:
            named_folder = slugify_label(export_json.stem) or "tanpa-label"
            return self.config.download_root / "berlabel" / named_folder

        plain_name = slugify_label(export_json.stem) or "tanpa-label"
        return self.config.download_root / "biasa" / plain_name

    def _warmup_if_needed(
        self, export_json: Path, download_dir: Path, *, client: TDLClient | None = None
    ) -> None:
        client = client or self.tdl_client
        metadata = self._read_export_metadata(export_json)
        chat_ref = str(metadata.get("chat_ref") or "")
        warmup_url = str(metadata.get("warmup_url") or "")
        if not chat_ref or not warmup_url:
            return

        source = self.state_store.get_source(chat_ref)
        if source is None:
            # A numeric one-off export may deliberately not be persisted as a
            # source, but its export metadata still carries the warmup URL.
            # Warm it up once from the artifact metadata so download does not
            # fail with CHAT_ID_INVALID.
            if not bool(metadata.get("warmup_required")):
                return
            warmup_dir = download_dir / "__warmup"
            try:
                client.download_url(warmup_url, warmup_dir)
            finally:
                shutil.rmtree(warmup_dir, ignore_errors=True)
            return
        if source.warmup_done:
            return

        warmup_dir = download_dir / "__warmup"
        try:
            client.download_url(warmup_url, warmup_dir)
        finally:
            shutil.rmtree(warmup_dir, ignore_errors=True)
        self.state_store.mark_warmup_done(chat_ref)

    def _force_warmup(
        self,
        export_json: Path,
        download_dir: Path,
        failure: TDLCommandError,
        *,
        client: TDLClient | None = None,
    ) -> None:
        """Resolve a chat in the active download session, then allow one retry."""
        client = client or self.tdl_client
        metadata = self._read_export_metadata(export_json)
        chat_ref = str(metadata.get("chat_ref") or "").strip()
        if not chat_ref:
            output = f"{failure.stdout}\n{failure.stderr}\n{failure}"
            match = re.search(r"failed to get result from\s+(-?\d+)", output, re.I)
            if match:
                chat_ref = match.group(1)
        warmup_url = str(metadata.get("warmup_url") or "").strip()
        if not warmup_url and chat_ref:
            media_ids = media_ids_in_export(export_json)
            if media_ids:
                warmup_url = build_telegram_message_url(chat_ref, min(media_ids))
        if not warmup_url:
            raise TDLCommandError(
                failure.command,
                failure.returncode,
                failure.stdout,
                "CHAT_ID_INVALID dan URL warm-up tidak dapat ditentukan dari export JSON.",
            ) from failure

        warmup_dir = download_dir / "__warmup"
        try:
            client.download_url(warmup_url, warmup_dir)
        finally:
            shutil.rmtree(warmup_dir, ignore_errors=True)
        if chat_ref:
            self.state_store.mark_warmup_done(chat_ref)

    @staticmethod
    def _is_chat_id_invalid(exc: TDLCommandError) -> bool:
        output = f"{exc.stdout}\n{exc.stderr}\n{exc}".upper()
        return "CHAT_ID_INVALID" in output

    @staticmethod
    def _read_export_metadata(export_json: Path) -> dict[str, Any]:
        try:
            payload = json.loads(export_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(payload, dict):
            return {}
        metadata = payload.get("tme3bot", {})
        return metadata if isinstance(metadata, dict) else {}

    def _move_to_processing(self, path: Path) -> Path:
        self.config.export_processing_dir.mkdir(parents=True, exist_ok=True)
        destination = unique_path(self.config.export_processing_dir / path.name)
        shutil.move(str(path), str(destination))
        return destination


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path

    counter = 1
    while True:
        candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def build_telegram_message_url(chat_ref: str, message_id: int) -> str:
    cleaned = chat_ref.strip()
    if cleaned.startswith("+"):
        return ""
    if cleaned.startswith("@"):
        return f"https://t.me/{cleaned.lstrip('@')}/{message_id}"

    numeric = cleaned.lstrip("-")
    if numeric.isdigit():
        if cleaned.startswith("-100") and len(cleaned) > 4:
            numeric = cleaned[4:]
        return f"https://t.me/c/{numeric}/{message_id}"

    return f"https://t.me/{cleaned}/{message_id}"


def has_healthy_completions(
    stdout: str, min_speed_bps: float = SOFT_THROTTLE_HEALTHY_SPEED_BPS
) -> bool:
    """Return True if at least one file completed at normal speed in ``stdout``."""
    for raw_line in (stdout or "").splitlines():
        if "... done!" not in raw_line.lower():
            continue
        if not _STALLED_ITEM_RE.search(raw_line):
            continue
        speed_bps = parse_speed_bps(raw_line)
        if speed_bps is None or speed_bps >= min_speed_bps:
            return True
    return False


def extract_stalled_message_ids(stdout: str, stderr: str = "") -> list[int]:
    """Extract sorted message IDs that were actively downloading but never finished."""
    active_ids: set[int] = set()
    completed_ids: set[int] = set()
    combined = f"{stdout or ''}\n{stderr or ''}"
    for raw_line in combined.splitlines():
        match = _STALLED_ITEM_RE.search(raw_line)
        if not match:
            continue
        message_id = int(match.group(1))
        lowered = raw_line.lower()
        if "... done!" in lowered or "... skip" in lowered:
            completed_ids.add(message_id)
        elif "%" in raw_line or " in " in lowered:
            active_ids.add(message_id)
    return sorted(active_ids - completed_ids)


def filter_export_json_excluding_ids(
    src: Path, dst: Path, exclude_ids: set[int]
) -> int:
    """Write a copy of a TDL export JSON excluding ``exclude_ids``; return remaining count."""
    payload = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"Invalid export JSON payload in {src}")
    messages = payload.get("messages")
    if not isinstance(messages, list):
        messages = []
    filtered_messages = [
        message
        for message in messages
        if not (
            isinstance(message, dict)
            and isinstance(message.get("id"), int)
            and message["id"] in exclude_ids
        )
    ]
    filtered_payload = dict(payload)
    filtered_payload["messages"] = filtered_messages
    dst.write_text(
        json.dumps(filtered_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return len(filtered_messages)


def media_ids_in_export(export_json: Path) -> list[int]:
    try:
        payload = json.loads(export_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list):
        return []
    ids: list[int] = []
    for message in messages:
        if (
            isinstance(message, dict)
            and isinstance(message.get("id"), int)
            and has_downloadable_media(message)
        ):
            ids.append(message["id"])
    return ids
