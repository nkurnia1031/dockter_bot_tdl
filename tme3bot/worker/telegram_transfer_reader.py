"""Live read-side access to the Telegram Storage channel for transfers."""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Mapping

from tme3bot.media import has_downloadable_media
from tme3bot.storage_sync import parse_storage_export
from tme3bot.tdl import TDLClient, tdl_access_denial_code
from tme3bot.worker.storage_transfer_executor import normalize_relative_path


class TelegramTransferReaderAdapter:
    """Expose the live reader through the transfer executor's adapter shape."""

    def __init__(self, reader: LiveTelegramTransferReader) -> None:
        self._reader = reader

    def list_folder_items(
        self,
        *,
        folder_id: int | None = None,
        folder_path: str = "",
        recursive: bool = True,
    ) -> list[dict[str, Any]]:
        return self._reader.list_folder_items(
            folder_id=folder_id,
            folder_path=folder_path,
            recursive=recursive,
        )

    def find_existing_item(
        self, *, folder_path: str, display_name: str
    ) -> dict[str, Any] | None:
        return self._reader.find_existing_item(
            folder_path=folder_path,
            display_name=display_name,
        )

    def resolve_item_size(self, item: dict[str, Any]) -> dict[str, Any]:
        return self._reader.resolve_item_size(item)

    def download_item(self, item: dict[str, Any], local_path: Path) -> None:
        self._reader.download_item(item, local_path)

    def delete_item(self, item: dict[str, Any]) -> None:
        del item
        raise RuntimeError(
            "TELEGRAM_SOURCE_MOVE_UNSUPPORTED: TDL tidak menyediakan perintah aman untuk menghapus pesan sumber."
        )


class LiveTelegramTransferReader:
    """Read and download Storage entries through a worker's authenticated TDL lanes.

    The Gateway catalog is not used as the source of truth here. A TDL export
    with matching, non-negative high-water marks supplies enough evidence to
    treat a missing exact-path result as absent for non-destructive transfers
    (while pagination_verified and history_complete remain strictly enforced
    for destructive storage_sync pruning). Known matches remain useful when
    export coverage is incomplete, while unknown results fail closed.
    """

    def __init__(
        self,
        *,
        runtimes: Mapping[str, Any],
        profiles: list[str],
        target_chat: str,
        expected_channel_id: int,
        command_callback: Any = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        self._runtimes = dict(runtimes)
        self._profiles = [str(profile).strip().lower() for profile in profiles if str(profile).strip()]
        self._target_chat = str(target_chat or "").strip()
        self._expected_channel_id = int(expected_channel_id)
        self._command_callback = command_callback
        self._cancel_check = cancel_check or (lambda: False)
        self._inventory_lock = threading.RLock()
        self._inventory_loaded = False
        self._inventory_complete = False
        self._inventory_error = "Inventori Telegram belum dimuat."
        self._items: list[dict[str, Any]] = []

    def _cancelled(self) -> None:
        if self._cancel_check():
            raise RuntimeError("JOB_TERMINATED: transfer Telegram dibatalkan.")

    def _set_command_callback(self, client: Any) -> Any:
        old_callback = getattr(client, "command_callback", None)
        if self._command_callback is not None and hasattr(client, "command_callback"):
            client.command_callback = self._command_callback
        return old_callback

    @staticmethod
    def _restore_command_callback(client: Any, callback: Any) -> None:
        if hasattr(client, "command_callback"):
            client.command_callback = callback

    @contextmanager
    def _command_lane(self, client: Any, lock: Any):
        with lock:
            callback = self._set_command_callback(client)
            try:
                yield
            finally:
                self._restore_command_callback(client, callback)

    def _load_inventory(self) -> None:
        with self._inventory_lock:
            if self._inventory_loaded:
                return
            self._inventory_loaded = True
            if not self._target_chat:
                self._inventory_error = "TDL_ACCESS_TARGET_UNAVAILABLE: tujuan Storage tidak tersedia."
                return

            denied: Exception | None = None
            for index, profile in enumerate(self._profiles):
                runtime = self._runtimes.get(profile)
                client = getattr(runtime, "upload_tdl_client", None)
                lock = getattr(runtime, "upload_operation_lock", None)
                exporter = getattr(client, "export_storage_history", None)
                if runtime is None or not callable(exporter) or lock is None:
                    continue
                self._cancelled()
                try:
                    with self._command_lane(client, lock), tempfile.TemporaryDirectory(
                        prefix="storage-transfer-inventory-"
                    ) as tmp:
                        exported = exporter(
                            self._target_chat,
                            Path(tmp) / "storage-history.json",
                            expected_channel_id=self._expected_channel_id,
                        )
                except Exception as exc:
                    denied = exc
                    if tdl_access_denial_code(exc) and index + 1 < len(self._profiles):
                        continue
                    self._inventory_error = str(exc) or "TDL tidak dapat membaca inventori Storage."
                    return

                if int(getattr(exported, "channel_id", 0) or 0) != self._expected_channel_id:
                    self._inventory_error = "STORAGE_CHANNEL_MISMATCH: ekspor TDL berasal dari channel berbeda."
                    return
                try:
                    parsed = parse_storage_export(getattr(exported, "messages", None))
                except Exception as exc:
                    self._inventory_error = str(exc) or "TDL mengembalikan inventori Storage yang tidak valid."
                    return
                self._items = [
                    {
                        "item_id": int(item["channel_message_id"]),
                        "message_id": int(item["channel_message_id"]),
                        "channel_message_id": int(item["channel_message_id"]),
                        "channel_id": self._expected_channel_id,
                        "chat_id": str(self._expected_channel_id),
                        "folder_path": normalize_relative_path(str(item.get("folder") or "")),
                        "display_name": str(item.get("display_name") or ""),
                        "name": str(item.get("display_name") or ""),
                        "original_name": str(item.get("original_name") or ""),
                        "size": item.get("file_size"),
                        "file_size": item.get("file_size"),
                        "keywords": str(item.get("keywords") or ""),
                    }
                    for item in parsed.items
                ]
                coverage = getattr(exported, "coverage", None)
                coverage = coverage if isinstance(coverage, dict) else {}
                before = coverage.get("latest_before_id")
                after = coverage.get("latest_after_id")
                range_max = coverage.get("range_max_id")
                export_succeeded = coverage.get("export_succeeded")
                iterator_completed = coverage.get("iterator_completed")
                high_water_matches = coverage.get("high_water_matches")
                pagination_verified = coverage.get("pagination_verified")
                history_complete = getattr(exported, "history_complete", False)
                # Non-destructive storage transfers (copy/move) only need a stable
                # TDL export with matching high-water marks. pagination_verified and
                # history_complete remain strictly enforced in tme3bot/tdl.py and
                # tme3bot/storage_sync.py so destructive catalog pruning stays fail-closed.
                stable = (
                    export_succeeded is True
                    and iterator_completed is True
                    and high_water_matches is True
                    and type(before) is int
                    and type(after) is int
                    and type(range_max) is int
                    and before >= 0
                    and before == after == range_max
                )
                self._inventory_complete = bool(stable)
                if stable:
                    self._inventory_error = ""
                else:
                    diagnostics = (
                        f"export_succeeded={export_succeeded}, "
                        f"iterator_completed={iterator_completed}, "
                        f"high_water_matches={high_water_matches}, "
                        f"latest_before_id={before}, "
                        f"latest_after_id={after}, "
                        f"range_max_id={range_max}, "
                        f"pagination_verified={pagination_verified}, "
                        f"history_complete={history_complete}"
                    )
                    self._inventory_error = (
                        "Inventori Telegram tidak lengkap: TDL tidak membuktikan "
                        f"high-water mark yang stabil ({diagnostics})."
                    )
                return

            self._inventory_error = (
                str(denied)
                if denied is not None
                else "PROFILE_SESSION_UNAVAILABLE: tidak ada profil worker untuk membaca Telegram Storage."
            )

    def _require_complete_inventory(self) -> None:
        self._load_inventory()
        if not self._inventory_complete:
            raise RuntimeError(self._inventory_error)

    def record_uploaded(self, item: dict[str, Any]) -> None:
        """Include a confirmed in-job upload in later collision checks."""
        folder = normalize_relative_path(str(item.get("folder_path") or ""))
        name = str(item.get("display_name") or item.get("name") or "").strip()
        if not name:
            return
        record = {**item, "folder_path": folder, "display_name": name, "name": name}
        with self._inventory_lock:
            self._items = [
                existing
                for existing in self._items
                if not (
                    existing.get("folder_path") == folder
                    and existing.get("display_name") == name
                )
            ]
            self._items.append(record)

    def list_folder_items(
        self,
        *,
        folder_id: int | None = None,
        folder_path: str = "",
        recursive: bool = True,
    ) -> list[dict[str, Any]]:
        del folder_id
        self._require_complete_inventory()
        base = normalize_relative_path(folder_path)
        results = []
        for item in self._items:
            item_folder = str(item["folder_path"])
            if not base:
                if recursive or not item_folder:
                    results.append(dict(item))
            elif item_folder == base:
                results.append(dict(item))
            elif recursive and item_folder.startswith(f"{base}/"):
                results.append(dict(item))
        return results

    def find_existing_item(
        self, *, folder_path: str, display_name: str
    ) -> dict[str, Any] | None:
        self._load_inventory()
        base = normalize_relative_path(folder_path)
        name = str(display_name or "").strip()
        match = next(
            (
                item
                for item in self._items
                if item["folder_path"] == base and item["display_name"] == name
            ),
            None,
        )
        if match is not None:
            return dict(match)
        if not self._inventory_complete:
            raise RuntimeError(self._inventory_error)
        return None

    @staticmethod
    def _message_id(item: dict[str, Any]) -> int:
        raw_message_id = item.get("message_id", item.get("channel_message_id"))
        if isinstance(raw_message_id, bool):
            raise ValueError("STORAGE_MESSAGE_ID_INVALID: ID pesan sumber tidak valid.")
        try:
            message_id = int(raw_message_id)
        except (TypeError, ValueError):
            raise ValueError("STORAGE_MESSAGE_ID_INVALID: ID pesan sumber tidak valid.") from None
        if message_id < 1:
            raise ValueError("STORAGE_MESSAGE_ID_INVALID: ID pesan sumber tidak valid.")
        return message_id

    @staticmethod
    def _source_location(item: dict[str, Any]) -> tuple[str | None, str]:
        folder_key = "folder_path" if "folder_path" in item else "folder" if "folder" in item else None
        folder = (
            normalize_relative_path(str(item.get(folder_key) or ""))
            if folder_key is not None
            else None
        )
        name = str(item.get("display_name") or item.get("name") or "").strip()
        return folder, name

    def _validated_source_message(
        self,
        exported: Any,
        *,
        message_id: int,
        requested_folder: str | None,
        requested_name: str,
    ) -> dict[str, Any]:
        expected_peer = TDLClient._expected_channel_peer_id(self._expected_channel_id)
        if int(getattr(exported, "peer_id", 0) or 0) != expected_peer:
            raise RuntimeError("STORAGE_CHANNEL_MISMATCH: ID pesan berasal dari channel berbeda.")
        rows = []
        for row in getattr(exported, "messages", None) or []:
            if not isinstance(row, dict) or isinstance(row.get("id"), bool):
                continue
            try:
                row_id = int(row.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if row_id == message_id:
                rows.append(row)
        if len(rows) != 1 or not has_downloadable_media(rows[0]):
            raise RuntimeError("STORAGE_MESSAGE_MEDIA_MISSING: pesan tidak lagi berisi file Storage.")
        parsed = parse_storage_export(rows)
        source = next(
            (entry for entry in parsed.items if int(entry["channel_message_id"]) == message_id),
            None,
        )
        if source is None or (
            requested_folder is not None
            and normalize_relative_path(str(source.get("folder") or "")) != requested_folder
        ) or (
            requested_name and str(source.get("display_name") or "") != requested_name
        ):
            raise RuntimeError("STORAGE_SOURCE_CHANGED: metadata sumber Telegram sudah berubah.")
        return source

    def resolve_item_size(self, item: dict[str, Any]) -> dict[str, Any]:
        """Read the live file size when the Gateway catalog does not know it."""
        if item.get("size_known") is True:
            return dict(item)
        message_id = self._message_id(item)
        requested_folder, requested_name = self._source_location(item)
        last_error: Exception | None = None
        for index, profile in enumerate(self._profiles):
            runtime = self._runtimes.get(profile)
            client = getattr(runtime, "download_tdl_client", None)
            lock = getattr(runtime, "download_operation_lock", None)
            if runtime is None or client is None or lock is None:
                continue
            self._cancelled()
            try:
                with self._command_lane(client, lock), tempfile.TemporaryDirectory(
                    prefix="storage-transfer-inspect-"
                ) as tmp:
                    exported = client.export_messages(
                        self._target_chat,
                        message_id,
                        Path(tmp) / "selected-message.json",
                        with_content=True,
                        end_id=message_id,
                        raw=True,
                        all_messages=True,
                    )
                    source = self._validated_source_message(
                        exported,
                        message_id=message_id,
                        requested_folder=requested_folder,
                        requested_name=requested_name,
                    )
                    live_size = source.get("file_size")
                    if isinstance(live_size, bool) or not isinstance(live_size, int) or live_size < 0:
                        raise RuntimeError(
                            "STORAGE_SOURCE_SIZE_UNKNOWN: TDL tidak memberikan ukuran file sumber yang valid."
                        )
                    resolved = dict(item)
                    resolved.update(size=live_size, size_known=True)
                    return resolved
            except Exception as exc:
                last_error = exc
                if tdl_access_denial_code(exc) and index + 1 < len(self._profiles):
                    continue
                raise
        raise RuntimeError(
            str(last_error)
            if last_error is not None
            else "PROFILE_SESSION_UNAVAILABLE: worker tidak memiliki lane TDL Download."
        )


    def download_item(self, item: dict[str, Any], local_path: Path) -> None:
        message_id = self._message_id(item)
        requested_folder, requested_name = self._source_location(item)
        last_error: Exception | None = None
        for index, profile in enumerate(self._profiles):
            runtime = self._runtimes.get(profile)
            client = getattr(runtime, "download_tdl_client", None)
            lock = getattr(runtime, "download_operation_lock", None)
            if runtime is None or client is None or lock is None:
                continue
            self._cancelled()
            try:
                with self._command_lane(client, lock), tempfile.TemporaryDirectory(
                    prefix="storage-transfer-download-"
                ) as tmp:
                    root = Path(tmp)
                    export_path = root / "selected-message.json"
                    exported = client.export_messages(
                        self._target_chat,
                        message_id,
                        export_path,
                        with_content=True,
                        end_id=message_id,
                        raw=True,
                        all_messages=True,
                    )
                    source = self._validated_source_message(
                        exported,
                        message_id=message_id,
                        requested_folder=requested_folder,
                        requested_name=requested_name,
                    )
                    download_dir = root / "files"
                    client.download(export_path, download_dir)
                    files = [path for path in download_dir.iterdir() if path.is_file() and not path.is_symlink()]
                    if len(files) != 1:
                        raise RuntimeError("STORAGE_DOWNLOAD_OUTPUT_INVALID: TDL tidak menghasilkan tepat satu file.")
                    expected_size = item.get("size", item.get("file_size"))
                    size_known = item.get("size_known") is True or (
                        "size_known" not in item
                        and isinstance(expected_size, int)
                        and not isinstance(expected_size, bool)
                    )
                    live_size = source.get("file_size")
                    if size_known and isinstance(expected_size, int) and not isinstance(expected_size, bool):
                        if isinstance(live_size, int) and not isinstance(live_size, bool) and live_size != expected_size:
                            raise RuntimeError("STORAGE_SOURCE_CHANGED: ukuran sumber Telegram sudah berubah.")
                        if files[0].stat().st_size != expected_size:
                            raise RuntimeError("STORAGE_DOWNLOAD_SIZE_MISMATCH: ukuran file unduhan tidak cocok.")
                    elif isinstance(live_size, int) and not isinstance(live_size, bool):
                        if files[0].stat().st_size != live_size:
                            raise RuntimeError("STORAGE_DOWNLOAD_SIZE_MISMATCH: ukuran file unduhan tidak cocok.")
                    local_path = Path(local_path)
                    local_path.parent.mkdir(parents=True, exist_ok=True)
                    if local_path.is_symlink():
                        raise RuntimeError("STORAGE_DOWNLOAD_PATH_UNSAFE: tujuan lokal berupa symbolic link.")
                    staged = local_path.with_name(f".{local_path.name}.{uuid.uuid4().hex}.part")
                    try:
                        shutil.copyfile(files[0], staged)
                        os.replace(staged, local_path)
                    finally:
                        staged.unlink(missing_ok=True)
                    return
            except Exception as exc:
                last_error = exc
                if tdl_access_denial_code(exc) and index + 1 < len(self._profiles):
                    continue
                raise

        raise RuntimeError(
            str(last_error)
            if last_error is not None
            else "PROFILE_SESSION_UNAVAILABLE: worker tidak memiliki lane TDL Download."
        )
