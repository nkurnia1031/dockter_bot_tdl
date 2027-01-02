from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from tme3bot.backup_service import BackupService, sha256_file
from tme3bot.command_audit import bounded_output_tail, sanitize_command, sanitize_text
from tme3bot.domain.models import DomainError, utc_now
from tme3bot.database_paths import DatabasePaths, ensure_private_directory
from tme3bot.export_catalog import discard_export_without_media, inspect_export_json
from tme3bot.infrastructure.http_client import JsonHttpError, request_json
from tme3bot.profile_queue import ResourceAwareQueue
from tme3bot.progress_reporter import ProgressReporter
from tme3bot.profile_diagnostics import (
    PROFILE_LOCAL_DIAGNOSTIC_CHECKS,
    PROFILE_LOCAL_DIAGNOSTIC_CODES,
)
from tme3bot.profiles import build_profile_config
from tme3bot.profile_provisioning import profile_bundle_identity
from tme3bot.names import normalize_profile_name
from tme3bot.state import HttpStateStore, StateApiError
from tme3bot.rclone import RcloneRunner
from tme3bot.service import ExportJobResult
from tme3bot.storage_catalog import build_storage_caption
from tme3bot.tdl import (
    ProcessStalledError,
    TDLClient,
    TDLStalledError,
    tdl_session_denial_code,
    tdl_write_denial_code,
)
from tme3bot.tdl_access_fingerprint import normalize_session_fingerprints
from tme3bot.tdl_output import is_tdl_telemetry_line
from tme3bot.utility import (
    DEFAULT_UTILITY_SETTINGS,
    UtilityRunner,
    probe_quickmode_runtime,
    probe_utility_runtime,
)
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
from tme3bot.worker.runtime_settings import WorkerRuntimeSettings
from tme3bot.worker.profile_sessions import ProfileSessionManager
from tme3bot.worker.profile_readiness import (
    ProfileReadinessCanary,
    ProfileReadinessCanaryOperations,
)
from tme3bot.worker.profile_distribution_events import ProfileDistributionEventReporter
from tme3bot.worker.upload_lane import UploadLanePreparer
from tme3bot.worker.command_runner import WorkerCommandRunner
from tme3bot.worker.command_store import WorkerCommandStore
from tme3bot.worker.public_download_links import PublicDownloadLinks
from tme3bot.worker.aria2_runtime import Aria2Runtime
from tme3bot.worker.telegram_upload_verification import TelegramUploadBatchVerifier

LOGGER = logging.getLogger(__name__)
from .executor_support import (
    BAR_ONLY_PROGRESS_KEY,
    CommandMilestoneRecorder,
    ScopedCommandMilestoneRecorder,
    JobOwnerCommandCallback,
    JAKARTA_TZ,
    JobLogSnapshot,
    RUNTIME_STATS_KEY,
    WorkerEventPublisher,
    _PROGRESS_BAR_RE,
    _has_transfer_telemetry,
    _is_named_progress_key,
    _quick_message_matches,
    _utility_progress_message,
    jakarta_timestamp,
    json_value,
    progress_line_key,
    storage_logical_folder,
    storage_relative_folders,
)




























from .executor_backup import BackupExecutorMixin
from .executor_backup_verify import BackupVerificationExecutorMixin
from .executor_chat_send import ChatSendExecutorMixin
from .executor_downloads import DownloadExecutorMixin
from .executor_quickmode import QuickModeExecutorMixin
from .executor_storage import StorageExecutorMixin
from .executor_tdl_access import TdlAccessExecutorMixin
from .executor_safelink import SafelinkExecutorMixin
from .executor_tts import TtsExecutorMixin
from .executor_utility import UtilityExecutorMixin
from .executor_workspace import WorkspaceExecutorMixin
from .job_lifecycle import WORKER_JOB_LIFECYCLE, lifecycle_policy


WORKER_JOB_HANDLER_METHODS = {
    "export": "_export",
    "leave": "_leave",
    "download": "_download",
    "download_clear_failed": "_download_clear_failed",
    "artifact_inventory": "_artifact_inventory",
    "artifact_delete": "_artifact_delete",
    "utility": "_utility",
    "storage_upload": "_storage_upload",
    "chat_send": "_chat_send",
    "storage_download": "_storage_download",
    "storage_rclone_manage": "_storage_rclone_manage",
    "storage_transfer": "_storage_transfer",
    "storage_reconcile": "_storage_reconcile",
    "storage_sync": "_storage_sync",
    "backup_node": "_backup",
    "backup_verify": "_backup_verify",
    "tts": "_tts",
    "tdl_access_verify": "_tdl_access_verify",
    "safelink_resolve": "_safelink_resolve",
}

class WorkerJobExecutor(
    QuickModeExecutorMixin,
    ChatSendExecutorMixin,
    DownloadExecutorMixin,
    UtilityExecutorMixin,
    StorageExecutorMixin,
    TdlAccessExecutorMixin,
    SafelinkExecutorMixin,
    TtsExecutorMixin,
    BackupExecutorMixin,
    BackupVerificationExecutorMixin,
    WorkspaceExecutorMixin,
):
    """Executes domain jobs and publishes JSON events; no UI dependency."""

    def __init__(self, config, profile_manager, publisher: WorkerEventPublisher) -> None:
        self.config = config
        self.profile_manager = profile_manager
        self.publisher = publisher
        self._profile_sessions = ProfileSessionManager(config)
        self.profile_readiness_canaries = ProfileReadinessCanaryOperations(
            ProfileReadinessCanary(
                profile_manager,
                self.diagnose_profile_tdl,
                Path(getattr(config, "temp_root", "/tmp")),
                upload_session_fingerprint=lambda profile: self.available_storage_session_fingerprints(
                    [profile]
                ).get(profile, ""),
            )
        )
        self.upload_lane_preparer = UploadLanePreparer(
            profile_manager=profile_manager,
            session_checker=lambda storage, namespace, home: self._profile_sessions.test_profile_session(
                storage, namespace=namespace, home=home
            ),
            state_path=config.state_file.parent / "upload-lanes.json",
        )
        self.runtime_settings = WorkerRuntimeSettings(
            config.state_file.parent / "worker_settings.json",
            default_storage_profile=getattr(config, "worker_storage_profile", "storage"),
            default_worker_api_token=str(getattr(config, "worker_api_token", "")),
            default_operational_settings={
                "job_stall_timeout_seconds": int(getattr(config, "job_stall_timeout_seconds", 600)),
                "tdl_export_stall_timeout_seconds": int(getattr(config, "tdl_export_stall_timeout_seconds", 300)),
                "tdl_download_stall_timeout_seconds": int(getattr(config, "tdl_download_stall_timeout_seconds", 300)),
                "tdl_upload_stall_timeout_seconds": int(getattr(config, "tdl_upload_stall_timeout_seconds", 1800)),
            },
            default_tts_settings={
                "tts_helper_urls": tuple(getattr(config, "tts_helper_urls", ())),
                "tts_tor_control_hosts": tuple(getattr(config, "tts_tor_control_hosts", ())),
                "tts_tor_control_ports": tuple(getattr(config, "tts_tor_control_ports", ())),
                "tts_part_retries": int(getattr(config, "tts_part_retries", 4)),
                "tts_retry_base_seconds": float(getattr(config, "tts_retry_base_seconds", 2.0)),
                "tts_newnym_after_retries": int(getattr(config, "tts_newnym_after_retries", 3)),
            },
        )
        self._active: dict[str, tuple[str, str]] = {}
        self.boot_id = str(uuid.uuid4())
        self.started_at = utc_now().isoformat()
        self._active_commands: dict[str, dict[str, Any]] = {}
        self._utility_runners: dict[str, UtilityRunner] = {}
        self._rclone_runners: dict[str, RcloneRunner] = {}
        self._backup_services: dict[str, BackupService] = {}
        self._quick_thumbnail_builders: dict[str, QuickThumbnailBuilder] = {}
        self._quick_export_clients: dict[str, Any] = {}
        self._quick_download_clients: dict[str, Any] = {}
        self._quick_active: set[str] = set()
        self._quick_verify_active: set[str] = set()
        self._quick_delete_active: set[str] = set()
        self._quick_stage_jobs: dict[str, str] = {}
        self._cancel_requested: set[str] = set()
        self._cancel_observed: set[str] = set()
        self._cancel_confirmed: set[str] = set()
        self._finalizing: set[str] = set()
        self._rclone_storage_lock = threading.RLock()
        self._archive_link_lock = threading.RLock()
        # Pause/resume process callbacks must complete in the same order as
        # their state changes. Cancellation deliberately does not acquire this
        # lock, so a slow process callback cannot delay Stop.
        self._process_control_lock = threading.RLock()
        self._pause_events: dict[str, threading.Event] = {}
        self._paused_pending_ids: set[str] = set()
        self._known: set[str] = set()
        self._lock = threading.RLock()
        self._job_log = threading.local()
        self._log_snapshots: dict[str, JobLogSnapshot] = {}
        self._quick_log_paths: dict[str, Path] = {}
        self._quick_log_locks: dict[str, threading.RLock] = {}
        self._quick_log_named_progress: dict[str, bool] = {}
        self._quick_log_state_lock = threading.RLock()
        database_paths = DatabasePaths(getattr(config, "database_root", "/database"))
        ensure_private_directory(database_paths.root)
        self.command_store = WorkerCommandStore(
            database_paths.sqlite("worker-command-journal.sqlite3")
        )
        self.public_download_links = PublicDownloadLinks(
            database_paths.sqlite("public-download-links.sqlite3"),
            Path(getattr(config, "utility_workspace_root", "/workspace")),
        )
        self.aria2_runtime = Aria2Runtime(
            state_root=database_paths.aria2_directory(),
            workspace_root=Path(getattr(config, "utility_workspace_root", "/workspace")),
            rpc_url=str(getattr(config, "aria2_rpc_url", "http://aria2:6800/jsonrpc")),
            pikpak_link_provider=self._fetch_pikpak_download_link,
            terabox_link_provider=self._fetch_terabox_download_link,
            yandex_link_provider=self._fetch_yandex_download_link,
            pikpak_trash_provider=self._trash_pikpak_entries,
        )
        self._pikpak_stop = threading.Event()
        self._pikpak_thread: threading.Thread | None = None
        self._job_first_seen: dict[str, float] = {}
        self._batch_first_seen: dict[str, float] = {}
        self._last_dispatched_worker_name: str = ""
        self._orphan_scan_stop = threading.Event()
        self._orphan_scan_thread: threading.Thread | None = None
        self._orphan_scan_lock = threading.Lock()
        self._orphan_scan_interval = self._parse_env_float(
            "TME3_ORPHAN_SCAN_INTERVAL_SECONDS", default=60.0, minimum=0.0
        )
        self._orphan_scan_grace = self._parse_env_float(
            "TME3_ORPHAN_SCAN_GRACE_SECONDS", default=30.0, minimum=0.0
        )

        self.command_runner = WorkerCommandRunner(self.command_store, self)
        self.profile_distribution_events = ProfileDistributionEventReporter(
            config,
            worker_token_provider=self.runtime_settings.worker_api_token,
        )
        self._durable_admission_lock = threading.RLock()
        # Inventory statistics are derived from the JSON file.  Keep a small
        # process-local fingerprint cache so repeated reconciles do not parse
        # unchanged exports again.  The cache is intentionally disposable;
        # a worker restart simply performs one full scan.
        self._inventory_cache: dict[
            tuple[str, str], tuple[tuple[int, int, int], dict[str, Any]]
        ] = {}
        self._jobs = ResourceAwareQueue[dict[str, Any]](
            self._run,
            error_handler=self._unhandled_resource,
            thread_name_prefix="tme3-domain-worker",
        )

    def _pikpak_internal_credentials(self) -> tuple[str, str]:
        live_origin = getattr(self.config, "live_backend_origin", None)
        resolved_origin = live_origin() if callable(live_origin) else live_origin
        backend_url = str(
            resolved_origin
            or getattr(self.config, "backend_api_url", "")
            or ""
        ).strip()
        internal_token = str(getattr(self.config, "backend_internal_token", "") or "").strip()
        return backend_url, internal_token

    def _fetch_pikpak_download_link(self, account_id: str, file_id: str) -> dict[str, Any]:
        from urllib.parse import quote
        from tme3bot.worker.aria2_pikpak import (
            PikpakLinkBlockedError,
            PikpakLinkRejectedError,
            PikpakLinkTransientError,
        )

        backend_url, internal_token = self._pikpak_internal_credentials()
        if not backend_url or not internal_token:
            raise PikpakLinkTransientError("Gateway internal API belum dikonfigurasi pada worker.")
        path = (
            f"/internal/v1/pikpak/accounts/{quote(str(account_id), safe='')}"
            f"/files/{quote(str(file_id), safe='')}/link"
        )
        try:
            return request_json(backend_url, internal_token, "POST", path, {}, timeout=30)
        except JsonHttpError as exc:
            error = exc.payload.get("error") if isinstance(exc.payload, dict) else None
            code = str(error.get("code") or "") if isinstance(error, dict) else ""
            message = str(error.get("message") or "") if isinstance(error, dict) else ""
            details = error.get("details") if isinstance(error, dict) else None
            if code == "PIKPAK_CAPTCHA_REQUIRED":
                captcha_url = str(details.get("captcha_url") or "") if isinstance(details, dict) else ""
                raise PikpakLinkBlockedError(
                    message or "PikPak meminta verifikasi captcha.",
                    captcha_url=captcha_url,
                ) from None
            if code in {"PIKPAK_TOKEN_REJECTED", "PIKPAK_ACCOUNT_NOT_FOUND"}:
                raise PikpakLinkRejectedError(
                    message or "Token akun PikPak tidak valid."
                ) from None
            raise PikpakLinkTransientError(
                message or "Gagal sementara meminta link PikPak dari Gateway."
            ) from None
        except Exception as exc:
            raise PikpakLinkTransientError(
                "Gateway tidak dapat dihubungi untuk membuat link PikPak."
            ) from exc

    def _fetch_terabox_download_link(self, batch_id: str, file_id: str) -> dict[str, Any]:
        from urllib.parse import quote
        from tme3bot.worker.aria2_pikpak import (
            PikpakLinkTransientError,
            TeraBoxLinkRejectedError,
        )

        backend_url, internal_token = self._pikpak_internal_credentials()
        if not backend_url or not internal_token:
            raise PikpakLinkTransientError("Gateway internal API belum dikonfigurasi pada worker.")
        path = (
            f"/internal/v1/pikpak/terabox/batches/{quote(str(batch_id), safe='')}"
            f"/files/{quote(str(file_id), safe='')}/link"
        )
        try:
            return request_json(backend_url, internal_token, "POST", path, {}, timeout=30)
        except JsonHttpError as exc:
            error = exc.payload.get("error") if isinstance(exc.payload, dict) else None
            code = str(error.get("code") or "") if isinstance(error, dict) else ""
            message = str(error.get("message") or "") if isinstance(error, dict) else ""
            if code.startswith("TERABOX_") and exc.status in {404, 409, 422}:
                raise TeraBoxLinkRejectedError(code, message) from None
            raise PikpakLinkTransientError(
                message or "Gagal sementara meminta link TeraBox dari Gateway."
            ) from None
        except Exception as exc:
            raise PikpakLinkTransientError(
                "Gateway tidak dapat dihubungi untuk membuat link TeraBox."
            ) from exc

    def _fetch_yandex_download_link(self, batch_id: str, file_id: str) -> dict[str, Any]:
        from urllib.parse import quote
        from tme3bot.worker.aria2_pikpak import (
            PikpakLinkTransientError,
            TeraBoxLinkRejectedError,
        )

        backend_url, internal_token = self._pikpak_internal_credentials()
        if not backend_url or not internal_token:
            raise PikpakLinkTransientError("Gateway internal API belum dikonfigurasi pada worker.")
        path = f"/internal/v1/pikpak/yandex/batches/{quote(str(batch_id), safe='')}/link"
        try:
            return request_json(
                backend_url,
                internal_token,
                "POST",
                path,
                {"file_id": str(file_id)},
                timeout=30,
            )
        except JsonHttpError as exc:
            error = exc.payload.get("error") if isinstance(exc.payload, dict) else None
            code = str(error.get("code") or "") if isinstance(error, dict) else ""
            message = str(error.get("message") or "") if isinstance(error, dict) else ""
            if code.startswith("YANDEX_") and exc.status in {404, 409, 422}:
                raise TeraBoxLinkRejectedError(code, message) from None
            raise PikpakLinkTransientError(
                message or "Gagal sementara meminta link Yandex Disk dari Gateway."
            ) from None
        except Exception as exc:
            raise PikpakLinkTransientError(
                "Gateway tidak dapat dihubungi untuk membuat link Yandex Disk."
            ) from exc

    def _trash_pikpak_entries(
        self,
        account_id: str,
        ids: list[str],
        only_if_empty: bool = False,
    ) -> dict[str, Any]:
        from urllib.parse import quote
        from tme3bot.worker.aria2_pikpak import (
            PikpakTrashBlockedError,
            PikpakTrashRejectedError,
            PikpakTrashTransientError,
        )

        backend_url, internal_token = self._pikpak_internal_credentials()
        if not backend_url or not internal_token:
            raise PikpakTrashTransientError("Gateway internal API belum dikonfigurasi pada worker.")
        path = f"/internal/v1/pikpak/accounts/{quote(str(account_id), safe='')}/files/trash"
        payload = {"ids": [str(item) for item in ids], "only_if_empty": bool(only_if_empty)}
        try:
            return request_json(backend_url, internal_token, "POST", path, payload, timeout=30)
        except JsonHttpError as exc:
            error = exc.payload.get("error") if isinstance(exc.payload, dict) else None
            code = str(error.get("code") or "") if isinstance(error, dict) else ""
            message = str(error.get("message") or "") if isinstance(error, dict) else ""
            details = error.get("details") if isinstance(error, dict) else None
            if code == "PIKPAK_CAPTCHA_REQUIRED":
                captcha_url = str(details.get("captcha_url") or "") if isinstance(details, dict) else ""
                raise PikpakTrashBlockedError(
                    message or "PikPak meminta verifikasi captcha.",
                    captcha_url=captcha_url,
                ) from None
            if code in {
                "PIKPAK_TOKEN_REJECTED",
                "PIKPAK_FORBIDDEN",
                "PIKPAK_SCOPE_INSUFFICIENT",
                "PIKPAK_ACCOUNT_NOT_FOUND",
            }:
                raise PikpakTrashRejectedError(
                    message or "Token atau izin akun PikPak ditolak saat memindahkan ke Trash."
                ) from None
            raise PikpakTrashTransientError(
                message or "Gagal sementara memindahkan item PikPak ke Trash lewat Gateway."
            ) from None
        except Exception as exc:
            raise PikpakTrashTransientError(
                "Gateway tidak dapat dihubungi untuk memindahkan item PikPak ke Trash."
            ) from exc

    def _pikpak_tick_loop(self) -> None:
        while not self._pikpak_stop.wait(2.0):
            try:
                self.aria2_runtime.pikpak_downloads.tick()
            except Exception:
                LOGGER.warning("PikPak Aria2 scheduler tick failed")

    def create_storage_download_link(
        self, file_path: str, *, public_base_url: str, job_id: str, provider: str
    ) -> dict[str, str]:
        return self.public_download_links.create(
            file_path,
            public_base_url=public_base_url,
            job_id=job_id,
            provider=provider,
        )

    def aria2_health(self) -> dict[str, object]:
        return self.aria2_runtime.health()

    def aria2_recovery_settings(self) -> dict[str, int]:
        return self.aria2_runtime.recovery_settings()

    def update_aria2_recovery_settings(self, payload: object) -> dict[str, int]:
        return self.aria2_runtime.update_recovery_settings(payload)

    def aria2_rpc(
        self, request_payload: dict[str, Any], *, requested_directory: str = ""
    ) -> dict[str, Any]:
        return self.aria2_runtime.rpc(
            request_payload, requested_directory=requested_directory
        )

    def aria2_rpc_with_cookie(
        self, request_payload: dict[str, Any], cookie_file: bytes
    ) -> dict[str, Any]:
        return self.aria2_runtime.rpc(
            request_payload, cookie_file=cookie_file
        )

    def aria2_ui_asset_path(self, asset_path: str) -> Path | None:
        return self.aria2_runtime.ui_asset_path(asset_path)

    def aria2_bunkr_links_preview(self, payload: object) -> dict[str, Any]:
        return self.aria2_runtime.bunkr_links_preview(payload)

    def aria2_bunkr_links_enqueue(self, payload: object) -> dict[str, Any]:
        return self.aria2_runtime.bunkr_links_enqueue(payload)

    def aria2_bunkr_links_tasks(self) -> dict[str, Any]:
        return self.aria2_runtime.bunkr_links_tasks()

    def aria2_bunkr_link_task_control(
        self, gid: str, action: str, payload: object = None
    ) -> dict[str, Any]:
        return self.aria2_runtime.bunkr_link_task_control(gid, action, payload)

    def aria2_pikpak_enqueue(self, payload: object) -> dict[str, Any]:
        return self.aria2_runtime.pikpak_downloads_enqueue(payload)

    def aria2_pikpak_batches(self) -> dict[str, Any]:
        return self.aria2_runtime.pikpak_downloads_batches()

    def aria2_pikpak_tasks(self, batch_id: str | None = None) -> dict[str, Any]:
        return self.aria2_runtime.pikpak_downloads_tasks(batch_id=batch_id)

    def aria2_pikpak_task_control(self, task_key: str, action: str) -> dict[str, Any]:
        return self.aria2_runtime.pikpak_download_control(task_key, action)

    def aria2_pikpak_batch_control(self, batch_id: str, action: str) -> dict[str, Any]:
        return self.aria2_runtime.pikpak_batch_control(batch_id, action)

    def storage_download_links(self) -> list[dict[str, str]]:
        return self.public_download_links.active_links(exclude_providers={"download_zip"})

    def storage_download_public_file(self, token: str) -> dict[str, str] | None:
        return self.public_download_links.public_file(token)

    def revoke_storage_download_link(self, link_id: str) -> dict[str, str | bool]:
        return self.public_download_links.revoke(link_id)

    def revoke_download_archive_link(self, job_id: str, link_id: str) -> dict[str, str | bool]:
        return self.public_download_links.revoke(
            link_id,
            expected_job_id=str(job_id),
            expected_provider="download_zip",
        )

    @staticmethod
    def _format_public_download_link(item: dict[str, str]) -> dict[str, Any]:
        base = str(item["public_base_url"]).rstrip("/")
        return {
            "id": item["id"],
            "file_name": item["file_name"],
            "url": f"{base}/public/download/{item['token']}",
            "created_at": item["created_at"],
            "expires_at": item.get("expires_at"),
        }

    def _workspace_root_resolved(self) -> Path:
        return Path(getattr(self.config, "utility_workspace_root", "/workspace")).resolve()

    @staticmethod
    def _safe_workspace_dir(path: Path, workspace_root: Path) -> Path | None:
        if path.is_symlink():
            return None
        abs_path = Path(os.path.abspath(path))
        try:
            relative = abs_path.relative_to(workspace_root)
        except ValueError:
            return None
        if any(part in {"", ".", ".."} for part in relative.parts):
            return None
        current = workspace_root
        if current.is_symlink():
            return None
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return None
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(workspace_root)
        except (OSError, ValueError):
            return None
        if not resolved.is_dir():
            return None
        return resolved

    @staticmethod
    def _collect_safe_archive_files(target_dir: Path, workspace_root: Path) -> list[Path]:
        files: list[Path] = []
        for item in sorted(target_dir.rglob("*")):
            if item.is_symlink():
                continue
            try:
                rel = item.relative_to(target_dir)
            except ValueError:
                continue
            if any(part in {"", ".", ".."} for part in rel.parts):
                continue
            cur = target_dir
            has_symlink_parent = False
            for part in rel.parts:
                cur = cur / part
                if cur.is_symlink():
                    has_symlink_parent = True
                    break
            if has_symlink_parent:
                continue
            try:
                resolved = item.resolve(strict=True)
                resolved.relative_to(target_dir)
                resolved.relative_to(workspace_root)
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                files.append(resolved)
        return files

    def _profile_session_config(self, profile: str | None) -> Any:
        profile_name = str(profile or "").strip().lower()
        profile_manager = getattr(self, "profile_manager", None)
        if profile_name and profile_manager is not None:
            try:
                return profile_manager.session_config(profile_name)
            except Exception:
                return self.config
        return self.config

    def _resolve_download_artifact_dir(
        self, artifact_key: str, *, profile: str | None = None
    ) -> Path | None:
        from tme3bot.url_parser import slugify_label

        raw_name = str(artifact_key or "").strip()
        if (
            not raw_name
            or "/" in raw_name
            or "\\" in raw_name
            or Path(raw_name).name != raw_name
            or not raw_name.lower().endswith(".json")
        ):
            return None
        profile_config = self._profile_session_config(profile)
        download_root = Path(profile_config.download_root)
        workspace_root = self._workspace_root_resolved()
        folder_slug = slugify_label(Path(raw_name).stem) or "tanpa-label"

        has_label = False
        done_dir_raw = getattr(profile_config, "export_done_dir", None)
        if done_dir_raw is not None:
            try:
                done_dir = Path(done_dir_raw).resolve(strict=False)
                done_json = Path(done_dir_raw) / raw_name
                if not done_json.is_symlink() and done_json.is_file():
                    resolved_json = done_json.resolve(strict=True)
                    resolved_json.relative_to(done_dir)
                    payload = json.loads(resolved_json.read_text(encoding="utf-8"))
                    if isinstance(payload, dict) and isinstance(payload.get("tme3bot"), dict):
                        has_label = bool(payload["tme3bot"].get("label"))
            except (OSError, ValueError):
                has_label = False

        order = ("berlabel", "biasa") if has_label else ("biasa", "berlabel")
        for bucket in order:
            candidate = download_root / bucket / folder_slug
            safe = self._safe_workspace_dir(candidate, workspace_root)
            if safe is not None:
                return safe
        return None

    def download_archive_link_status(
        self, job_id: str, artifact_key: str, *, profile: str | None = None
    ) -> dict[str, Any]:
        workspace_root = self._workspace_root_resolved()
        target_dir = self._resolve_download_artifact_dir(artifact_key, profile=profile)
        files = (
            self._collect_safe_archive_files(target_dir, workspace_root)
            if target_dir is not None
            else []
        )
        active = next(
            (
                item
                for item in self.public_download_links.active_links(providers={"download_zip"})
                if item.get("job_id") == str(job_id)
            ),
            None,
        )
        link_payload = self._format_public_download_link(active) if active is not None else None
        return {
            "available": bool(target_dir is not None and len(files) > 0),
            "file_count": len(files),
            "folder_name": target_dir.name if target_dir is not None else "",
            "link": link_payload,
        }

    def create_download_archive_link(
        self,
        job_id: str,
        artifact_key: str,
        *,
        public_base_url: str,
        ttl_seconds: int = 3600,
        profile: str | None = None,
    ) -> dict[str, Any]:
        import zipfile

        normalized_base_url = PublicDownloadLinks.normalize_public_base_url(public_base_url)
        lock = getattr(self, "_archive_link_lock", None) or nullcontext()
        with lock:
            status = self.download_archive_link_status(job_id, artifact_key, profile=profile)
            if status.get("link") is not None:
                return status
            workspace_root = self._workspace_root_resolved()
            target_dir = self._resolve_download_artifact_dir(artifact_key, profile=profile)
            if target_dir is None:
                raise FileNotFoundError("Folder hasil download tidak lagi tersedia di worker.")
            files = self._collect_safe_archive_files(target_dir, workspace_root)
            if not files:
                raise FileNotFoundError("File hasil download tidak lagi tersedia di worker.")

            tmp_dir = workspace_root / ".tmp-download-zips"
            if tmp_dir.is_symlink():
                raise ValueError("Direktori sementara ZIP tidak aman.")
            tmp_dir.mkdir(parents=True, exist_ok=True)
            safe_tmp_dir = self._safe_workspace_dir(tmp_dir, workspace_root)
            if safe_tmp_dir is None:
                raise ValueError("Direktori sementara ZIP berada di luar Workspace.")

            safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", target_dir.name).strip("._-") or "download"
            job_digest = hashlib.sha256(str(job_id).encode("utf-8")).hexdigest()[:8]
            zip_path = safe_tmp_dir / f"{safe_stem}_{job_digest}.zip"
            if zip_path.is_symlink():
                raise ValueError("Target arsip ZIP tidak valid.")

            fd, raw_tmp = tempfile.mkstemp(prefix=".zip-", suffix=".tmp", dir=str(safe_tmp_dir))
            tmp_zip = Path(raw_tmp)
            try:
                with os.fdopen(fd, "wb") as handle:
                    with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_STORED) as zf:
                        for item in files:
                            zf.write(item, arcname=item.relative_to(target_dir).as_posix())
                os.replace(tmp_zip, zip_path)
            except Exception:
                tmp_zip.unlink(missing_ok=True)
                raise

            try:
                created = self.public_download_links.create(
                    zip_path,
                    public_base_url=normalized_base_url,
                    job_id=job_id,
                    provider="download_zip",
                    ttl_seconds=ttl_seconds,
                )
            except Exception:
                zip_path.unlink(missing_ok=True)
                raise
            return {
                "available": True,
                "file_count": len(files),
                "folder_name": target_dir.name,
                "link": self._format_public_download_link(created),
            }

    @staticmethod
    def _parse_env_float(name: str, *, default: float, minimum: float = 0.0) -> float:
        raw = str(os.getenv(name, "") or "").strip()
        if not raw:
            return default
        try:
            value = float(raw)
        except ValueError:
            return default
        if value < minimum:
            return minimum
        return value

    def _resolve_orphan_scan_worker_name(self, override: str | None = None) -> str:
        explicit = str(override or "").strip()
        if explicit:
            return explicit
        remembered = str(getattr(self, "_last_dispatched_worker_name", "") or "").strip()
        if remembered:
            return remembered
        return str(getattr(self.config, "backup_node_name", "") or "").strip()

    def _gateway_internal_credentials(self) -> tuple[str, str]:
        return self._pikpak_internal_credentials()

    def _fetch_gateway_active_jobs(self, worker_name: str) -> dict[str, Any]:
        from urllib.parse import quote

        backend_url, internal_token = self._gateway_internal_credentials()
        if not backend_url or not internal_token:
            raise RuntimeError("Gateway internal API belum dikonfigurasi pada worker.")
        path = f"/internal/v1/workers/{quote(str(worker_name), safe='')}/active-jobs"
        return request_json(backend_url, internal_token, "GET", path, timeout=15)

    @staticmethod
    def _orphan_scan_result(
        *,
        worker: str,
        checked: bool,
        skipped_reason: str | None = None,
        scanned_jobs: int = 0,
        scanned_pikpak_batches: int = 0,
        cancelled_job_ids: list[str] | None = None,
        cancelled_pikpak_batch_ids: list[str] | None = None,
        skipped_grace_job_ids: list[str] | None = None,
        skipped_grace_pikpak_batch_ids: list[str] | None = None,
        errors: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "worker": worker,
            "checked": checked,
            "skipped_reason": skipped_reason,
            "scanned_jobs": scanned_jobs,
            "scanned_pikpak_batches": scanned_pikpak_batches,
            "cancelled_job_ids": cancelled_job_ids or [],
            "cancelled_pikpak_batch_ids": cancelled_pikpak_batch_ids or [],
            "skipped_grace_job_ids": skipped_grace_job_ids or [],
            "skipped_grace_pikpak_batch_ids": skipped_grace_pikpak_batch_ids or [],
            "errors": errors or [],
        }

    def _active_local_pikpak_batches(self) -> list[dict[str, Any]]:
        runtime = getattr(self, "aria2_runtime", None)
        if runtime is None:
            return []
        try:
            payload = runtime.pikpak_downloads_batches()
        except Exception:
            LOGGER.warning("Orphan scan could not inspect local PikPak batches", exc_info=True)
            return []
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []
        active: list[dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            bid = str(entry.get("batch_id") or "").strip()
            if not bid:
                continue
            is_active = (
                not bool(entry.get("all_terminal", False))
                or bool(entry.get("has_active", False))
                or int(entry.get("cancellable_count") or 0) > 0
            )
            if is_active:
                active.append(entry)
        return active

    def scan_orphan_jobs(
        self,
        *,
        worker_name: str | None = None,
        ignore_grace: bool = False,
        skip_if_idle: bool = False,
    ) -> dict[str, Any]:
        """Fail-safe scan cancelling local Gateway jobs & PikPak batches absent from Gateway."""
        lock = getattr(self, "_orphan_scan_lock", None)
        guard = lock if lock is not None else nullcontext()
        with guard:
            resolved_worker = self._resolve_orphan_scan_worker_name(worker_name)
            now_mono = time.monotonic()
            now_wall = time.time()
            grace = float(getattr(self, "_orphan_scan_grace", 30.0))

            snapshot = self.active_jobs_snapshot()
            local_job_ids = [
                str(jid)
                for jid in (snapshot.get("active_job_ids") or [])
                if str(jid).strip()
            ]
            local_batches = self._active_local_pikpak_batches()
            local_batch_ids = [str(b["batch_id"]) for b in local_batches]

            with self._lock:
                first_seen = getattr(self, "_job_first_seen", {})
                for jid in local_job_ids:
                    first_seen.setdefault(jid, now_mono)
                for key in [k for k in first_seen if k not in local_job_ids]:
                    first_seen.pop(key, None)

                batch_seen = getattr(self, "_batch_first_seen", {})
                for bid in local_batch_ids:
                    batch_seen.setdefault(bid, now_mono)
                for key in [k for k in batch_seen if k not in local_batch_ids]:
                    batch_seen.pop(key, None)

            if skip_if_idle and not local_job_ids and not local_batch_ids:
                return self._orphan_scan_result(
                    worker=resolved_worker,
                    checked=True,
                    skipped_reason="idle",
                )

            if not resolved_worker:
                return self._orphan_scan_result(
                    worker="",
                    checked=False,
                    skipped_reason="worker_name_missing",
                    scanned_jobs=len(local_job_ids),
                    scanned_pikpak_batches=len(local_batch_ids),
                )

            try:
                gateway_state = self._fetch_gateway_active_jobs(resolved_worker)
            except Exception as exc:
                LOGGER.warning(
                    "Orphan scan skipped (fail-safe): Gateway unreachable for worker %s: %s",
                    resolved_worker,
                    exc,
                )
                return self._orphan_scan_result(
                    worker=resolved_worker,
                    checked=False,
                    skipped_reason=f"gateway_unreachable: {str(exc)[:160]}",
                    scanned_jobs=len(local_job_ids),
                    scanned_pikpak_batches=len(local_batch_ids),
                )

            if (
                not isinstance(gateway_state, dict)
                or gateway_state.get("authoritative") is not True
                or not isinstance(gateway_state.get("active_job_ids"), list)
                or not isinstance(gateway_state.get("active_pikpak_batch_ids"), list)
            ):
                LOGGER.warning(
                    "Orphan scan skipped (fail-safe): non-authoritative Gateway response for worker %s",
                    resolved_worker,
                )
                return self._orphan_scan_result(
                    worker=resolved_worker,
                    checked=False,
                    skipped_reason="gateway_non_authoritative",
                    scanned_jobs=len(local_job_ids),
                    scanned_pikpak_batches=len(local_batch_ids),
                )

            gateway_job_ids = {
                str(jid).strip()
                for jid in gateway_state["active_job_ids"]
                if str(jid).strip()
            }
            gateway_batch_ids = {
                str(bid).strip()
                for bid in gateway_state["active_pikpak_batch_ids"]
                if str(bid).strip()
            }

            cancelled_job_ids: list[str] = []
            skipped_grace_job_ids: list[str] = []
            cancelled_batch_ids: list[str] = []
            skipped_grace_batch_ids: list[str] = []
            errors: list[str] = []

            for jid in local_job_ids:
                if jid in gateway_job_ids:
                    continue
                with self._lock:
                    seen_at = getattr(self, "_job_first_seen", {}).get(jid, now_mono)
                if not ignore_grace and (now_mono - seen_at) < grace:
                    skipped_grace_job_ids.append(jid)
                    continue
                try:
                    self.cancel(jid)
                    cancelled_job_ids.append(jid)
                except Exception as exc:
                    errors.append(f"job:{jid}: {str(exc)[:120]}")

            for batch in local_batches:
                bid = str(batch["batch_id"])
                if bid in gateway_batch_ids:
                    continue
                created_at = float(batch.get("created_at") or 0.0)
                if created_at > 0:
                    age = max(0.0, now_wall - created_at)
                else:
                    with self._lock:
                        seen_at = getattr(self, "_batch_first_seen", {}).get(bid, now_mono)
                    age = max(0.0, now_mono - seen_at)
                if not ignore_grace and age < grace:
                    skipped_grace_batch_ids.append(bid)
                    continue
                try:
                    self.aria2_pikpak_batch_control(bid, "cancel")
                    cancelled_batch_ids.append(bid)
                except Exception as exc:
                    errors.append(f"pikpak:{bid}: {str(exc)[:120]}")

            if cancelled_job_ids or cancelled_batch_ids:
                LOGGER.info(
                    "Orphan scan cancelled %d job(s) and %d PikPak batch(es) on worker %s",
                    len(cancelled_job_ids),
                    len(cancelled_batch_ids),
                    resolved_worker,
                )

            return self._orphan_scan_result(
                worker=resolved_worker,
                checked=True,
                scanned_jobs=len(local_job_ids),
                scanned_pikpak_batches=len(local_batch_ids),
                cancelled_job_ids=cancelled_job_ids,
                cancelled_pikpak_batch_ids=cancelled_batch_ids,
                skipped_grace_job_ids=skipped_grace_job_ids,
                skipped_grace_pikpak_batch_ids=skipped_grace_batch_ids,
                errors=errors,
            )

    def _orphan_scan_loop(self) -> None:
        interval = max(0.05, float(getattr(self, "_orphan_scan_interval", 60.0)))
        while not self._orphan_scan_stop.wait(interval):
            try:
                self.scan_orphan_jobs(ignore_grace=False, skip_if_idle=True)
            except Exception:
                LOGGER.warning("Periodic orphan job scan failed", exc_info=True)

    def stop_orphan_scanner(self) -> None:
        stop_event = getattr(self, "_orphan_scan_stop", None)
        if stop_event is not None:
            stop_event.set()

    def start(self) -> None:
        # Vault bundles are distributed only by an explicit operator action.
        # Startup prepares the derived local Upload lane without replacing any
        # local profile session from the vault.
        self.prepare_upload_lanes()
        self._recover_legacy_quick_stages()
        self.publisher.attach_outbox(self.command_store)
        self._jobs.start()
        self.publisher.start_sender()
        self.command_runner.start()
        pikpak_stop = getattr(self, "_pikpak_stop", None)
        if pikpak_stop is not None and getattr(self, "aria2_runtime", None) is not None:
            pikpak_thread = getattr(self, "_pikpak_thread", None)
            if pikpak_thread is None or not pikpak_thread.is_alive():
                pikpak_stop.clear()
                self._pikpak_thread = threading.Thread(
                    target=self._pikpak_tick_loop,
                    daemon=True,
                    name="tme3-pikpak-aria2",
                )
                self._pikpak_thread.start()
        orphan_stop = getattr(self, "_orphan_scan_stop", None)
        orphan_interval = float(getattr(self, "_orphan_scan_interval", 60.0))
        if orphan_stop is not None and orphan_interval > 0:
            orphan_thread = getattr(self, "_orphan_scan_thread", None)
            if orphan_thread is None or not orphan_thread.is_alive():
                orphan_stop.clear()
                self._orphan_scan_thread = threading.Thread(
                    target=self._orphan_scan_loop,
                    daemon=True,
                    name="tme3-orphan-scanner",
                )
                self._orphan_scan_thread.start()
        self._publish_storage_upload_recoveries()
        self._publish_command_recoveries()

    def _publish_command_recoveries(self) -> None:
        """Report interrupted durable commands without replaying external effects."""
        store = getattr(self, "command_store", None)
        publisher = getattr(self, "publisher", None)
        list_commands = getattr(store, "list_recovery_commands", None)
        if not callable(list_commands) or publisher is None:
            return
        for command in list_commands():
            command_id = str(command.get("command_id") or "")
            job_id = str(command.get("job_id") or "")
            kind = str(command.get("kind") or "unknown")
            if not command_id or not job_id:
                continue
            try:
                policy = lifecycle_policy(kind)
                publisher.begin(job_id, command.get("event_sequence_start"))
                publisher.bind_command(
                    job_id,
                    command_id,
                    int(command.get("attempt") or 1),
                    str(command.get("dispatch_token") or ""),
                )
                worker = str(command.get("worker") or "")
                if worker:
                    publisher.bind_job_worker(job_id, worker)
                reconcile = policy.restart_policy == "report_reconciliation"
                checkpoint = command.get("checkpoint")
                checkpoint = checkpoint if isinstance(checkpoint, dict) else {}
                checkpoint_progress = checkpoint.get("progress")
                checkpoint_progress = (
                    checkpoint_progress if isinstance(checkpoint_progress, dict) else {}
                )
                previous_phase = str(
                    checkpoint_progress.get("phase")
                    or command.get("phase")
                    or "unknown"
                )
                recovery_events: list[dict[str, Any]] = []
                restart_result = {
                    "value": {
                        "outcome": "needs_reconciliation" if reconcile else "failed",
                        "interrupted_by_worker_restart": True,
                        "kind": kind,
                    }
                }
                if kind == "artifact_delete":
                    delete_items = self._reconcile_interrupted_artifact_deletes(command)
                    restart_result["value"]["artifact_delete_recovery"] = {
                        "items": delete_items,
                    }
                    recovery_events.extend(
                        {
                            "status": "running",
                            "event_type": "artifact.delete.missing",
                            "result": {"artifact_key": item["artifact_key"]},
                        }
                        for item in delete_items
                        if item["status"] == "missing"
                    )
                recovery_event = {
                    "status": "failed",
                    "event_type": "worker.restart_interrupted",
                    "progress": {
                        "phase": "restart_interrupted",
                        "finished_at": utc_now().isoformat(),
                        "previous_phase": previous_phase,
                        "restart_recovery": {
                            "status": "needs_reconciliation" if reconcile else "failed",
                            "policy": policy.restart_policy,
                            "worker_confirmed_stopped": False,
                            "external_outcome_may_be_ambiguous": reconcile,
                        },
                    },
                    "result": restart_result,
                    "error": {
                        "code": (
                            "WORKER_RESTART_RECONCILIATION_REQUIRED"
                            if reconcile
                            else "WORKER_RESTART_INTERRUPTED"
                        ),
                        "message": (
                            "Worker dimulai ulang saat job berjalan. Efek eksternal mungkin sudah terjadi; "
                            "job tidak dijalankan ulang otomatis dan perlu diperiksa."
                            if reconcile
                            else "Worker dimulai ulang saat job berjalan. Job ditandai gagal dan tidak dijalankan ulang otomatis."
                        ),
                    },
                }
                recovery_events.append(recovery_event)
                append_recovery_events = getattr(
                    store, "append_recovery_events_once", None
                )
                emit_recovery_events = getattr(
                    publisher, "emit_recovery_events_once", None
                )
                if callable(append_recovery_events) and callable(emit_recovery_events):
                    if not emit_recovery_events(
                        job_id,
                        command_id,
                        reported_phase="recovery_reported",
                        events=recovery_events,
                    ):
                        continue
                else:
                    for event in recovery_events:
                        publisher.emit(
                            job_id,
                            event["status"],
                            event["event_type"],
                            progress=event.get("progress"),
                            result=event.get("result"),
                            error=event.get("error"),
                        )
                    store.mark_recovery_reported(command_id)
            except Exception:
                LOGGER.exception(
                    "Could not report interrupted worker command %s", command_id
                )

    def _reconcile_interrupted_artifact_deletes(
        self, command: dict[str, Any]
    ) -> list[dict[str, str]]:
        """Check only deletes that were durably started before worker restart."""
        profile = str(command.get("profile") or "").strip()
        keys = command.get("started_artifact_keys")
        if not profile or not isinstance(keys, list):
            return []
        try:
            runtime = self.profile_manager.runtime(profile)
            roots = (
                Path(runtime.config.export_pending_dir),
                Path(runtime.config.export_failed_dir),
            )
        except Exception:
            return [
                {"artifact_key": str(key), "status": "unverified"}
                for key in keys
                if isinstance(key, str) and key
            ]

        outcomes: list[dict[str, str]] = []
        for raw_key in keys:
            key = str(raw_key or "")
            if not key or Path(key).name != key or not key.lower().endswith(".json"):
                outcomes.append({"artifact_key": key, "status": "unverified"})
                continue
            present = False
            unverified = False
            for root in roots:
                try:
                    resolved_root = root.resolve()
                    candidate = (resolved_root / key).resolve(strict=True)
                    candidate.relative_to(resolved_root)
                    candidate.stat()
                    present = True
                    break
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    unverified = True
            outcomes.append(
                {
                    "artifact_key": key,
                    "status": "present" if present else "unverified" if unverified else "missing",
                }
            )
        return outcomes

    def _publish_storage_upload_recoveries(self) -> None:
        """Report durable per-file states for Storage commands interrupted by a restart."""
        store = getattr(self, "command_store", None)
        publisher = getattr(self, "publisher", None)
        list_commands = getattr(store, "list_storage_reconciliation_commands", None)
        if not callable(list_commands) or publisher is None:
            return
        for command in list_commands():
            command_id = str(command.get("command_id") or "")
            job_id = str(command.get("job_id") or "")
            if not command_id or not job_id:
                continue
            try:
                worker = str(command.get("worker") or "")
                publisher.begin(job_id, command.get("event_sequence_start"))
                publisher.bind_command(
                    job_id,
                    command_id,
                    int(command.get("attempt") or 1),
                    str(command.get("dispatch_token") or ""),
                )
                if worker:
                    publisher.bind_job_worker(job_id, worker)
                raw_items = store.storage_upload_items(command_id)
                if command.get("provider") == "rclone":
                    reconcile = getattr(self, "reconcile_rclone_storage_recovery", None)
                    if callable(reconcile):
                        raw_items = reconcile(
                            command_id,
                            str(command.get("folder_path") or ""),
                            str(command.get("rclone_destination") or ""),
                            raw_items,
                        )
                if command.get("transfer_mode") == "move":
                    try:
                        source_root = self._workspace_path(str(command.get("folder_path") or ""))
                    except Exception:
                        source_root = None
                    persist_item = getattr(store, "record_storage_upload_item", None)
                    if source_root is not None and callable(persist_item):
                        for item in raw_items:
                            uploaded = item.get("uploaded_item")
                            if item.get("status") != "succeeded" or not isinstance(uploaded, dict):
                                continue
                            if uploaded.get("cleanup_status") != "pending":
                                continue
                            relative = str(item.get("path") or "")
                            source = source_root / relative
                            identity = uploaded.get("source_identity")
                            if not isinstance(identity, dict):
                                cleanup_status = "retained_unverified"
                            else:
                                cleanup_status = self._storage_move_cleanup(source, source_root, identity)
                            uploaded = {**uploaded, "cleanup_status": cleanup_status}
                            persist_item(command_id, relative, file_name=str(item.get("name") or ""),
                                         status="succeeded", attempt=int(item.get("attempt") or 0),
                                         retryable=False, result_item=uploaded)
                        raw_items = store.storage_upload_items(command_id)
                items = [
                    {
                        key: item.get(key)
                        for key in (
                            "path", "name", "status", "attempt", "profile", "retryable",
                            "error_code", "error", "reason_code", "reason", "message_id", "attempts",
                        )
                    }
                    | {
                        key: (item.get("uploaded_item") or {}).get(key)
                        for key in (
                            "provider", "upload_status", "cleanup_status", "target_path",
                            "reason_code", "reason",
                        )
                    }
                    for item in raw_items
                ]
                uploaded_items = [
                    item["uploaded_item"]
                    for item in raw_items
                    if item.get("status") == "succeeded"
                    and isinstance(item.get("uploaded_item"), dict)
                ]
                # Bounded recovery batches carry catalog side effects; they
                # are inserted atomically with the terminal event/report fence.
                recovery_events = [
                    {
                        "status": "running",
                        "event_type": "storage.recovery_batch",
                        "result": {"items": uploaded_items[offset : offset + 100]},
                    }
                    for offset in range(0, len(uploaded_items), 100)
                ]
                succeeded = sum(item.get("status") == "succeeded" for item in items)
                skipped = sum(item.get("status") == "skipped" for item in items)
                incomplete = any(
                    item.get("status") in {"pending", "failed", "needs_reconciliation"}
                    for item in items
                )
                ambiguous = any(
                    item.get("status") == "needs_reconciliation" for item in items
                )
                retryable = any(
                    item.get("retryable") is True
                    and item.get("status") in {"pending", "failed"}
                    for item in items
                )
                if items and not incomplete:
                    outcome = "succeeded"
                    message = (
                        f"Upload Storage pulih dari checkpoint: {succeeded} berhasil, "
                        f"{skipped} dilewati; semua item selesai."
                    )
                    event_status = "succeeded"
                    error = None
                else:
                    outcome = (
                        "needs_reconciliation"
                        if ambiguous and not succeeded
                        else "partial_failure"
                        if succeeded
                        else "failed"
                    )
                    message = "Worker terhenti saat upload; file ambigu tidak dikirim ulang otomatis."
                    event_status = "failed"
                    error = {
                        "code": "STORAGE_UPLOAD_INTERRUPTED",
                        "message": message,
                    }
                result = {
                    "outcome": outcome,
                    "total": len(items),
                    "succeeded": succeeded,
                    "skipped": skipped,
                    "failed": [
                        item for item in items
                        if item.get("status") in {"failed", "needs_reconciliation"}
                    ],
                    "items": items,
                    "retryable": retryable,
                    "interrupted": True,
                }
                recovery_events.append({
                    "status": event_status,
                    "event_type": "storage.batch_interrupted",
                    "progress": {
                        "phase": outcome,
                        "message": message,
                        "overall": {"current": succeeded + skipped, "total": len(items), "unit": "files"},
                        "counters": {
                            "succeeded": succeeded,
                            "skipped": skipped,
                            "failed": sum(
                                item.get("status") in {"failed", "needs_reconciliation"}
                                for item in items
                            ),
                        },
                        "indeterminate": False,
                    },
                    "result": {"value": result},
                    "error": error,
                })
                append_recovery_events = getattr(
                    store, "append_recovery_events_once", None
                )
                emit_recovery_events = getattr(
                    publisher, "emit_recovery_events_once", None
                )
                if callable(append_recovery_events) and callable(emit_recovery_events):
                    if not emit_recovery_events(
                        job_id,
                        command_id,
                        reported_phase="reconciliation_reported",
                        events=recovery_events,
                    ):
                        continue
                else:
                    for event in recovery_events:
                        publisher.emit(
                            job_id,
                            event["status"],
                            event["event_type"],
                            progress=event.get("progress"),
                            result=event.get("result"),
                            error=event.get("error"),
                        )
                    store.mark_storage_reconciliation_reported(command_id)
            except Exception:
                LOGGER.exception(
                    "Could not report recovered Storage upload command %s", command_id
                )

    def durable_commands_ready(self) -> bool:
        return bool(
            getattr(self, "command_store", None) is not None
            and getattr(self, "publisher", None) is not None
            and self.publisher.sender_ready
            and getattr(self, "command_runner", None) is not None
            and self.command_runner.ready
        )

    def shared_export_cursor_ready(self) -> bool:
        """Advertise cursor support only when authenticated backend state is configured."""
        try:
            store = self.profile_manager.state_store(
                str(getattr(self.config, "default_profile", "default") or "default")
            )
        except Exception:
            return False
        return bool(
            isinstance(store, HttpStateStore)
            and store.base_url
            and store.token
            and callable(getattr(store, "resolve_export_peer", None))
            and callable(getattr(store, "acquire_export_cursor", None))
            and callable(getattr(store, "heartbeat_export_cursor", None))
            and callable(getattr(store, "commit_export_cursor", None))
            and callable(getattr(TDLClient, "resolve_chat_peer", None))
            and shutil.which("tdl") is not None
        )

    def accept_durable_command(self, envelope: dict[str, Any]) -> dict[str, Any]:
        if not self.durable_commands_ready():
            raise DomainError(
                "DURABLE_COMMANDS_NOT_READY",
                "Jurnal command worker belum siap.",
                status_code=503,
            )
        return self.command_runner.accept(envelope)

    def durable_command_status(self, command_id: str) -> dict[str, Any] | None:
        return self.command_runner.status(command_id)

    def durable_job_progress_snapshots(self, job_ids: list[str]) -> list[dict[str, Any]]:
        if not self.durable_commands_ready():
            raise DomainError(
                "DURABLE_COMMANDS_NOT_READY",
                "Jurnal command worker belum siap.",
                status_code=503,
            )
        return self.command_store.progress_snapshots_for_jobs(job_ids)

    def active_jobs_snapshot(self) -> dict[str, Any]:
        """Return an authoritative snapshot of jobs still active or flushing on this worker."""
        command_store = getattr(self, "command_store", None)
        admission_lock = getattr(self, "_durable_admission_lock", None)
        guard = admission_lock if admission_lock is not None else threading.RLock()
        active_ids: set[str] = set()
        with guard:
            if command_store is not None:
                list_active = getattr(command_store, "active_job_ids", None)
                if callable(list_active):
                    active_ids.update(list_active())
            with self._lock:
                active_ids.update(str(job_id) for job_id in self._active)
                active_ids.update(str(job_id) for job_id in self._known)
                active_ids.update(str(job_id) for job_id in self._finalizing)
                active_ids.update(str(job_id) for job_id in self._paused_pending_ids)
                active_ids.update(str(job_id) for job_id in self._quick_active)
            queue = getattr(self, "_jobs", None)
            queue_ids = getattr(queue, "known_job_ids", None) if queue is not None else None
            if callable(queue_ids):
                active_ids.update(queue_ids())
        pending_outbox_ids: set[str] = set()
        if command_store is not None:
            list_outbox = getattr(command_store, "pending_outbox_job_ids", None)
            if callable(list_outbox):
                pending_outbox_ids.update(list_outbox())
        return {
            "authoritative": True,
            "boot_id": self.boot_id,
            "started_at": self.started_at,
            "active_job_ids": sorted(job_id for job_id in active_ids if job_id),
            "pending_outbox_job_ids": sorted(
                job_id for job_id in pending_outbox_ids if job_id
            ),
        }

    def _recover_legacy_quick_stages(self) -> None:
        """Make pre-manager Quick Mode staging visible after worker restart."""
        workspace = self._quick_workspace(self.config)
        legacy_root = workspace / ".tme3bot-quick"
        if not legacy_root.is_dir():
            return
        for candidate in sorted(legacy_root.iterdir()):
            if not candidate.is_dir():
                continue
            try:
                migrate_legacy_quick_stage(workspace, candidate.name)
            except Exception:
                LOGGER.warning(
                    "Could not migrate legacy Quick Mode staging %s", candidate, exc_info=True
                )
        try:
            legacy_root.rmdir()
        except OSError:
            pass

    def prepare_upload_lanes(self) -> None:
        """Queue idempotent Upload lane checks for all profiles on this worker."""
        list_local = getattr(self.profile_manager, "local_profiles", None)
        if not callable(list_local):
            return
        for raw_name in list_local():
            profile = normalize_profile_name(str(raw_name or ""))
            if profile:
                self.upload_lane_preparer.ensure(profile)

    def local_profile_inventory(self, *, prepare_upload: bool = False) -> dict[str, Any]:
        """Return a safe summary of the local profiles actually present on this worker."""
        list_local = getattr(self.profile_manager, "local_profiles", None)
        if not callable(list_local):
            raise RuntimeError("Local profile inventory is unavailable.")
        items: list[dict[str, Any]] = []
        for raw_name in list_local():
            profile = normalize_profile_name(str(raw_name or ""))
            if not profile:
                continue
            try:
                diagnostic = self.diagnose_profile_export(profile)
            except Exception:
                diagnostic = {
                    "ready": False,
                    "reason_codes": ["PROFILE_SESSION_UNAVAILABLE"],
                    "checks": [
                        {"name": "identity", "ready": False, "code": "PROFILE_SESSION_UNAVAILABLE"},
                        {"name": "root_session", "ready": False, "code": "PROFILE_SESSION_UNAVAILABLE"},
                        {"name": "user1_session", "ready": False, "code": "PROFILE_SESSION_UNAVAILABLE"},
                    ],
                }
            if not isinstance(diagnostic, dict):
                diagnostic = {}
            checks = diagnostic.get("checks") if isinstance(diagnostic, dict) else None
            checks_by_name: dict[str, dict[str, Any]] = {}
            session_busy = False
            if isinstance(checks, list):
                for item in checks:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or "")
                    if name == "session_locks" and item.get("code") == "PROFILE_SESSION_BUSY":
                        session_busy = True
                        continue
                    if name not in PROFILE_LOCAL_DIAGNOSTIC_CHECKS or name in checks_by_name:
                        continue
                    raw_code = str(item.get("code") or "PROFILE_SESSION_UNAVAILABLE")
                    code = raw_code if raw_code in PROFILE_LOCAL_DIAGNOSTIC_CODES else "PROFILE_SESSION_UNAVAILABLE"
                    checks_by_name[name] = {
                        "name": name,
                        "ready": bool(item.get("ready")),
                        "code": code,
                    }
            safe_checks = [
                {
                    "name": name,
                    "ready": False,
                    "code": "PROFILE_SESSION_BUSY",
                }
                for name in ("identity", "root_session", "user1_session")
            ] if session_busy else [
                checks_by_name.get(name, {
                    "name": name,
                    "ready": False,
                    "code": "PROFILE_SESSION_UNAVAILABLE",
                })
                for name in ("identity", "root_session", "user1_session")
            ]
            if prepare_upload:
                preparer = getattr(self, "upload_lane_preparer", None)
                ensure = getattr(preparer, "ensure", None)
                if callable(ensure):
                    ensure(profile)
            if profile == normalize_profile_name(
                str(getattr(getattr(self, "config", None), "default_profile", "default") or "default")
            ) and {
                item["code"] for item in safe_checks
            } == {
                "PROFILE_IDENTITY_MISSING",
                "PROFILE_ROOT_SESSION_MISSING",
                "PROFILE_USER1_SESSION_MISSING",
            }:
                # The default profile is part of the runtime configuration,
                # even on a fresh worker that has never had a local TDL login.
                # Do not report that placeholder as an installed profile.
                continue
            reasons = list(dict.fromkeys(
                str(item["code"]) for item in safe_checks if not item["ready"]
            ))
            items.append({
                "name": profile,
                "ready": bool(diagnostic.get("ready")) and not reasons,
                "reason_codes": reasons,
                "checks": safe_checks,
                "upload_lane": self._upload_lane_status(profile),
            })
        return {"items": items}

    def _upload_lane_status(self, profile: str) -> dict[str, Any]:
        preparer = getattr(self, "upload_lane_preparer", None)
        status = getattr(preparer, "status", None)
        if callable(status):
            return status(profile)
        return {
            "status": "pending",
            "phase": "not_started",
            "progress": 0,
            "code": "PROFILE_UPLOAD_PREPARATION_INTERRUPTED",
            "updated_at": "",
        }

    def validate_profile_session(self, archive_data: bytes) -> dict[str, int]:
        return {"telegram_user_id": self._profile_sessions.validate_upload(archive_data)}

    def start_profile_login(self, operation_id: str, method: str, phone: str = "") -> dict[str, Any]:
        return self._profile_sessions.start(operation_id, method, phone)

    def profile_login_input(self, operation_id: str, field_name: str, value: str) -> dict[str, Any]:
        return self._profile_sessions.input(operation_id, field_name, value)

    def profile_login_state(self, operation_id: str) -> dict[str, Any]:
        return self._profile_sessions.state(operation_id)

    def profile_login_bundle_path(self, operation_id: str) -> Path | None:
        return self._profile_sessions.bundle_path(operation_id)

    def cancel_profile_login(self, operation_id: str) -> bool:
        return self._profile_sessions.cancel(operation_id)

    @contextmanager
    def _profile_session_locks(self, profile: str, *, blocking: bool = True):
        lock_getter = getattr(self.profile_manager, "profile_operation_locks", None)
        if callable(lock_getter):
            locks = list(lock_getter(profile))
        else:
            runtime = self.profile_manager.runtime(profile)
            locks = [runtime.export_operation_lock, runtime.download_operation_lock]
        upload_lock_getter = getattr(
            self.profile_manager, "profile_upload_operation_lock", None
        )
        if callable(upload_lock_getter):
            locks.append(upload_lock_getter(profile))
        else:
            cached_runtime = getattr(self.profile_manager, "cached_runtime", None)
            runtime = cached_runtime(profile) if callable(cached_runtime) else None
            if runtime is not None:
                locks.append(runtime.upload_operation_lock)
        held = []
        try:
            for lock in locks:
                if not lock.acquire(blocking=blocking):
                    raise DomainError(
                        "PROFILE_SESSION_BUSY",
                        "Sesi profil sedang dipakai; tidak ada data yang dihapus.",
                        status_code=409,
                    )
                held.append(lock)
            yield
        finally:
            for lock in reversed(held):
                lock.release()

    def install_profile_bundle(
        self,
        profile: str,
        telegram_user_id: int,
        bundle: bytes,
        operation_id: str,
        *,
        install_run_id: str = "",
        install_revision: int = 0,
        distribution_operation_id: str = "",
    ) -> dict[str, Any]:
        sequence = 0

        def report(phase: str, status: str, code: str = "") -> None:
            nonlocal sequence
            if not install_run_id or install_revision < 1:
                return
            try:
                allocator = getattr(self.profile_distribution_events, "next_external_event_sequence", None)
                if callable(allocator):
                    event_sequence = allocator(install_run_id)
                else:
                    sequence += 1
                    event_sequence = sequence
                self.profile_distribution_events.report_external_event(
                    run_id=install_run_id,
                    sequence=event_sequence,
                    profile=profile,
                    revision=install_revision,
                    phase=phase,
                    status=status,
                    code=code,
                    distribution_operation_id=distribution_operation_id,
                )
            except Exception:
                LOGGER.debug("Could not report profile bundle install progress")

        # Wait for current TDL commands to release their session locks and keep
        # new commands out until the replacement has completed.
        report("session_install", "running")
        try:
            with self._profile_session_locks(profile):
                stage_callback = None
                if install_run_id:
                    stage_callback = lambda phase, status, code="": report(
                        phase, status, code
                    )
                result = self._profile_sessions.install_bundle(
                    profile,
                    telegram_user_id,
                    bundle,
                    operation_id,
                    **({"on_stage": stage_callback} if stage_callback else {}),
                )
                refresh = getattr(self.profile_manager, "refresh_profile_runtime", None)
                if callable(refresh):
                    refresh(profile)
            report("session_install", "succeeded")
            return result
        except Exception as exc:
            code = re.sub(r"[^A-Z0-9_-]", "", str(getattr(exc, "code", "PROFILE_INSTALL_FAILED")).upper())[:64]
            report("session_install", "failed", code or "PROFILE_INSTALL_FAILED")
            raise

    def commit_profile_bundle(
        self,
        profile: str,
        operation_id: str,
        *,
        install_run_id: str = "",
        install_revision: int = 0,
        distribution_operation_id: str = "",
    ) -> bool:
        def report(status: str, code: str = "") -> None:
            if not install_run_id or install_revision < 1:
                return
            try:
                allocator = getattr(self.profile_distribution_events, "next_external_event_sequence", None)
                sequence = allocator(install_run_id) if callable(allocator) else 0
                if sequence < 1:
                    return
                self.profile_distribution_events.report_external_event(
                    run_id=install_run_id,
                    sequence=sequence,
                    profile=profile,
                    revision=install_revision,
                    phase="session_commit",
                    status=status,
                    code=code,
                    distribution_operation_id=distribution_operation_id,
                )
            except Exception:
                LOGGER.debug("Could not report profile bundle commit progress")

        report("running")
        with self._profile_session_locks(profile):
            committed = self._profile_sessions.commit_bundle(profile, operation_id)
        if committed:
            preparer = getattr(self, "upload_lane_preparer", None)
            ensure_upload = getattr(preparer, "ensure", None)
            if callable(ensure_upload):
                ensure_upload(profile)
        report("succeeded" if committed else "failed", "" if committed else "PROFILE_INSTALL_COMMIT_FAILED")
        return committed

    def distribute_profile_bundle(
        self,
        operation_id: str,
        payload: dict[str, Any],
        *,
        encrypted_artifact: bytes | None = None,
    ) -> dict[str, Any]:
        """Fetch or receive worker-bound ciphertext, then validate and install it."""
        import hashlib
        import tempfile
        from pathlib import Path

        from tme3bot.profile_distribution_crypto import decrypt_distribution_bundle
        from tme3bot.profile_provisioning import MAX_PROFILE_BUNDLE_BYTES
        from tme3bot.worker.backup_channel_download import (
            BackupChannelDownloadError,
            download_profile_distribution_artifact,
        )

        profile = str(payload.get("profile") or "").strip().lower()
        revision = payload.get("revision")
        user_id = payload.get("telegram_user_id")
        message_ids = payload.get("message_ids")
        archive_sha256 = str(payload.get("archive_sha256") or "").lower()
        bundle_sha256 = str(payload.get("bundle_sha256") or "").lower()
        worker = str(getattr(self.config, "backup_node_name", "") or "").strip().lower()
        requested_worker = str(payload.get("worker") or "").strip().lower()
        event_sequence_start = payload.get("event_sequence_start")
        channel_ref = str(payload.get("channel_ref") or "").strip()
        configured_channel_ref = str(getattr(self.config, "backup_channel_ref", "") or "").strip()
        if (
            not profile or type(revision) is not int or revision < 1
            or type(user_id) is not int or user_id < 1
            or not isinstance(message_ids, list) or len(message_ids) > 100
            or (encrypted_artifact is None and not message_ids)
            or any(type(value) is not int or value < 1 for value in message_ids)
            or len(set(message_ids)) != len(message_ids)
            or not re.fullmatch(r"[a-f0-9]{64}", archive_sha256)
            or not re.fullmatch(r"[a-f0-9]{64}", bundle_sha256)
            or not worker or requested_worker != worker
            or type(event_sequence_start) is not int or event_sequence_start < 0
            or (encrypted_artifact is None and (not channel_ref or len(channel_ref) > 200))
            or any(ord(char) < 33 or ord(char) > 126 for char in channel_ref)
            or (encrypted_artifact is None and configured_channel_ref and channel_ref != configured_channel_ref)
            or (
                encrypted_artifact is not None
                and len(encrypted_artifact) > MAX_PROFILE_BUNDLE_BYTES + 28
            )
        ):
            raise RuntimeError("PROFILE_DISTRIBUTION_METADATA_INVALID")

        sequence = 0

        def report(phase: str, status: str, code: str = "") -> None:
            nonlocal sequence
            try:
                sequence = self.profile_distribution_events.next_external_event_sequence(operation_id)
                self.profile_distribution_events.report_external_event(
                    run_id=operation_id,
                    sequence=sequence,
                    profile=profile,
                    revision=revision,
                    phase=phase,
                    status=status,
                    code=code,
                    distribution_operation_id=operation_id,
                )
            except Exception:
                LOGGER.debug("Could not report profile distribution progress")

        report("archive_download", "running")
        runtime = self.profile_manager.runtime(
            str(getattr(self.config, "default_profile", "default") or "default")
        )
        worker_token_provider = getattr(getattr(self, "runtime_settings", None), "worker_api_token", None)
        worker_token = str(worker_token_provider() or "") if callable(worker_token_provider) else str(getattr(self.config, "worker_api_token", "") or "")
        if (encrypted_artifact is None and not channel_ref) or len(worker_token) < 16:
            report("failed", "failed", "PROFILE_DISTRIBUTION_CONFIG_INVALID")
            raise RuntimeError("PROFILE_DISTRIBUTION_CONFIG_INVALID")

        self.profile_distribution_events.seed_external_event_sequence(operation_id, event_sequence_start)

        temp_root = Path(getattr(self.config, "temp_root", "/tmp"))
        temp_root.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix="profile-distribution-", dir=str(temp_root)) as raw_temp:
                with runtime.export_operation_lock, runtime.download_operation_lock:
                    if encrypted_artifact is None:
                        artifact_path = download_profile_distribution_artifact(
                            runtime.export_tdl_client,
                            channel_ref=channel_ref,
                            node_name=worker,
                            operation_id=operation_id,
                            profile=profile,
                            revision=revision,
                            destination=Path(raw_temp),
                            message_ids=message_ids,
                            archive_sha256=archive_sha256,
                        )
                    else:
                        artifact_path = Path(raw_temp) / f"{operation_id}.enc"
                        with artifact_path.open("xb") as output:
                            output.write(encrypted_artifact)
                        artifact_path.chmod(0o600)
                encrypted = artifact_path.read_bytes()
                if not hashlib.sha256(encrypted).hexdigest() == archive_sha256:
                    raise RuntimeError("PROFILE_DISTRIBUTION_ARCHIVE_CHECKSUM_INVALID")
                report("archive_download", "succeeded")
                report("bundle_validation", "running")
                bundle = decrypt_distribution_bundle(
                    encrypted,
                    worker_token=worker_token,
                    operation_id=operation_id,
                    profile=profile,
                    revision=revision,
                    worker=worker,
                )
                if not hashlib.sha256(bundle).hexdigest() == bundle_sha256:
                    raise RuntimeError("PROFILE_DISTRIBUTION_BUNDLE_CHECKSUM_INVALID")
                try:
                    bundle_user_id = profile_bundle_identity(bundle)
                except ValueError:
                    raise RuntimeError("PROFILE_DISTRIBUTION_BUNDLE_INVALID") from None
                if bundle_user_id != user_id:
                    raise RuntimeError("PROFILE_DISTRIBUTION_IDENTITY_MISMATCH")
                report("bundle_validation", "succeeded")
            installed = self.install_profile_bundle(
                profile,
                user_id,
                bundle,
                operation_id,
                install_run_id=operation_id,
                install_revision=revision,
                distribution_operation_id=operation_id,
            )
            if not isinstance(installed, dict) or installed.get("ready") is not True:
                raise RuntimeError("PROFILE_INSTALL_FAILED")
            committed = self.commit_profile_bundle(
                profile,
                operation_id,
                install_run_id=operation_id,
                install_revision=revision,
                distribution_operation_id=operation_id,
            )
            if not committed:
                self.rollback_profile_bundle(profile, operation_id)
                raise RuntimeError("PROFILE_INSTALL_COMMIT_FAILED")
            report("completed", "succeeded")
            return {"ready": True, "profile": profile, "revision": revision}
        except Exception as exc:
            code = str(getattr(exc, "code", "") or "")
            if not re.fullmatch(r"[A-Z][A-Z0-9_-]{1,63}", code):
                code = str(exc) if re.fullmatch(r"PROFILE_[A-Z0-9_-]{1,56}", str(exc)) else "PROFILE_DISTRIBUTION_FAILED"
            try:
                self.rollback_profile_bundle(profile, operation_id)
            except Exception:
                code = "PROFILE_INSTALL_ROLLBACK_FAILED"
            report("failed", "failed", code)
            raise RuntimeError(code) from None

    def rollback_profile_bundle(self, profile: str, operation_id: str) -> bool:
        with self._profile_session_locks(profile):
            restored = self._profile_sessions.rollback_bundle(profile, operation_id)
            refresh = getattr(self.profile_manager, "refresh_profile_runtime", None)
            if restored and callable(refresh):
                refresh(profile)
        return restored

    def delete_local_profile(self, profile: str) -> dict[str, Any]:
        normalized = normalize_profile_name(profile)
        if not normalized or str(profile or "").strip().lower() != normalized:
            raise DomainError(
                "PROFILE_NAME_INVALID", "Nama profil lokal tidak valid.", status_code=422
            )
        if normalized == normalize_profile_name(
            str(getattr(self.config, "default_profile", "default") or "default")
        ):
            raise DomainError(
                "PROFILE_DEFAULT_PROTECTED", "Profil default tidak dapat dihapus.", status_code=409
            )
        preparer = self.upload_lane_preparer
        reserve = getattr(preparer, "reserve_profile_deletion", None)
        reserved = bool(reserve(normalized)) if callable(reserve) else False
        if callable(reserve) and not reserved:
            raise DomainError(
                "PROFILE_SESSION_BUSY",
                "Sesi profil sedang dipakai; tidak ada data yang dihapus.",
                status_code=409,
            )
        deleted = False
        try:
            with self._profile_session_locks(normalized, blocking=False):
                result = self._profile_sessions.delete_local_profile(normalized)
                deleted = bool(result.get("deleted"))
                if deleted:
                    forget = getattr(self.profile_manager, "forget_profile_runtime", None)
                    if callable(forget):
                        forget(normalized)
                return result
        finally:
            release = getattr(preparer, "release_profile_deletion", None)
            if callable(release) and reserved:
                release(normalized, deleted=deleted)

    def export_profile_bundle(self, profile: str) -> tuple[int, bytes]:
        # Take a consistent snapshot while TDL commands are not changing its
        # Bolt databases. The shared helper acquires each stable lane lock once.
        with self._profile_session_locks(profile):
            return self._profile_sessions.export_bundle(profile)

    def diagnose_profile_export(self, profile: str) -> dict[str, Any]:
        cached_runtime = getattr(self.profile_manager, "cached_runtime", None)
        runtime = cached_runtime(profile) if callable(cached_runtime) else None
        if runtime is None:
            # A profile with no active executor runtime cannot be changing its
            # Bolt files. Avoid creating runtime directories as a side effect
            # of this read-only diagnostic.
            return self._profile_sessions.diagnose_export_bundle(profile)
        export_lock = runtime.export_operation_lock
        download_lock = runtime.download_operation_lock
        if not export_lock.acquire(blocking=False):
            return {
                "ready": False,
                "reason_codes": ["PROFILE_SESSION_BUSY"],
                "checks": [{"name": "session_locks", "ready": False, "code": "PROFILE_SESSION_BUSY"}],
            }
        download_acquired = False
        try:
            download_acquired = download_lock.acquire(blocking=False)
            if not download_acquired:
                return {
                    "ready": False,
                    "reason_codes": ["PROFILE_SESSION_BUSY"],
                    "checks": [{"name": "session_locks", "ready": False, "code": "PROFILE_SESSION_BUSY"}],
                }
            return self._profile_sessions.diagnose_export_bundle(profile)
        finally:
            if download_acquired:
                download_lock.release()
            export_lock.release()

    def diagnose_profile_tdl(self, profile: str) -> dict[str, Any]:
        """Open each configured TDL session read-only under its normal profile locks."""
        locks_method = getattr(self.profile_manager, "profile_operation_locks", None)
        config_method = getattr(self.profile_manager, "session_config", None)
        if not callable(locks_method) or not callable(config_method):
            return {
                "ready": False,
                "identity_match": False,
                "reason_codes": ["WORKER_UPDATE_REQUIRED"],
                "sessions": [
                    {"name": name, "ready": False, "code": "WORKER_UPDATE_REQUIRED", "identity_matches_metadata": False}
                    for name in ("root", "user1")
                ],
            }
        export_lock, download_lock = locks_method(profile)
        if not export_lock.acquire(blocking=False):
            return self._profile_tdl_busy_result()
        download_acquired = False
        try:
            download_acquired = download_lock.acquire(blocking=False)
            if not download_acquired:
                return self._profile_tdl_busy_result()
            profile_config = config_method(profile)
            return self._profile_sessions.diagnose_tdl_sessions(profile, profile_config)
        finally:
            if download_acquired:
                download_lock.release()
            export_lock.release()

    def start_profile_readiness_canary(
        self,
        profile: str,
        storage_target: str,
        tts_target: str,
        checks: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.profile_readiness_canaries.start(
            profile, storage_target, tts_target, checks
        )

    def profile_readiness_canary(self, operation_id: str) -> dict[str, Any] | None:
        return self.profile_readiness_canaries.get(operation_id)

    @staticmethod
    def _profile_tdl_busy_result() -> dict[str, Any]:
        return {
            "ready": False,
            "identity_match": False,
            "reason_codes": ["PROFILE_SESSION_BUSY"],
            "sessions": [
                {"name": name, "ready": False, "code": "PROFILE_SESSION_BUSY", "identity_matches_metadata": False}
                for name in ("root", "user1")
            ],
        }

    def enqueue(self, command: dict[str, Any]) -> int:
        job_id = str(command["job_id"])
        worker = str(command.get("worker") or self.config.backup_node_name).strip()
        payload = command.get("payload") or {}
        quick_stage_id = None
        if str(command.get("kind") or "") == "export" and bool(payload.get("quick_mode")):
            retry = payload.get("quick_retry") or {}
            retry = retry if isinstance(retry, dict) else {}
            quick_stage_id = str(retry.get("stage_job_id") or job_id).strip()
        with self._lock:
            if quick_stage_id and quick_stage_id in self._quick_delete_active:
                raise DomainError(
                    "QUICKMODE_STAGE_BUSY",
                    "Folder staging Quick Mode sedang dihapus. Coba kirim job lagi sebentar.",
                    status_code=409,
                )
            self.publisher.begin(job_id, command.get("event_sequence_start"))
            if worker:
                self.publisher.bind_job_worker(job_id, worker)
                self._last_dispatched_worker_name = worker
            if command.get("command_id"):
                self.publisher.bind_command(
                    job_id,
                    str(command.get("command_id")),
                    int(command.get("attempt") or 1),
                    str(command.get("dispatch_token") or ""),
                )
            if job_id in self._known:
                return self._jobs.queue_size()
            self._known.add(job_id)
            self._job_first_seen.setdefault(job_id, time.monotonic())
            if quick_stage_id:
                self._quick_stage_jobs[job_id] = quick_stage_id
        execution = command.get("execution") or {}
        resources = execution.get("resource_keys") or self._resource_keys_for_command(command)
        try:
            position = self._jobs.enqueue(
                resources,
                command,
                priority=0 if command.get("payload", {}).get("priority") == "next" else 100,
                job_id=job_id,
            )
        except Exception:
            with self._lock:
                self._known.discard(job_id)
                self._quick_stage_jobs.pop(job_id, None)
            raise
        try:
            self.publisher.emit(
                job_id,
                "dispatched",
                "queue",
                progress={"position": position, "worker": self.config.backup_node_name},
            )
        except Exception:
            LOGGER.exception("Could not publish queue position for %s", job_id)
        return position

    def cancel(self, job_id: str, *, attempt: int | None = None) -> bool:
        command_store = getattr(self, "command_store", None)
        with getattr(self, "_durable_admission_lock", threading.RLock()):
            # Serialize cancellation against the finalization boundary. Keep
            # lock order durable-admission -> executor lock, matching command
            # admission; whichever reaches this boundary first owns the outcome.
            with self._lock:
                if job_id in getattr(self, "_finalizing", set()):
                    return False
                current_active = self._active.get(job_id)
                if (
                    current_active is not None
                    and not lifecycle_policy(current_active[1]).cancel_supported
                ):
                    return False
                if current_active is not None and attempt is not None:
                    active_command = self._active_commands.get(job_id, {})
                    try:
                        active_attempt = max(1, int(active_command.get("attempt") or 1))
                    except (TypeError, ValueError):
                        active_attempt = 1
                    if active_attempt != max(1, int(attempt)):
                        # Job IDs are stable across retries. A delayed cancel
                        # for an older attempt must never interrupt the newer
                        # command currently occupying the executor slot.
                        return False
                cancel_kwargs = {
                    "cancellable_kinds": frozenset(
                        kind
                        for kind, policy in WORKER_JOB_LIFECYCLE.items()
                        if policy.cancel_supported
                    )
                }
                if attempt is not None:
                    cancel_kwargs["attempt"] = max(1, int(attempt))
                durable_cancel = (
                    command_store.request_cancel_by_job(job_id, **cancel_kwargs)
                    if command_store is not None
                    else None
                )
                if attempt is not None and durable_cancel is None:
                    # A missing row means this exact durable attempt has not
                    # reached the worker (or is already terminal). Do not use
                    # the stable job ID to cancel a newer retry in the local
                    # queue or clear its paused state.
                    return False
                cancel_rejected = bool(
                    isinstance(durable_cancel, dict)
                    and durable_cancel.get("cancel_rejected")
                )
                if not cancel_rejected and (
                    current_active is not None
                    or (
                        isinstance(durable_cancel, dict)
                        and durable_cancel.get("status") == "cancelling"
                    )
                ):
                    self._cancel_requested.add(job_id)
        with self._lock:
            pause_events = getattr(self, "_pause_events", {})
            was_paused = job_id in pause_events and pause_events[job_id].is_set()
            if was_paused:
                pause_events[job_id].clear()
            paused_pending = job_id in getattr(self, "_paused_pending_ids", set())
            if paused_pending:
                self._paused_pending_ids.discard(job_id)
        if paused_pending and self._jobs.cancel_pending(job_id):
            with self._lock:
                self._known.discard(job_id)
                self._quick_stage_jobs.pop(job_id, None)
            try:
                self.publisher.emit(
                    job_id,
                    "cancelled",
                    "cancelled",
                    progress={"phase": "cancelled", "finished_at": utc_now().isoformat()},
                    error={"code": "JOB_TERMINATED", "message": "Job antrean Quick Mode dibatalkan."},
                )
                if durable_cancel is not None:
                    command_store.finish(str(durable_cancel["command_id"]), "cancelled")
                self.publisher.forget(job_id)
                return True
            except Exception:
                LOGGER.warning("Could not publish cancellation for paused queued job %s", job_id, exc_info=True)
                return False
        if was_paused:
            self._set_job_process_paused(job_id, False)
        if self._jobs.cancel_pending(job_id):
            with self._lock:
                self._known.discard(job_id)
                self._quick_stage_jobs.pop(job_id, None)
            if durable_cancel is not None:
                self.publisher.emit(
                    job_id,
                    "cancelled",
                    "cancelled",
                    progress={"phase": "cancelled", "finished_at": utc_now().isoformat()},
                    error={"code": "JOB_TERMINATED", "message": "Job antrean dibatalkan."},
                )
                command_store.finish(str(durable_cancel["command_id"]), "cancelled")
                self.publisher.forget(job_id)
                return True
            self.publisher.forget(job_id)
            # Returning false tells the backend to persist the terminal
            # cancelled event for a command that never started.
            return False
        with self._lock:
            active = self._active.get(job_id)
            active_command = self._active_commands.get(job_id, {})
            utility_runner = self._utility_runners.get(job_id)
            rclone_runner = self._rclone_runners.get(job_id)
            quick_export_client = self._quick_export_clients.get(job_id)
            quick_download_client = self._quick_download_clients.get(job_id)
            backup_service = getattr(self, "_backup_services", {}).get(job_id)
        if active is None:
            if durable_cancel is None:
                return False
            if durable_cancel.get("cancel_rejected"):
                return False
            if str(durable_cancel.get("status") or "") == "cancelled":
                binding_method = getattr(command_store, "event_binding", None)
                binding = binding_method(str(durable_cancel["command_id"])) if callable(binding_method) else None
                if isinstance(binding, dict):
                    self.publisher.begin(job_id, binding.get("event_sequence_start"))
                    self.publisher.bind_command(
                        job_id,
                        str(binding["command_id"]),
                        int(binding["attempt"]),
                        str(binding["dispatch_token"]),
                    )
                    if binding.get("worker"):
                        self.publisher.bind_job_worker(job_id, str(binding["worker"]))
                self.publisher.emit(
                    job_id,
                    "cancelled",
                    "cancelled_before_start",
                    progress={"phase": "cancelled", "finished_at": utc_now().isoformat()},
                    error={
                        "code": "JOB_TERMINATED",
                        "message": "Job dibatalkan sebelum mulai dijalankan worker.",
                    },
                )
                command_store.finish(str(durable_cancel["command_id"]), "cancelled")
                self.publisher.forget(job_id)
                return True
            # The command runner and executor share the durable admission lock.
            # This branch covers the brief handoff after the queue starts but
            # before the executor registers the active command.
            with self._lock:
                self._cancel_requested.add(job_id)
            return True
        profile, kind = active
        policy = lifecycle_policy(kind)
        if not policy.cancel_supported:
            return False
        with self._lock:
            quick_active = job_id in self._quick_active
            thumbnail_builder = self._quick_thumbnail_builders.get(job_id)
            # Set this before interrupting any subprocess.  A phase can finish
            # between two interrupt calls; the worker must still terminate
            # instead of entering the next Quick Mode phase.
            self._cancel_requested.add(job_id)
        # Persist and publish the stop intent before waiting on process
        # interrupt callbacks. The event outbox promotes this control event
        # ahead of ordinary worker telemetry.
        try:
            self.publisher.emit(
                job_id,
                "running",
                "cancel.requested",
                progress={
                    "cancel_request": {
                        "status": "accepted",
                        "requested_at": utc_now().isoformat(),
                        "message": "Permintaan diterima; menunggu proses worker berhenti.",
                    }
                },
            )
        except Exception:
            LOGGER.warning(
                "Could not publish accepted cancellation for job %s", job_id, exc_info=True
            )
        self._write_quick_log_line(
            job_id,
            f"[cancel] request received kind={kind} quick_mode={quick_active}",
        )

        cancelled = False

        def interrupt(label: str, callback, *, owner_aware: bool = False) -> None:
            nonlocal cancelled
            if callback is None:
                self._write_quick_log_line(
                    job_id, f"[cancel] interrupt={label} result=unavailable"
                )
                return
            try:
                result = bool(callback(job_id) if owner_aware else callback())
                cancelled = result or cancelled
                self._write_quick_log_line(
                    job_id, f"[cancel] interrupt={label} result={result}"
                )
            except Exception as exc:
                # Cancellation is best effort.  One missing runtime/client
                # must not turn the API request into an HTTP 500 or prevent
                # the remaining resources from receiving the signal.
                self._write_quick_log_line(
                    job_id,
                    f"[cancel] interrupt={label} error_type={type(exc).__name__}",
                )
                LOGGER.warning(
                    "Could not interrupt %s for job %s", label, job_id, exc_info=True
                )

        try:
            runtime = self.profile_manager.runtime(profile)
        except Exception:
            runtime = None
            LOGGER.warning(
                "Could not resolve runtime for cancellation of job %s",
                job_id,
                exc_info=True,
            )
        if kind == "download":
            interrupt(
                "download",
                getattr(getattr(runtime, "download_tdl_client", None), "interrupt_current", None),
                owner_aware=True,
            )
        elif kind == "storage_download":
            active_payload = active_command.get("payload", {}) if isinstance(active_command, dict) else {}
            if isinstance(active_payload, dict) and active_payload.get("provider") == "rclone":
                if rclone_runner is not None:
                    interrupt("Storage rclone download", rclone_runner.cancel_current, owner_aware=True)
            else:
                interrupt(
                    "Storage Telegram download",
                    getattr(getattr(runtime, "download_tdl_client", None), "interrupt_current", None),
                    owner_aware=True,
                )
        elif kind == "storage_rclone_manage":
            if rclone_runner is not None:
                interrupt("Storage rclone management", rclone_runner.cancel_current, owner_aware=True)
        elif kind == "backup_node":
            # Backup upload selects the first runtime from the worker inventory,
            # not necessarily the profile attached to the gateway job.
            try:
                profiles = sorted(self.profile_manager.list_profiles())
                uploader_profile = profiles[0] if profiles else profile
                uploader_runtime = self.profile_manager.runtime(uploader_profile)
            except Exception:
                uploader_runtime = runtime
                LOGGER.warning(
                    "Could not resolve backup uploader runtime for job %s",
                    job_id,
                    exc_info=True,
                )
            interrupt(
                "backup archive",
                getattr(backup_service, "cancel_current", None),
                owner_aware=True,
            )
            interrupt(
                "backup upload",
                getattr(getattr(uploader_runtime, "export_tdl_client", None), "interrupt_current", None),
                owner_aware=True,
            )
        elif kind in {"export", "backup_verify"}:
            interrupt(
                "export",
                getattr(getattr(runtime, "export_tdl_client", None), "interrupt_current", None),
                owner_aware=True,
            )
            if quick_active:
                interrupt(
                    "quick isolated export",
                    getattr(quick_export_client, "interrupt_current", None),
                    owner_aware=True,
                )
                interrupt(
                    "quick isolated download",
                    getattr(quick_download_client, "interrupt_current", None),
                    owner_aware=True,
                )
                interrupt(
                    "quick download",
                    getattr(getattr(runtime, "download_tdl_client", None), "interrupt_current", None),
                    owner_aware=True,
                )
                try:
                    storage_runtime = self.profile_manager.runtime(
                        self.storage_profile()
                    )
                except Exception:
                    storage_runtime = None
                    LOGGER.warning(
                        "Could not resolve storage runtime for cancellation of job %s",
                        job_id,
                        exc_info=True,
                    )
                interrupt(
                    "quick storage",
                    getattr(getattr(storage_runtime, "export_tdl_client", None), "interrupt_current", None),
                    owner_aware=True,
                )
                if thumbnail_builder is not None:
                    interrupt("quick thumbnail", thumbnail_builder.cancel_current)
                if utility_runner is not None:
                    interrupt("quick utility", utility_runner.cancel_current, owner_aware=True)
                if rclone_runner is not None:
                    interrupt("quick rclone", rclone_runner.cancel_current, owner_aware=True)
        elif kind == "tts":
            active_payload = (
                active_command.get("payload", {})
                if isinstance(active_command, dict)
                else {}
            )
            requested_senders = (
                active_payload.get("_tdl_sender_profiles")
                if isinstance(active_payload, dict)
                else None
            )
            if (
                isinstance(active_payload, dict)
                and active_payload.get("_tdl_sender_profiles_use_worker_inventory") is True
            ):
                list_profiles = getattr(self.profile_manager, "list_profiles", None)
                requested_senders = list_profiles() if callable(list_profiles) else []
            sender_profiles = (
                [str(item).strip().lower() for item in requested_senders if str(item).strip()]
                if isinstance(requested_senders, list)
                else []
            )
            sender_profiles = list(dict.fromkeys([profile, *sender_profiles]))
            for sender_profile in sender_profiles:
                try:
                    sender_runtime = self.profile_manager.runtime(sender_profile)
                except Exception:
                    sender_runtime = None
                interrupt(
                    f"TTS sender {sender_profile}",
                    getattr(
                        getattr(sender_runtime, "export_tdl_client", None),
                        "interrupt_current",
                        None,
                    ),
                    owner_aware=True,
                )
        elif kind in {"chat_send", "storage_upload", "storage_reconcile", "storage_sync"}:
            if kind == "chat_send":
                active_payload = active_command.get("payload", {}) if isinstance(active_command, dict) else {}
                requested_senders = active_payload.get("_tdl_sender_profiles") if isinstance(active_payload, dict) else None
                sender_profiles = [
                    str(item).strip().lower()
                    for item in requested_senders
                    if str(item).strip()
                ] if isinstance(requested_senders, list) else []
                selected_profile = (
                    str(active_command.get("profile") or profile).strip().lower()
                    if isinstance(active_command, dict)
                    else profile
                )
                sender_profiles = list(dict.fromkeys([*sender_profiles, selected_profile]))
                for sender_profile in sender_profiles:
                    try:
                        sender_runtime = self.profile_manager.runtime(sender_profile)
                    except Exception:
                        sender_runtime = None
                    interrupt(
                        f"Kirim ke Chat {sender_profile}",
                        getattr(getattr(sender_runtime, "upload_tdl_client", None), "interrupt_current", None),
                        owner_aware=True,
                    )
            elif kind == "storage_upload":
                active_payload = active_command.get("payload", {}) if isinstance(active_command, dict) else {}
                requested_senders = active_payload.get("_tdl_sender_profiles") if isinstance(active_payload, dict) else None
                if (
                    isinstance(active_payload, dict)
                    and active_payload.get("_tdl_sender_profiles_use_worker_inventory") is True
                ):
                    list_profiles = getattr(self.profile_manager, "list_profiles", None)
                    requested_senders = list_profiles() if callable(list_profiles) else []
                sender_profiles = [
                    str(item).strip().lower()
                    for item in requested_senders
                    if str(item).strip()
                ] if isinstance(requested_senders, list) else []
                selected_profile = (
                    str(active_command.get("profile") or profile).strip().lower()
                    if isinstance(active_command, dict)
                    else profile
                )
                sender_profiles = list(dict.fromkeys([*sender_profiles, selected_profile]))
                for sender_profile in sender_profiles:
                    try:
                        sender_runtime = self.profile_manager.runtime(sender_profile)
                    except Exception:
                        sender_runtime = None
                    interrupt(
                        f"Storage upload sender {sender_profile}",
                        getattr(getattr(sender_runtime, "upload_tdl_client", None), "interrupt_current", None),
                        owner_aware=True,
                    )
                if rclone_runner is not None:
                    interrupt("storage rclone", rclone_runner.cancel_current, owner_aware=True)
            elif kind == "storage_sync":
                try:
                    storage_runtime = self.profile_manager.runtime(profile)
                except Exception:
                    storage_runtime = None
                interrupt(
                    "Storage sync",
                    getattr(getattr(storage_runtime, "upload_tdl_client", None), "interrupt_current", None),
                    owner_aware=True,
                )
            else:
                active_payload = active_command.get("payload", {}) if isinstance(active_command, dict) else {}
                if str(
                    active_payload.get("_storage_reconcile_provider") or "telegram"
                ).strip().lower() == "rclone":
                    if rclone_runner is not None:
                        interrupt("storage rclone reconciliation", rclone_runner.cancel_current, owner_aware=True)
                else:
                    requested_senders = active_payload.get("_tdl_sender_profiles") if isinstance(active_payload, dict) else None
                    if (
                        isinstance(active_payload, dict)
                        and active_payload.get("_tdl_sender_profiles_use_worker_inventory") is True
                    ):
                        list_profiles = getattr(self.profile_manager, "list_profiles", None)
                        sender_profiles = list_profiles() if callable(list_profiles) else []
                    else:
                        sender_profiles = (
                            requested_senders
                            if isinstance(requested_senders, list) and requested_senders
                            else self.available_storage_profiles()
                        )
                    for sender_profile in sender_profiles:
                        try:
                            sender_runtime = self.profile_manager.runtime(str(sender_profile))
                        except Exception:
                            sender_runtime = None
                        interrupt(
                            f"Storage reconcile {sender_profile}",
                            getattr(getattr(sender_runtime, "upload_tdl_client", None), "interrupt_current", None),
                            owner_aware=True,
                        )
        elif kind == "tdl_access_verify":
            active_payload = active_command.get("payload", {}) if isinstance(active_command, dict) else {}
            purpose = str(active_payload.get("purpose") or "") if isinstance(active_payload, dict) else ""
            client_name = "upload_tdl_client" if purpose == "storage" else "export_tdl_client"
            list_profiles = getattr(self.profile_manager, "list_profiles", None)
            candidate_profiles = list_profiles() if callable(list_profiles) else [profile]
            for selected_profile in candidate_profiles:
                try:
                    selected_runtime = self.profile_manager.runtime(str(selected_profile))
                except Exception:
                    selected_runtime = None
                interrupt(
                    f"TDL access verify {selected_profile}",
                    getattr(
                        getattr(selected_runtime, client_name, None),
                        "interrupt_current",
                        None,
                    ),
                    owner_aware=True,
                )
        elif kind == "leave":
            interrupt(
                "leave",
                getattr(
                    getattr(getattr(runtime, "leave_service", None), "runner", None),
                    "interrupt_current",
                    None,
                ),
                owner_aware=True,
            )
        elif kind == "utility" and utility_runner is not None:
            interrupt("utility", utility_runner.cancel_current, owner_aware=True)
        if cancelled:
            with self._lock:
                confirmed = getattr(self, "_cancel_confirmed", None)
                if confirmed is None:
                    confirmed = set()
                    self._cancel_confirmed = confirmed
                confirmed.add(job_id)
        return bool(
            cancelled
            or quick_active
            or policy.cancel_supported
        )

    def pause(self, job_id: str) -> bool:
        target = str(job_id)
        admission_lock = getattr(self, "_durable_admission_lock", None)
        if admission_lock is None:
            admission_lock = threading.RLock()
        with admission_lock:
            with self._lock:
                if target in getattr(self, "_cancel_requested", set()):
                    return False
            if self._jobs.pause_pending(target):
                try:
                    self.publisher.emit(
                        target,
                        "paused",
                        "paused",
                        progress={"phase": "queued", "paused_phase": "queued", "pause_kind": "worker"},
                    )
                    with self._lock:
                        self._paused_pending_ids.add(target)
                    return True
                except Exception:
                    LOGGER.warning("Could not publish pause for queued job %s", target, exc_info=True)
                    self._jobs.resume_pending(target)
                    return False
        process_control_lock = getattr(self, "_process_control_lock", None)
        if process_control_lock is None:
            process_control_lock = threading.RLock()
            self._process_control_lock = process_control_lock
        with process_control_lock:
            if self._jobs.is_active(target):
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    with self._lock:
                        if target in self._active_commands:
                            break
                    time.sleep(0.01)
            with admission_lock:
                with self._lock:
                    if (
                        target in getattr(self, "_cancel_requested", set())
                        or target in getattr(self, "_finalizing", set())
                    ):
                        return False
                    active = self._active.get(target)
                    command = self._active_commands.get(target)
                    if active is None or command is None:
                        return False
                    pause_event = self._pause_events.setdefault(target, threading.Event())
                    if pause_event.is_set():
                        return True
                    pause_event.set()
                    tts_active = active[1] == "tts"
            if tts_active:
                # TTS acknowledges pause after its current three-request batch.
                with admission_lock:
                    with self._lock:
                        if (
                            target in getattr(self, "_cancel_requested", set())
                            or target in getattr(self, "_finalizing", set())
                        ):
                            pause_event.clear()
                            return False
                return True

            # Process signaling stays outside the global admission lock so a
            # stop request can set its token and signal the process immediately.
            self._set_job_process_paused(target, True)
            cancelled = False
            undo_pause = False
            with admission_lock:
                with self._lock:
                    cancelled = target in getattr(self, "_cancel_requested", set())
                    invalidated = (
                        target in getattr(self, "_finalizing", set())
                        or self._active.get(target) != active
                        or self._active_commands.get(target) is not command
                    )
                    if cancelled or invalidated:
                        pause_event.clear()
                        undo_pause = not cancelled
                if not cancelled and not invalidated:
                    phase = self._quick_terminal_phase(command, "running")
                    try:
                        self.publisher.emit(
                            target,
                            "paused",
                            "paused",
                            progress={
                                "phase": phase,
                                "paused_phase": phase,
                                "pause_kind": "worker",
                                "message": "Quick Mode dijeda",
                            },
                        )
                        return True
                    except Exception:
                        LOGGER.warning("Could not publish pause for job %s", target, exc_info=True)
                        with self._lock:
                            pause_event.clear()
                        undo_pause = True
            if undo_pause:
                # Do not issue a late resume after Stop won. The cancelling
                # runner owns unpausing/interrupting that process.
                self._set_job_process_paused(target, False)
            return False

    def resume(self, job_id: str, event_sequence_start: int | None = None) -> bool:
        target = str(job_id)
        admission_lock = getattr(self, "_durable_admission_lock", None)
        if admission_lock is None:
            admission_lock = threading.RLock()
        process_control_lock = getattr(self, "_process_control_lock", None)
        if process_control_lock is None:
            process_control_lock = threading.RLock()
            self._process_control_lock = process_control_lock
        with process_control_lock:
            with admission_lock:
                with self._lock:
                    if target in getattr(self, "_cancel_requested", set()):
                        pause_event = self._pause_events.get(target)
                        if pause_event is not None:
                            pause_event.clear()
                        return False
                    if target in getattr(self, "_finalizing", set()):
                        return False
                self.publisher.begin(target, event_sequence_start)
                if self._jobs.resume_pending(target, event_sequence_start=event_sequence_start):
                    with self._lock:
                        self._paused_pending_ids.discard(target)
                    return True
                with self._lock:
                    pause_event = self._pause_events.get(target)
                    active = self._active.get(target)
                    if pause_event is None or not pause_event.is_set() or active is None:
                        return False
                    pause_event.clear()
            self._set_job_process_paused(target, False)
            with admission_lock:
                with self._lock:
                    if (
                        target in getattr(self, "_cancel_requested", set())
                        or target in getattr(self, "_finalizing", set())
                    ):
                        return False
                try:
                    self.publisher.emit(
                        target,
                        "running",
                        "resumed",
                        progress={
                            "phase": "resuming",
                            "message": "Quick Mode dilanjutkan",
                            "resumed_at": utc_now().isoformat(),
                        },
                    )
                    return True
                except Exception:
                    LOGGER.warning("Could not publish resume for job %s", target, exc_info=True)
                    return False

    def _set_job_process_paused(self, job_id: str, paused: bool) -> None:
        with self._lock:
            active = self._active.get(job_id)
            command = self._active_commands.get(job_id)
            clients = [
                self._quick_export_clients.get(job_id),
                self._quick_download_clients.get(job_id),
                self._quick_thumbnail_builders.get(job_id),
                self._utility_runners.get(job_id),
                self._rclone_runners.get(job_id),
            ]
        if active is not None:
            try:
                runtime = self.profile_manager.runtime(active[0])
            except Exception:
                runtime = None
            kind = str(command.get("kind") or "") if command else ""
            payload = command.get("payload") if command else {}
            purpose = str(payload.get("purpose") or "") if isinstance(payload, dict) else ""
            if runtime is not None:
                if kind == "storage_upload" or (kind == "tdl_access_verify" and purpose == "storage"):
                    clients.append(getattr(runtime, "upload_tdl_client", None))
                elif kind in {"tdl_access_verify", "tts"}:
                    clients.append(getattr(runtime, "export_tdl_client", None))
            if command and command.get("kind") == "leave" and runtime is not None:
                clients.append(getattr(getattr(runtime, "leave_service", None), "runner", None))
        seen: set[int] = set()
        for client in clients:
            if client is None or id(client) in seen:
                continue
            seen.add(id(client))
            method = getattr(client, "pause_current" if paused else "resume_current", None)
            if method is None and isinstance(client, RcloneRunner):
                method = getattr(client.runner, "pause_current" if paused else "resume_current", None)
            if callable(method):
                try:
                    method(job_id)
                except Exception:
                    LOGGER.warning("Could not %s process for job %s", "pause" if paused else "resume", job_id, exc_info=True)

    def queue_size(self, profile: str) -> int:
        del profile
        return self._jobs.queue_size()

    def capabilities(self) -> dict[str, Any]:
        """Return non-secret worker capabilities for backend target checks."""
        export_profiles = self.available_export_profiles()
        download_profiles = self.available_download_profiles()
        profiles = export_profiles
        storage_profiles_available = self.available_storage_profiles()
        storage_profile = self.storage_profile()
        storage_available = storage_profile in storage_profiles_available
        storage_session_fingerprints = self.available_storage_session_fingerprints(
            storage_profiles_available
        )
        tts_ready = False
        tts_health: dict[str, Any] = {
            "helpers_ready": False,
            "ready": False,
            "available_profiles": storage_profiles_available,
            "tts_profiles": [],
            "helpers": [
                {"slot": slot, "status": "helper_unreachable", "bootstrap_percent": None, "checked_at": None}
                for slot in range(1, 4)
            ],
        }
        tts_profiles: list[str] = []
        try:
            tts_health = self.tts_health()
            tts_profiles = [str(item) for item in tts_health.get("tts_profiles", [])]
            tts_ready = bool(tts_health.get("ready"))
        except Exception:
            tts_ready = False
        resolver_supported = callable(getattr(self, "_safelink_resolve", None))
        profile_manager = getattr(self, "profile_manager", None)
        list_local_profiles = getattr(profile_manager, "list_profiles", None)
        local_profiles = list_local_profiles() if callable(list_local_profiles) else []
        return {
            "local_profiles": sorted({str(item).strip().lower() for item in local_profiles if str(item).strip()}),
            "profiles": profiles,
            "export_profiles": export_profiles,
            "download_profiles": download_profiles,
            "storage_profile": storage_profile,
            "storage_profile_available": storage_available,
            "available_storage_profiles": storage_profiles_available,
            "storage_upload_fingerprints": storage_session_fingerprints,
            "workspace": Path(getattr(self.config, "utility_workspace_root", "/workspace")).is_dir(),
            "tts": tts_ready,
            "tts_profiles": tts_profiles,
            "tts_health": tts_health,
            # This is a code capability, not a live addon health check. Runtime
            # readiness is scanned explicitly and persisted by the backend.
            "safelink_resolver": resolver_supported,
        }

    def utility_runtime_readiness(self) -> dict[str, object]:
        """Run the read-only Utility probe for an explicit Profile scan."""
        utility_root = Path("/app/utility") if Path("/app/utility").exists() else Path("utility")
        return probe_utility_runtime(
            utility_root,
            Path(getattr(self.config, "utility_workspace_root", "/workspace")),
        )

    def quickmode_runtime_readiness(self, rclone_destination: str) -> dict[str, object]:
        """Inspect Quick Mode runtime dependencies for an explicit Profile scan."""
        utility_root = Path("/app/utility") if Path("/app/utility").exists() else Path("utility")
        return probe_quickmode_runtime(
            utility_root,
            Path(getattr(self.config, "utility_workspace_root", "/workspace")),
            Path(getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")),
            Path(getattr(self.config, "profile_root", "/data")),
            str(rclone_destination or ""),
        )

    def _safelink_resolver_ready(self) -> bool:
        from tme3bot.worker.resolver_client import resolver_addon_ready

        return resolver_addon_ready()

    def safelink_runtime_readiness(self) -> dict[str, object]:
        """Run the read-only resolver addon health probe for Profile scan."""
        ready = self._safelink_resolver_ready()
        return {
            "ready": ready,
            "reason_code": "" if ready else "RESOLVER_RUNTIME_UNAVAILABLE",
            "fingerprint": hashlib.sha256(b"safelink-resolver-runtime-v1").hexdigest() if ready else "",
        }

    def storage_profile(self) -> str:
        return self.runtime_settings.storage_profile()

    def available_export_profiles(self) -> list[str]:
        list_profiles = getattr(self.profile_manager, "profiles_with_tdl_session", None)
        if callable(list_profiles):
            return [str(item) for item in list_profiles("export")]
        return []

    def available_storage_profiles(self) -> list[str]:
        list_profiles = getattr(self.profile_manager, "profiles_with_tdl_session", None)
        if callable(list_profiles):
            candidates = list_profiles("storage")
        else:
            list_local = getattr(self.profile_manager, "list_profiles", None)
            candidates = list_local() if callable(list_local) else []
        return [
            profile
            for profile in dict.fromkeys(str(item).strip().lower() for item in candidates if str(item).strip())
            if self._upload_lane_ready(profile)
        ]

    def available_storage_session_fingerprints(
        self, profiles: list[str] | None = None
    ) -> dict[str, str]:
        """Expose opaque generation hashes for ready Upload lanes only."""
        selected = profiles if profiles is not None else self.available_storage_profiles()
        preparer = getattr(self, "upload_lane_preparer", None)
        fingerprint_method = getattr(preparer, "session_fingerprint", None)
        if not callable(fingerprint_method):
            return {}
        raw: dict[str, str] = {}
        for profile in selected:
            normalized = str(profile or "").strip().lower()
            if not normalized:
                continue
            try:
                fingerprint = fingerprint_method(normalized)
            except Exception:
                continue
            if isinstance(fingerprint, str):
                raw[normalized] = fingerprint
        return normalize_session_fingerprints(raw)

    def _upload_lane_ready(self, profile: str) -> bool:
        preparer = getattr(self, "upload_lane_preparer", None)
        status_method = getattr(preparer, "status", None)
        if not callable(status_method):
            return False
        status = status_method(profile)
        if not isinstance(status, dict) or status.get("status") != "ready":
            return False
        session_available = getattr(self.profile_manager, "tdl_session_available", None)
        return not callable(session_available) or session_available(profile, "storage") is True

    def available_download_profiles(self) -> list[str]:
        list_profiles = getattr(self.profile_manager, "profiles_with_tdl_session", None)
        if callable(list_profiles):
            return [str(item) for item in list_profiles("download")]
        return []

    def worker_settings(self) -> dict[str, Any]:
        selected = self.storage_profile()
        available = self.available_storage_profiles()
        tts = self.runtime_settings.tts_settings()
        operational = self.runtime_settings.operational_settings()
        return {
            "storage_profile": selected,
            "storage_profile_available": selected in available,
            "available_storage_profiles": available,
            "worker_api_token_configured": bool(self.runtime_settings.worker_api_token()),
            **operational,
            "tts_helper_urls": list(tts.get("tts_helper_urls", ())),
            "tts_tor_control_hosts": list(tts.get("tts_tor_control_hosts", ())),
            "tts_tor_control_ports": list(tts.get("tts_tor_control_ports", ())),
            "tts_part_retries": int(tts.get("tts_part_retries", 4)),
            "tts_retry_base_seconds": float(tts.get("tts_retry_base_seconds", 2.0)),
            "tts_newnym_after_retries": int(tts.get("tts_newnym_after_retries", 3)),
        }

    def update_storage_profile(self, profile: str) -> dict[str, Any]:
        return self.update_worker_settings({"storage_profile": profile})

    def update_worker_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        updates = dict(values)
        selected = str(updates.get("storage_profile") or "").strip()
        if "storage_profile" in updates:
            available = self.available_storage_profiles()
            if selected not in available:
                raise DomainError(
                    "STORAGE_PROFILE_UNAVAILABLE",
                    "Profil Storage yang dipilih belum memiliki sesi TDL pada worker ini.",
                    status_code=409,
                    details={"available_storage_profiles": available},
                )

        worker_api_token = updates.pop("worker_api_token", None)
        operational_updates = {
            key: value
            for key, value in updates.items()
            if key in self.runtime_settings.default_operational_settings
        }
        if any(
            isinstance(value, bool) or not 0 <= int(value) <= 86400
            for value in operational_updates.values()
        ):
            raise DomainError(
                "INVALID_WORKER_SETTINGS",
                "Timeout worker harus berada antara 0 dan 86400 detik.",
                status_code=422,
            )
        # Tor control stays loopback-only inside each helper.  Circuit
        # rotation uses the helper HTTP endpoint, so no password is needed.
        updates.pop("tts_tor_control_password", None)
        updates.pop("clear_tts_tor_control_password", None)
        tts_updates = {key: value for key, value in updates.items() if key.startswith("tts_")}
        if tts_updates:
            self._validate_tts_settings(tts_updates)

        with self._lock:
            if "storage_profile" in updates and self._storage_settings_busy():
                raise DomainError(
                    "WORKER_SETTINGS_BUSY",
                    "Profil Storage tidak dapat diubah saat job Storage atau Quick Mode sedang berjalan.",
                    status_code=409,
                )
            if tts_updates and any(kind == "tts" for _, kind in self._active.values()):
                raise DomainError(
                    "WORKER_SETTINGS_BUSY",
                    "Pengaturan TTS tidak dapat diubah saat job TTS sedang berjalan.",
                    status_code=409,
                )
            if operational_updates and self._active:
                raise DomainError(
                    "WORKER_SETTINGS_BUSY",
                    "Timeout worker tidak dapat diubah saat ada job aktif.",
                    status_code=409,
                )
            if "storage_profile" in updates:
                self.runtime_settings.set_storage_profile(selected)
                updates.pop("storage_profile", None)
            if tts_updates:
                self.runtime_settings.set_tts_settings(tts_updates)
            if worker_api_token is not None:
                try:
                    self.runtime_settings.set_worker_api_token(str(worker_api_token))
                except ValueError as exc:
                    raise DomainError(
                        "INVALID_WORKER_SETTINGS", str(exc), status_code=422
                    ) from exc
            if operational_updates:
                self.runtime_settings.set_operational_settings(operational_updates)
                for key, value in operational_updates.items():
                    object.__setattr__(self.config, key, int(value))
        return self.worker_settings()

    def worker_token_matches(self, token: str) -> bool:
        return self.runtime_settings.worker_token_matches(token)

    def _storage_settings_busy(self) -> bool:
        storage_job_active = any(
            kind in {"storage_upload", "storage_sync"}
            for _, kind in self._active.values()
        )
        quick_job_active = any(
            str(command.get("kind") or "") == "export"
            and bool((command.get("payload") or {}).get("quick_mode"))
            for command in self._active_commands.values()
        )
        return bool(
            storage_job_active
            or quick_job_active
            or self._quick_active
            or self._quick_verify_active
        )

    def _validate_tts_settings(self, updates: dict[str, Any]) -> None:
        from urllib.parse import urlsplit

        current = self.runtime_settings.tts_settings()
        candidate = {**current, **updates}
        urls = tuple(str(item).strip().rstrip("/") for item in candidate.get("tts_helper_urls", ()))
        hosts = tuple(str(item).strip() for item in candidate.get("tts_tor_control_hosts", ()))
        ports = tuple(int(item) for item in candidate.get("tts_tor_control_ports", ()))
        valid_urls = True
        try:
            for url in urls:
                parsed = urlsplit(url)
                if (
                    parsed.scheme not in {"http", "https"}
                    or not parsed.hostname
                    or parsed.username is not None
                    or parsed.password is not None
                    or parsed.fragment
                ):
                    valid_urls = False
                    break
                _ = parsed.port
        except ValueError:
            valid_urls = False
        if len(urls) != 3 or not valid_urls:
            raise DomainError(
                "INVALID_TTS_SETTINGS",
                "TTS harus memiliki tepat tiga URL helper HTTP/HTTPS.",
                status_code=422,
            )
        if len(hosts) != 3 or any(not host or len(host) > 253 or any(ch.isspace() for ch in host) for host in hosts):
            raise DomainError(
                "INVALID_TTS_SETTINGS",
                "TTS harus memiliki tepat tiga host Tor yang valid.",
                status_code=422,
            )
        if len(ports) != 3 or any(port < 1 or port > 65535 for port in ports):
            raise DomainError(
                "INVALID_TTS_SETTINGS",
                "TTS harus memiliki tepat tiga port Tor antara 1 dan 65535.",
                status_code=422,
            )
        if int(candidate.get("tts_part_retries", 4)) not in range(0, 11):
            raise DomainError("INVALID_TTS_SETTINGS", "Retry TTS harus antara 0 dan 10.", status_code=422)
        if not 0.1 <= float(candidate.get("tts_retry_base_seconds", 2.0)) <= 60:
            raise DomainError("INVALID_TTS_SETTINGS", "Backoff TTS harus antara 0,1 dan 60 detik.", status_code=422)
        if int(candidate.get("tts_newnym_after_retries", 3)) not in range(1, 21):
            raise DomainError("INVALID_TTS_SETTINGS", "Batas rotasi circuit TTS harus antara 1 dan 20.", status_code=422)

    def _unhandled_resource(self, command: dict[str, Any], exc: Exception) -> None:
        LOGGER.exception("Worker queue failed for job %s", command.get("job_id"))
        self._failed(command, exc)
        command_id = str(command.get("command_id") or "")
        if command_id:
            self.command_store.finish(
                command_id,
                "failed",
                ack={"error_code": "WORKER_JOB_FAILED"},
            )

    @staticmethod
    def _workspace_resource_keys(worker: str, raw_paths: list[object]) -> set[str]:
        keys: set[str] = set()
        for raw_path in raw_paths:
            normalized = str(raw_path or "").replace("\\", "/").rstrip("/")
            parts = [part for part in normalized.split("/") if part]
            start = 2 if parts and parts[0].casefold() == "workspace" else 1
            if len(parts) < start:
                parts = ["workspace"]
                start = 1
            for index in range(start, len(parts) + 1):
                ancestor = "/" + "/".join(parts[:index])
                keys.add(f"worker:{worker}:workspace:{ancestor}")
        return keys

    @classmethod
    def _workspace_transfer_resource_keys(
        cls, worker: str, raw_path: object, *, transfer_mode: str
    ) -> set[str]:
        keys = cls._workspace_resource_keys(worker, [raw_path])
        if not keys:
            return set()
        leaf = max(keys, key=lambda key: (key.count("/"), len(key)))
        lock_mode = "exclusive" if transfer_mode == "move" else "shared"
        return {f"{lock_mode}:{leaf}"}

    def _resource_keys_for_command(self, command: dict[str, Any]) -> set[str]:
        profile = str(command.get("profile") or "default")
        kind = str(command.get("kind") or "unknown")
        worker = str(command.get("worker") or self.config.backup_node_name)
        keys: set[str] = {f"profile:{profile}:worker:{worker}:kind:{kind}"}
        if kind in {"export", "leave"}:
            if kind == "export" and bool((command.get("payload") or {}).get("quick_mode")):
                retry = (command.get("payload") or {}).get("quick_retry") or {}
                retry = retry if isinstance(retry, dict) else {}
                retry_phase = str(
                    retry.get("resume_phase")
                    or payload.get("quick_phase")
                    or retry.get("retry_phase")
                    or "exporting"
                ).strip().lower()
                stage_job_id = str(retry.get("stage_job_id") or command.get("job_id") or "")
                if stage_job_id:
                    keys.add(f"worker:{worker}:quick-stage:{stage_job_id}")
                if retry_phase not in {"exporting", "auto"}:
                    keys.discard(f"profile:{profile}:worker:{worker}:kind:{kind}")
                else:
                    keys.add(f"profile:{profile}:worker:{worker}:tdl:export")
            else:
                keys.add(f"profile:{profile}:worker:{worker}:tdl:export")
        elif kind == "storage_upload":
            keys = set()
            payload = command.get("payload") or {}
            workspace_path = payload.get("folder_path") or payload.get("folder")
            if workspace_path:
                transfer_mode = str(payload.get("transfer_mode") or "copy").strip().lower()
                keys.update(
                    self._workspace_transfer_resource_keys(
                        worker,
                        workspace_path,
                        transfer_mode=transfer_mode,
                    )
                )
            if str(payload.get("provider") or "telegram").strip().lower() == "rclone":
                keys.add(f"worker:{worker}:rclone:storage")
            else:
                keys.add(f"worker:{worker}:tdl:storage")
                sender_profiles = payload.get("_tdl_sender_profiles") or [profile]
                for sender_profile in sender_profiles:
                    keys.add(f"profile:{str(sender_profile).lower()}:worker:{worker}:tdl:upload")
        elif kind == "chat_send":
            payload = command.get("payload") or {}
            keys = set()
            folders = payload.get("folders") or []
            transfer_mode = str(payload.get("transfer_mode") or "copy").strip().lower()
            for folder in folders if isinstance(folders, list) else []:
                keys.update(self._workspace_transfer_resource_keys(
                    worker, folder, transfer_mode=transfer_mode
                ))
            sender_profiles = payload.get("_tdl_sender_profiles") or [profile]
            for sender_profile in sender_profiles:
                keys.add(f"profile:{str(sender_profile).lower()}:worker:{worker}:tdl:upload")
        elif kind == "storage_reconcile":
            keys = {f"worker:{worker}:kind:storage_reconcile"}
            payload = command.get("payload") or {}
            workspace_path = payload.get("folder_path") or payload.get("folder")
            reconcile_provider = str(
                payload.get("_storage_reconcile_provider") or "telegram"
            ).strip().lower()
            if reconcile_provider == "rclone":
                keys.add(f"worker:{worker}:rclone:storage")
                if workspace_path:
                    keys.update(
                        self._workspace_transfer_resource_keys(
                            worker,
                            workspace_path,
                            transfer_mode=str(payload.get("transfer_mode") or "copy"),
                        )
                    )
            else:
                keys.add(f"worker:{worker}:tdl:storage")
                if workspace_path:
                    keys.update(self._workspace_resource_keys(worker, [workspace_path]))
                sender_profiles = (
                    []
                    if payload.get("_tdl_sender_profiles_use_worker_inventory") is True
                    else payload.get("_tdl_sender_profiles") or [profile]
                )
                for sender_profile in sender_profiles:
                    keys.add(f"profile:{str(sender_profile).lower()}:worker:{worker}:tdl:upload")
        elif kind == "storage_sync":
            keys = {
                f"worker:{worker}:kind:storage_sync",
                f"worker:{worker}:tdl:storage",
                f"profile:{profile}:worker:{worker}:tdl:upload",
            }
        elif kind == "tts":
            # Lock every verified fallback profile because only explicit
            # pre-send permission denials may move this job to another one.
            payload = command.get("payload") or {}
            sender_profiles = (
                []
                if payload.get("_tdl_sender_profiles_use_worker_inventory") is True
                else payload.get("_tdl_sender_profiles") or [profile]
            )
            for sender_profile in sender_profiles:
                keys.add(f"profile:{str(sender_profile).lower()}:worker:{worker}:tdl:export")
        elif kind == "tdl_access_verify":
            keys = {f"worker:{worker}:kind:tdl_access_verify"}
            payload = command.get("payload") or {}
            candidate_profiles = payload.get("candidate_profiles") or self.profile_manager.list_profiles()
            lane = "upload" if str(payload.get("purpose") or "") == "storage" else "export"
            for candidate_profile in candidate_profiles:
                keys.add(f"profile:{str(candidate_profile).lower()}:worker:{worker}:tdl:{lane}")
        elif kind == "backup_verify":
            keys = {
                f"worker:{worker}:kind:backup_verify",
                f"profile:{profile}:worker:{worker}:tdl:export",
            }
        elif kind == "safelink_resolve":
            keys = {f"worker:{worker}:kind:safelink_resolve"}
        elif kind == "storage_download":
            payload = command.get("payload") or {}
            keys = {f"worker:{worker}:kind:storage_download"}
            keys.update(
                self._workspace_resource_keys(worker, [payload.get("destination_path")])
            )
            if str(payload.get("provider") or "") == "rclone":
                keys.add(f"worker:{worker}:rclone:storage")
            else:
                keys.add(f"profile:{profile}:worker:{worker}:tdl:download")
        elif kind == "storage_rclone_manage":
            keys = {
                f"worker:{worker}:kind:storage_rclone_manage",
                f"worker:{worker}:rclone:storage",
            }
        elif kind == "storage_transfer":
            payload = command.get("payload") or {}
            keys = {f"worker:{worker}:kind:storage_transfer"}
            endpoints = [payload.get("source") or {}] + list(payload.get("destinations") or [])
            if any(ep.get("kind") == "rclone" for ep in endpoints if isinstance(ep, dict)):
                keys.add(f"worker:{worker}:rclone:storage")
            if any(ep.get("kind") == "telegram" for ep in endpoints if isinstance(ep, dict)):
                keys.add(f"profile:{profile}:worker:{worker}:tdl:download")
                keys.add(f"profile:{profile}:worker:{worker}:tdl:upload")
            ws_paths = [
                ep.get("path")
                for ep in endpoints
                if isinstance(ep, dict) and ep.get("kind") == "workspace" and ep.get("path")
            ]
            if ws_paths:
                keys.update(self._workspace_resource_keys(worker, ws_paths))
        elif kind in {"download", "download_clear_failed"}:
            keys.add(f"profile:{profile}:worker:{worker}:tdl:download")
            payload = command.get("payload") or {}
            artifact_keys = payload.get("artifact_keys") or payload.get("artifact_key") or []
            if not isinstance(artifact_keys, (list, tuple, set)):
                artifact_keys = [artifact_keys]
            keys.update(f"worker:{worker}:artifact:{item}" for item in artifact_keys)
        elif kind == "backup_node":
            # Current backup snapshots all profiles and uploads through the
            # export client. Keep this conservative until a dedicated lane is
            # provisioned.
            for name in self.profile_manager.list_profiles():
                keys.add(f"profile:{name}:tdl:export")
                keys.add(f"profile:{name}:tdl:download")
        elif kind == "utility":
            payload = command.get("payload") or {}
            folders = payload.get("folders") or []
            if folders:
                keys = set()
                for folder in folders:
                    normalized = str(folder).replace("\\", "/").rstrip("/")
                    parts = [part for part in normalized.split("/") if part]
                    start = 2 if parts and parts[0].casefold() == "workspace" else 1
                    if len(parts) < start:
                        parts = ["workspace"]
                        start = 1
                    for index in range(start, len(parts) + 1):
                        ancestor = "/" + "/".join(parts[:index])
                        keys.add(
                            f"worker:{worker}:workspace:{ancestor}"
                        )
            else:
                keys.add(
                    f"worker:{worker}:workspace"
                )
            from tme3bot.application.job_scheduler import utility_aggressive_resource_key

            aggressive_key = utility_aggressive_resource_key(worker, payload)
            if aggressive_key:
                keys.add(aggressive_key)
        elif kind.startswith("artifact_"):
            payload = command.get("payload") or {}
            artifact_ids = (
                payload.get("artifact_keys")
                or payload.get("artifact_key")
                or payload.get("artifact_ids")
                or payload.get("artifact_id")
                or []
            )
            if not isinstance(artifact_ids, (list, tuple, set)):
                artifact_ids = [artifact_ids]
            keys.update(
                f"worker:{worker}:artifact:{item}"
                for item in artifact_ids
            )
        return keys


    def _cancel_error(self, command: dict[str, Any]) -> str:
        staging = self._quick_staging_path(command)
        if staging:
            return f"Job dihentikan oleh user (Ctrl+C). Staging dipertahankan di {staging}."
        return "Job dihentikan oleh user (Ctrl+C)."

    def _require_local_job_session(self, command: dict[str, Any]) -> None:
        kind = str(command.get("kind") or "")
        if kind in {
            "export", "leave", "download", "download_clear_failed", "tts",
            "storage_upload", "storage_download", "storage_sync", "storage_reconcile",
            "chat_send",
        }:
            return
        purpose = {
            "backup_verify": "export",
        }.get(kind)
        profile = str(command.get("profile") or "")
        if purpose is None:
            return
        checker = getattr(self.profile_manager, "tdl_session_available", None)
        if callable(checker) and checker(profile, purpose):
            return
        raise RuntimeError(
            f"PROFILE_SESSION_UNAVAILABLE: sesi TDL profil {profile or '(kosong)'} "
            f"untuk {purpose} tidak tersedia di worker ini."
        )

    def _run(self, command: dict[str, Any], resource_keys: set[str]) -> None:
        del resource_keys
        job_id = str(command["job_id"])
        command_id = str(command.get("command_id") or "")
        if command_id:
            self.command_store.mark_running(command_id)
            durable_status = self.command_store.get(command_id)
            if durable_status and durable_status["status"] in {"cancelled", "cancelling"}:
                with self._lock:
                    self._cancel_requested.add(job_id)
                    self._cancel_observed.add(job_id)
        profile = str(command["profile"])
        kind = str(command["kind"])
        started_at = utc_now().isoformat()
        snapshot = JobLogSnapshot()
        self._job_log.snapshot = snapshot
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        quick_settings = payload.get("quick_settings") if isinstance(payload, dict) else {}
        utility_settings = payload.get("settings") if isinstance(payload, dict) else {}
        secrets = [
            str(payload.get("password") or "") if isinstance(payload, dict) else "",
            str(payload.get("compress_password") or "") if isinstance(payload, dict) else "",
            str(payload.get("tdl_access_target") or "") if isinstance(payload, dict) else "",
            str(quick_settings.get("compress_password") or "")
            if isinstance(quick_settings, dict)
            else "",
            str(utility_settings.get("compress_password") or "")
            if isinstance(utility_settings, dict)
            else "",
            str(Path(getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")).resolve()),
        ]
        self._job_log.audit = CommandMilestoneRecorder(
            self.publisher,
            job_id,
            [value for value in secrets if value],
            before_command=lambda: self._before_job_command(job_id),
        )
        self._job_log.job_id = job_id
        self._job_log.secrets = [value for value in secrets if value]
        try:
            self._job_log.file_path = self._quick_log_path(command)
        except Exception:
            self._job_log.file_path = None
            LOGGER.warning(
                "Could not initialize Quick Mode worker log for %s",
                job_id,
                exc_info=True,
            )
        if isinstance(self._job_log.file_path, Path):
            self._register_quick_log(job_id, self._job_log.file_path)
        self._job_log.heartbeat_at = 0.0
        self._append_job_log(
            f"[job {job_id} started: {kind} "
            f"event_sequence_start={command.get('event_sequence_start', 'missing')}]"
        )
        heartbeat_stop = threading.Event()
        heartbeat_thread: threading.Thread | None = None
        command_terminal_status = "failed"
        with self._lock:
            self._active[job_id] = (profile, kind)
            self._active_commands[job_id] = command
            self._pause_events.setdefault(job_id, threading.Event())
            self._log_snapshots[job_id] = snapshot
        try:
            self._wait_if_paused(job_id)
            heartbeat_thread = threading.Thread(
                target=self._worker_heartbeat_loop,
                args=(job_id, heartbeat_stop),
                daemon=True,
                name=f"worker-heartbeat-{job_id[:8]}",
            )
            heartbeat_thread.start()
            with self._lock:
                cancelled_before_execute = job_id in self._cancel_requested
                if cancelled_before_execute:
                    self._cancel_observed.add(job_id)
            if not cancelled_before_execute:
                self._require_local_job_session(command)
            if not cancelled_before_execute:
                self.publisher.emit(
                    job_id,
                    "running",
                    "started",
                    progress={
                        "phase": "starting",
                        "started_at": started_at,
                        "message": f"{kind} mulai diproses",
                        "overall": {},
                        "item": {},
                        "transfer": {},
                        "counters": {"succeeded": 0, "failed": 0, "skipped": 0},
                        "indeterminate": True,
                    },
                )
            result = None if cancelled_before_execute else self._execute(command)
            with self._lock:
                self._finalizing.add(job_id)
                cancelled = self._cancellation_was_effective(
                    job_id, cancelled_before_execute=cancelled_before_execute
                )
            self._append_job_log("[job terminated]" if cancelled else "[job completed]")
            if cancelled:
                self._publish_log_snapshot(job_id, snapshot)
                phase = self._quick_terminal_phase(command, "cancelled")
                staging_path = self._quick_staging_path(command)
                self.publisher.emit(
                    job_id,
                    "cancelled",
                    "cancelled",
                    progress={
                        "phase": phase,
                        **({"terminal_phase": "cancelled"} if phase != "cancelled" else {}),
                        **({"staging_path": staging_path, "staging_cleaned": False} if staging_path else {}),
                        "finished_at": utc_now().isoformat(),
                    },
                    **(
                        {"result": {"value": json_value(result)}}
                        if kind in {
                            "storage_upload", "storage_reconcile", "storage_download",
                            "storage_rclone_manage", "storage_transfer", "artifact_inventory", "artifact_delete",
                            "chat_send",
                        } and isinstance(result, dict)
                        else {}
                    ),
                    error={"code": "JOB_TERMINATED", "message": self._cancel_error(command)},
                )
                command_terminal_status = "cancelled"
            else:
                artifact_delete_failures = (
                    result.get("failed", [])
                    if kind == "artifact_delete" and isinstance(result, dict)
                    else []
                )
                storage_outcome = (
                    str(result.get("outcome") or "")
                    if kind in {"storage_upload", "storage_reconcile", "storage_download", "storage_rclone_manage", "storage_transfer", "chat_send"} and isinstance(result, dict)
                    else ""
                )
                utility_outcome = (
                    str(result.get("outcome") or "")
                    if kind == "utility" and isinstance(result, dict)
                    else ""
                )
                if isinstance(artifact_delete_failures, list) and artifact_delete_failures:
                    self._publish_log_snapshot(job_id, snapshot)
                    deleted = result.get("deleted", []) if isinstance(result, dict) else []
                    missing = result.get("missing", []) if isinstance(result, dict) else []
                    completed_count = (
                        len(deleted) + len(missing)
                        if isinstance(deleted, list) and isinstance(missing, list)
                        else 0
                    )
                    outcome = "partial_failure" if completed_count else "failed"
                    message = (
                        "Sebagian file artifact gagal dihapus; hasil per file tersedia."
                        if completed_count
                        else "File artifact gagal dihapus; hasil per file tersedia."
                    )
                    total = (
                        completed_count + len(artifact_delete_failures)
                        if isinstance(deleted, list) and isinstance(missing, list)
                        else len(artifact_delete_failures)
                    )
                    self.publisher.emit(
                        job_id,
                        "failed",
                        "artifact.delete.batch_completed",
                        progress={
                            "phase": outcome,
                            "message": message,
                            "finished_at": utc_now().isoformat(),
                            "overall": {
                                "current": completed_count,
                                "total": total,
                                "unit": "files",
                            },
                            "indeterminate": False,
                        },
                        result={"value": json_value(result)},
                        error={
                            "code": "ARTIFACT_DELETE_PARTIAL"
                            if outcome == "partial_failure"
                            else "ARTIFACT_DELETE_FAILED",
                            "message": message,
                        },
                    )
                    command_terminal_status = "failed"
                elif storage_outcome and storage_outcome != "succeeded":
                    self._publish_log_snapshot(job_id, snapshot)
                    if kind == "storage_rclone_manage":
                        error_code = (
                            "RCLONE_MANAGE_PARTIAL"
                            if storage_outcome == "partial_failure"
                            else "RCLONE_MANAGE_FAILED"
                        )
                        error_message = (
                            "Sebagian operasi rclone gagal. Periksa hasil tiap item."
                            if storage_outcome == "partial_failure"
                            else "Semua operasi rclone gagal. Periksa hasil tiap item."
                        )
                        event_type = "storage.rclone_manage_completed"
                        unit = "items"
                    elif kind == "storage_transfer":
                        error_code = (
                            "STORAGE_TRANSFER_AMBIGUOUS"
                            if storage_outcome == "needs_reconciliation"
                            else "STORAGE_TRANSFER_PARTIAL"
                            if storage_outcome == "partial_failure"
                            else "STORAGE_TRANSFER_FAILED"
                        )
                        error_message = (
                            "Sebagian tujuan transfer berstatus ambigu dan memerlukan rekonsiliasi."
                            if storage_outcome == "needs_reconciliation"
                            else "Sebagian leg transfer gagal. Gunakan Retry untuk mengulang leg yang belum selesai."
                            if storage_outcome == "partial_failure"
                            else "Transfer gagal. Periksa ringkasan per tujuan dan per file."
                        )
                        event_type = "storage.transfer_completed"
                        unit = "legs"
                    elif kind == "chat_send":
                        error_code = (
                            "CHAT_SEND_PARTIAL"
                            if storage_outcome == "partial_failure"
                            else "CHAT_SEND_FAILED"
                        )
                        error_message = (
                            "Sebagian file gagal atau belum terkonfirmasi; periksa hasil per file."
                            if storage_outcome == "partial_failure"
                            else "Tidak ada file yang berhasil dikirim; periksa hasil per file."
                        )
                        event_type = "chat_send.completed"
                        unit = "files"
                    else:
                        error_code = (
                        "STORAGE_DOWNLOAD_PARTIAL"
                        if kind == "storage_download" and storage_outcome == "partial_failure"
                        else "STORAGE_DOWNLOAD_FAILED"
                        if kind == "storage_download"
                        else "STORAGE_UPLOAD_RECONCILIATION_REQUIRED"
                        if storage_outcome == "needs_reconciliation"
                        else "STORAGE_UPLOAD_PARTIAL"
                        if storage_outcome == "partial_failure"
                        else "STORAGE_UPLOAD_FAILED"
                        )
                        error_message = {
                            "STORAGE_DOWNLOAD_PARTIAL": "Sebagian file gagal diunduh. Periksa hasil per file sebelum mengulangi.",
                            "STORAGE_DOWNLOAD_FAILED": "Semua file yang dipilih gagal diunduh.",
                            "STORAGE_UPLOAD_RECONCILIATION_REQUIRED": "Sebagian hasil upload belum dapat dipastikan dan perlu rekonsiliasi.",
                            "STORAGE_UPLOAD_PARTIAL": "Sebagian file gagal. Retry hanya mencakup file yang dipastikan belum terkirim.",
                            "STORAGE_UPLOAD_FAILED": "Semua file upload gagal. Retry hanya mencakup file yang dipastikan belum terkirim.",
                        }[error_code]
                        if kind == "storage_reconcile":
                            error_code = "STORAGE_RECONCILIATION_INCOMPLETE"
                            error_message = "Sebagian file tetap ambigu; hasil ekspor tidak membuktikan file aman untuk Retry."
                        event_type = "storage.download_completed" if kind == "storage_download" else "storage.reconciliation_completed" if kind == "storage_reconcile" else "storage.batch_completed"
                        unit = "files"
                    self.publisher.emit(
                        job_id,
                        "failed",
                        event_type,
                        progress={
                            "phase": storage_outcome,
                            "message": error_message,
                            "finished_at": utc_now().isoformat(),
                            "overall": {
                                "current": int(result.get("succeeded") or 0),
                                "total": int(result.get("total") or 0),
                                "unit": unit,
                            },
                        },
                        result={"value": json_value(result)},
                        error={"code": error_code, "message": error_message},
                    )
                    command_terminal_status = "failed"
                elif utility_outcome in {"partial_failure", "failed"}:
                    self._publish_log_snapshot(job_id, snapshot)
                    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
                    utility_payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
                    utility_name = str(utility_payload.get("utility") or "")
                    media_mode = utility_name in {"video_convert", "image_compress", "media_pipeline"}
                    if media_mode:
                        files_total = int(summary.get("files_total") or 0)
                        files_succeeded = int(summary.get("files_succeeded") or 0)
                        files_failed = int(summary.get("files_failed") or 0)
                        error_message = (
                            f"Konversi media selesai sebagian: {files_succeeded} berhasil, "
                            f"{files_failed} gagal dari {files_total} file."
                            if files_succeeded
                            else f"Konversi media gagal untuk {files_failed} dari {files_total} file."
                        )
                        error_code = "UTILITY_MEDIA_PARTIAL" if files_succeeded else "UTILITY_MEDIA_FAILED"
                        overall = {
                            "current": files_succeeded + files_failed,
                            "total": files_total,
                            "unit": "files",
                        }
                        counters = {"succeeded": files_succeeded, "failed": files_failed}
                    else:
                        archive_total = int(summary.get("archives_processed") or 0)
                        archive_succeeded = int(summary.get("archives_succeeded") or 0)
                        archive_failed = int(summary.get("archives_failed") or 0)
                        error_message = (
                            f"{archive_failed} arsip gagal setelah semua kandidat password dicoba."
                            if archive_failed
                            else "Extract gagal pada folder pilihan."
                        )
                        error_code = "UTILITY_EXTRACT_FAILED"
                        overall = {
                            "current": archive_succeeded + archive_failed,
                            "total": archive_total,
                            "unit": "archives",
                        }
                        counters = {"succeeded": archive_succeeded, "failed": archive_failed}
                    self.publisher.emit(
                        job_id,
                        "failed",
                        "utility.completed",
                        progress={
                            "phase": utility_outcome,
                            "message": error_message,
                            "finished_at": utc_now().isoformat(),
                            "overall": overall,
                            "counters": counters,
                        },
                        result={"value": json_value(result)},
                        error={"code": error_code, "message": error_message},
                    )
                    command_terminal_status = "failed"
                else:
                    completed_progress: dict[str, Any] = {
                        "phase": "completed",
                        "indeterminate": False,
                        "finished_at": utc_now().isoformat(),
                    }
                    if kind == "storage_transfer" and isinstance(result, dict):
                        summary = (
                            result.get("summary")
                            if isinstance(result.get("summary"), dict)
                            else {}
                        )
                        total_legs = int(
                            summary.get("total_legs") or result.get("total") or 0
                        )
                        succeeded_legs = int(summary.get("succeeded_legs") or 0)
                        skipped_legs = int(summary.get("skipped_duplicate_legs") or 0)
                        failed_legs = int(summary.get("failed_legs") or 0)
                        done_legs = (
                            min(total_legs, succeeded_legs + skipped_legs)
                            if total_legs
                            else (succeeded_legs + skipped_legs)
                        )
                        completed_progress["message"] = (
                            str(result.get("message") or "").strip()
                            or (
                                f"Transfer selesai: {succeeded_legs} berhasil, "
                                f"{skipped_legs} duplikat, {failed_legs} gagal"
                            )
                        )
                        completed_progress["overall"] = {
                            "current": done_legs,
                            "total": total_legs,
                            "percent": 100,
                            "unit": "legs",
                        }
                        completed_progress["counters"] = {
                            "succeeded": succeeded_legs,
                            "failed": failed_legs,
                            "skipped": skipped_legs,
                        }
                    elif kind in {"storage_upload", "storage_download"} and isinstance(result, dict):
                        total_items = int(result.get("total") or 0)
                        succeeded_items = int(result.get("succeeded") or 0)
                        skipped_items_count = int(result.get("skipped") or 0)
                        raw_failed = result.get("failed")
                        failed_items_count = (
                            len(raw_failed)
                            if isinstance(raw_failed, list)
                            else int(raw_failed or 0)
                        )
                        done_items = (
                            min(total_items, succeeded_items + skipped_items_count)
                            if total_items
                            else (succeeded_items + skipped_items_count)
                        )
                        provider_label = str(result.get("provider") or "").strip() or kind
                        completed_progress["message"] = (
                            f"{provider_label} selesai: {succeeded_items} berhasil, "
                            f"{skipped_items_count} dilewati, {failed_items_count} gagal"
                        )
                        completed_progress["overall"] = {
                            "current": done_items,
                            "total": total_items,
                            "percent": 100,
                            "unit": "files",
                            "files_current": done_items,
                            "files_total": total_items,
                        }
                        completed_progress["counters"] = {
                            "succeeded": succeeded_items,
                            "failed": failed_items_count,
                            "skipped": skipped_items_count,
                        }
                    self.publisher.emit(
                        job_id,
                        "succeeded",
                        "completed",
                        progress=completed_progress,
                        result={"value": json_value(result)},
                    )
                    command_terminal_status = "succeeded"
        except Exception as exc:
            with self._lock:
                self._finalizing.add(job_id)
                cancelled = self._cancellation_was_effective(job_id)
            LOGGER.exception("Job %s (%s) failed", job_id, kind)
            self._append_job_log(f"[job failed: {exc}]")
            self._publish_log_snapshot(job_id, snapshot)
            payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
            quick_mode_job = kind == "export" and bool(payload.get("quick_mode"))
            stalled = isinstance(exc, (ProcessStalledError, TDLStalledError))
            if cancelled:
                phase = self._quick_terminal_phase(command, "cancelled")
                staging_path = self._quick_staging_path(command)
                self.publisher.emit(
                    job_id,
                    "cancelled",
                    "cancelled",
                    progress={
                        "phase": phase,
                        **({"terminal_phase": "cancelled"} if phase != "cancelled" else {}),
                        **({"staging_path": staging_path, "staging_cleaned": False} if staging_path else {}),
                        "finished_at": utc_now().isoformat(),
                    },
                    error=(
                        {
                            "code": "JOB_STALLED",
                            "message": (
                                "Job dibatalkan karena tidak ada progress "
                                f"selama {exc.timeout_seconds} detik."
                            ),
                        }
                        if stalled
                        else {
                            "code": "JOB_TERMINATED",
                            "message": self._cancel_error(command),
                        }
                    ),
                )
                command_terminal_status = "cancelled"
            else:
                failure = exc
                if quick_mode_job:
                    error_code = (
                        str(getattr(exc, "code", "") or "").strip().upper()
                        or tdl_session_denial_code(exc)
                        or tdl_write_denial_code(exc)
                        or ("QUICK_MODE_RUNTIME_UNAVAILABLE" if stalled else "")
                    )
                    if error_code and not str(getattr(exc, "code", "") or "").strip():
                        failure = QuickModeError(str(exc), code=error_code)
                elif stalled and not str(getattr(exc, "code", "") or "").strip():
                    failure = QuickModeError(str(exc), code="JOB_STALLED")
                self._failed(
                    command,
                    failure,
                    started_at=started_at,
                    phase=self._quick_terminal_phase(command, "failed"),
                    staging_path=self._quick_staging_path(command),
                )
                command_terminal_status = "failed"
        finally:
            heartbeat_stop.set()
            if heartbeat_thread is not None:
                heartbeat_thread.join(timeout=2)
            file_path = getattr(self._job_log, "file_path", None)
            if isinstance(file_path, Path):
                self._compact_quick_log(file_path)
            self.publisher.unregister_audit_callback(job_id)
            with self._quick_log_state_lock:
                self._quick_log_paths.pop(job_id, None)
                self._quick_log_locks.pop(job_id, None)
                self._quick_log_named_progress.pop(job_id, None)
            del self._job_log.snapshot
            del self._job_log.audit
            for name in ("job_id", "secrets", "file_path", "heartbeat_at"):
                if hasattr(self._job_log, name):
                    delattr(self._job_log, name)
            with self._lock:
                self._active.pop(job_id, None)
                self._active_commands.pop(job_id, None)
                self._pause_events.pop(job_id, None)
                # Job IDs are stable across retries. Allow the next attempt
                # to be enqueued after this run has reached a terminal event.
                self._known.discard(job_id)
                self._log_snapshots.pop(job_id, None)
                self._utility_runners.pop(job_id, None)
                self._rclone_runners.pop(job_id, None)
                self._quick_thumbnail_builders.pop(job_id, None)
                self._quick_export_clients.pop(job_id, None)
                self._quick_download_clients.pop(job_id, None)
                self._quick_active.discard(job_id)
                self._quick_stage_jobs.pop(job_id, None)
                self._cancel_requested.discard(job_id)
                self._cancel_observed.discard(job_id)
                self._cancel_confirmed.discard(job_id)
                self._finalizing.discard(job_id)
            if command_id:
                self.command_store.finish(command_id, command_terminal_status)
            self.publisher.forget(job_id)

    def _failed(
        self,
        command: dict[str, Any],
        exc: Exception,
        *,
        started_at: str | None = None,
        phase: str | None = None,
        staging_path: str | None = None,
    ) -> None:
        try:
            message = str(exc)[:1000]
            error_code = str(getattr(exc, "code", "") or "").strip().upper()
            job_kind = str(command.get("kind") or "").strip().lower()
            command_payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
            is_quick_mode = (
                str(command.get("kind") or "").strip().lower() == "export"
                and bool(command_payload.get("quick_mode"))
            )
            prefix_code = is_quick_mode or (
                str(command.get("kind") or "").strip().lower() == "tts"
                and error_code != "TTS_ERROR"
            )
            if (
                prefix_code
                and re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", error_code)
                and not message.startswith(error_code + ":")
            ):
                message = f"{error_code}: {message}"[:1000]
            storage_download_failure_codes = {
                "PROFILE_SESSION_UNAVAILABLE",
                "TDL_ACCESS_TARGET_UNAVAILABLE",
                "TDL_SESSION_UNAUTHORIZED",
                "RCLONE_RUNTIME_UNAVAILABLE",
                "RCLONE_ACCESS_FAILED",
            }
            storage_download_error = (
                error_code
                if job_kind == "storage_download"
                and error_code in storage_download_failure_codes
                else "WORKER_JOB_FAILED"
            )
            if storage_download_error != "WORKER_JOB_FAILED":
                message = {
                    "PROFILE_SESSION_UNAVAILABLE": "Lane Download profil Telegram tidak tersedia.",
                    "TDL_ACCESS_TARGET_UNAVAILABLE": "Tujuan Telegram Storage tidak tersedia.",
                    "TDL_SESSION_UNAUTHORIZED": "Sesi Telegram atau akses channel tidak lagi siap.",
                    "RCLONE_RUNTIME_UNAVAILABLE": "Runtime rclone tidak tersedia pada worker.",
                    "RCLONE_ACCESS_FAILED": "Worker tidak dapat mengakses sumber rclone.",
                }[storage_download_error]
            self.publisher.emit(
                str(command["job_id"]),
                "failed",
                "failed",
                progress={
                    "phase": phase or "failed",
                    **({"terminal_phase": "failed"} if phase and phase != "failed" else {}),
                    **({"started_at": started_at} if started_at else {}),
                    **({"staging_path": staging_path, "staging_cleaned": False} if staging_path else {}),
                    "finished_at": utc_now().isoformat(),
                },
                error={
                    "code": (
                        error_code
                        if str(command.get("kind") or "").strip().lower() == "safelink_resolve"
                        and error_code == "RESOLVER_RUNTIME_UNAVAILABLE"
                        else error_code
                        if str(command.get("kind") or "").strip().lower() == "utility"
                        and error_code == "UTILITY_FLATTEN_PREVIEW_STALE"
                        else storage_download_error
                        if job_kind == "storage_download"
                        else "WORKER_JOB_FAILED"
                    ),
                    "message": message,
                },
            )
        except Exception:
            LOGGER.exception("Could not publish failure for job %s", command.get("job_id"))

    def _job_cancelled(self, job_id: str) -> bool:
        with self._lock:
            requested = job_id in self._cancel_requested
            if requested and job_id not in getattr(self, "_finalizing", set()):
                observed = getattr(self, "_cancel_observed", None)
                if observed is None:
                    observed = set()
                    self._cancel_observed = observed
                observed.add(job_id)
            return requested

    def _cancellation_was_effective(
        self, job_id: str, *, cancelled_before_execute: bool = False
    ) -> bool:
        """Honor any accepted stop request that won before finalization.

        ``cancel()`` and this finalization check serialize on ``_lock``. Once
        finalization begins, later stop requests are rejected; a request that
        already set the cancellation token must therefore win even if the
        handler returned between its last cooperative checkpoint and here.
        """
        with self._lock:
            return bool(
                cancelled_before_execute
                or job_id in getattr(self, "_cancel_requested", set())
                or job_id in getattr(self, "_cancel_observed", set())
                or job_id in getattr(self, "_cancel_confirmed", set())
            )


    def _append_job_log(self, line: str) -> None:
        secrets = getattr(self._job_log, "secrets", [])
        safe_line = sanitize_text(str(line), secrets) if secrets else str(line)
        snapshot = getattr(self._job_log, "snapshot", None)
        if snapshot is not None:
            snapshot.add(safe_line)
        file_path = getattr(self._job_log, "file_path", None)
        if isinstance(file_path, Path):
            safe_lines = safe_line.splitlines() or [safe_line]
            job_id = getattr(self._job_log, "job_id", None)
            if job_id:
                for value in safe_lines:
                    self._write_quick_log_line(
                        str(job_id), value, secrets, fallback_path=file_path
                    )

        # Raw TDL/utility/ffmpeg output is meaningful activity even when it
        # does not contain a parseable percentage. Refresh the backend
        # watchdog from that activity, but throttle network calls so a busy
        # subprocess cannot be slowed by telemetry.
        job_id = getattr(self._job_log, "job_id", None)
        if job_id:
            now = time.monotonic()
            last = float(getattr(self._job_log, "heartbeat_at", 0.0) or 0.0)
            if now - last >= 15.0:
                self._job_log.heartbeat_at = now
                try:
                    self.publisher.emit(
                        str(job_id),
                        "running",
                        "progress.snapshot",
                        transient=True,
                        progress={
                            "worker_output_at": utc_now().isoformat(),
                            "heartbeat": True,
                        },
                    )
                except Exception:
                    LOGGER.warning(
                        "Could not publish worker output heartbeat for %s",
                        job_id,
                        exc_info=True,
                    )

    def _worker_heartbeat_loop(
        self, job_id: str, stop_event: threading.Event
    ) -> None:
        """Keep backend liveness independent from noisy subprocess output.

        A Quick Mode upload can spend a long time inside Telegram/rclone even
        when no new parseable progress line is produced.  This heartbeat is
        deliberately small and advisory; it never changes the physical job
        result and stops before the executor publishes its terminal event.
        """
        while not stop_event.wait(10.0):
            try:
                with self._lock:
                    pause_event = self._pause_events.get(job_id)
                    is_paused = pause_event is not None and pause_event.is_set()
                self.publisher.emit(
                    job_id,
                    "paused" if is_paused else "running",
                    "progress.snapshot",
                    transient=True,
                    progress={
                        "heartbeat": True,
                        "worker_heartbeat_at": utc_now().isoformat(),
                    },
                )
            except Exception:
                LOGGER.warning(
                    "Could not publish worker heartbeat for %s",
                    job_id,
                    exc_info=True,
                )

    def _wait_if_paused(self, job_id: str) -> None:
        while True:
            with self._lock:
                pause_event = self._pause_events.get(job_id)
                is_paused = pause_event is not None and pause_event.is_set()
            if not is_paused:
                return
            self._set_job_process_paused(job_id, True)
            time.sleep(0.25)

    def _before_job_command(self, job_id: str) -> None:
        """Pause at command boundaries and do not start effects after cancel."""
        self._wait_if_paused(job_id)
        if self._job_cancelled(job_id):
            raise RuntimeError(
                "JOB_TERMINATED: operasi dihentikan sebelum command berikutnya."
            )

    def _command_callback(self, *, profile: str | None = None, runtime: str | None = None):
        recorder = getattr(getattr(self, "_job_log", None), "audit", None)
        context = {}
        if profile:
            context["profile"] = str(profile).strip().lower()
        if runtime:
            context["runtime"] = str(runtime).strip().lower()
        return ScopedCommandMilestoneRecorder(recorder, **context) if recorder and context else recorder

    def _publish_log_snapshot(self, job_id: str, snapshot: JobLogSnapshot) -> None:
        self.publisher.emit(
            job_id,
            "running",
            "log.snapshot",
            result={"log": snapshot.tail_value()},
        )

    def job_log_snapshot(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            snapshot = self._log_snapshots.get(job_id)
        return snapshot.value() if snapshot is not None else None

    @contextmanager
    def _capture_tdl_output(self, client, *, log_callback=None, command_callback=None):
        had_output_callback = hasattr(client, "output_callback")
        previous = getattr(client, "output_callback", None)
        previous_command = getattr(client, "command_callback", None)

        def capture(line: str) -> None:
            (log_callback or self._append_job_log)(line)
            if previous is not None:
                previous(line)

        client.output_callback = capture
        callback = command_callback or self._command_callback()
        if callback is not None:
            client.command_callback = callback
        try:
            yield
        finally:
            if had_output_callback:
                client.output_callback = previous
            else:
                try:
                    delattr(client, "output_callback")
                except AttributeError:
                    pass
            if hasattr(client, "command_callback"):
                client.command_callback = previous_command

    def _telegram_upload_verifier(self, job_id: str) -> TelegramUploadBatchVerifier:
        """Create a batch verifier backed by each sender profile's Export lane."""
        return TelegramUploadBatchVerifier.for_profile_manager(
            self.profile_manager,
            capture_export=lambda _profile, client: self._capture_tdl_output(
                client,
                command_callback=JobOwnerCommandCallback(str(job_id)),
            ),
        )

    @contextmanager
    def _capture_tdl_commands(self, client):
        previous = getattr(client, "command_callback", None)
        callback = self._command_callback()
        if callback is not None:
            client.command_callback = callback
        try:
            yield
        finally:
            if hasattr(client, "command_callback"):
                client.command_callback = previous

    @contextmanager
    def _capture_tdl_progress(self, client, callback):
        previous = client.progress_callback

        def capture(progress) -> None:
            callback(progress)
            if previous is not None:
                previous(progress)

        client.progress_callback = capture
        try:
            yield
        finally:
            client.progress_callback = previous

    @contextmanager
    def _download_progress_operation(self, runtime, callback):
        """Bind the shared tracker callback only while owning its TDL lock."""
        with runtime.download_operation_lock:
            previous = runtime.download_progress.set_event_callback(callback)
            try:
                yield
            finally:
                runtime.download_progress.set_event_callback(previous)

    @staticmethod
    def _uses_rclone_storage(command: dict[str, Any]) -> bool:
        kind = str(command.get("kind") or "")
        payload = command.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        if kind == "storage_rclone_manage":
            return True
        if kind in {"storage_upload", "storage_download"}:
            return str(payload.get("provider") or "telegram").strip().lower() == "rclone"
        return kind == "export" and payload.get("quick_mode") is True

    def _execute(self, command: dict[str, Any]) -> Any:
        if self._uses_rclone_storage(command):
            with self._rclone_storage_lock:
                return self._execute_unlocked(command)
        return self._execute_unlocked(command)

    def _execute_unlocked(self, command: dict[str, Any]) -> Any:
        kind = str(command["kind"])
        method_name = WORKER_JOB_HANDLER_METHODS.get(kind)
        if method_name is None:
            raise ValueError(f"Jenis job tidak dikenal: {kind}.")
        lifecycle_policy(kind)
        return getattr(self, method_name)(command)

    def _cursor_commit_checkpoint(self, command: dict[str, Any]) -> dict[str, Any] | None:
        command_id = str(command.get("command_id") or "")
        if not command_id:
            return None
        snapshot = self.command_store.get(command_id)
        checkpoint = snapshot.get("checkpoint") if isinstance(snapshot, dict) else None
        cursor = checkpoint.get("cursor_commit") if isinstance(checkpoint, dict) else None
        return cursor if isinstance(cursor, dict) else None

    @staticmethod
    def _restore_export_result(snapshot: dict[str, Any]) -> tuple[ExportJobResult, dict[str, Any]]:
        raw_result = snapshot.get("result")
        raw_stats = snapshot.get("stats")
        if not isinstance(raw_result, dict) or not isinstance(raw_stats, dict):
            raise RuntimeError("Checkpoint commit cursor export tidak lengkap.")
        values = dict(raw_result)
        values["export_path"] = Path(str(values["export_path"]))
        return ExportJobResult(**values), dict(raw_stats)

    def _replay_cursor_commit(
        self, command: dict[str, Any], runtime: Any
    ) -> tuple[ExportJobResult, dict[str, Any]] | None:
        snapshot = self._cursor_commit_checkpoint(command)
        if snapshot is None:
            return None
        request = snapshot.get("request")
        if not isinstance(request, dict):
            raise RuntimeError("Checkpoint commit cursor export tidak valid.")
        result, stats = self._restore_export_result(snapshot)
        artifact = request.get("artifact")
        if not isinstance(artifact, dict):
            raise RuntimeError("Checkpoint artifact cursor export tidak valid.")
        if (
            (bool(artifact.get("catalog")) or bool((command.get("payload") or {}).get("quick_mode")))
            and not result.export_path.is_file()
        ):
            raise RuntimeError("Artifact export untuk pemulihan cursor tidak ditemukan; job perlu rekonsiliasi.")
        commit = getattr(runtime.state_store, "commit_export_cursor", None)
        if not callable(commit):
            raise RuntimeError("Worker tidak mendukung pemulihan commit cursor export.")
        self._submit_cursor_commit(command, commit, request)
        return result, stats

    def _submit_cursor_commit(
        self,
        command: dict[str, Any],
        commit: Callable[..., Any],
        request: dict[str, Any],
    ) -> Any:
        retries = 0
        while True:
            try:
                return commit(**request)
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                retryable = (
                    status is None
                    or int(status) in {408, 425, 429}
                    or int(status) >= 500
                )
                if not retryable or (
                    status is None and not isinstance(
                        exc, (StateApiError, TimeoutError, ConnectionError, OSError)
                    )
                ):
                    raise
                retries += 1
                if retries == 1 or retries % 5 == 0:
                    LOGGER.warning(
                        "Shared export cursor commit pending for job %s (%s)",
                        command.get("job_id"),
                        type(exc).__name__,
                    )
                    try:
                        self.publisher.emit(
                            str(command["job_id"]),
                            "running",
                            "export.cursor_commit_pending",
                            progress={
                                "phase": "cursor_commit_pending",
                                "message": "Menunggu konfirmasi backend untuk menyimpan hasil export.",
                                "indeterminate": True,
                            },
                        )
                    except Exception:
                        pass
                time.sleep(min(30, 2 ** min(retries - 1, 5)))

    def _commit_export_cursor(
        self,
        command: dict[str, Any],
        runtime: Any,
        lease: dict[str, Any],
        result: ExportJobResult,
        stats: dict[str, Any],
        *,
        quick_mode: bool,
    ) -> None:
        commit = getattr(runtime.state_store, "commit_export_cursor", None)
        if not callable(commit):
            raise RuntimeError("Backend cursor export tidak tersedia; source lokal tidak digunakan sebagai fallback.")
        filename = result.export_path.name
        media_count = int(stats.get("media_count") or 0)
        artifact_kind = (
            "quickmode_stage"
            if quick_mode
            else "export"
            if media_count > 0
            else "empty_export"
        )
        artifact = {
            "artifact_kind": artifact_kind,
            "catalog": artifact_kind == "export",
            "artifact_key": filename,
            "filename": filename,
            "chat_ref": str(stats.get("chat_ref") or result.chat_ref),
            "label": stats.get("label"),
            "json_bytes": int(stats.get("json_bytes") or 0),
            "message_count": int(stats.get("message_count") or 0),
            "media_count": media_count,
            "photo_count": int(stats.get("photo_count") or 0),
            "video_count": int(stats.get("video_count") or 0),
            "other_media_count": int(stats.get("other_media_count") or 0),
            "expected_media_bytes": stats.get("expected_media_bytes"),
        }
        request = {
            "job_id": str(command["job_id"]),
            "worker": str(command.get("worker") or self.config.backup_node_name),
            "attempt": int(command.get("attempt") or 1),
            "fencing_token": int(lease["fencing_token"]),
            "expected_revision": int(lease["revision"]),
            "last_id": max(int(lease.get("last_id") or 0), int(result.end_id or 0)),
            "artifact": artifact,
        }
        command_id = str(command.get("command_id") or "")
        if command_id:
            result_data = asdict(result)
            result_data["export_path"] = str(result.export_path)
            self.command_store.set_status(
                command_id,
                "running",
                phase="cursor_commit_pending",
                checkpoint={
                    "cursor_commit": {
                        "request": request,
                        "result": result_data,
                        "stats": stats,
                    }
                },
            )
        self._submit_cursor_commit(command, commit, request)


    def _run_advanced_export(
        self,
        command: dict[str, Any],
        runtime: Any,
        reporter: ProgressReporter,
    ) -> dict[str, Any]:
        from tme3bot.tdl import TDLCommandError
        from tme3bot.worker.advanced_export import (
            build_date_artifact_filename,
            build_post_artifact_filename,
            extract_exact_media_message,
            is_media_message,
            parse_date_range_to_unix,
            sanitize_label_prefix,
            split_messages_by_date,
            write_tdl_export_json,
        )

        payload = command["payload"]
        job_id = str(command["job_id"])
        execution_profile = str(command.get("profile") or getattr(runtime, "name", "")).strip().lower()
        worker_name = str(command.get("worker") or self.config.backup_node_name)
        export_mode = str(payload.get("export_mode") or "by_date").strip().lower()
        date_from = payload.get("date_from")
        date_to = payload.get("date_to")
        raw_post_id = payload.get("post_id")
        target_post_id: int | None = None
        if raw_post_id is not None and str(raw_post_id).strip() != "":
            target_post_id = int(raw_post_id)
            if target_post_id < 1:
                raise ValueError("ID post channel harus bilangan positif.")
        include_channel_media = bool(payload.get("include_channel_media", False))
        start_ts, end_ts = parse_date_range_to_unix(date_from, date_to)

        chat_ref = str(payload.get("chat_ref") or "").strip()
        if not chat_ref and payload.get("url"):
            from tme3bot.chat_refs import normalize_tdl_chat_ref
            chat_ref = normalize_tdl_chat_ref(str(payload["url"]))
        if not chat_ref:
            raise ValueError("Target chat_ref wajib diisi untuk Export Lanjutan.")

        explicit_label = str(payload.get("label") or "").strip()
        fallback_label = sanitize_label_prefix(chat_ref, fallback="Export")
        label = explicit_label or fallback_label
        pending_dir = Path(runtime.config.export_pending_dir)
        pending_dir.mkdir(parents=True, exist_ok=True)
        export_client = runtime.export_service.tdl_client

        reporter.report(
            phase="exporting",
            message=f"Menyiapkan Export Lanjutan ({export_mode}) untuk {chat_ref}",
            item={"name": chat_ref},
            indeterminate=True,
            force=True,
        )

        created_artifacts: list[dict[str, Any]] = []
        total_media = 0

        def _exported_chat_id(payload_obj: dict[str, Any], result_obj: Any) -> int:
            return int(
                payload_obj.get("id")
                or (getattr(result_obj, "peer_id", None) if result_obj is not None else None)
                or (getattr(result_obj, "chat_id", None) if result_obj is not None else None)
                or 0
            )

        def register_json(
            out_path: Path,
            chat_id: int,
            msgs: list[dict[str, Any]],
            *,
            extra: dict[str, Any] | None = None,
        ) -> None:
            nonlocal total_media
            if not msgs:
                return
            write_tdl_export_json(out_path, chat_id, msgs, extra=extra)
            stats = inspect_export_json(out_path)
            if int(stats.get("media_count") or 0) <= 0:
                out_path.unlink(missing_ok=True)
                return
            total_media += int(stats.get("media_count") or 0)
            artifact = {
                **stats,
                "profile": execution_profile,
                "worker": worker_name,
                "export_job_id": job_id,
                "filename": out_path.name,
                "artifact_key": out_path.name,
                "status": "pending",
            }
            created_artifacts.append(artifact)
            reporter.milestone(
                "artifact.discovered",
                progress=reporter.report(
                    phase="exporting",
                    message=f"JSON siap: {out_path.name} ({stats.get('media_count', 0)} media)",
                    item={"name": out_path.name},
                    force=True,
                ),
                result={"artifact": artifact},
            )

        export_lock = getattr(runtime, "export_operation_lock", None)
        with tempfile.TemporaryDirectory(prefix="tme3bot-adv-export-") as tmp_dir:
            tmp_root = Path(tmp_dir)
            with (export_lock if export_lock is not None else nullcontext()):
                with self._capture_tdl_output(
                    export_client,
                    command_callback=self._command_callback(profile=execution_profile, runtime="export"),
                ):
                    if export_mode == "by_date":
                        raw_path = tmp_root / "range.json"
                        exported = export_client.export_messages_by_time_raw(
                            chat_ref,
                            start_ts,
                            end_ts,
                            raw_path,
                            include_all=False,
                            with_content=False,
                        )
                        source_data = json.loads(raw_path.read_text(encoding="utf-8")) if raw_path.is_file() else {}
                        source_chat_id = _exported_chat_id(source_data, exported)
                        grouped = split_messages_by_date(
                            source_data.get("messages") or [],
                            date_from=date_from,
                            date_to=date_to,
                        )
                        total_days = len(grouped)
                        for idx, (day, day_msgs) in enumerate(grouped.items(), start=1):
                            if self._job_cancelled(job_id):
                                raise RuntimeError("Export Lanjutan dibatalkan.")
                            filename = build_date_artifact_filename(label, day)
                            register_json(pending_dir / filename, source_chat_id, day_msgs)
                            reporter.report(
                                phase="exporting",
                                message=f"Memecah per tanggal: {day} ({idx}/{total_days})",
                                overall={"current": idx, "total": total_days, "percent": round(idx * 100 / max(1, total_days)), "unit": "tanggal"},
                                item={"name": filename},
                            )
                    else:
                        # channel_discussion mode: export single post_id when given, or list channel posts in date range
                        posts_path = tmp_root / "channel_posts.json"
                        post_fetch_error: Exception | None = None
                        if target_post_id is not None:
                            exported_posts = None
                            try:
                                exported_posts = export_client.export_messages(
                                    chat_ref,
                                    target_post_id,
                                    posts_path,
                                    end_id=target_post_id,
                                    with_content=True,
                                    raw=True,
                                    all_messages=True,
                                )
                            except (TDLCommandError, RuntimeError) as exc:
                                post_fetch_error = exc
                                exported_posts = None
                                LOGGER.warning(
                                    "Gagal mengambil post #%s di %s: %s",
                                    target_post_id,
                                    chat_ref,
                                    exc,
                                )
                            posts_data = json.loads(posts_path.read_text(encoding="utf-8")) if posts_path.is_file() else {}
                            channel_chat_id = _exported_chat_id(posts_data, exported_posts)
                            raw_posts = [
                                m for m in (posts_data.get("messages") or [])
                                if isinstance(m, dict) and int(m.get("id") or 0) == target_post_id
                            ]
                            if not raw_posts:
                                raw_posts = [{"id": target_post_id, "text": ""}]
                        else:
                            exported_posts = export_client.export_messages_by_time_raw(
                                chat_ref,
                                start_ts,
                                end_ts,
                                posts_path,
                                include_all=True,
                                with_content=True,
                            )
                            posts_data = json.loads(posts_path.read_text(encoding="utf-8")) if posts_path.is_file() else {}
                            channel_chat_id = _exported_chat_id(posts_data, exported_posts)
                            raw_posts = [
                                m for m in (posts_data.get("messages") or [])
                                if isinstance(m, dict) and isinstance(m.get("id"), int) and m["id"] > 0
                            ]
                            raw_posts.sort(key=lambda m: int(m["id"]))
                        total_posts = len(raw_posts)
                        reporter.report(
                            phase="exporting",
                            message=(
                                f"Mengambil post #{target_post_id} dan media discussion..."
                                if target_post_id is not None
                                else f"Ditemukan {total_posts} post channel dalam rentang tanggal; mengambil media discussion..."
                            ),
                            overall={"current": 0, "total": total_posts, "percent": 0, "unit": "post"},
                            item={"name": f"Post #{target_post_id}" if target_post_id is not None else chat_ref},
                            force=True,
                        )
                        for idx, post in enumerate(raw_posts, start=1):
                            if self._job_cancelled(job_id):
                                raise RuntimeError("Export Lanjutan dibatalkan.")
                            post_id = int(post["id"])
                            caption = str(post.get("text") or "")
                            reply_path = tmp_root / f"reply_{post_id}.json"
                            try:
                                reply_res = export_client.export_reply_messages(
                                    chat_ref, post_id, reply_path
                                )
                            except (TDLCommandError, RuntimeError):
                                reply_res = None
                            if reply_res is not None and reply_path.is_file():
                                try:
                                    reply_data = json.loads(reply_path.read_text(encoding="utf-8"))
                                except (OSError, ValueError):
                                    reply_data = {}
                                disc_chat_id = _exported_chat_id(reply_data, reply_res)
                                disc_msgs = [
                                    extract_exact_media_message(m)
                                    for m in (reply_data.get("messages") or [])
                                    if isinstance(m, dict)
                                ]
                                disc_msgs = [m for m in disc_msgs if is_media_message(m)]
                                disc_msgs.sort(key=lambda m: int(m.get("id") or 0))
                                if disc_msgs and disc_chat_id:
                                    filename = build_post_artifact_filename(
                                        explicit_label,
                                        post_id,
                                        caption,
                                        fallback_label=fallback_label,
                                    )
                                    register_json(
                                        pending_dir / filename,
                                        disc_chat_id,
                                        disc_msgs,
                                        extra={"discussion_source": {"chat_ref": chat_ref, "post_id": post_id}},
                                    )
                            if include_channel_media:
                                cleaned_post = extract_exact_media_message(post)
                                if is_media_message(cleaned_post) and channel_chat_id:
                                    post_filename = build_post_artifact_filename(
                                        explicit_label,
                                        post_id,
                                        caption,
                                        suffix="_post",
                                        fallback_label=fallback_label,
                                    )
                                    register_json(pending_dir / post_filename, channel_chat_id, [cleaned_post])
                            reporter.report(
                                phase="exporting",
                                message=f"Memproses post #{post_id} ({idx}/{total_posts}) · {len(created_artifacts)} JSON dibuat",
                                overall={"current": idx, "total": total_posts, "percent": round(idx * 100 / max(1, total_posts)), "unit": "post"},
                                item={"name": f"Post #{post_id}"},
                            )
                        if (
                            target_post_id is not None
                            and post_fetch_error is not None
                            and not created_artifacts
                        ):
                            raise post_fetch_error

        reporter.report(
            phase="completed",
            message=f"Export Lanjutan selesai: {len(created_artifacts)} file JSON ({total_media} media) siap di halaman Downloads.",
            overall={"current": len(created_artifacts), "total": max(1, len(created_artifacts)), "percent": 100, "unit": "file"},
            counters={"succeeded": len(created_artifacts), "failed": 0, "skipped": 0},
            force=True,
        )
        return {
            "export_mode": export_mode,
            "artifacts_created": len(created_artifacts),
            "media_count": total_media,
            "filenames": [item["filename"] for item in created_artifacts],
        }

    def _export(self, command: dict[str, Any]) -> Any:
        runtime = self.profile_manager.runtime(str(command["profile"]))
        execution_profile = str(command.get("profile") or getattr(runtime, "name", "")).strip().lower()
        payload = command["payload"]
        reporter = ProgressReporter(self.publisher, str(command["job_id"]))
        export_mode = str(payload.get("export_mode") or "standard").strip().lower()
        if export_mode in {"by_date", "channel_discussion"}:
            return self._run_advanced_export(command, runtime, reporter)
        quick_mode = bool(payload.get("quick_mode"))
        stage_root: Path | None = None
        quick_manifest: dict[str, Any] = {}
        resume_phase = "exporting"
        if quick_mode:
            with self._lock:
                self._quick_active.add(str(command["job_id"]))
            stage_root, quick_manifest, resume_phase, _ = self._prepare_quick_stage(
                command, runtime
            )
            retry = payload.get("quick_retry") or {}
            requested_phase = str(
                retry.get("resume_phase")
                or payload.get("quick_phase")
                or retry.get("retry_phase")
                or "exporting"
            ).strip().lower() if isinstance(retry, dict) else str(payload.get("quick_phase") or "exporting").strip().lower()
            if resume_phase == "exporting" and requested_phase != "exporting":
                destination_fields = {
                    key: quick_manifest[key]
                    for key in (
                        "rclone_destination_root", "rclone_destination",
                        "quick_rclone_path", "quick_rclone_create",
                        "quick_rclone_destination_prepared",
                        "quick_rclone_create_pending", "quick_rclone_destination_created",
                    )
                    if key in quick_manifest
                }
                self._clear_quick_stage(stage_root)
                quick_manifest = {
                    "version": 2,
                    "stage_job_id": str(quick_manifest.get("stage_job_id") or command["job_id"]),
                    "quick_operation_id": str(quick_manifest.get("quick_operation_id") or command["job_id"]),
                    "phase": "exporting",
                }
                quick_manifest.update(destination_fields)
                write_quick_manifest(stage_root, quick_manifest)
            if resume_phase != "cleanup":
                quick_rclone_destination = self._prepare_quick_rclone_destination(
                    command, stage_root, quick_manifest
                )
                payload["quick_rclone_destination"] = quick_rclone_destination
            restored = self._quick_manifest_export(quick_manifest)
            can_resume = resume_phase != "exporting" and (
                restored is not None
                or resume_phase in {"thumbnailing", "compressing", "uploading", "cleanup"}
                or (
                    resume_phase == "downloading"
                    and bool(self._quick_json_path(runtime, quick_manifest, stage_root))
                )
            )
            if can_resume:
                reporter.report(
                    phase=resume_phase,
                    message=f"Melanjutkan Quick Mode dari fase {resume_phase}",
                    item={"name": str(quick_manifest.get("folder_name") or "Quick Mode")},
                    indeterminate=True,
                    force=True,
                )
                restored_result, restored_stats = restored or (
                    None,
                    dict(quick_manifest.get("stats") or {}),
                )
                return self._quick_export_pipeline(
                    command,
                    runtime,
                    restored_result,
                    restored_stats,
                    reporter,
                    stage_root=stage_root,
                    manifest=quick_manifest,
                    resume_phase=resume_phase,
                )
        export_start_id, export_end_id = self._export_retry_range(payload)
        url = payload.get("url")
        if not url:
            from urllib.parse import quote

            chat_ref = str(payload["chat_ref"]).strip()
            if not chat_ref.lstrip("-").isdigit() and not chat_ref.startswith("@"):
                chat_ref = f"@{chat_ref}"
            start_id = max(1, int(payload.get("start_id") or 1))
            label = str(payload.get("label") or "").strip()
            url = f"https://{runtime.config.tme3_host}/c/{quote(chat_ref, safe='@-')}/{start_id}"
            if label:
                url += f"/{quote(label, safe='')}"
        reporter.report(
            phase="connecting",
            message="Menghubungkan sesi Telegram untuk export",
            item={"name": str(payload.get("chat_ref") or url)},
            indeterminate=True,
            force=True,
        )
        if quick_mode:
            reporter.report(
                phase="exporting",
                message="Mengekspor JSON untuk Quick Mode",
                item={"name": str(payload.get("chat_ref") or url)},
                indeterminate=True,
                force=True,
            )

        def export_progress(progress) -> None:
            if not _has_transfer_telemetry(progress):
                return
            reporter.report(
                phase="exporting",
                message=f"Export {progress.file_name or payload.get('chat_ref') or 'chat'}",
                item={
                    "name": progress.file_name or str(payload.get("chat_ref") or url),
                    "index": progress.fraction_current,
                    "total": progress.fraction_total,
                    "percent": progress.percent,
                },
                transfer=reporter.tdl_transfer(progress),
                indeterminate=progress.percent is None,
            )

        export_client = runtime.export_tdl_client
        if quick_mode and stage_root is not None:
            export_client = self._quick_isolated_client(runtime, stage_root, "export")
            with self._lock:
                self._quick_export_clients[str(command["job_id"])] = export_client
        shared_cursor = bool(payload.get("_shared_export_cursor"))
        cursor_lease: dict[str, Any] | None = None
        replayed_cursor = False
        try:
            restored = (
                self._replay_cursor_commit(command, runtime)
                if shared_cursor
                else None
            )
            if restored is not None:
                result, stats = restored
                replayed_cursor = True
            else:
                heartbeat_stop = threading.Event()
                heartbeat_thread: threading.Thread | None = None
                heartbeat_errors: list[str] = []
                with runtime.export_operation_lock:
                    if shared_cursor:
                        store = runtime.state_store
                        resolver = getattr(export_client, "resolve_chat_peer", None)
                        if not callable(resolver):
                            raise RuntimeError("TDL worker belum mendukung resolve identitas peer.")
                        if not all(
                            callable(getattr(store, name, None))
                            for name in (
                                "resolve_export_peer",
                                "acquire_export_cursor",
                                "heartbeat_export_cursor",
                                "commit_export_cursor",
                            )
                        ):
                            raise RuntimeError("Worker tidak memiliki kontrak backend shared export cursor.")
                        parsed = runtime.export_service.validate_url(str(url))
                        peer = resolver(parsed.chat_ref)
                        worker_name = str(command.get("worker") or self.config.backup_node_name)
                        attempt = int(command.get("attempt") or 1)
                        store.resolve_export_peer(
                            job_id=str(command["job_id"]),
                            worker=worker_name,
                            attempt=attempt,
                            requested_ref=parsed.chat_ref,
                            peer_type=str(peer["peer_type"]),
                            peer_id=str(peer["peer_id"]),
                        )
                        cursor_lease = store.acquire_export_cursor(
                            job_id=str(command["job_id"]),
                            worker=worker_name,
                            attempt=attempt,
                            requested_ref=parsed.chat_ref,
                        )
                        if not all(
                            key in cursor_lease
                            for key in ("last_id", "revision", "fencing_token")
                        ):
                            raise RuntimeError("Backend mengembalikan lease cursor yang tidak lengkap.")
                        if export_start_id is None:
                            explicit_start = payload.get("start_id")
                            if explicit_start is not None:
                                export_start_id = max(1, int(explicit_start))
                            elif bool(payload.get("use_url_message_id")):
                                export_start_id = parsed.bootstrap_message_id
                            else:
                                export_start_id = max(1, int(cursor_lease["last_id"]) + 1)

                        def heartbeat_loop() -> None:
                            while not heartbeat_stop.wait(30):
                                try:
                                    store.heartbeat_export_cursor(
                                        job_id=str(command["job_id"]),
                                        worker=worker_name,
                                        attempt=attempt,
                                        fencing_token=int(cursor_lease["fencing_token"]),
                                    )
                                except Exception:
                                    heartbeat_errors.append("failed")
                                    return

                        heartbeat_thread = threading.Thread(
                            target=heartbeat_loop,
                            daemon=True,
                            name=f"export-cursor-heartbeat-{str(command['job_id'])[:8]}",
                        )
                        heartbeat_thread.start()

                    export_options: dict[str, Any] = {
                        "use_url_message_id": bool(payload.get("use_url_message_id", False)),
                        "save_source": (
                            bool(payload["save_source"])
                            if "save_source" in payload
                            and payload.get("save_source") is not None
                            else None
                        ),
                        "export_start_id": export_start_id,
                        "export_end_id": export_end_id,
                        "tdl_client": export_client if quick_mode else None,
                        "output_dir": stage_root if quick_mode else None,
                    }
                    if shared_cursor and cursor_lease is not None:
                        export_options.update(
                            {
                                "save_source": False,
                                "read_source": False,
                                "source_last_id": int(cursor_lease["last_id"]),
                                "source_exists": int(cursor_lease["last_id"]) > 0,
                            }
                        )
                    try:
                        with self._capture_tdl_output(
                            export_client,
                            command_callback=self._command_callback(
                                profile=execution_profile, runtime="export"
                            ),
                        ):
                            with self._capture_tdl_progress(
                                export_client, export_progress
                            ):
                                result = runtime.export_service.export_from_url(
                                    str(url),
                                    **export_options,
                                )
                    finally:
                        if heartbeat_thread is not None:
                            heartbeat_stop.set()
                            heartbeat_thread.join(timeout=2)
                    if heartbeat_errors:
                        raise RuntimeError("Backend tidak mengonfirmasi heartbeat lease export.")
        finally:
            if 'heartbeat_stop' in locals():
                heartbeat_stop.set()
            if 'heartbeat_thread' in locals() and heartbeat_thread is not None:
                heartbeat_thread.join(timeout=2)
            if quick_mode:
                with self._lock:
                    self._quick_export_clients.pop(str(command["job_id"]), None)
        if not replayed_cursor:
            stats = inspect_export_json(result.export_path)
            if shared_cursor:
                if cursor_lease is None:
                    raise RuntimeError("Lease backend untuk export tidak tersedia.")
                self._commit_export_cursor(
                    command,
                    runtime,
                    cursor_lease,
                    result,
                    stats,
                    quick_mode=quick_mode,
                )
        json_ready_progress = reporter.report(
            phase="json_ready",
            message=f"File JSON berhasil dibuat: {result.export_path.name}",
            overall={
                "current": 1,
                "total": 1,
                "percent": 100,
                "unit": "file",
            },
            item={"name": result.export_path.name, "percent": 100},
            extra={
                "export_start_id": result.start_id,
                "export_end_id": result.end_id,
            },
            force=True,
        )
        reporter.milestone(
            "export.json_ready",
            progress=json_ready_progress,
            result={
                "json_name": result.export_path.name,
                "exported_count": result.exported_count,
                "media_count": stats.get("media_count", 0),
                "export_start_id": result.start_id,
                "export_end_id": result.end_id,
            },
        )
        if quick_mode:
            # The two TDL sessions are independent: export uses user1/.tdl,
            # while the next phase uses root/.tdl. Do not keep the export
            # queue reservation while this job downloads or compresses.
            self._release_quick_export_lane(command)
            if stage_root is not None:
                quick_manifest.update(
                    {
                        "phase": "downloading",
                        "folder_name": quick_folder_name(result.export_path),
                        "export_json_name": result.export_path.name,
                        "export_result": json_value(asdict(result)),
                        "stats": json_value(stats),
                    }
                )
                self._ensure_quick_export_json(
                    result.export_path, stage_root, quick_manifest
                )
                write_quick_manifest(stage_root, quick_manifest)
            if stats.get("media_count") == 0:
                reporter.report(
                    phase="failed",
                    message="Quick Mode gagal: export tidak memiliki foto maupun video.",
                    overall={
                        "current": result.exported_count,
                        "total": result.exported_count,
                        "percent": 100,
                        "unit": "messages",
                    },
                    counters={"succeeded": result.exported_count, "failed": 0},
                    force=True,
                )
                discard_export_without_media(result.export_path, stats)
                raise QuickModeError(
                    "Quick Mode gagal: export tidak memiliki foto maupun video."
                )
            if stage_root is None:
                raise QuickModeError("Staging Quick Mode belum disiapkan.")
            return self._quick_export_pipeline(
                command,
                runtime,
                result,
                stats,
                reporter,
                stage_root=stage_root,
                manifest=quick_manifest,
                resume_phase="downloading",
            )
        if stats.get("media_count") == 0:
            artifact_deleted = False
            artifact_delete_error = None
            try:
                artifact_deleted = discard_export_without_media(result.export_path, stats)
            except OSError as exc:
                # Export itself succeeded. Keep that result visible, but make
                # cleanup failure explicit so the leftover file can be fixed
                # by a later inventory/maintenance pass.
                artifact_delete_error = str(exc)
                LOGGER.warning(
                    "Could not remove media-less export %s: %s",
                    result.export_path,
                    exc,
                )
            reporter.report(
                phase="completed",
                message=(
                    f"Export selesai: {result.exported_count} message tanpa media; "
                    + (
                        "JSON dihapus otomatis"
                        if artifact_deleted
                        else "JSON gagal dihapus"
                    )
                ),
                overall={
                    "current": result.exported_count,
                    "total": result.exported_count,
                    "percent": 100,
                    "unit": "messages",
                },
                counters={"succeeded": result.exported_count, "failed": 0, "skipped": 0},
                force=True,
            )
            empty_result = {
                **asdict(result),
                **stats,
                "artifact_deleted": artifact_deleted,
                "artifact_delete_reason": "no_media",
            }
            if artifact_delete_error:
                empty_result["artifact_delete_error"] = artifact_delete_error
            # No artifact.discovered event: a media-less JSON must never enter
            # the download catalog, even if the cleanup encountered an error.
            return empty_result
        artifact = {
            **stats,
            "profile": str(command["profile"]),
            "worker": str(command.get("worker") or self.config.backup_node_name),
            "export_job_id": str(command["job_id"]),
            "filename": result.export_path.name,
            "artifact_key": result.export_path.name,
            "status": "pending",
        }
        reporter.report(
            phase="completed",
            message=(
                f"Export selesai: {result.exported_count} message"
                + (" dengan media" if result.has_media else "")
            ),
            overall={
                "current": result.exported_count,
                "total": result.exported_count,
                "percent": 100,
                "unit": "messages",
            },
            counters={"succeeded": result.exported_count},
            force=True,
        )
        if not shared_cursor:
            self.publisher.emit(
                str(command["job_id"]),
                "running",
                "artifact.discovered",
                result={"artifact": artifact},
            )
        return {**asdict(result), **stats}


    def _leave(self, command: dict[str, Any]) -> dict[str, Any]:
        runtime = self.profile_manager.runtime(str(command["profile"]))
        with runtime.export_operation_lock:
            result = runtime.leave_service.leave(
                [str(item) for item in command["payload"].get("chat_refs", [])],
                output_callback=self._append_job_log,
                command_callback=self._command_callback(),
            )
            deleted = runtime.state_store.delete_sources(result.succeeded)
        return {"succeeded": deleted, "failed": result.failed}
