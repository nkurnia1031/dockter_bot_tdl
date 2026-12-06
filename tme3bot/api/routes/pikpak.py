from __future__ import annotations

from typing import Any

from fastapi import Body, Depends

from tme3bot.api.schemas import (
    PikpakAccountCreateRequest,
    PikpakAccountRenameRequest,
    PikpakAccountTokenReplaceRequest,
    PikpakDownloadCreateRequest,
)
from tme3bot.domain.models import DomainError
from tme3bot.infrastructure.http_client import JsonHttpError
from tme3bot.pikpak import PIKPAK_TASK_ACTIONS


def _service(context):
    service = getattr(context, "pikpak_service", None)
    if service is None:
        raise DomainError(
            "PIKPAK_UNAVAILABLE",
            "Layanan akun PikPak belum tersedia.",
            status_code=503,
        )
    return service


def _require_worker(context, worker: str, *, require_enabled: bool = True) -> dict:
    registry = getattr(context, "worker_registry", None)
    record = registry.get(worker) if registry is not None else None
    if record is None:
        raise DomainError("WORKER_NOT_FOUND", "Worker tidak ditemukan.", status_code=404)
    if require_enabled and not bool(record.get("enabled", True)):
        raise DomainError("WORKER_DISABLED", "Worker sedang nonaktif.", status_code=409)
    return record


def _dispatch_worker_pikpak(context, worker: str, method_name: str, *args, require_enabled: bool = True):
    _require_worker(context, worker, require_enabled=require_enabled)
    dispatcher = getattr(context, "worker_dispatcher", None)
    call = getattr(dispatcher, method_name, None) if dispatcher is not None else None
    if not callable(call):
        raise DomainError(
            "WORKER_UPDATE_REQUIRED",
            "Worker belum mendukung Unduhan PikPak.",
            status_code=409,
        )
    try:
        result = call(worker, *args)
    except JsonHttpError as exc:
        if exc.status in {400, 404, 409, 422}:
            detail = exc.payload.get("error") if isinstance(exc.payload, dict) else None
            if not isinstance(detail, dict):
                detail = exc.payload.get("detail") if isinstance(exc.payload, dict) else None
            code = detail.get("code") if isinstance(detail, dict) else None
            message = detail.get("message") if isinstance(detail, dict) else None
            raise DomainError(
                str(code or "PIKPAK_DOWNLOAD_INVALID"),
                str(message or "Worker menolak permintaan Unduhan PikPak.")[:240],
                status_code=exc.status,
            ) from None
        raise DomainError(
            "ARIA2_WORKER_UNAVAILABLE",
            "Worker Unduhan PikPak tidak dapat dihubungi.",
            status_code=503,
        ) from None
    except Exception:
        raise DomainError(
            "ARIA2_WORKER_UNAVAILABLE",
            "Worker Unduhan PikPak tidak dapat dihubungi.",
            status_code=503,
        ) from None
    if not isinstance(result, dict):
        raise DomainError(
            "PIKPAK_DOWNLOAD_RESPONSE_INVALID",
            "Worker memberikan respons Unduhan PikPak yang tidak valid.",
            status_code=502,
        )
    return result


def register_pikpak(app, context, *, current_actor, require_internal=None) -> None:
    @app.get("/api/v1/pikpak/accounts")
    def list_pikpak_accounts(actor=Depends(current_actor)):
        del actor
        service = _service(context)
        return {
            "items": service.list_accounts(),
            "active_account_id": service.active_account_id(),
        }

    @app.post("/api/v1/pikpak/accounts", status_code=201)
    def add_pikpak_account(
        body: PikpakAccountCreateRequest,
        actor=Depends(current_actor),
    ):
        del actor
        service = _service(context)
        item = service.add_account(body.token, body.label)
        return {"item": item, "active_account_id": service.active_account_id()}

    @app.post("/api/v1/pikpak/accounts/{account_id}/activate")
    def activate_pikpak_account(account_id: str, actor=Depends(current_actor)):
        del actor
        service = _service(context)
        item = service.activate_account(account_id)
        return {"item": item, "active_account_id": service.active_account_id()}

    @app.patch("/api/v1/pikpak/accounts/{account_id}")
    def rename_pikpak_account(
        account_id: str,
        body: PikpakAccountRenameRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return {"item": _service(context).rename_account(account_id, body.label)}

    @app.put("/api/v1/pikpak/accounts/{account_id}/token")
    def replace_pikpak_account_token(
        account_id: str,
        body: PikpakAccountTokenReplaceRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return {"item": _service(context).replace_token(account_id, body.token)}

    @app.delete("/api/v1/pikpak/accounts/{account_id}")
    def delete_pikpak_account(account_id: str, actor=Depends(current_actor)):
        del actor
        return _service(context).delete_account(account_id)

    @app.get("/api/v1/pikpak/accounts/{account_id}/files")
    def list_pikpak_files(
        account_id: str,
        parent_id: str = "",
        actor=Depends(current_actor),
    ):
        del actor
        return _service(context).list_files(account_id, parent_id=parent_id)

    @app.post("/api/v1/pikpak/accounts/{account_id}/downloads")
    def start_pikpak_downloads(
        account_id: str,
        body: PikpakDownloadCreateRequest,
        actor=Depends(current_actor),
    ):
        del actor
        worker_name = str(body.worker).strip()
        _require_worker(context, worker_name, require_enabled=True)
        manifest = _service(context).build_download_manifest(
            account_id,
            [
                {
                    "id": item.id,
                    "kind": item.kind,
                    "name": item.name,
                    "size": item.size,
                }
                for item in body.items
            ],
        )
        worker_result = _dispatch_worker_pikpak(
            context,
            worker_name,
            "aria2_pikpak_enqueue",
            {
                "account_id": manifest["account_id"],
                "directory": str(body.directory).strip(),
                "items": manifest["items"],
                "empty_dirs": manifest["empty_dirs"],
            },
            require_enabled=True,
        )
        return {
            "worker": worker_name,
            "account_id": manifest["account_id"],
            "batch_id": worker_result.get("batch_id") or "",
            "items": worker_result.get("items") or [],
            "created_dirs": worker_result.get("created_dirs") or [],
        }

    @app.get("/api/v1/pikpak/workers/{name}/batches")
    def list_pikpak_worker_batches(name: str, actor=Depends(current_actor)):
        del actor
        return _dispatch_worker_pikpak(
            context,
            name,
            "aria2_pikpak_batches",
            require_enabled=False,
        )

    @app.get("/api/v1/pikpak/workers/{name}/tasks")
    def list_pikpak_worker_tasks(
        name: str,
        batch_id: str | None = None,
        actor=Depends(current_actor),
    ):
        del actor
        args = (batch_id,) if batch_id else ()
        return _dispatch_worker_pikpak(
            context,
            name,
            "aria2_pikpak_tasks",
            *args,
            require_enabled=False,
        )

    @app.post("/api/v1/pikpak/workers/{name}/batches/{action}")
    def control_pikpak_worker_batch(
        name: str,
        action: str,
        body: dict[str, Any] = Body(...),
        actor=Depends(current_actor),
    ):
        del actor
        if action not in PIKPAK_TASK_ACTIONS:
            raise DomainError(
                "PIKPAK_TASK_ACTION_INVALID",
                "Aksi batch PikPak tidak dikenal.",
                status_code=404,
            )
        batch_id = str((body or {}).get("batch_id") or "").strip()
        return _dispatch_worker_pikpak(
            context,
            name,
            "aria2_pikpak_batch_control",
            batch_id,
            action,
            require_enabled=False,
        )

    @app.post("/api/v1/pikpak/workers/{name}/tasks/{task_key}/{action}")
    def control_pikpak_worker_task(
        name: str,
        task_key: str,
        action: str,
        actor=Depends(current_actor),
    ):
        del actor
        if action not in PIKPAK_TASK_ACTIONS:
            raise DomainError(
                "PIKPAK_TASK_ACTION_INVALID",
                "Aksi task PikPak tidak dikenal.",
                status_code=404,
            )
        return _dispatch_worker_pikpak(
            context,
            name,
            "aria2_pikpak_task_control",
            task_key,
            action,
            require_enabled=False,
        )

    if require_internal is not None:
        @app.post(
            "/internal/v1/pikpak/accounts/{account_id}/files/{file_id}/link",
            include_in_schema=False,
            dependencies=[Depends(require_internal)],
        )
        def internal_mint_pikpak_download_link(account_id: str, file_id: str):
            return _service(context).mint_download_link(account_id, file_id)
