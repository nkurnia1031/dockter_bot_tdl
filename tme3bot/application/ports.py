from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Protocol

from tme3bot.domain.models import Job, JobEvent
from tme3bot.domain.operations import Operation, OperationStatus


class JobRepository(Protocol):
    def create(self, job: Job) -> Job: ...

    def get(self, job_id: str) -> Job | None: ...

    def reset_for_retry(self, job_id: str, payload: dict[str, Any]) -> Job: ...

    def pikpak_share_selections(self, share_id: str) -> list[tuple[str, dict[str, Any]]]: ...

    def list(
        self,
        *,
        actor_user_id: int | None = None,
        profile: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        worker: str | None = None,
        quick_mode: bool | None = None,
        archived: bool | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> list[Job]: ...

    def count(
        self,
        *,
        profile: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        worker: str | None = None,
        quick_mode: bool | None = None,
        archived: bool | None = None,
    ) -> int: ...

    def command_payload(self, job_id: str) -> dict[str, Any] | None: ...

    def begin_queued_worker_dispatch(
        self,
        job_id: str,
        *,
        attempt: int | None = None,
        command_id: str | None = None,
        operation_id: str | None = None,
    ) -> str: ...

    def request_queued_cancellation(self, job_id: str) -> str: ...

    def advance_durable_attempt(
        self, job_id: str, attempt: int, payload: dict[str, Any]
    ) -> str: ...

    def dispatch_cancel_requests(self, limit: int = 500) -> list[tuple[Job, int]]: ...

    def acknowledge_dispatch_cancellation(self, job_id: str, attempt: int) -> bool: ...

    def try_acquire_execution(self, job_id: str) -> dict[str, Any]: ...

    def set_queue_info(self, job_id: str, position: int, reason: str | None) -> None: ...

    def monitor_metrics(
        self,
        *,
        profile: str | None = None,
        worker: str | None = None,
        now=None,
    ) -> dict[str, Any]: ...

    def release_execution(self, job_id: str) -> None: ...

    def replace_execution_resources(
        self, job_id: str, resource_keys: set[str] | list[str] | tuple[str, ...]
    ) -> bool: ...

    def append_event(self, event: JobEvent) -> tuple[Job, bool]: ...

    def update_progress_snapshot(self, event: JobEvent) -> tuple[Job, bool]: ...

    def update_progress_metadata(
        self,
        job_id: str,
        updates: dict[str, Any],
        *,
        remove_keys: tuple[str, ...] = (),
    ) -> tuple[Job, bool]: ...

    def update_result(self, job_id: str, result: dict[str, Any]) -> Job: ...

    def complete_storage_upload_reconciliation(
        self, job_id: str, result: dict[str, Any], *, progress: dict[str, Any]
    ) -> Job: ...

    def record_late_worker_event(
        self, job_id: str, event: dict[str, Any]
    ) -> tuple[Job, bool]: ...

    def late_worker_events(
        self, job_id: str, *, event_type: str | None = None
    ) -> list[dict[str, Any]]: ...

    def events(self, job_id: str, *, after_sequence: int = 0) -> list[JobEvent]: ...

    def has_active(self, profile: str) -> bool: ...

    def create_telegram_notification(
        self,
        job_id: str,
        telegram_user_id: int,
        telegram_chat_id: int,
        profile: str,
    ) -> dict[str, Any]: ...

    def pending_telegram_notifications(self, limit: int = 100) -> list[dict[str, Any]]: ...

    def update_telegram_notification(
        self, notification_id: int, values: dict[str, Any]
    ) -> dict[str, Any] | None: ...


class OperationRepository(Protocol):
    def find_idempotent(self, actor_user_id: int, action: str, key_sha256: str, payload_sha256: str) -> Operation | None: ...

    def create_submission(self, operation: Operation, **values) -> tuple[Operation, bool]: ...

    def get_for_actor(self, operation_id: str, actor_user_id: int) -> Operation | None: ...

    def list_for_actor(self, actor_user_id: int, *, status: str | None, offset: int, limit: int) -> tuple[list[Operation], bool]: ...

    def apply_action(self, **values) -> tuple[Operation, bool]: ...

    def set_visibility(self, **values) -> tuple[Operation, bool]: ...

    def get_by_job_id(self, job_id: str) -> Operation | None: ...

    def transition_from_job(self, operation_id: str, *, expected_revision: int, status: OperationStatus, phase: str, safe_progress: dict[str, Any]) -> Operation | None: ...


class WorkerDispatcher(Protocol):
    def dispatch(self, worker: str, payload: dict[str, Any]) -> dict[str, Any]: ...

    def dispatch_command(self, worker: str, envelope: dict[str, Any]) -> dict[str, Any]: ...

    def job_progress_snapshots(
        self, worker: str, job_ids: list[str]
    ) -> list[dict[str, Any]]: ...

    def cancel(self, worker: str, job_id: str) -> bool: ...

    def worker_settings(self, worker: str) -> dict[str, Any]: ...

    def update_worker_settings(
        self, worker: str, payload: dict[str, Any]
    ) -> dict[str, Any]: ...

    def quickmode_scan(self, worker: str) -> dict[str, Any]: ...

    def request_worker_upgrade(
        self, worker: str, target_tag: str, *, force: bool = False
    ) -> dict[str, Any]: ...

    def sync_worker_rclone_config(
        self, worker: str, content_b64: str, sha256: str
    ) -> dict[str, Any]: ...

    def rclone_storage_remotes(self, worker: str) -> dict[str, Any]: ...

    def rclone_storage_browse(
        self, worker: str, rclone_destination: str, *, path: str = "", q: str = "",
        sort: str = "name", order: str = "asc", limit: int = 100, offset: int = 0,
    ) -> dict[str, Any]: ...

    def rclone_storage_folder_summaries(
        self, worker: str, rclone_destination: str, *, path: str = "",
    ) -> dict[str, Any]: ...

    def rclone_storage_mutate(
        self, worker: str, rclone_destination: str, *, action: str, path: str, name: str,
    ) -> dict[str, Any]: ...

    def rclone_storage_trash(
        self, worker: str, rclone_destination: str, *, limit: int = 100, offset: int = 0,
    ) -> dict[str, Any]: ...

    def public_download_links(self, worker: str) -> dict[str, Any]: ...

    def aria2_recovery_settings(self, worker: str) -> dict[str, Any]: ...

    def update_aria2_recovery_settings(
        self, worker: str, payload: dict[str, Any]
    ) -> dict[str, Any]: ...

    def aria2_rpc_with_cookie(
        self, worker: str, request_payload: dict[str, Any], cookie_file: bytes
    ) -> dict[str, Any]: ...

    def revoke_public_download_link(self, worker: str, link_id: str) -> dict[str, Any]: ...

    def storage_move_cleanup(
        self, worker: str, source_job_id: str, folder_path: str, relative_path: str,
    ) -> dict[str, Any]: ...


class ActorResolver(Protocol):
    def resolve(self, telegram_user_id: int): ...


class ProfileStateStore(Protocol):
    """Profile-scoped source state used by export and metadata endpoints."""

    def load(self) -> Any: ...

    def get_source(self, chat_ref: str) -> Any | None: ...

    def list_sources(self) -> list[tuple[str, Any]]: ...

    def upsert_source(
        self,
        chat_ref: str,
        label: str | None,
        last_id: int,
        warmup_url: str | None = None,
        warmup_done: bool | None = None,
    ) -> Any: ...

    def mark_warmup_done(self, chat_ref: str) -> None: ...

    def delete_source(self, chat_ref: str) -> bool: ...

    def delete_sources(self, chat_refs: Iterable[str]) -> list[str]: ...


class SourceRepository(Protocol):
    """Backend-owned source records with atomic revision-checked commits."""

    def is_enabled(self) -> bool: ...

    def set_enabled(self, enabled: bool) -> None: ...

    def get_source(self, profile: str, chat_ref: str) -> Any | None: ...

    def list_sources(self, profile: str) -> list[tuple[str, Any]]: ...

    def upsert_source(
        self,
        profile: str,
        chat_ref: str,
        label: str | None,
        last_id: int,
        warmup_url: str | None = None,
        warmup_done: bool | None = None,
    ) -> Any: ...

    def commit_source(
        self,
        profile: str,
        chat_ref: str,
        source: Any,
        *,
        expected_revision: int,
        peer_type: str | None = None,
        peer_id: str | None = None,
    ) -> Any: ...

    def mark_warmup_done(self, profile: str, chat_ref: str) -> None: ...

    def delete_sources(self, profile: str, chat_refs: Iterable[str]) -> list[str]: ...


class StorageDelivery(Protocol):
    def deliver(self, item: Any, telegram_user_id: int) -> dict[str, Any]: ...
