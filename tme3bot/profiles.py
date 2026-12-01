from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from tme3bot.config import AppConfig
from tme3bot.database_paths import DatabasePaths
from tme3bot.application.ports import ProfileStateStore, SourceRepository
from tme3bot.names import normalize_profile_name
from tme3bot.persistence import write_json_atomic
from tme3bot.profile_registry import ProfileRegistry
from tme3bot.progress import DownloadProgressTracker
from tme3bot.service import BatchDownloadService, ExportService
from tme3bot.state import HttpStateStore, StateStore
from tme3bot.tdl import TDLClient
from tme3bot.leave import LeaveService
from tme3bot.worker_registry import (
    WorkerRegistry,
    normalize_worker_name,
    valid_worker_name,
)

LOGGER = logging.getLogger(__name__)
DOWNLOAD_MODE_SHARED = "shared"
DOWNLOAD_MODE_ISOLATED = "isolated"
VALID_DOWNLOAD_MODES = {DOWNLOAD_MODE_SHARED, DOWNLOAD_MODE_ISOLATED}


@dataclass
class ProfileRuntime:
    name: str
    config: AppConfig
    state_store: ProfileStateStore
    download_progress: DownloadProgressTracker
    export_tdl_client: TDLClient
    download_tdl_client: TDLClient
    upload_tdl_client: TDLClient
    export_service: ExportService
    download_service: BatchDownloadService
    leave_service: LeaveService
    export_operation_lock: threading.RLock
    download_operation_lock: threading.RLock
    upload_operation_lock: threading.RLock


class ProfileSelectionStore:
    def __init__(self, path: Path, default_profile: str) -> None:
        self.path = path
        self.default_profile = default_profile
        self._lock = threading.RLock()
        self._chat_profiles: dict[str, str] | None = None

    def get_chat_profile(self, chat_id: int) -> str:
        with self._lock:
            self._load_locked()
            assert self._chat_profiles is not None
            return self._chat_profiles.get(str(chat_id), self.default_profile)

    def set_chat_profile(self, chat_id: int, profile_name: str) -> None:
        with self._lock:
            self._load_locked()
            assert self._chat_profiles is not None
            self._chat_profiles[str(chat_id)] = profile_name
            self._save_locked()

    def _load_locked(self) -> None:
        if self._chat_profiles is not None:
            return
        if not self.path.exists():
            self._chat_profiles = {}
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            LOGGER.warning("Tidak bisa membaca profile selection store: %s", self.path)
            self._chat_profiles = {}
            return
        raw_chat_profiles = (
            payload.get("chat_profiles", {}) if isinstance(payload, dict) else {}
        )
        self._chat_profiles = {
            str(chat_id): normalize_profile_name(str(profile_name))
            for chat_id, profile_name in raw_chat_profiles.items()
            if normalize_profile_name(str(profile_name))
        }

    def _save_locked(self) -> None:
        write_json_atomic(self.path, {"chat_profiles": self._chat_profiles or {}})


class ProfileManager:
    def __init__(
        self,
        base_config: AppConfig,
        worker_registry: WorkerRegistry | None = None,
        *,
        source_repository: SourceRepository | None = None,
        source_state_store_factory: Callable[[SourceRepository, str], ProfileStateStore] | None = None,
    ) -> None:
        self.base_config = base_config
        self.worker_registry = worker_registry
        self.default_profile = (
            normalize_profile_name(base_config.default_profile) or "default"
        )
        self.selection_store = ProfileSelectionStore(
            base_config.state_file.parent / "profile_state.json", self.default_profile
        )
        self.profile_registry = (
            ProfileRegistry(base_config.state_file.parent / "profiles.json", self.default_profile)
            if base_config.app_role == "backend"
            else None
        )
        self.worker_routes_path = base_config.state_file.parent / "worker_routes.json"
        self._worker_routes: dict[str, str] | None = None
        self._lock = threading.RLock()
        self._runtimes: dict[str, ProfileRuntime] = {}
        self._operation_locks: dict[str, tuple[threading.RLock, threading.RLock]] = {}
        self._upload_operation_locks: dict[str, threading.RLock] = {}
        self.source_repository = source_repository
        self.source_state_store_factory = source_state_store_factory
        self._state_stores: dict[str, ProfileStateStore] = {}
        self._state_store_modes: dict[str, str] = {}

    def active_profile_for_chat(self, chat_id: int) -> str:
        profile = self.profile_for_user(chat_id)
        if profile is None:
            raise PermissionError("User Telegram belum terdaftar pada sesi TDL.")
        return profile

    def profile_for_user(self, telegram_user_id: int) -> str | None:
        if self.profile_registry is not None:
            return self.profile_registry.profile_for_user(telegram_user_id)
        for profile_name in self.list_profiles():
            config = build_profile_config(self.base_config, profile_name)
            identity_path = Path(config.profile_root) / "identity.json"
            try:
                payload = json.loads(identity_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            raw_id = payload.get("telegram_user_id", payload.get("tdl_user_id"))
            try:
                if int(raw_id) == int(telegram_user_id):
                    return profile_name
            except (TypeError, ValueError):
                continue
        return None

    def is_authorized(self, telegram_user_id: int) -> bool:
        return self.profile_for_user(telegram_user_id) is not None

    def set_active_profile_for_chat(self, chat_id: int, profile_name: str) -> str:
        del profile_name
        selected = self.profile_for_user(chat_id)
        if selected is None:
            raise PermissionError("Profile ditentukan otomatis dari identity sesi TDL.")
        return selected

    def list_profiles(self) -> list[str]:
        if self.profile_registry is not None:
            return self.profile_registry.names()
        return self.local_profiles()

    def local_profiles(self) -> list[str]:
        profiles = {self.default_profile}
        if self.base_config.profiles_root.exists():
            for child in self.base_config.profiles_root.iterdir():
                if child.is_dir():
                    profiles.add(normalize_profile_name(child.name))
        return sorted(profile for profile in profiles if profile)

    def local_profile_identities(self) -> list[dict[str, object]]:
        """Metadata a worker can safely publish to the backend registry."""
        result: list[dict[str, object]] = []
        for profile_name in self.local_profiles():
            config = build_profile_config(self.base_config, profile_name)
            identity_path = Path(config.profile_root) / "identity.json"
            user_id: int | None = None
            try:
                payload = json.loads(identity_path.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    raw_id = payload.get("telegram_user_id", payload.get("tdl_user_id"))
                    if raw_id is not None:
                        user_id = int(raw_id)
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                pass
            result.append({"name": profile_name, "telegram_user_id": user_id})
        return result

    def available_worker_routes(self) -> list[str]:
        if self.worker_registry is not None:
            return self.worker_registry.names() or ["local"]
        routes = list((self.base_config.worker_endpoints or {}).keys())
        if not routes:
            if self.base_config.worker_local_url:
                routes.append("local")
            if self.base_config.worker_remote_url:
                routes.append("remote")
        return routes or ["local"]

    def _resolve_worker_route(self, route: str | None) -> str:
        name = normalize_worker_name(route or "")
        resolve = getattr(self.worker_registry, "resolve_name", None)
        return resolve(name) if callable(resolve) else name

    def worker_route(self, profile_name: str) -> str:
        normalized = normalize_profile_name(profile_name) or self.default_profile
        with self._lock:
            self._load_worker_routes_locked()
            assert self._worker_routes is not None
            available = self.available_worker_routes()
            for candidate in (
                self._worker_routes.get(normalized),
                (self.base_config.worker_routes or {}).get(normalized),
                "local",
            ):
                resolved = self._resolve_worker_route(candidate)
                if resolved in available:
                    return resolved
            return available[0]

    def set_worker_route(self, profile_name: str, route: str) -> str:
        normalized = normalize_profile_name(profile_name) or self.default_profile
        with self._lock:
            selected = self._resolve_worker_route(route)
            if selected not in self.available_worker_routes():
                raise ValueError(f"Worker tidak tersedia: {route}.")
            self._load_worker_routes_locked()
            assert self._worker_routes is not None
            self._worker_routes[normalized] = selected
            write_json_atomic(self.worker_routes_path, {"profiles": self._worker_routes})
        return selected

    def migrate_worker_identity(
        self,
        name: str,
        canonical_name: str,
        endpoint_url: str | None = None,
    ) -> str:
        """Migrate registry identity and profile routes under the route lock."""
        if self.worker_registry is None:
            raise ValueError("Worker registry is unavailable.")
        canonical = normalize_worker_name(canonical_name)
        if not valid_worker_name(canonical):
            raise ValueError("Worker identity must be a valid name or FQDN.")

        with self._lock:
            previous = self.worker_registry.resolve_name(name)
            previous_record = self.worker_registry.list().get(previous)
            if previous_record is None:
                raise ValueError("Unknown worker")
            previous_names = [name, previous]
            aliases = previous_record.get("aliases", [])
            if isinstance(aliases, list):
                previous_names.extend(str(alias) for alias in aliases)

            self._load_worker_routes_locked()
            assert self._worker_routes is not None
            original_routes = dict(self._worker_routes)
            routes_file_existed = self.worker_routes_path.exists()
            try:
                self.migrate_worker_routes(previous_names, canonical)
                return self.worker_registry.migrate_identity(
                    name, canonical, endpoint_url
                )
            except Exception:
                self._worker_routes = original_routes
                try:
                    if routes_file_existed:
                        write_json_atomic(
                            self.worker_routes_path,
                            {"profiles": original_routes},
                        )
                    else:
                        self.worker_routes_path.unlink(missing_ok=True)
                except OSError as rollback_error:
                    raise RuntimeError(
                        "Worker route rollback failed during identity migration."
                    ) from rollback_error
                raise

    def migrate_worker_routes(
        self, previous_names: list[str] | tuple[str, ...], canonical_name: str
    ) -> int:
        """Rewrite persisted and configured profile routes during identity migration."""
        canonical = normalize_worker_name(canonical_name)
        if not valid_worker_name(canonical):
            raise ValueError("Worker identity must be a valid name or FQDN.")
        previous = {
            normalize_worker_name(str(name))
            for name in previous_names
            if normalize_worker_name(str(name))
        }
        if not previous:
            return 0

        with self._lock:
            self._load_worker_routes_locked()
            assert self._worker_routes is not None
            profiles: set[str] = set()
            configured = getattr(self.base_config, "worker_routes", None) or {}
            if isinstance(configured, dict):
                for profile, route in configured.items():
                    normalized_profile = normalize_profile_name(str(profile))
                    if (
                        normalized_profile
                        and normalize_worker_name(str(route)) in previous
                    ):
                        profiles.add(normalized_profile)
            profiles.update(
                profile
                for profile, route in self._worker_routes.items()
                if normalize_worker_name(route) in previous
            )

            for profile in profiles:
                self._worker_routes[profile] = canonical
            if profiles:
                write_json_atomic(
                    self.worker_routes_path, {"profiles": self._worker_routes}
                )
            return len(profiles)

    def _load_worker_routes_locked(self) -> None:
        if self._worker_routes is not None:
            return
        self._worker_routes = {}
        if not self.worker_routes_path.exists():
            return
        try:
            payload = json.loads(self.worker_routes_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            LOGGER.warning("Tidak bisa membaca worker route store: %s", self.worker_routes_path)
            return
        raw = payload.get("profiles", {}) if isinstance(payload, dict) else {}
        if isinstance(raw, dict):
            self._worker_routes = {
                normalize_profile_name(str(profile)): normalize_worker_name(str(route))
                for profile, route in raw.items()
                if normalize_profile_name(str(profile)) and normalize_worker_name(str(route))
            }

    def download_mode(self, profile_name: str) -> str:
        normalized = normalize_profile_name(profile_name) or self.default_profile
        return get_profile_download_mode(self.base_config, normalized)

    def set_download_mode(self, profile_name: str, mode: str) -> str:
        normalized = normalize_profile_name(profile_name) or self.default_profile
        selected_mode = set_profile_download_mode(self.base_config, normalized, mode)
        with self._lock:
            self._runtimes.pop(normalized, None)
        self.runtime(normalized)
        return selected_mode

    def state_store(self, profile_name: str) -> ProfileStateStore:
        """Return source state without constructing profile TDL clients."""
        normalized = normalize_profile_name(profile_name) or self.default_profile
        if self.base_config.app_role == "worker":
            mode = "http"
        elif self.source_repository is not None and self.source_repository.is_enabled():
            mode = "sqlite"
        else:
            mode = "legacy"

        with self._lock:
            existing = self._state_stores.get(normalized)
            if existing is not None and self._state_store_modes.get(normalized) == mode:
                return existing

            profile_config = build_profile_config(self.base_config, normalized)
            if mode == "sqlite":
                if self.source_repository is None or self.source_state_store_factory is None:
                    raise RuntimeError("Backend source repository aktif tanpa adapter profile state.")
                store = self.source_state_store_factory(self.source_repository, normalized)
            elif mode == "http":
                store = HttpStateStore(
                    profile_config.backend_origin_provider or profile_config.backend_api_url,
                    profile_config.backend_internal_token,
                    normalized,
                )
            else:
                store = StateStore(profile_config.state_file, profile_config.legacy_max_json)

            self._state_stores[normalized] = store
            self._state_store_modes[normalized] = mode
            if existing is not None:
                self._runtimes.pop(normalized, None)
            return store

    def runtime(self, profile_name: str) -> ProfileRuntime:
        normalized = normalize_profile_name(profile_name) or self.default_profile
        with self._lock:
            profile_config = self.session_config(normalized)
            export_storage = Path(profile_config.tdl_export_storage)
            profile_state_store = self.state_store(normalized)
            runtime = self._runtimes.get(normalized)
            if (
                runtime is not None
                and Path(runtime.config.tdl_export_storage).resolve()
                == export_storage.resolve()
                and runtime.state_store is profile_state_store
            ):
                return runtime
            ensure_profile_runtime_dirs(profile_config)
            runtime = build_profile_runtime(
                normalized,
                profile_config,
                state_store=profile_state_store,
                operation_locks=self.profile_operation_locks(normalized),
                upload_operation_lock=self.profile_upload_operation_lock(normalized),
            )
            self._runtimes[normalized] = runtime
            return runtime

    def profile_operation_locks(
        self, profile_name: str
    ) -> tuple[threading.RLock, threading.RLock]:
        """Return stable locks shared by every runtime and diagnostic for a profile."""
        normalized = normalize_profile_name(profile_name) or self.default_profile
        with self._lock:
            locks = self._operation_locks.get(normalized)
            if locks is None:
                locks = (threading.RLock(), threading.RLock())
                self._operation_locks[normalized] = locks
            return locks

    def profile_upload_operation_lock(self, profile_name: str) -> threading.RLock:
        """Return the stable lock for the profile's dedicated Upload lane."""
        normalized = normalize_profile_name(profile_name) or self.default_profile
        with self._lock:
            lock = self._upload_operation_locks.get(normalized)
            if lock is None:
                lock = threading.RLock()
                self._upload_operation_locks[normalized] = lock
            return lock

    def session_config(self, profile_name: str) -> AppConfig:
        """Resolve the actual TDL session paths without loading state or creating files."""
        normalized = normalize_profile_name(profile_name) or self.default_profile
        return build_profile_config(self.base_config, normalized)

    def cached_runtime(self, profile_name: str) -> ProfileRuntime | None:
        """Return an already initialized runtime without creating profile files."""
        normalized = normalize_profile_name(profile_name)
        if not normalized:
            return None
        with self._lock:
            return self._runtimes.get(normalized)

    def refresh_profile_runtime(self, profile_name: str) -> None:
        """Refresh cached session paths after a locked install or rollback."""
        normalized = normalize_profile_name(profile_name) or self.default_profile
        with self._lock:
            runtime = self._runtimes.get(normalized)
            if runtime is None:
                return
            profile_config = self.session_config(normalized)
            export_storage = Path(profile_config.tdl_export_storage)
            runtime.config = profile_config
            runtime.export_tdl_client.storage_root = export_storage
            runtime.export_tdl_client.home = Path(profile_config.tdl_export_home)
            runtime.download_tdl_client.storage_root = Path(profile_config.tdl_download_storage)
            runtime.download_tdl_client.home = Path(profile_config.tdl_download_home)
            runtime.upload_tdl_client.storage_root = self.upload_tdl_storage_path(normalized)
            runtime.upload_tdl_client.home = Path(profile_config.profile_root) / "upload"

    def forget_profile_runtime(self, profile_name: str) -> None:
        """Discard cached worker objects after a complete local profile removal."""
        normalized = normalize_profile_name(profile_name)
        if not normalized or normalized == self.default_profile:
            return
        with self._lock:
            self._runtimes.pop(normalized, None)
            self._state_stores.pop(normalized, None)
            self._state_store_modes.pop(normalized, None)

    def export_tdl_storage_path(self, profile_name: str) -> Path:
        """Resolve the Export Bolt store below this worker's database mount."""
        normalized = normalize_profile_name(profile_name) or self.default_profile
        return Path(build_profile_config(self.base_config, normalized).tdl_export_storage)

    def upload_tdl_storage_path(self, profile_name: str) -> Path:
        """Resolve the dedicated Storage upload session path for one profile."""
        normalized = normalize_profile_name(profile_name) or self.default_profile
        return DatabasePaths(self.base_config.database_root).tdl(normalized, "upload")

    def tdl_session_available(self, profile_name: str, purpose: str = "export") -> bool:
        """Check an initialized local TDL session without creating runtime files."""
        return self.tdl_session_diagnostic(profile_name, purpose)["available"] is True

    def tdl_session_diagnostic(
        self, profile_name: str, purpose: str = "export"
    ) -> dict[str, object]:
        """Return safe local session health metadata without exposing its path."""
        normalized = normalize_profile_name(profile_name) or self.default_profile
        config = build_profile_config(self.base_config, normalized)
        purpose = str(purpose or "export").strip().lower()
        if purpose == "storage":
            storage_root = self.upload_tdl_storage_path(normalized)
            namespace = config.tdl_export_namespace
        elif purpose in {"export", "tts", "leave"}:
            storage_root = self.export_tdl_storage_path(normalized)
            namespace = config.tdl_export_namespace
        else:
            storage_root = Path(config.tdl_download_storage)
            namespace = config.tdl_download_namespace
        error_code = _tdl_session_database_error(storage_root, namespace)
        return {
            "profile": normalized,
            "purpose": purpose,
            "available": error_code is None,
            "error_code": error_code,
        }

    def profiles_with_tdl_session(self, purpose: str = "export") -> list[str]:
        """Return locally initialized sessions for the requested TDL lane."""
        return [
            profile
            for profile in self.list_profiles()
            if self.tdl_session_available(profile, purpose)
        ]


def profile_settings_path(base_config: AppConfig, profile_name: str) -> Path:
    normalized = normalize_profile_name(profile_name) or normalize_profile_name(
        base_config.default_profile
    )
    return base_config.profiles_root / normalized / "profile.json"


def read_profile_settings(
    base_config: AppConfig, profile_name: str
) -> dict[str, object]:
    path = profile_settings_path(base_config, profile_name)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        LOGGER.warning("Tidak bisa membaca profile settings: %s", path)
        return {}
    return payload if isinstance(payload, dict) else {}


def write_profile_settings(
    base_config: AppConfig, profile_name: str, settings: dict[str, object]
) -> None:
    path = profile_settings_path(base_config, profile_name)
    write_json_atomic(path, settings)


def get_profile_download_mode(base_config: AppConfig, profile_name: str) -> str:
    normalized = normalize_profile_name(profile_name) or normalize_profile_name(
        base_config.default_profile
    )
    if normalized == normalize_profile_name(base_config.default_profile):
        return DOWNLOAD_MODE_SHARED
    raw_mode = str(
        read_profile_settings(base_config, normalized).get("download_mode")
        or DOWNLOAD_MODE_SHARED
    )
    return raw_mode if raw_mode in VALID_DOWNLOAD_MODES else DOWNLOAD_MODE_SHARED


def set_profile_download_mode(
    base_config: AppConfig, profile_name: str, mode: str
) -> str:
    normalized = normalize_profile_name(profile_name) or normalize_profile_name(
        base_config.default_profile
    )
    selected_mode = normalize_profile_name(mode).replace("-", "_")
    if selected_mode not in VALID_DOWNLOAD_MODES:
        raise ValueError("Mode download harus 'shared' atau 'isolated'.")
    if (
        normalized == normalize_profile_name(base_config.default_profile)
        and selected_mode == DOWNLOAD_MODE_ISOLATED
    ):
        raise ValueError("Profile default selalu memakai folder download utama.")
    settings = read_profile_settings(base_config, normalized)
    settings["download_mode"] = selected_mode
    write_profile_settings(base_config, normalized, settings)
    return selected_mode


def describe_download_mode(mode: str) -> str:
    return (
        "terpisah per profile"
        if mode == DOWNLOAD_MODE_ISOLATED
        else "download utama/default"
    )


def _tdl_session_database_ready(storage_root: Path, namespace: str) -> bool:
    """Return whether TDL initialized its Bolt database in this session root."""
    return _tdl_session_database_error(storage_root, namespace) is None


def _tdl_session_database_error(storage_root: Path, namespace: str) -> str | None:
    """Check the configured Bolt namespace without returning local paths."""
    root = Path(storage_root)
    data_root = root / "data"
    namespace_name = str(namespace or "").strip()
    if (
        not namespace_name
        or namespace_name in {".", ".."}
        or "/" in namespace_name
        or "\\" in namespace_name
    ):
        return "TDL_SESSION_DATABASE_INVALID"
    try:
        if root.is_symlink() or not root.is_dir():
            return "TDL_SESSION_DIRECTORY_MISSING"
        if data_root.is_symlink():
            return "TDL_SESSION_DATABASE_INVALID"
        if not data_root.exists():
            return "TDL_SESSION_DATABASE_MISSING"
        if not data_root.is_dir():
            return "TDL_SESSION_DATABASE_INVALID"
        database = data_root / namespace_name
        if database.is_symlink():
            return "TDL_SESSION_DATABASE_INVALID"
        if not database.exists():
            return "TDL_SESSION_DATABASE_MISSING"
        if not database.is_file():
            return "TDL_SESSION_DATABASE_INVALID"
        if database.stat().st_size <= 0:
            return "TDL_SESSION_DATABASE_EMPTY"
        return None
    except OSError:
        return "TDL_SESSION_UNREADABLE"


def build_profile_runtime(
    profile_name: str,
    config: AppConfig,
    *,
    state_store: ProfileStateStore | None = None,
    operation_locks: tuple[threading.RLock, threading.RLock] | None = None,
    upload_operation_lock: threading.RLock | None = None,
) -> ProfileRuntime:
    if state_store is None and config.app_role == "worker":
        # Workers must use the gateway API.  A local state.json here would
        # silently diverge as soon as a profile changes worker.
        state_store = HttpStateStore(
            config.backend_origin_provider or config.backend_api_url, config.backend_internal_token, profile_name
        )
    elif state_store is None:
        # Backend owns state.json and must not accidentally call itself through
        # BACKEND_API_URL.
        state_store = StateStore(config.state_file, config.legacy_max_json)
    state_store.load()
    download_progress = DownloadProgressTracker()
    export_tdl_client = TDLClient(
        storage_root=config.tdl_export_storage,
        namespace=config.tdl_export_namespace,
        debug=config.log_level == "DEBUG",
        home=config.tdl_export_home,
        log_prefix=f"tdl-export:{profile_name}",
        stall_timeout_seconds=config.tdl_export_stall_timeout_seconds,
        upload_progress_stall_timeout_seconds=getattr(
            config, "tdl_upload_progress_stall_timeout_seconds", 60
        ),
    )
    download_tdl_client = TDLClient(
        storage_root=config.tdl_download_storage,
        namespace=config.tdl_download_namespace,
        debug=config.log_level == "DEBUG",
        home=config.tdl_download_home,
        log_prefix=f"tdl-download:{profile_name}",
        stall_timeout_seconds=config.tdl_download_stall_timeout_seconds,
        upload_progress_stall_timeout_seconds=getattr(
            config, "tdl_upload_progress_stall_timeout_seconds", 60
        ),
        progress_callback=download_progress.update_tdl_progress,
    )
    upload_storage = DatabasePaths(config.database_root).tdl(profile_name, "upload")
    upload_home = Path(config.profile_root) / "upload"
    upload_tdl_client = TDLClient(
        storage_root=upload_storage,
        namespace=config.tdl_export_namespace,
        debug=config.log_level == "DEBUG",
        home=upload_home,
        log_prefix=f"tdl-upload:{profile_name}",
        stall_timeout_seconds=int(
            getattr(
                config,
                "tdl_upload_stall_timeout_seconds",
                config.tdl_export_stall_timeout_seconds,
            )
        ),
        upload_progress_stall_timeout_seconds=getattr(
            config, "tdl_upload_progress_stall_timeout_seconds", 60
        ),
    )
    export_service = ExportService(config, state_store, export_tdl_client)
    download_service = BatchDownloadService(
        config, state_store, download_tdl_client, progress_tracker=download_progress
    )
    leave_service = LeaveService(config)
    locks = operation_locks or (threading.RLock(), threading.RLock())
    upload_lock = upload_operation_lock or threading.RLock()
    return ProfileRuntime(
        name=profile_name,
        config=config,
        state_store=state_store,
        download_progress=download_progress,
        export_tdl_client=export_tdl_client,
        download_tdl_client=download_tdl_client,
        upload_tdl_client=upload_tdl_client,
        export_service=export_service,
        download_service=download_service,
        leave_service=leave_service,
        export_operation_lock=locks[0],
        download_operation_lock=locks[1],
        upload_operation_lock=upload_lock,
    )


def build_profile_config(base_config: AppConfig, profile_name: str) -> AppConfig:
    normalized = normalize_profile_name(profile_name) or base_config.default_profile
    if normalized == normalize_profile_name(base_config.default_profile):
        return base_config

    root = base_config.profiles_root / normalized
    export_root = root / "exports"
    download_home = root / "root"
    export_home = root / "user1"
    download_mode = get_profile_download_mode(base_config, normalized)
    download_root = (
        root / "download"
        if download_mode == DOWNLOAD_MODE_ISOLATED
        else base_config.download_root
    )
    return replace(
        base_config,
        profile_root=str(root),
        download_root=download_root,
        export_pending_dir=export_root / "pending",
        export_processing_dir=export_root / "processing",
        export_done_dir=export_root / "done",
        export_failed_dir=export_root / "failed",
        state_file=root / "state.json",
        legacy_max_json=root / "max.json",
        tdl_download_home=download_home,
        tdl_download_storage=DatabasePaths(base_config.database_root).tdl(normalized, "download"),
        tdl_export_home=export_home,
        tdl_export_storage=DatabasePaths(base_config.database_root).tdl(normalized, "export"),
        temp_root=root / "tmp",
    )


def ensure_profile_runtime_dirs(config: AppConfig) -> None:
    if config.app_role == "backend":
        config.state_file.parent.mkdir(parents=True, exist_ok=True)
        return
    root_owned_paths = [
        config.download_root,
        config.download_root / "berlabel",
        config.download_root / "biasa",
        config.export_processing_dir,
        config.export_done_dir,
        config.export_failed_dir,
        config.tdl_download_home,
        config.tdl_download_storage,
    ]
    additional_paths = [
        config.tdl_export_home,
        config.tdl_export_storage,
        config.temp_root,
        config.export_pending_dir,
    ]
    for path in root_owned_paths + additional_paths:
        path.mkdir(parents=True, exist_ok=True)
    (config.tdl_export_storage / "log").mkdir(parents=True, exist_ok=True)
    (config.tdl_download_storage / "log").mkdir(parents=True, exist_ok=True)
