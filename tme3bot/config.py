from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from tme3bot.channel_ref import channel_chat_id, channel_tdl_ref, compact_channel_ref
from tme3bot.database_paths import DatabasePaths
from tme3bot.env_values import parse_bool_setting

try:
    from dotenv import load_dotenv
except (
    ModuleNotFoundError
):  # pragma: no cover - local tests may run before deps are installed

    def load_dotenv(*args, **kwargs):
        return False


def _database_path(
    configured: str,
    default: Path,
    database_root: Path,
    name: str,
) -> Path:
    if not str(configured or "").strip():
        return default
    path = Path(configured).expanduser()
    root = database_root.expanduser().resolve(strict=False)
    resolved = path.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{name} harus berada di bawah DATABASE_ROOT.") from exc
    if not path.is_absolute():
        raise ValueError(f"{name} harus berupa absolute path di bawah DATABASE_ROOT.")
    return path


@dataclass(frozen=True)
class AppConfig:
    bot_token: str
    profile_root: str
    profiles_root: Path
    default_profile: str
    tme3_host: str
    download_root: Path
    export_pending_dir: Path
    export_processing_dir: Path
    export_done_dir: Path
    export_failed_dir: Path
    state_file: Path
    legacy_max_json: Path
    tdl_export_home: Path
    tdl_download_home: Path
    tdl_export_storage: Path
    tdl_download_storage: Path
    tdl_export_namespace: str
    tdl_download_namespace: str
    tdl_export_stall_timeout_seconds: int
    tdl_download_stall_timeout_seconds: int
    temp_root: Path
    log_level: str
    tdl_upload_stall_timeout_seconds: int = 1800
    tdl_upload_progress_stall_timeout_seconds: int = 60
    database_root: Path = Path("/database")
    app_role: str = "backend"
    gateway_mode: str = "full"
    gateway_lite_local_stack_enabled: bool = True
    leave_helper_binary: str = "/usr/local/bin/tdl-leave"
    utility_workspace_root: Path = Path("/workspace")
    rclone_config_path: Path = Path("/data/.config/rclone.conf")
    utility_folders_file: Path = Path("/data/utility_folders.json")
    utility_settings_file: Path = Path("/data/utility_settings.json")
    job_stall_timeout_seconds: int = 600
    job_cancel_grace_seconds: int = 30
    storage_channel_ref: str = ""
    storage_channel_id: int = 0
    storage_channel_username: str = ""
    storage_channel: str = ""
    storage_db_file: Path = Path("/database/gateway/storage.db")
    database_compaction_min_free_bytes: int = 64 * 1024 * 1024
    gateway_lite_recovery_interval_seconds: int = 30
    gateway_lite_trash_interval_seconds: int = 3600
    storage_trash_retention_days: int = 30
    backup_enabled: bool = True
    backup_channel_ref: str = ""
    backup_channel_id: int = 0
    backup_channel_username: str = ""
    backup_channel: str = ""
    backup_schedule: str = "03:00"
    backup_timezone: str = "Asia/Jakarta"
    backup_retention: int = 7
    backup_volume_size: str = "45m"
    backup_node_name: str = "gateway"
    worker_bind_host: str = "0.0.0.0"
    gateway_port: int = 8080
    worker_port: int = 8080
    worker_api_token: str = ""
    gateway_api_url: str = ""
    gateway_api_token: str = ""
    worker_local_url: str = ""
    worker_remote_url: str = ""
    worker_routes: dict[str, str] | None = None
    worker_endpoints: dict[str, str] | None = None
    worker_api_tokens: dict[str, str] | None = None
    worker_storage_profile: str = "storage"
    backend_api_url: str = ""
    backend_origin_provider: Callable[[], str] | None = None
    redis_url: str = ""
    durable_dispatch_enabled: bool = False
    backend_bind_host: str = "0.0.0.0"
    backend_port: int = 8080
    frontend_service_token: str = ""
    management_api_token: str = ""
    backend_internal_token: str = ""
    auth_jwt_secret: str = ""
    auth_access_minutes: int = 15
    auth_refresh_days: int = 30
    auth_challenge_minutes: int = 5
    bot_username: str = ""
    web_public_origin: str = ""
    web_cookie_secret: str = ""
    web_cookie_secure: bool = True
    tts_helper_urls: tuple[str, ...] = ()
    tts_tor_control_hosts: tuple[str, ...] = ()
    tts_tor_control_ports: tuple[int, ...] = ()
    tts_data_root: Path = Path("/data/tts")
    tts_part_retries: int = 4
    tts_retry_base_seconds: float = 2.0
    tts_newnym_after_retries: int = 3
    telegram_tts_chat_id: str = ""
    safelink_resolver_enabled: bool = False

    def live_backend_origin(self) -> str:
        return self.backend_origin_provider() if self.backend_origin_provider else self.backend_api_url

    def validate_runtime(self) -> None:
        """Fail fast when a production role is missing its trust boundary."""

        required: dict[str, str] = {}
        if self.app_role == "backend":
            required = {
                "FRONTEND_SERVICE_TOKEN": self.frontend_service_token,
                "MANAGEMENT_API_TOKEN": self.management_api_token,
                "BACKEND_INTERNAL_TOKEN": self.backend_internal_token,
                "AUTH_JWT_SECRET": self.auth_jwt_secret,
                "BOT_USERNAME": self.bot_username,
            }
            if self.auth_jwt_secret and len(self.auth_jwt_secret) < 32:
                raise ValueError(
                    "AUTH_JWT_SECRET minimal 32 karakter untuk APP_ROLE=backend."
                )
            if self.durable_dispatch_enabled and not self.redis_url:
                required["REDIS_URL"] = self.redis_url
        elif self.app_role in {"telegram", "telegram-login"}:
            required = {
                "BACKEND_API_URL": self.backend_api_url,
                "FRONTEND_SERVICE_TOKEN": self.frontend_service_token,
            }
        elif self.app_role == "worker":
            required = {
                "BACKEND_API_URL": self.backend_api_url,
                "BACKEND_INTERNAL_TOKEN": self.backend_internal_token,
                "WORKER_API_TOKEN": self.worker_api_token,
            }
        elif self.app_role == "backend-queue":
            required = {
                "BACKEND_API_URL": self.backend_api_url,
                "BACKEND_INTERNAL_TOKEN": self.backend_internal_token,
                "REDIS_URL": self.redis_url,
            }
        missing = [name for name, value in required.items() if not str(value).strip()]
        if missing:
            raise ValueError(
                f"Konfigurasi wajib untuk APP_ROLE={self.app_role} belum diisi: "
                + ", ".join(missing)
            )

    @classmethod
    def from_env(cls) -> "AppConfig":
        load_dotenv(override=False)

        app_role = os.getenv("APP_ROLE", "backend").strip().lower() or "backend"
        if app_role not in {
            "backend",
            "backend-queue",
            "telegram",
            "telegram-login",
            "worker",
        }:
            raise ValueError(
                "APP_ROLE harus backend, backend-queue, telegram, telegram-login, atau worker."
            )
        gateway_mode = os.getenv("GATEWAY_MODE", "full").strip().lower() or "full"
        if gateway_mode not in {"full", "lite"}:
            raise ValueError("GATEWAY_MODE harus full atau lite.")
        gateway_lite_local_stack_enabled = parse_bool_setting(
            os.getenv("GATEWAY_LITE_LOCAL_STACK"),
            name="GATEWAY_LITE_LOCAL_STACK",
            default=True,
        )
        bot_token = os.getenv("BOT_TOKEN", "").strip()
        if app_role in {"backend", "telegram", "telegram-login"} and not bot_token:
            raise ValueError("BOT_TOKEN is required.")

        # PROFILE_ROOT is the host path used by Compose. The application sees
        # that mount at /data, so identity and runtime paths must use the
        # container path instead of the host path.
        profile_root = os.getenv("PROFILE_DATA_ROOT", "/data").strip() or "/data"
        profiles_root = Path(os.getenv("PROFILES_ROOT", "/data/profiles"))
        default_profile = os.getenv("DEFAULT_PROFILE", "default").strip() or "default"
        tme3_host = os.getenv("TME3_HOST", "t.me3").strip() or "t.me3"
        download_root = Path(os.getenv("DOWNLOAD_ROOT", "/data/download"))
        export_root = Path(os.getenv("EXPORT_ROOT", "/data/exports"))

        export_pending_dir = Path(
            os.getenv("EXPORT_PENDING_DIR", str(export_root / "pending"))
        )
        export_processing_dir = Path(
            os.getenv("EXPORT_PROCESSING_DIR", str(export_root / "processing"))
        )
        export_done_dir = Path(os.getenv("EXPORT_DONE_DIR", str(export_root / "done")))
        export_failed_dir = Path(
            os.getenv("EXPORT_FAILED_DIR", str(export_root / "failed"))
        )

        state_file = Path(os.getenv("STATE_FILE", "/data/state.json"))
        legacy_max_json = Path(os.getenv("LEGACY_MAX_JSON", "/data/max.json"))
        database_root = Path(os.getenv("DATABASE_ROOT", "/database"))
        database_paths = DatabasePaths(database_root)

        tdl_export_home = Path(os.getenv("TDL_EXPORT_HOME", "/data/user1"))
        tdl_download_home = Path(os.getenv("TDL_DOWNLOAD_HOME", "/data/root"))
        tdl_export_storage = _database_path(
            os.getenv("TDL_EXPORT_STORAGE", ""),
            database_paths.tdl(default_profile, "export"),
            database_root,
            "TDL_EXPORT_STORAGE",
        )
        tdl_download_storage = _database_path(
            os.getenv("TDL_DOWNLOAD_STORAGE", ""),
            database_paths.tdl(default_profile, "download"),
            database_root,
            "TDL_DOWNLOAD_STORAGE",
        )
        tdl_export_namespace = (
            os.getenv("TDL_EXPORT_NAMESPACE", "default").strip() or "default"
        )
        tdl_download_namespace = (
            os.getenv("TDL_DOWNLOAD_NAMESPACE", "default").strip() or "default"
        )
        tdl_export_stall_timeout_seconds = int(
            os.getenv("TDL_EXPORT_STALL_TIMEOUT_SECONDS", "300")
        )
        tdl_download_stall_timeout_seconds = int(
            os.getenv("TDL_DOWNLOAD_STALL_TIMEOUT_SECONDS", "300")
        )
        tdl_upload_stall_timeout_seconds = int(
            os.getenv("TDL_UPLOAD_STALL_TIMEOUT_SECONDS", "1800")
        )
        tdl_upload_progress_stall_timeout_seconds = max(
            0, int(os.getenv("TDL_UPLOAD_PROGRESS_STALL_TIMEOUT_SECONDS", "60"))
        )
        temp_root = Path(os.getenv("TEMP_ROOT", "/data/tmp"))
        log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
        utility_workspace_root = Path(os.getenv("UTILITY_WORKSPACE_ROOT", "/workspace"))
        rclone_config_path = Path(
            os.getenv("RCLONE_CONFIG_PATH", "/data/.config/rclone.conf")
        )
        job_stall_timeout_seconds = max(
            0, int(os.getenv("JOB_STALL_TIMEOUT_SECONDS", "600"))
        )
        job_cancel_grace_seconds = max(
            0, int(os.getenv("JOB_CANCEL_GRACE_SECONDS", "30"))
        )
        utility_folders_file = Path(os.getenv("UTILITY_FOLDERS_FILE", "/data/utility_folders.json"))
        utility_settings_file = Path(os.getenv("UTILITY_SETTINGS_FILE", "/data/utility_settings.json"))
        storage_channel = compact_channel_ref(os.getenv("STORAGE_CHANNEL", "").strip() or os.getenv("STORAGE_CHANNEL_REF", "").strip())
        storage_channel_ref = channel_tdl_ref(storage_channel)
        storage_channel_username = os.getenv("STORAGE_CHANNEL_USERNAME", "").strip().lstrip("@")
        raw_storage_channel_id = os.getenv("STORAGE_CHANNEL_ID", "").strip()
        try:
            storage_channel_id = channel_chat_id(storage_channel) or (int(raw_storage_channel_id) if raw_storage_channel_id else 0)
        except ValueError as exc:
            raise ValueError("STORAGE_CHANNEL_ID harus berupa angka Telegram chat ID.") from exc
        storage_db_file = _database_path(
            os.getenv("STORAGE_DB_FILE", str(database_paths.sqlite("gateway/storage.db"))),
            database_paths.sqlite("gateway/storage.db"),
            database_root,
            "STORAGE_DB_FILE",
        )
        try:
            database_compaction_min_free_bytes = max(
                0, int(os.getenv("DATABASE_COMPACTION_MIN_FREE_BYTES", str(64 * 1024 * 1024)))
            )
        except ValueError as exc:
            raise ValueError(
                "DATABASE_COMPACTION_MIN_FREE_BYTES harus berupa bilangan bulat non-negatif."
            ) from exc
        try:
            gateway_lite_recovery_interval_seconds = int(
                os.getenv("GATEWAY_LITE_RECOVERY_INTERVAL_SECONDS", "30")
            )
            gateway_lite_trash_interval_seconds = int(
                os.getenv("GATEWAY_LITE_TRASH_INTERVAL_SECONDS", "3600")
            )
        except ValueError as exc:
            raise ValueError(
                "Interval maintenance Lite harus berupa bilangan bulat positif."
            ) from exc
        if gateway_lite_recovery_interval_seconds < 10:
            raise ValueError(
                "GATEWAY_LITE_RECOVERY_INTERVAL_SECONDS minimal 10 detik."
            )
        if gateway_lite_trash_interval_seconds < gateway_lite_recovery_interval_seconds:
            raise ValueError(
                "GATEWAY_LITE_TRASH_INTERVAL_SECONDS tidak boleh lebih cepat daripada recovery."
            )
        storage_trash_retention_days = max(
            1, int(os.getenv("STORAGE_TRASH_RETENTION_DAYS", "30"))
        )
        backup_enabled = os.getenv("BACKUP_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}
        backup_channel = compact_channel_ref(os.getenv("BACKUP_CHANNEL", "").strip() or os.getenv("BACKUP_CHANNEL_REF", "").strip())
        backup_channel_ref = channel_tdl_ref(backup_channel)
        backup_channel_username = os.getenv("BACKUP_CHANNEL_USERNAME", "").strip().lstrip("@")
        raw_backup_channel_id = os.getenv("BACKUP_CHANNEL_ID", "").strip()
        try:
            backup_channel_id = channel_chat_id(backup_channel) or (int(raw_backup_channel_id) if raw_backup_channel_id else 0)
        except ValueError as exc:
            raise ValueError("BACKUP_CHANNEL_ID harus berupa angka Telegram chat ID.") from exc
        try:
            backup_retention = max(1, int(os.getenv("BACKUP_RETENTION", "7")))
        except ValueError as exc:
            raise ValueError("BACKUP_RETENTION harus berupa angka positif.") from exc
        backup_schedule = os.getenv("BACKUP_SCHEDULE", "03:00").strip() or "03:00"
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", backup_schedule):
            raise ValueError("BACKUP_SCHEDULE harus berformat HH:MM.")
        backup_volume_size = os.getenv("BACKUP_VOLUME_SIZE", "45m").strip() or "45m"
        backup_node_name = os.getenv("BACKUP_NODE_NAME", "gateway").strip() or "gateway"
        routes: dict[str, str] = {}
        for item in os.getenv("WORKER_ROUTES", "").split(","):
            if "=" not in item:
                continue
            profile, route = item.split("=", 1)
            profile, route = profile.strip(), route.strip().lower()
            if profile and route:
                routes[profile] = route

        endpoints = _parse_named_values(os.getenv("WORKER_ENDPOINTS", ""), lower_keys=True)
        if not endpoints:
            if worker_local_url := os.getenv("WORKER_LOCAL_URL", "").strip().rstrip("/"):
                endpoints["local"] = worker_local_url
            if worker_remote_url := os.getenv("WORKER_REMOTE_URL", "").strip().rstrip("/"):
                endpoints["remote"] = worker_remote_url
        api_tokens = _parse_named_values(os.getenv("WORKER_API_TOKENS", ""), lower_keys=True)

        return cls(
            bot_token=bot_token,
            app_role=app_role,
            gateway_mode=gateway_mode,
            gateway_lite_local_stack_enabled=gateway_lite_local_stack_enabled,
            profile_root=profile_root,
            profiles_root=profiles_root,
            default_profile=default_profile,
            tme3_host=tme3_host,
            download_root=download_root,
            export_pending_dir=export_pending_dir,
            export_processing_dir=export_processing_dir,
            export_done_dir=export_done_dir,
            export_failed_dir=export_failed_dir,
            state_file=state_file,
            legacy_max_json=legacy_max_json,
            database_root=database_root,
            tdl_export_home=tdl_export_home,
            tdl_download_home=tdl_download_home,
            tdl_export_storage=tdl_export_storage,
            tdl_download_storage=tdl_download_storage,
            tdl_export_namespace=tdl_export_namespace,
            tdl_download_namespace=tdl_download_namespace,
            tdl_export_stall_timeout_seconds=tdl_export_stall_timeout_seconds,
            tdl_download_stall_timeout_seconds=tdl_download_stall_timeout_seconds,
            tdl_upload_stall_timeout_seconds=tdl_upload_stall_timeout_seconds,
            tdl_upload_progress_stall_timeout_seconds=tdl_upload_progress_stall_timeout_seconds,
            temp_root=temp_root,
            log_level=log_level,
            leave_helper_binary=os.getenv("LEAVE_HELPER_BINARY", "/usr/local/bin/tdl-leave"),
            utility_workspace_root=utility_workspace_root,
            rclone_config_path=rclone_config_path,
            utility_folders_file=utility_folders_file,
            utility_settings_file=utility_settings_file,
            job_stall_timeout_seconds=job_stall_timeout_seconds,
            job_cancel_grace_seconds=job_cancel_grace_seconds,
            storage_channel_ref=storage_channel_ref,
            storage_channel_id=storage_channel_id,
            storage_channel_username=storage_channel_username,
            storage_channel=storage_channel,
            storage_db_file=storage_db_file,
            database_compaction_min_free_bytes=database_compaction_min_free_bytes,
            gateway_lite_recovery_interval_seconds=gateway_lite_recovery_interval_seconds,
            gateway_lite_trash_interval_seconds=gateway_lite_trash_interval_seconds,
            storage_trash_retention_days=storage_trash_retention_days,
            backup_enabled=backup_enabled,
            backup_channel_ref=backup_channel_ref,
            backup_channel_id=backup_channel_id,
            backup_channel_username=backup_channel_username,
            backup_channel=backup_channel,
            backup_schedule=backup_schedule,
            backup_timezone=os.getenv("BACKUP_TIMEZONE", "Asia/Jakarta").strip() or "Asia/Jakarta",
            backup_retention=backup_retention,
            backup_volume_size=backup_volume_size,
            backup_node_name=backup_node_name,
            worker_bind_host=os.getenv("WORKER_BIND_HOST", "0.0.0.0").strip() or "0.0.0.0",
            gateway_port=int(os.getenv("GATEWAY_PORT", "8080")),
            worker_port=int(os.getenv("WORKER_PORT", "8080")),
            worker_api_token=os.getenv("WORKER_API_TOKEN", "").strip(),
            gateway_api_url=os.getenv("GATEWAY_API_URL", "").strip().rstrip("/"),
            gateway_api_token=os.getenv("GATEWAY_API_TOKEN", "").strip(),
            worker_local_url=os.getenv("WORKER_LOCAL_URL", "").strip().rstrip("/"),
            worker_remote_url=os.getenv("WORKER_REMOTE_URL", "").strip().rstrip("/"),
            worker_routes=routes,
            worker_endpoints=endpoints,
            worker_api_tokens=api_tokens,
            worker_storage_profile=os.getenv("WORKER_STORAGE_PROFILE", "storage").strip() or "storage",
            backend_api_url=os.getenv("BACKEND_API_URL", "").strip().rstrip("/"),
            redis_url=os.getenv("REDIS_URL", "").strip(),
            durable_dispatch_enabled=(
                os.getenv("DURABLE_DISPATCH_ENABLED", "false").strip().lower()
                in {"1", "true", "yes", "on"}
            ),
            backend_bind_host=os.getenv("BACKEND_BIND_HOST", "0.0.0.0").strip() or "0.0.0.0",
            backend_port=int(os.getenv("BACKEND_PORT", os.getenv("GATEWAY_PORT", "8080"))),
            frontend_service_token=os.getenv("FRONTEND_SERVICE_TOKEN", "").strip(),
            management_api_token=os.getenv("MANAGEMENT_API_TOKEN", "").strip(),
            backend_internal_token=os.getenv("BACKEND_INTERNAL_TOKEN", "").strip(),
            auth_jwt_secret=os.getenv("AUTH_JWT_SECRET", "").strip(),
            auth_access_minutes=max(1, int(os.getenv("AUTH_ACCESS_MINUTES", "15"))),
            auth_refresh_days=max(1, int(os.getenv("AUTH_REFRESH_DAYS", "30"))),
            auth_challenge_minutes=max(1, int(os.getenv("AUTH_CHALLENGE_MINUTES", "5"))),
            bot_username=os.getenv("BOT_USERNAME", "").strip().lstrip("@"),
            web_public_origin=os.getenv("WEB_PUBLIC_ORIGIN", "").strip().rstrip("/"),
            web_cookie_secret=os.getenv("WEB_COOKIE_SECRET", "").strip(),
            web_cookie_secure=os.getenv("WEB_COOKIE_SECURE", "true").strip().lower()
            not in {"0", "false", "no", "off"},
            tts_helper_urls=tuple(
                value.strip().rstrip("/")
                for value in os.getenv(
                    "TTS_HELPER_URLS",
                    "http://tts-1:8090,http://tts-2:8090,http://tts-3:8090",
                ).split(",")
                if value.strip()
            ),
            tts_tor_control_hosts=tuple(
                value.strip()
                for value in os.getenv(
                    "TTS_TOR_CONTROL_HOSTS", "tts-1,tts-2,tts-3"
                ).split(",")
                if value.strip()
            ),
            tts_tor_control_ports=tuple(
                int(value.strip())
                for value in os.getenv("TTS_TOR_CONTROL_PORTS", "9051,9051,9051").split(",")
                if value.strip()
            ),
            # TTS_DATA_ROOT holds generated audio artifacts, not a database.
            # Keep potentially large job outputs on the worker data volume.
            tts_data_root=Path(os.getenv("TTS_DATA_ROOT", "/data/tts")).expanduser(),
            tts_part_retries=max(0, int(os.getenv("TTS_PART_RETRIES", "4"))),
            tts_retry_base_seconds=max(0.1, float(os.getenv("TTS_RETRY_BASE_SECONDS", "2"))),
            tts_newnym_after_retries=max(1, int(os.getenv("TTS_NEWNYM_AFTER_RETRIES", "3"))),
            telegram_tts_chat_id=os.getenv("TELEGRAM_TTS_CHAT_ID", "").strip(),
            safelink_resolver_enabled=(
                os.getenv("SAFELINK_RESOLVER_ENABLED", "false").strip().lower()
                in {"1", "true", "yes", "on"}
            ),
        )


def _parse_named_values(raw: str, *, lower_keys: bool = False) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in raw.split(","):
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        key, value = key.strip(), value.strip()
        if lower_keys:
            key = key.lower()
        if key and value:
            values[key] = value
    return values
