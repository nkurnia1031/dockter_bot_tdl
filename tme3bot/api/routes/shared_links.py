"""Gateway API routes for persistent Shared Link Map (> 6 GiB and manual entries)."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends
from pydantic import BaseModel, Field

from tme3bot.api.routes.pikpak import (
    _dispatch_worker_pikpak,
    _require_worker,
    _service as _pikpak_service,
    _terabox_service,
    _yandex_service,
)
from tme3bot.application.pikpak_jobs import (
    submit_pikpak_share_import_download_job,
    submit_terabox_share_download_job,
    submit_yandex_share_download_job,
    validate_pikpak_workspace_directory,
)
from tme3bot.application.shared_links import (
    is_folder_item,
    item_count,
    item_size,
    scan_share_manifest,
    seed_shared_link_statuses_from_history,
    sync_shared_link_statuses,
)
from tme3bot.domain.models import DomainError
from tme3bot.infrastructure.http_client import JsonHttpError
from tme3bot.infrastructure.shared_links_store import (
    CLOUD_PROVIDERS,
    SHARED_LINK_THRESHOLD_BYTES,
    VALID_PROVIDERS,
)

LOGGER = logging.getLogger(__name__)
ACTIVE_STATUSES = frozenset({"queued", "running"})
RETRYABLE_STATUSES = frozenset({"failed", "cancelled"})


class SharedLinkFileInput(BaseModel):
    file_key: str = Field(default="", max_length=256)
    file_name: str = Field(min_length=1, max_length=300)
    relative_path: str = Field(default="", max_length=500)
    kind: str = Field(default="file", max_length=32)
    size_bytes: int | None = Field(default=None, ge=0)
    item_count: int = Field(default=0, ge=0)
    status: str = Field(default="pending", max_length=32)


class SharedLinkSaveRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=32)
    url: str = Field(min_length=1, max_length=4096)
    share_id: str = Field(default="", max_length=256)
    title: str = Field(default="", max_length=240)
    pass_code: str = Field(default="", max_length=128)
    pass_code_token: str = Field(default="", max_length=1024)
    total_bytes: int = Field(default=0, ge=0)
    size_complete: bool = True
    last_worker: str = Field(default="", max_length=64)
    last_directory: str = Field(default="", max_length=512)
    last_route: str = Field(default="non", max_length=16)
    account_id: str = Field(default="", max_length=128)
    files: list[SharedLinkFileInput] = Field(default_factory=list, max_length=2000)


class SharedLinkRetryRequest(BaseModel):
    worker: str = Field(default="", max_length=64)
    directory: str = Field(default="", max_length=512)
    route: str = Field(default="", max_length=16)
    account_id: str = Field(default="", max_length=128)
    file_keys: list[str] | None = Field(default=None, max_length=500)
    include_share_root: bool = False


class SharedLinkBrowseRequest(BaseModel):
    folder_key: str = Field(default="", max_length=256)
    folder_path: str = Field(default="", max_length=500)


def _job_store(context):
    return getattr(getattr(context, "control_plane", None), "jobs", None)


def _store(context):
    store = getattr(context, "shared_link_store", None)
    if store is None:
        raise DomainError(
            "SHARED_LINKS_UNAVAILABLE",
            "Daftar Shared Link belum tersedia.",
            status_code=503,
        )
    return store


def _validate_http_url(raw_url: str) -> str:
    clean = str(raw_url or "").strip()
    try:
        parts = urlsplit(clean)
    except ValueError as exc:
        raise DomainError("SHARED_LINK_URL_INVALID", "URL shared link tidak valid.", status_code=422) from exc
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise DomainError(
            "SHARED_LINK_URL_INVALID",
            "URL shared link harus berupa tautan http/https yang valid.",
            status_code=422,
        )
    return clean


def _build_cloud_selections(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": file_row["file_key"],
            "kind": "drive#folder" if file_row.get("kind") == "folder" else "drive#file",
            "name": file_row["file_name"],
            "size": int(file_row["size_bytes"] or 0),
            "path": file_row.get("relative_path") or file_row["file_name"],
        }
        for file_row in targets
    ]


def _queued_updates(targets: list[dict[str, Any]], worker_name: str, batch_id: str) -> list[dict[str, Any]]:
    return [
        {
            "file_key": file_row["file_key"],
            "status": "queued",
            "worker": worker_name,
            "batch_id": batch_id,
            "error_message": "",
        }
        for file_row in targets
    ]


def _expand_cloud_manifest_if_needed(
    context,
    *,
    provider: str,
    url: str,
    pass_code: str,
    pass_code_token: str,
    fallback_files: list[dict[str, Any]],
    size_complete: bool,
) -> tuple[list[dict[str, Any]], int, bool, str]:
    total_fallback = sum(int(f["size_bytes"]) for f in fallback_files if f.get("size_bytes") is not None)
    if provider not in CLOUD_PROVIDERS or size_complete:
        return fallback_files, total_fallback, size_complete, pass_code_token
    try:
        if provider == "terabox":
            svc = _terabox_service(context)
            root = svc.inspect_share(url, pass_code=pass_code, parent_id="")
            fetch_folder = lambda fid: svc.inspect_share(url, pass_code=pass_code, parent_id=fid)
        elif provider == "yandex":
            svc = _yandex_service(context)
            root = svc.inspect_share(url, parent_id="")
            fetch_folder = lambda fid: svc.inspect_share(url, parent_id=fid)
        else:
            svc = _pikpak_service(context)
            root = svc.inspect_share(url, pass_code=pass_code, parent_id="", pass_code_token=pass_code_token)
            effective_tok = str(root.get("pass_code_token") or pass_code_token or "")
            fetch_folder = lambda fid: svc.inspect_share(
                url, pass_code=pass_code, parent_id=fid, pass_code_token=effective_tok
            )
        if bool(root.get("needs_pass_code")):
            return fallback_files, total_fallback, False, pass_code_token
        files, total_bytes, complete = scan_share_manifest(
            initial_items=root.get("items") or [],
            fetch_folder=fetch_folder,
            use_path_as_parent_id=provider in {"terabox", "yandex"},
        )
        return files or fallback_files, total_bytes or total_fallback, complete, str(
            root.get("pass_code_token") or pass_code_token or ""
        )
    except Exception as exc:
        LOGGER.warning("Manual share subfolder expansion skipped (provider=%s, error=%s)", provider, type(exc).__name__)
        return fallback_files, total_fallback, False, pass_code_token


def _fetch_aria2_tasks_for_worker(context, worker: str) -> dict[str, Any]:
    _require_worker(context, worker, require_enabled=False)
    dispatcher = getattr(context, "worker_dispatcher", None)
    call = getattr(dispatcher, "aria2_links_tasks", None) if dispatcher is not None else None
    if not callable(call):
        return {"items": []}
    result = call(worker)
    return result if isinstance(result, dict) else {"items": []}


def _dispatch_aria2_enqueue(context, worker: str, payload: dict[str, Any]) -> dict[str, Any]:
    _require_worker(context, worker, require_enabled=True)
    dispatcher = getattr(context, "worker_dispatcher", None)
    call = getattr(dispatcher, "aria2_links_enqueue", None) if dispatcher is not None else None
    if not callable(call):
        raise DomainError(
            "WORKER_UPDATE_REQUIRED",
            "Worker belum mendukung AriaNg Links.",
            status_code=409,
        )
    try:
        result = call(worker, payload)
    except JsonHttpError as exc:
        if exc.status in {400, 404, 409, 422}:
            detail = exc.payload.get("error") if isinstance(exc.payload, dict) else None
            if not isinstance(detail, dict):
                detail = exc.payload.get("detail") if isinstance(exc.payload, dict) else None
            code = detail.get("code") if isinstance(detail, dict) else None
            message = detail.get("message") if isinstance(detail, dict) else None
            raise DomainError(
                str(code or "ARIA2_LINK_REQUEST_INVALID"),
                str(message or "Worker menolak permintaan unduh ulang Links.")[:240],
                status_code=exc.status,
            ) from None
        raise DomainError(
            "ARIA2_WORKER_UNAVAILABLE",
            "Worker Aria2 Links tidak dapat dihubungi.",
            status_code=503,
        ) from None
    except Exception:
        raise DomainError(
            "ARIA2_WORKER_UNAVAILABLE",
            "Worker Aria2 Links tidak dapat dihubungi.",
            status_code=503,
        ) from None
    if not isinstance(result, dict):
        raise DomainError(
            "ARIA2_LINK_RESPONSE_INVALID",
            "Worker memberikan respons Links yang tidak valid.",
            status_code=502,
        )
    return result


def _resolve_pikpak_account_id(context, preferred: str) -> str:
    clean = str(preferred or "").strip()
    if clean:
        return clean
    svc = getattr(context, "pikpak_service", None)
    if svc is None:
        return ""
    try:
        active = svc.active_account_id() if hasattr(svc, "active_account_id") else None
        if active:
            return str(active).strip()
        accounts = svc.list_accounts() if hasattr(svc, "list_accounts") else []
        if isinstance(accounts, list) and accounts:
            return str(accounts[0].get("id") or "").strip()
    except Exception:
        return ""
    return ""


def register_shared_links(app, context, *, current_actor) -> None:
    @app.get("/api/v1/shared-links")
    def list_shared_links(actor=Depends(current_actor)):
        del actor
        return {
            "items": _store(context).list_links(),
            "threshold_bytes": SHARED_LINK_THRESHOLD_BYTES,
        }

    @app.post("/api/v1/shared-links", status_code=201)
    def save_shared_link(
        body: SharedLinkSaveRequest,
        actor=Depends(current_actor),
    ):
        del actor
        provider = str(body.provider or "").strip().lower()
        if provider not in VALID_PROVIDERS:
            raise DomainError(
                "SHARED_LINK_PROVIDER_INVALID",
                "Provider shared link tidak didukung.",
                status_code=422,
            )
        clean_url = _validate_http_url(body.url)
        clean_route = body.last_route if body.last_route in {"non", "tor"} else "non"
        initial_files = [f.model_dump() for f in body.files]
        files, scanned_bytes, size_complete, effective_token = _expand_cloud_manifest_if_needed(
            context,
            provider=provider,
            url=clean_url,
            pass_code=body.pass_code,
            pass_code_token=body.pass_code_token,
            fallback_files=initial_files,
            size_complete=body.size_complete,
        )
        total_bytes = max(int(body.total_bytes or 0), scanned_bytes)
        file_count = sum(1 for entry in files if entry.get("kind") != "folder")
        exceeds_6gb = total_bytes > SHARED_LINK_THRESHOLD_BYTES
        saved = _store(context).upsert_link(
            provider=provider,
            url=clean_url,
            share_id=body.share_id,
            title=body.title,
            pass_code=body.pass_code,
            pass_code_token=effective_token,
            total_bytes=total_bytes,
            total_files=file_count,
            size_complete=size_complete,
            estimated_exceeds_6gb=exceeds_6gb,
            saved_reason="auto_over_6gb" if exceeds_6gb else "manual",
            last_worker=body.last_worker,
            last_directory=body.last_directory,
            last_route=clean_route,
            account_id=body.account_id,
            files=files,
        )
        job_store = _job_store(context)
        if job_store is not None:
            seeded = seed_shared_link_statuses_from_history(_store(context), job_store, saved["link_id"])
            if seeded is not None:
                saved = seeded
        return {"item": saved}

    @app.get("/api/v1/shared-links/{link_id}")
    def get_shared_link(
        link_id: str,
        sync: bool = False,
        seed_history: bool = True,
        actor=Depends(current_actor),
    ):
        del actor
        store = _store(context)
        job_store = _job_store(context)
        if seed_history and job_store is not None:
            seed_shared_link_statuses_from_history(store, job_store, link_id)
        if sync:
            detail = sync_shared_link_statuses(
                store,
                link_id,
                fetch_pikpak_tasks=lambda worker, batch_id: _dispatch_worker_pikpak(
                    context,
                    worker,
                    "aria2_pikpak_tasks",
                    *((batch_id,) if batch_id else ()),
                    require_enabled=False,
                ),
                fetch_aria2_tasks=lambda worker: _fetch_aria2_tasks_for_worker(context, worker),
            )
        else:
            detail = store.get_link(link_id)
        if detail is None:
            raise DomainError(
                "SHARED_LINK_NOT_FOUND",
                "Entry shared link tidak ditemukan.",
                status_code=404,
            )
        return {"item": detail}

    @app.post("/api/v1/shared-links/{link_id}/browse")
    def browse_shared_link_folder(
        link_id: str,
        body: SharedLinkBrowseRequest,
        actor=Depends(current_actor),
    ):
        del actor
        store = _store(context)
        detail = store.get_link(link_id)
        if detail is None:
            raise DomainError(
                "SHARED_LINK_NOT_FOUND",
                "Entry shared link tidak ditemukan.",
                status_code=404,
            )
        provider = str(detail["provider"])
        if provider not in CLOUD_PROVIDERS:
            return {"item": detail}
        secrets = store.get_link_secrets(link_id)
        if not secrets or not secrets.get("url"):
            raise DomainError(
                "SHARED_LINK_SECRET_MISSING",
                "URL sumber terenkripsi tidak tersedia untuk memuat folder.",
                status_code=400,
            )
        folder_key = str(body.folder_key or "").strip()
        folder_path = str(body.folder_path or "").strip().strip("/")
        existing_row = (
            next(
                (f for f in (detail.get("files") or []) if f["file_key"] == folder_key),
                None,
            )
            if folder_key
            else (
                next(
                    (
                        f
                        for f in (detail.get("files") or [])
                        if f.get("kind") == "folder"
                        and str(f.get("relative_path") or f.get("file_name") or "").strip().strip("/") == folder_path
                    ),
                    None,
                )
                if folder_path
                else None
            )
        )
        if not folder_key and existing_row is not None:
            folder_key = str(existing_row.get("file_key") or "").strip()
        if not folder_path and existing_row:
            folder_path = str(existing_row.get("relative_path") or existing_row.get("file_name") or "").strip().strip("/")

        # TeraBox & Yandex expect the upstream folder path (e.g. '/Folder/Sub') as parent_id, while PikPak expects folder_key.
        if provider in {"terabox", "yandex"}:
            raw_parent = (
                str(existing_row.get("relative_path") or "").strip()
                if existing_row is not None
                else ""
            ) or folder_path
            upstream_parent = f"/{raw_parent.lstrip('/')}" if raw_parent else ""
        else:
            upstream_parent = folder_key
            if not upstream_parent:
                folder_path = ""

        new_token = secrets.get("pass_code_token") or ""
        if provider == "terabox":
            res = _terabox_service(context).inspect_share(
                secrets["url"],
                pass_code=secrets.get("pass_code") or "",
                parent_id=upstream_parent,
            )
        elif provider == "yandex":
            res = _yandex_service(context).inspect_share(
                secrets["url"],
                parent_id=upstream_parent,
            )
        else:
            svc = _pikpak_service(context)
            try:
                res = svc.inspect_share(
                    secrets["url"],
                    pass_code=secrets.get("pass_code") or "",
                    parent_id=upstream_parent,
                    pass_code_token=new_token,
                )
            except DomainError as exc:
                if exc.status_code not in {400, 401, 403, 422}:
                    raise
                root = svc.inspect_share(
                    secrets["url"],
                    pass_code=secrets.get("pass_code") or "",
                    parent_id="",
                )
                new_token = str(root.get("pass_code_token") or new_token).strip()
                res = svc.inspect_share(
                    secrets["url"],
                    pass_code=secrets.get("pass_code") or "",
                    parent_id=upstream_parent,
                    pass_code_token=new_token,
                )
            new_token = str(res.get("pass_code_token") or new_token).strip()

        discovered: list[dict[str, Any]] = []
        if existing_row is not None:
            discovered.append(
                {
                    "file_key": folder_key,
                    "file_name": existing_row["file_name"],
                    "relative_path": existing_row.get("relative_path") or folder_path or existing_row["file_name"],
                    "kind": "folder",
                    "size_bytes": existing_row.get("size_bytes"),
                    "item_count": int(existing_row.get("item_count") or 0),
                    "status": existing_row.get("status") or "pending",
                    "task_ref": "scanned",
                }
            )
        for item in (res.get("items") or []):
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or item.get("item_id") or "").strip()
            name = str(item.get("name") or item.get("file_name") or item_id).strip()
            if not name:
                continue
            upstream_path = str(item.get("path") or "").strip()
            rel_path = upstream_path or (f"{folder_path}/{name}" if folder_path else name)
            size_val = item_size(item)
            if is_folder_item(item):
                discovered.append(
                    {
                        "file_key": item_id or rel_path,
                        "file_name": name,
                        "relative_path": rel_path,
                        "kind": "folder",
                        "size_bytes": size_val,
                        "item_count": item_count(item),
                        "status": "pending",
                        "task_ref": "",
                    }
                )
            else:
                discovered.append(
                    {
                        "file_key": item_id or rel_path,
                        "file_name": name,
                        "relative_path": rel_path,
                        "kind": "file",
                        "size_bytes": size_val,
                        "status": "pending",
                    }
                )

        store.upsert_link(
            provider=provider,
            url=secrets["url"],
            share_id=str(detail.get("share_id") or ""),
            pass_code=secrets.get("pass_code") or "",
            pass_code_token=new_token,
            size_complete=bool(detail.get("size_complete")),
            saved_reason=str(detail.get("saved_reason") or "manual"),
            files=discovered,
        )
        job_store = _job_store(context)
        if job_store is not None:
            seed_shared_link_statuses_from_history(store, job_store, link_id)
        updated = store.get_link(link_id)
        return {"item": updated}

    @app.delete("/api/v1/shared-links/{link_id}")
    def delete_shared_link(
        link_id: str,
        actor=Depends(current_actor),
    ):
        del actor
        deleted = _store(context).delete_link(link_id)
        if not deleted:
            raise DomainError(
                "SHARED_LINK_NOT_FOUND",
                "Entry shared link tidak ditemukan.",
                status_code=404,
            )
        return {"deleted": True, "link_id": link_id}

    @app.post("/api/v1/shared-links/{link_id}/retry", status_code=202)
    def retry_shared_link(
        link_id: str,
        body: SharedLinkRetryRequest,
        actor=Depends(current_actor),
    ):
        store = _store(context)
        detail = store.get_link(link_id)
        if detail is None:
            raise DomainError(
                "SHARED_LINK_NOT_FOUND",
                "Entry shared link tidak ditemukan.",
                status_code=404,
            )
        provider = str(detail["provider"])
        worker_name = str(body.worker or detail.get("last_worker") or "").strip()
        if not worker_name:
            raise DomainError(
                "SHARED_LINK_WORKER_REQUIRED",
                "Pilih worker tujuan terlebih dahulu.",
                status_code=422,
            )
        _require_worker(context, worker_name, require_enabled=True)

        raw_directory = str(body.directory or detail.get("last_directory") or "").strip()
        if not raw_directory:
            raise DomainError(
                "SHARED_LINK_DIRECTORY_REQUIRED",
                "Folder tujuan wajib diisi.",
                status_code=422,
            )
        clean_dir = validate_pikpak_workspace_directory(raw_directory)

        route = str(body.route or detail.get("last_route") or "non").strip().lower()
        if route not in {"non", "tor"}:
            raise DomainError(
                "SHARED_LINK_ROUTE_INVALID",
                "Mode jaringan harus non atau tor.",
                status_code=422,
            )

        files = detail.get("files") or []
        if body.file_keys is not None:
            wanted = {str(k).strip() for k in body.file_keys if str(k).strip()}
            targets = [
                f for f in files if f["file_key"] in wanted and f["status"] not in ACTIVE_STATUSES
            ]
        else:
            targets = [
                f
                for f in files
                if f.get("kind") != "folder" and f["status"] in RETRYABLE_STATUSES
            ]

        if not targets:
            raise DomainError(
                "SHARED_LINK_NOTHING_TO_RETRY",
                "Tidak ada file gagal atau batal yang dapat diunduh ulang.",
                status_code=409,
            )

        secrets = store.get_link_secrets(link_id)
        if not secrets or not secrets.get("url"):
            raise DomainError(
                "SHARED_LINK_SECRET_MISSING",
                "URL sumber terenkripsi tidak tersedia untuk unduh ulang.",
                status_code=400,
            )

        batch_id = ""
        job_id = ""
        account_id = ""
        status_updates: list[dict[str, Any]] = []

        if provider == "pikpak":
            svc = _pikpak_service(context)
            account_id = _resolve_pikpak_account_id(context, body.account_id or detail.get("account_id") or "")
            if not account_id:
                raise DomainError(
                    "PIKPAK_ACCOUNT_REQUIRED",
                    "Pilih akun PikPak untuk mengunduh ulang share ini.",
                    status_code=400,
                )
            token_value = secrets.get("pass_code_token") or ""
            share_id = str(detail.get("share_id") or "").strip()

            def _refresh_pikpak_token() -> tuple[str, str]:
                inspected = svc.inspect_share(
                    secrets["url"],
                    pass_code=secrets.get("pass_code") or "",
                    parent_id="",
                )
                new_tok = str(inspected.get("pass_code_token") or "").strip()
                new_sid = str(inspected.get("share_id") or share_id).strip()
                if new_tok:
                    store.upsert_link(
                        provider="pikpak",
                        url=secrets["url"],
                        share_id=new_sid,
                        pass_code=secrets.get("pass_code") or "",
                        pass_code_token=new_tok,
                    )
                return new_sid, new_tok

            if not token_value or not share_id:
                share_id, token_value = _refresh_pikpak_token()
            try:
                res = submit_pikpak_share_import_download_job(
                    context,
                    actor=actor,
                    account_id=account_id,
                    worker_name=worker_name,
                    directory=clean_dir,
                    share_id=share_id,
                    pass_code_token=token_value,
                    file_ids=[f["file_key"] for f in targets],
                    selected_names=[f["file_name"] for f in targets],
                    dispatch_fn=_dispatch_worker_pikpak,
                    service=svc,
                )
            except DomainError as exc:
                if exc.status_code not in {400, 401, 403, 422}:
                    raise
                share_id, token_value = _refresh_pikpak_token()
                res = submit_pikpak_share_import_download_job(
                    context,
                    actor=actor,
                    account_id=account_id,
                    worker_name=worker_name,
                    directory=clean_dir,
                    share_id=share_id,
                    pass_code_token=token_value,
                    file_ids=[f["file_key"] for f in targets],
                    selected_names=[f["file_name"] for f in targets],
                    dispatch_fn=_dispatch_worker_pikpak,
                    service=svc,
                )
            batch_id = str(res.get("batch_id") or "")
            job_id = str(res.get("job_id") or "")
            status_updates = _queued_updates(targets, worker_name, batch_id)
        elif provider in {"terabox", "yandex"}:
            selections = _build_cloud_selections(targets)
            if provider == "terabox":
                res = submit_terabox_share_download_job(
                    context,
                    actor=actor,
                    share_id=str(detail.get("share_id") or ""),
                    share_url=secrets["url"],
                    pass_code=secrets.get("pass_code") or "",
                    selections=selections,
                    worker_name=worker_name,
                    directory=clean_dir,
                    include_share_root=bool(body.include_share_root),
                    dispatch_fn=_dispatch_worker_pikpak,
                    service=_terabox_service(context),
                )
            else:
                res = submit_yandex_share_download_job(
                    context,
                    actor=actor,
                    share_id=str(detail.get("share_id") or ""),
                    share_url=secrets["url"],
                    selections=selections,
                    worker_name=worker_name,
                    directory=clean_dir,
                    include_share_root=bool(body.include_share_root),
                    dispatch_fn=_dispatch_worker_pikpak,
                    service=_yandex_service(context),
                )
            batch_id = str(res.get("batch_id") or "")
            job_id = str(res.get("job_id") or "")
            status_updates = _queued_updates(targets, worker_name, batch_id)
        else:
            enqueue_res = _dispatch_aria2_enqueue(
                context,
                worker_name,
                {
                    "sources": [secrets["url"]],
                    "selections": {"0": [f["file_key"] for f in targets]},
                    "directory": clean_dir,
                    "route": route,
                    "resolver": provider,
                },
            )
            res_items = enqueue_res.get("items") if isinstance(enqueue_res, dict) else []
            by_item = {
                str(item.get("item_id") or ""): item
                for item in (res_items or [])
                if isinstance(item, dict) and item.get("item_id")
            }
            by_name = {
                str(item.get("file_name") or ""): item
                for item in (res_items or [])
                if isinstance(item, dict) and item.get("file_name")
            }
            for file_row in targets:
                match = by_item.get(file_row["file_key"]) or by_name.get(file_row["file_name"])
                if match and str(match.get("status") or "").lower() in {"failed", "skipped"}:
                    status_updates.append(
                        {
                            "file_key": file_row["file_key"],
                            "status": "failed",
                            "worker": worker_name,
                            "task_ref": str(match.get("gid") or ""),
                            "error_message": str(match.get("reason_code") or "RETRY_FAILED"),
                        }
                    )
                else:
                    status_updates.append(
                        {
                            "file_key": file_row["file_key"],
                            "status": "queued",
                            "worker": worker_name,
                            "task_ref": str((match or {}).get("gid") or ""),
                            "error_message": "",
                        }
                    )

        store.update_link_target(
            link_id,
            last_worker=worker_name,
            last_directory=clean_dir,
            last_route=route,
            last_batch_id=batch_id,
            account_id=account_id,
        )
        if status_updates:
            store.update_file_statuses(link_id, status_updates)

        return {
            "accepted": True,
            "link_id": link_id,
            "provider": provider,
            "worker": worker_name,
            "directory": clean_dir,
            "route": route,
            "batch_id": batch_id,
            "job_id": job_id,
            "count": len(targets),
            "retried_file_keys": [f["file_key"] for f in targets],
        }
