from __future__ import annotations

import logging
import os
from pathlib import Path
from urllib.parse import quote

import httpx
import uvicorn

from tme3bot.api.backend import BackendContext, create_backend_app
from tme3bot.api.worker import WorkerContext, create_worker_app
from tme3bot.application.control_plane import ControlPlane
from tme3bot.application.operations import OperationsService
from tme3bot.application.runtime_readiness import RuntimeReadinessGate
from tme3bot.application.worker_health import WorkerHealthMonitor
from tme3bot.application.worker_restart import WorkerRestartCoordinator
from tme3bot.background_schedule import GatewayBackgroundSchedule
from tme3bot.backup_coordinator import BackupCoordinator, BackupScheduler
from tme3bot.backend_runtime_settings import BackendRuntimeSettings
from tme3bot.config import AppConfig
from tme3bot.database_paths import ensure_private_directory
from tme3bot.infrastructure.auth import BotAuthService, SqliteAuthRepository
from tme3bot.infrastructure.activity_journal import ActivityJournalStore
from tme3bot.infrastructure.database_compaction import DatabaseCompactionService
from tme3bot.application.getlink_runner import GetlinkBackgroundRunner
from tme3bot.infrastructure.decrypt_history_store import SqliteDecryptHistoryStore
from tme3bot.infrastructure.getlink_job_store import SqliteGetlinkJobStore
from tme3bot.infrastructure.pikpak_store import SqlitePikpakAccountStore
from tme3bot.pikpak import PIKPAK_DRIVE_BASE_URL, PikpakAccountService, PikpakClient
from tme3bot.infrastructure.terabox_store import SqliteTeraBoxSessionStore
from tme3bot.infrastructure.virtuavixen_store import SqliteVirtuaVixenSessionStore
from tme3bot.infrastructure.yandex_store import SqliteYandexSessionStore
from tme3bot.terabox import TeraBoxClient, TeraBoxShareService
from tme3bot.yandex_disk import (
    YandexCaptchaProxyManager,
    YandexDiskClient,
    YandexShareService,
)
from tme3bot.infrastructure.device_auth import DeviceAuthService
from tme3bot.infrastructure.http_client import WorkerHttpDispatcher
from tme3bot.infrastructure.job_store import SqliteJobRepository
from tme3bot.infrastructure.local_profile_catalog import LocalProfileCatalog
from tme3bot.infrastructure.profile_scan_store import ProfileScanOperationStore
from tme3bot.infrastructure.operation_store import SqliteOperationStore
from tme3bot.infrastructure.runtime_readiness_store import RuntimeReadinessStore
from tme3bot.infrastructure.worker_restart_store import SqliteWorkerRestartStore
from tme3bot.infrastructure.queue_transport import (
    QueueCommandService,
    QueueOutboxPublisher,
)
from tme3bot.infrastructure.source_store import (
    SqliteProfileStateStore,
    SqliteSourceRepository,
)
from tme3bot.infrastructure.settings_store import SqliteSettingsStore
from tme3bot.infrastructure.tdl_access_store import SqliteTdlAccessStore
from tme3bot.export_catalog import ExportArtifactCatalog
from tme3bot.labels import LabelStore
from tme3bot.profiles import ProfileManager
from tme3bot.profile_provisioning import ProfileProvisioningService, ProfileProvisioningStore
from tme3bot.profile_distribution import ProfileDistributionService
from tme3bot.profile_distribution_store import ProfileDistributionStore
from tme3bot.storage_catalog import StorageCatalog
from tme3bot.storage_maintenance import StorageMaintenanceService
from tme3bot.utility import UtilityFolderStore, UtilitySettingsStore
from tme3bot.worker.executor import WorkerEventPublisher, WorkerJobExecutor
from tme3bot.worker_registry import WorkerRegistry, worker_local_urls

LOGGER = logging.getLogger(__name__)


def _gateway_tor_proxy_url(config: AppConfig) -> str | None:
    """Resolve an available internal Tor HTTP proxy URL for transient upstream fallback."""
    candidates: list[Path] = []
    env_path = str(os.environ.get("ARIA2_TOR_PROXY_TOKEN_FILE") or "").strip()
    if env_path:
        candidates.append(Path(env_path))
    candidates.extend([
        config.database_root / "worker-local" / "aria2-proxy" / "token",
        Path("/database/worker-local/aria2-proxy/token"),
        Path("/aria2-proxy/token"),
    ])
    token = ""
    for path in candidates:
        try:
            value = path.read_text(encoding="utf-8").strip()
            if value:
                token = value
                break
        except OSError:
            continue
    if not token:
        return None
    quoted_token = quote(token, safe="")
    for host in ("tts-1", "tts-2", "tts-3"):
        try:
            with httpx.Client(timeout=2.0, trust_env=False) as client:
                if client.get(f"http://{host}:8090/aria2-proxy-readyz").status_code == 200:
                    return f"http://aria2:{quoted_token}@{host}:8118"
        except Exception:
            continue
    return None


def build_backend_context(config: AppConfig) -> tuple[BackendContext, BackupScheduler]:
    from telegram import Bot

    background_schedule = GatewayBackgroundSchedule.for_mode(
        config.gateway_mode,
        recovery_seconds=config.gateway_lite_recovery_interval_seconds,
        trash_seconds=config.gateway_lite_trash_interval_seconds,
    )
    ensure_private_directory(config.database_root)
    ensure_private_directory(config.storage_db_file.parent)
    runtime_settings = BackendRuntimeSettings(
        config.state_file.parent / "app_runtime_settings.json",
        {
            "backup_enabled": config.backup_enabled,
            "backup_schedule": config.backup_schedule,
            "backup_timezone": config.backup_timezone,
            "backup_retention": config.backup_retention,
            "backup_volume_size": config.backup_volume_size,
            "backup_channel": config.backup_channel,
            "backup_channel_id": config.backup_channel_id,
            "storage_trash_retention_days": config.storage_trash_retention_days,
            "job_stall_timeout_seconds": config.job_stall_timeout_seconds,
            "job_cancel_grace_seconds": config.job_cancel_grace_seconds,
            "bot_token": config.bot_token,
            "telegram_tts_chat_id": config.telegram_tts_chat_id,
        },
    )
    legacy_runtime_values = runtime_settings.get()
    legacy_utility_settings = UtilitySettingsStore(config.utility_settings_file)
    legacy_utility_values = legacy_utility_settings.get()
    runtime_settings_store = SqliteSettingsStore(
        config.storage_db_file,
        config.state_file.parent / "runtime-settings" / "settings.key",
    )
    decrypt_history_store = SqliteDecryptHistoryStore(
        config.storage_db_file,
        config.state_file.parent / "runtime-settings" / "settings.key",
    )
    getlink_job_store = SqliteGetlinkJobStore(
        config.storage_db_file,
        config.state_file.parent / "runtime-settings" / "settings.key",
    )
    getlink_runner = GetlinkBackgroundRunner(getlink_job_store)
    pikpak_service = PikpakAccountService(
        SqlitePikpakAccountStore(
            config.storage_db_file,
            config.state_file.parent / "pikpak" / "pikpak.key",
        ),
        PikpakClient(os.environ.get("PIKPAK_DRIVE_BASE_URL") or PIKPAK_DRIVE_BASE_URL),
    )
    terabox_share_service = TeraBoxShareService(
        SqliteTeraBoxSessionStore(
            config.storage_db_file,
            config.state_file.parent / "terabox" / "terabox.key",
        ),
        TeraBoxClient(tor_proxy_url=lambda: _gateway_tor_proxy_url(config)),
    )
    yandex_share_service = YandexShareService(
        SqliteYandexSessionStore(
            config.storage_db_file,
            config.state_file.parent / "yandex" / "yandex.key",
        ),
        YandexDiskClient(),
    )
    yandex_captcha_proxy = YandexCaptchaProxyManager(yandex_share_service)
    virtuavixen_session_store = SqliteVirtuaVixenSessionStore(
        config.storage_db_file,
        config.state_file.parent / "virtuavixen" / "virtuavixen.key",
    )
    runtime_settings_store.seed_once(
        "backend-runtime-json-env-v1",
        legacy_runtime_values,
        source="legacy-runtime-json-env",
    )
    runtime_settings_store.seed_once(
        "utility-settings-json-v1",
        legacy_utility_values,
        source="legacy-utility-json",
    )
    runtime_settings.attach_settings_store(runtime_settings_store)
    BackendRuntimeSettings.apply_to(config, runtime_settings.get())

    bootstrap_endpoints = config.worker_endpoints or {
        "local": "http://worker-local:8080"
    }
    bootstrap_tokens = dict(config.worker_api_tokens or {})
    for worker_name in bootstrap_endpoints:
        bootstrap_tokens.setdefault(worker_name, config.worker_api_token)
    registry = WorkerRegistry(
        config.state_file.parent / "workers.json",
        bootstrap_endpoints,
        bootstrap_tokens,
    )
    local_profile_catalog = LocalProfileCatalog(
        config.state_file.parent / "local_profile_catalog.json"
    )
    profile_scan_store = ProfileScanOperationStore(config.storage_db_file)
    runtime_readiness_store = RuntimeReadinessStore(
        config.state_file.parent / "runtime_readiness.json"
    )
    runtime_readiness_gate = RuntimeReadinessGate(runtime_readiness_store)
    source_repository = SqliteSourceRepository(config.storage_db_file)
    profile_vault = ProfileProvisioningStore(
        config.storage_db_file,
        config.state_file.parent / "profile-vault",
    )
    profile_distribution_store = ProfileDistributionStore(config.storage_db_file)
    profiles = ProfileManager(
        config,
        registry,
        source_repository=source_repository,
        source_state_store_factory=SqliteProfileStateStore,
    )
    for vaulted_name, telegram_user_id in profile_vault.vaulted_identities().items():
        try:
            profiles.profile_registry.register_vaulted(vaulted_name, telegram_user_id)
        except ValueError:
            LOGGER.warning("Vault identity registry conflict for profile %s.", vaulted_name)
    vaulted_profiles = set(profile_vault.vaulted_identities())
    for item in profiles.local_profile_identities():
        profile_name = str(item.get("name") or "")
        telegram_user_id = item.get("telegram_user_id")
        if not profile_name or profile_name in vaulted_profiles:
            continue
        try:
            if telegram_user_id is not None:
                profile_vault.record_legacy_discovery(
                    profile_name, int(telegram_user_id), "local"
                )
            profiles.profile_registry.register_discovered(
                profile_name,
                int(telegram_user_id) if telegram_user_id is not None else None,
            )
        except (TypeError, ValueError):
            LOGGER.warning("Local worker profile metadata is invalid for %s.", profile_name)
    catalog = StorageCatalog(config.storage_db_file)
    export_catalog = ExportArtifactCatalog(config.storage_db_file)
    jobs = SqliteJobRepository(config.storage_db_file)
    database_compaction_service = DatabaseCompactionService(
        jobs,
        min_free_bytes=config.database_compaction_min_free_bytes,
    )
    activity_journal = ActivityJournalStore(config.storage_db_file)
    tdl_access_store = SqliteTdlAccessStore(config.storage_db_file)
    operation_store = SqliteOperationStore(jobs)
    recover_profile_deletions = getattr(
        profiles.profile_registry, "recover_local_deletions", None
    )
    active_profile_deletions = getattr(
        operation_store, "active_profile_local_deletions", None
    )
    if callable(recover_profile_deletions) and callable(active_profile_deletions):
        recover_profile_deletions(active_profile_deletions())
    operation_service = OperationsService(
        operation_store, activity_journal=activity_journal
    )
    operation_service.flush_activity_events()
    queue_command_service = QueueCommandService(operation_store)
    queue_publisher = (
        QueueOutboxPublisher(
            operation_store,
            config.redis_url,
            operations=operation_service,
            interval_seconds=background_schedule.queue_recovery_seconds,
            reconcile_seconds=background_schedule.queue_reconcile_seconds,
        )
        if config.durable_dispatch_enabled
        else None
    )
    if queue_publisher is not None:
        operation_service.set_change_notifier(queue_publisher.wake)
    dispatcher = WorkerHttpDispatcher(registry)
    worker_health_monitor = WorkerHealthMonitor(
        registry, dispatcher.check_worker_fast
    )
    worker_restart_store = SqliteWorkerRestartStore(config.storage_db_file)
    profile_provisioner = ProfileProvisioningService(
        profile_vault,
        profiles,
        registry,
        dispatcher,
        recovery_interval_seconds=background_schedule.profile_provisioning_seconds,
        gateway_mode=config.gateway_mode,
        include_local_in_lite=config.gateway_lite_local_stack_enabled,
        local_worker_urls=worker_local_urls(config),
        database_activity=database_compaction_service.database_activity,
    )
    folders = UtilityFolderStore(
        config.utility_folders_file, config.utility_workspace_root
    )
    settings = UtilitySettingsStore(
        config.utility_settings_file, desired_store=runtime_settings_store
    )
    labels = LabelStore(config.state_file.parent / "labels.json")
    def tdl_access_target(purpose: str) -> str:
        if purpose == "tts":
            values = runtime_settings_store.get_values("telegram", include_secrets=True)
            return str(values.get("telegram_tts_chat_id") or "")
        if purpose == "storage":
            return str(
                getattr(config, "storage_channel_ref", "")
                or getattr(config, "storage_channel", "")
                or getattr(config, "storage_channel_id", "")
                or ""
            )
        return ""

    control_plane = ControlPlane(
        jobs,
        dispatcher,
        profiles,
        storage_catalog=catalog,
        export_catalog=export_catalog,
        worker_registry=registry,
        local_profile_catalog=local_profile_catalog,
        runtime_readiness_gate=runtime_readiness_gate,
        utility_folders=folders,
        utility_settings=settings,
        runtime_settings_store=runtime_settings_store,
        label_store=labels,
        tdl_access_store=tdl_access_store,
        tdl_access_target_resolver=tdl_access_target,
        job_stall_timeout_seconds=config.job_stall_timeout_seconds,
        job_cancel_grace_seconds=config.job_cancel_grace_seconds,
        gateway_mode=config.gateway_mode,
        gateway_lite_local_stack_enabled=config.gateway_lite_local_stack_enabled,
        worker_health_cache=worker_health_monitor,
        worker_restart_store=worker_restart_store,
        scheduler_recovery_seconds=background_schedule.job_recovery_seconds,
    )
    worker_restart_service = WorkerRestartCoordinator(
        worker_restart_store,
        registry,
        worker_health_monitor,
        jobs,
        control_plane,
        dispatcher=dispatcher,
    )
    control_plane.add_event_observer(operation_service.on_job_event)
    control_plane.start_scheduler()
    auth_repository = SqliteAuthRepository(config.storage_db_file)
    auth = BotAuthService(
        auth_repository,
        control_plane.actor,
        config.auth_jwt_secret,
        config.bot_username,
        access_minutes=config.auth_access_minutes,
        refresh_days=config.auth_refresh_days,
        challenge_minutes=config.auth_challenge_minutes,
    )
    device_auth = DeviceAuthService(
        auth_repository,
        auth,
        config.web_public_origin,
    )
    bot = Bot(token=config.bot_token)
    if config.backup_channel_ref and not config.backup_channel_id:
        try:
            from tme3bot.chat_refs import normalize_bot_api_chat_ref

            resolved = bot.get_chat(
                normalize_bot_api_chat_ref(config.backup_channel_ref)
            )
            object.__setattr__(config, "backup_channel_id", int(resolved.id))
            values = runtime_settings.get()
            if not values.get("backup_channel_id"):
                runtime_settings.update({"backup_channel_id": config.backup_channel_id})
                BackendRuntimeSettings.apply_to(config, runtime_settings.get())
        except Exception:
            LOGGER.warning(
                "Backup channel username belum bisa di-resolve ke numeric chat ID."
            )
    storage_maintenance = StorageMaintenanceService(
        catalog,
        bot,
        config.storage_trash_retention_days,
        interval_seconds=int(background_schedule.storage_recovery_seconds),
        database_activity=database_compaction_service.database_activity,
        trash_interval_seconds=int(background_schedule.storage_trash_seconds),
    )
    catalog.set_caption_notifier(storage_maintenance.wake)
    coordinator = BackupCoordinator(
        config,
        bot,
        catalog,
        database_activity=database_compaction_service.database_activity,
    )
    scheduler = BackupScheduler(
        config,
        coordinator,
        scheduling_enabled=background_schedule.scheduled_backups_enabled,
    )

    def backup_observer(event) -> None:
        job = control_plane.jobs.get(event.job_id)
        if job is None or job.kind != "backup_node":
            return
        run_id = str(job.payload.get("backup_run_id") or "").strip()
        node_name = str(job.payload.get("node_name") or job.worker).strip()
        if not run_id or not node_name:
            return
        status = str(getattr(event.status, "value", event.status) or "").lower()
        if status == "succeeded":
            coordinator.prune_node(node_name)
        elif status in {"failed", "cancelled"}:
            catalog.finish_backup_run(
                run_id,
                node_name,
                status,
                "Backup worker dibatalkan." if status == "cancelled" else "Backup worker gagal.",
            )

    control_plane.add_event_observer(backup_observer)
    profile_distribution_service = ProfileDistributionService(
        config,
        bot,
        profile_distribution_store,
        profile_vault,
        registry,
        dispatcher,
        recovery_interval_seconds=background_schedule.profile_distribution_seconds,
        gateway_mode=config.gateway_mode,
        include_local_in_lite=config.gateway_lite_local_stack_enabled,
        local_worker_urls=worker_local_urls(config),
    )
    from pathlib import Path
    from tme3bot.application.fleet_reconciler import FleetReconciler
    from tme3bot.rclone_config_manager import RcloneConfigManager

    rclone_conf_path = Path(getattr(config, "rclone_config_path", "/data/.config/rclone.conf"))
    rclone_config_manager = RcloneConfigManager(rclone_conf_path)
    fleet_reconciler = FleetReconciler(
        worker_registry=registry,
        worker_dispatcher=dispatcher,
        profile_provisioner=profile_provisioner,
        profile_distribution_store=profile_distribution_store,
        profile_distribution_service=profile_distribution_service,
        rclone_config_path=rclone_conf_path,
        default_actor_user_id=int(getattr(config, "admin_user_id", 0) or 0),
    )

    context = BackendContext(
        config=config,
        control_plane=control_plane,
        auth=auth,
        profile_manager=profiles,
        storage_catalog=catalog,
        export_catalog=export_catalog,
        worker_registry=registry,
        utility_folders=folders,
        utility_settings=settings,
        label_store=labels,
        backup_coordinator=coordinator,
        bot=bot,
        worker_dispatcher=dispatcher,
        worker_health_monitor=worker_health_monitor,
        worker_restart_service=worker_restart_service,
        storage_maintenance=storage_maintenance,
        database_compaction_service=database_compaction_service,
        runtime_settings=runtime_settings,
        runtime_settings_store=runtime_settings_store,
        backup_scheduler=scheduler,
        profile_provisioner=profile_provisioner,
        profile_distribution_store=profile_distribution_store,
        profile_distribution_service=profile_distribution_service,
        fleet_reconciler=fleet_reconciler,
        device_auth=device_auth,
        source_repository=source_repository,
        operation_service=operation_service,
        queue_command_service=queue_command_service,
        queue_publisher=queue_publisher,
        local_profile_catalog=local_profile_catalog,
        profile_scan_store=profile_scan_store,
        runtime_readiness_store=runtime_readiness_store,
        activity_journal=activity_journal,
        decrypt_history_store=decrypt_history_store,
        getlink_job_store=getlink_job_store,
        getlink_runner=getlink_runner,
        pikpak_service=pikpak_service,
        terabox_share_service=terabox_share_service,
        yandex_share_service=yandex_share_service,
        yandex_captcha_proxy=yandex_captcha_proxy,
        virtuavixen_session_store=virtuavixen_session_store,
        rclone_config_manager=rclone_config_manager,
    )
    return context, scheduler


def run_backend(config: AppConfig) -> None:
    context, scheduler = build_backend_context(config)
    try:
        scheduler.start()
        if config.gateway_mode == "lite" and context.worker_health_monitor is not None:
            context.worker_health_monitor.start()
        context.storage_maintenance.start()
        if context.profile_provisioner is not None:
            context.profile_provisioner.start()
        if context.profile_distribution_service is not None:
            context.profile_distribution_service.start()
        fleet_reconciler = getattr(context, "fleet_reconciler", None)
        if fleet_reconciler is not None:
            fleet_reconciler.start()
        if context.queue_publisher is not None:
            context.queue_publisher.start()
        # Provisioning and distribution perform synchronous recovery writes
        # against the gateway database during start(). Run VACUUM only after
        # those recovery phases have completed.
        if context.database_compaction_service is not None:
            context.database_compaction_service.start()
        uvicorn.run(
            create_backend_app(context),
            host=config.backend_bind_host,
            port=config.backend_port,
            log_level=config.log_level.lower(),
        )
    finally:
        getlink_runner = getattr(context, "getlink_runner", None)
        if getlink_runner is not None:
            getlink_runner.shutdown(wait=False)
        if context.database_compaction_service is not None:
            context.database_compaction_service.stop()
        if context.worker_health_monitor is not None:
            context.worker_health_monitor.stop()
        if context.profile_provisioner is not None:
            context.profile_provisioner.stop()
        if context.profile_distribution_service is not None:
            context.profile_distribution_service.stop()
        fleet_reconciler = getattr(context, "fleet_reconciler", None)
        if fleet_reconciler is not None:
            fleet_reconciler.stop()
        if context.queue_publisher is not None:
            context.queue_publisher.stop()


def run_queue(config: AppConfig) -> None:
    from redis import Redis
    from rq import Queue, Worker
    from rq.serializers import JSONSerializer

    from tme3bot.infrastructure.queue_transport import QUEUE_NAME

    connection = Redis.from_url(
        config.redis_url,
        socket_connect_timeout=5,
        socket_timeout=10,
        health_check_interval=30,
    )
    connection.ping()
    queue = Queue(QUEUE_NAME, connection=connection, serializer=JSONSerializer)
    worker = Worker(
        [queue],
        connection=connection,
        serializer=JSONSerializer,
        name=f"backend-queue-{os.getpid()}",
    )
    LOGGER.info("Backend queue runner started.")
    worker.work(with_scheduler=True, logging_level=config.log_level.upper())


def run_worker(config: AppConfig) -> None:
    from dataclasses import replace
    from tme3bot.worker.gateway_origin import GatewayOrigin

    origin = GatewayOrigin(config.database_root / "gateway-origin.json", config.backend_api_url)
    config = replace(config, backend_origin_provider=origin.get)
    profiles = ProfileManager(config)
    publisher = WorkerEventPublisher(
        config.live_backend_origin, config.backend_internal_token
    )
    executor = WorkerJobExecutor(config, profiles, publisher)
    executor.start()
    uvicorn.run(
        create_worker_app(WorkerContext(config, executor, origin)),
        host=config.worker_bind_host,
        port=config.worker_port,
        log_level=config.log_level.lower(),
    )
