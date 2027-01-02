from __future__ import annotations

from typing import Any

from fastapi import Body, Depends, Request
from fastapi.responses import Response

from tme3bot.api.schemas import (
    InternalPikpakTrashRequest,
    PikpakAccountCreateRequest,
    PikpakAccountRenameRequest,
    PikpakAccountTokenReplaceRequest,
    PikpakDownloadCreateRequest,
    PikpakFileMoveRequest,
    PikpakFileRenameRequest,
    PikpakFileTrashRequest,
    PikpakFolderCreateRequest,
    PikpakShareImportRequest,
    PikpakShareInspectRequest,
    TeraBoxSessionRequest,
    TeraBoxShareDownloadRequest,
    YandexCaptchaStartRequest,
    YandexSessionRequest,
    YandexShareDownloadRequest,
)
from tme3bot.application.pikpak_jobs import (
    control_pikpak_job,
    retry_pikpak_download_job,
    share_import_status,
    submit_pikpak_download_job,
    submit_pikpak_share_import_download_job,
    submit_terabox_share_download_job,
    submit_yandex_share_download_job,
    sync_pikpak_worker_batches,
)
from tme3bot.domain.models import DomainError
from tme3bot.infrastructure.http_client import JsonHttpError
from tme3bot.pikpak import PIKPAK_TASK_ACTIONS
from tme3bot.terabox import detect_share_provider


def _service(context):
    service = getattr(context, "pikpak_service", None)
    if service is None:
        raise DomainError(
            "PIKPAK_UNAVAILABLE",
            "Layanan akun PikPak belum tersedia.",
            status_code=503,
        )
    return service


def _terabox_service(context):
    service = getattr(context, "terabox_share_service", None)
    if service is None:
        raise DomainError(
            "TERABOX_UNAVAILABLE",
            "Layanan TeraBox belum tersedia.",
            status_code=503,
        )
    return service


def _yandex_service(context):
    service = getattr(context, "yandex_share_service", None)
    if service is None:
        raise DomainError(
            "YANDEX_UNAVAILABLE",
            "Layanan Yandex Disk belum tersedia.",
            status_code=503,
        )
    return service


def _yandex_captcha_proxy(context):
    proxy = getattr(context, "yandex_captcha_proxy", None)
    if proxy is None:
        raise DomainError(
            "YANDEX_UNAVAILABLE",
            "Proxy captcha Yandex Disk belum tersedia.",
            status_code=503,
        )
    return proxy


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
        error = DomainError(
            "ARIA2_WORKER_UNAVAILABLE",
            "Worker Unduhan PikPak tidak dapat dihubungi.",
            status_code=503,
        )
        # Keep this cleanup hint on the exception object; `details` is part
        # of the public API error response.
        error.dispatch_rejected = 400 <= exc.status < 500
        raise error from None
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
    @app.get("/api/v1/pikpak/terabox/session")
    def get_terabox_session(actor=Depends(current_actor)):
        del actor
        return _terabox_service(context).session_status()

    def _sync_terabox_rclone_remote(cookie: str | None) -> dict | None:
        import logging
        from pathlib import Path
        from tme3bot.rclone_config_manager import RcloneConfigManager, sync_rclone_fleet

        logger = logging.getLogger(__name__)
        manager = getattr(context, "rclone_config_manager", None)
        if manager is None:
            manager = RcloneConfigManager(
                Path(getattr(context.config, "rclone_config_path", "/data/.config/rclone.conf"))
            )
            try:
                context.rclone_config_manager = manager
            except Exception:
                pass
        try:
            manager.sync_managed_terabox(cookie)
        except Exception:
            logger.warning("Failed to sync managed [terabox] section in rclone.conf", exc_info=True)
            return None
        return sync_rclone_fleet(context, secrets=manager.secret_values())

    @app.put("/api/v1/pikpak/terabox/session")
    def save_terabox_session(
        body: TeraBoxSessionRequest,
        actor=Depends(current_actor),
    ):
        del actor
        svc = _terabox_service(context)
        status = svc.save_session(body.cookie)
        cookie = svc.store.get_cookie()
        sync_result = _sync_terabox_rclone_remote(cookie)
        if sync_result is not None:
            return {**status, "rclone_sync": sync_result}
        return status

    @app.delete("/api/v1/pikpak/terabox/session")
    def delete_terabox_session(actor=Depends(current_actor)):
        del actor
        status = _terabox_service(context).remove_session()
        sync_result = _sync_terabox_rclone_remote(None)
        if sync_result is not None:
            return {**status, "rclone_sync": sync_result}
        return status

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

    @app.post("/api/v1/pikpak/accounts/{account_id}/folders", status_code=201)
    def create_pikpak_folder(
        account_id: str,
        body: PikpakFolderCreateRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return {"item": _service(context).create_folder(account_id, body.parent_id, body.name)}

    @app.patch("/api/v1/pikpak/accounts/{account_id}/files/{file_id}")
    def rename_pikpak_entry(
        account_id: str,
        file_id: str,
        body: PikpakFileRenameRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return {"item": _service(context).rename_entry(account_id, file_id, body.name)}

    @app.post("/api/v1/pikpak/accounts/{account_id}/files/move")
    def move_pikpak_entries(
        account_id: str,
        body: PikpakFileMoveRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return _service(context).move_entries(account_id, body.ids, body.parent_id)

    @app.post("/api/v1/pikpak/accounts/{account_id}/files/trash")
    def trash_pikpak_entries(
        account_id: str,
        body: PikpakFileTrashRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return _service(context).trash_entries(account_id, body.ids)

    @app.post("/api/v1/pikpak/shares/inspect")
    def inspect_pikpak_share(
        body: PikpakShareInspectRequest,
        actor=Depends(current_actor),
    ):
        del actor
        provider = detect_share_provider(body.url)
        if provider == "terabox":
            result = _terabox_service(context).inspect_share(
                body.url,
                pass_code=body.pass_code,
                parent_id=body.parent_id,
            )
            fetch_folder = lambda fid: _terabox_service(context).inspect_share(
                body.url, pass_code=body.pass_code, parent_id=fid
            )
        elif provider == "yandex":
            result = _yandex_service(context).inspect_share(
                body.url,
                parent_id=body.parent_id,
            )
            fetch_folder = lambda fid: _yandex_service(context).inspect_share(
                body.url, parent_id=fid
            )
        else:
            raw = _service(context).inspect_share(
                body.url,
                pass_code=body.pass_code,
                parent_id=body.parent_id,
                pass_code_token=body.pass_code_token,
            )
            result = {**raw, "provider": "pikpak"}
            pct = str(result.get("pass_code_token") or body.pass_code_token or "")
            fetch_folder = lambda fid: _service(context).inspect_share(
                body.url, pass_code=body.pass_code, parent_id=fid, pass_code_token=pct
            )

        store = getattr(context, "shared_link_store", None)
        if store is not None and not body.parent_id and not bool(result.get("needs_pass_code")):
            try:
                from tme3bot.application.shared_links import evaluate_and_maybe_save_share

                shared_meta = evaluate_and_maybe_save_share(
                    store,
                    provider=provider,
                    url=body.url,
                    inspect_result=result,
                    fetch_folder=fetch_folder,
                    pass_code=body.pass_code,
                    pass_code_token=str(result.get("pass_code_token") or body.pass_code_token or ""),
                    job_store=getattr(getattr(context, "control_plane", None), "jobs", None),
                )
                return {**result, "shared_link": shared_meta}
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning(
                    "Shared link evaluation skipped (provider=%s, error=%s)",
                    provider,
                    type(exc).__name__,
                )
        return result

    @app.get("/api/v1/pikpak/yandex/session")
    def get_yandex_session(actor=Depends(current_actor)):
        del actor
        return _yandex_service(context).session_status()

    @app.put("/api/v1/pikpak/yandex/session")
    def save_yandex_session(
        body: YandexSessionRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return _yandex_service(context).save_session(str(body.cookie or ""))

    @app.delete("/api/v1/pikpak/yandex/session")
    def delete_yandex_session(actor=Depends(current_actor)):
        del actor
        return _yandex_service(context).remove_session()

    @app.post("/api/v1/pikpak/yandex/captcha/sessions")
    def start_yandex_captcha_session(
        body: YandexCaptchaStartRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return _yandex_captcha_proxy(context).create_session(body.url)

    @app.api_route("/api/v1/pikpak/yandex/captcha/sessions/{session_id}/view", methods=["GET", "POST"])
    async def view_yandex_captcha_session(
        session_id: str,
        request: Request,
        target: str | None = None,
    ):
        # The iframe runs with sandbox="allow-forms allow-scripts" (no allow-same-origin),
        # so the opaque origin cannot send Gateway cookies or access window.parent;
        # the short-lived 128-bit session_id created by authenticated POST /sessions
        # serves as the single-purpose capability token for this captcha frame.
        raw_body: bytes | None = None
        if request.method == "POST":
            chunks: list[bytes] = []
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > 262_144:
                    raise DomainError("YANDEX_CAPTCHA_BODY_TOO_LARGE", "Payload captcha terlalu besar.", status_code=413)
                chunks.append(chunk)
            raw_body = b"".join(chunks)
        resolved_target = target
        if request.method == "GET" and resolved_target:
            extra_params = [(k, v) for k, v in request.query_params.multi_items() if k != "target"]
            if extra_params:
                from urllib.parse import urlencode
                sep = "&" if "?" in resolved_target else "?"
                resolved_target = f"{resolved_target}{sep}{urlencode(extra_params)}"
        status_code, content_type, body_bytes = _yandex_captcha_proxy(context).proxy_request(
            session_id,
            method=request.method,
            target_url=resolved_target,
            body=raw_body,
            content_type=request.headers.get("content-type"),
        )
        return Response(
            content=body_bytes,
            status_code=status_code,
            media_type=content_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "frame-ancestors 'self'",
            },
        )

    @app.post("/api/v1/pikpak/yandex/captcha/sessions/{session_id}/save")
    def save_yandex_captcha_session(
        session_id: str,
        actor=Depends(current_actor),
    ):
        del actor
        return _yandex_captcha_proxy(context).save_session_cookies(session_id)

    def _track_shared_link_queued(**kwargs: Any) -> None:
        from tme3bot.application.shared_links import track_cloud_share_queued

        track_cloud_share_queued(getattr(context, "shared_link_store", None), **kwargs)

    @app.post("/api/v1/pikpak/accounts/{account_id}/shares/import", status_code=202)
    def import_pikpak_share(
        account_id: str,
        body: PikpakShareImportRequest,
        actor=Depends(current_actor),
    ):
        worker_name = str(body.worker).strip()
        _require_worker(context, worker_name, require_enabled=True)
        res = submit_pikpak_share_import_download_job(
            context,
            actor=actor,
            account_id=account_id,
            worker_name=worker_name,
            directory=str(body.directory).strip(),
            share_id=body.share_id,
            pass_code_token=body.pass_code_token,
            file_ids=body.file_ids,
            selected_names=body.selected_names,
            dispatch_fn=_dispatch_worker_pikpak,
            service=_service(context),
        )
        _track_shared_link_queued(
            provider="pikpak",
            share_id=body.share_id,
            url="",
            pass_code_token=body.pass_code_token,
            worker_name=worker_name,
            directory=str(body.directory).strip(),
            batch_id=str(res.get("batch_id") or ""),
            account_id=account_id,
            file_keys=list(body.file_ids or []),
        )
        return res

    @app.post("/api/v1/pikpak/shares/terabox/downloads", status_code=202)
    def start_terabox_share_download(
        body: TeraBoxShareDownloadRequest,
        actor=Depends(current_actor),
    ):
        worker_name = str(body.worker).strip()
        _require_worker(context, worker_name, require_enabled=True)
        selections = [item.model_dump() for item in body.selections]
        res = submit_terabox_share_download_job(
            context,
            actor=actor,
            share_id=body.share_id,
            share_url=body.share_url,
            pass_code=body.pass_code,
            selections=selections,
            worker_name=worker_name,
            directory=str(body.directory).strip(),
            include_share_root=bool(body.include_share_root),
            dispatch_fn=_dispatch_worker_pikpak,
            service=_terabox_service(context),
        )
        _track_shared_link_queued(
            provider="terabox",
            share_id=body.share_id,
            url=body.share_url,
            pass_code=body.pass_code,
            worker_name=worker_name,
            directory=str(body.directory).strip(),
            batch_id=str(res.get("batch_id") or ""),
            file_keys=[str(s.get("id") or "") for s in selections],
            selections=selections,
        )
        return res

    @app.post("/api/v1/pikpak/shares/yandex/downloads", status_code=202)
    def start_yandex_share_download(
        body: YandexShareDownloadRequest,
        actor=Depends(current_actor),
    ):
        worker_name = str(body.worker).strip()
        _require_worker(context, worker_name, require_enabled=True)
        selections = [item.model_dump() for item in body.selections]
        res = submit_yandex_share_download_job(
            context,
            actor=actor,
            share_id=body.share_id,
            share_url=body.share_url,
            selections=selections,
            worker_name=worker_name,
            directory=str(body.directory).strip(),
            include_share_root=bool(body.include_share_root),
            dispatch_fn=_dispatch_worker_pikpak,
            service=_yandex_service(context),
        )
        _track_shared_link_queued(
            provider="yandex",
            share_id=body.share_id,
            url=body.share_url,
            worker_name=worker_name,
            directory=str(body.directory).strip(),
            batch_id=str(res.get("batch_id") or ""),
            file_keys=[str(s.get("id") or "") for s in selections],
            selections=selections,
        )
        return res

    @app.post("/api/v1/pikpak/jobs/{job_id}/retry", status_code=202)
    def retry_pikpak_job_route(
        job_id: str,
        actor=Depends(current_actor),
    ):
        store = getattr(getattr(context, "control_plane", None), "jobs", None)
        existing = store.get(str(job_id or "").strip()) if store is not None else None
        if existing is not None and existing.kind == "pikpak_download" and existing.worker:
            _require_worker(context, str(existing.worker).strip(), require_enabled=True)
        return retry_pikpak_download_job(
            context,
            job_id=job_id,
            actor=actor,
            dispatch_fn=_dispatch_worker_pikpak,
            terabox_service=getattr(context, "terabox_share_service", None),
            yandex_service=getattr(context, "yandex_share_service", None),
        )

    @app.get("/api/v1/pikpak/shares/{share_id}/import-status")
    def get_pikpak_share_import_status(
        share_id: str,
        actor=Depends(current_actor),
    ):
        del actor
        return share_import_status(context, share_id)

    @app.post("/api/v1/pikpak/accounts/{account_id}/downloads", status_code=202)
    def start_pikpak_downloads(
        account_id: str,
        body: PikpakDownloadCreateRequest,
        actor=Depends(current_actor),
    ):
        worker_name = str(body.worker).strip()
        _require_worker(context, worker_name, require_enabled=True)
        return submit_pikpak_download_job(
            context,
            actor=actor,
            account_id=account_id,
            worker_name=worker_name,
            directory=str(body.directory).strip(),
            items=[
                {
                    "id": item.id,
                    "kind": item.kind,
                    "name": item.name,
                    "size": item.size,
                }
                for item in body.items
            ],
            dispatch_fn=_dispatch_worker_pikpak,
            service=_service(context),
        )

    @app.get("/api/v1/pikpak/workers/{name}/batches")
    def list_pikpak_worker_batches(name: str, actor=Depends(current_actor)):
        del actor
        worker_res = _dispatch_worker_pikpak(
            context,
            name,
            "aria2_pikpak_batches",
            require_enabled=False,
        )
        items = sync_pikpak_worker_batches(
            context,
            name,
            worker_res.get("items") or [],
            service=_service(context),
        )
        return {"items": items}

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
        store = getattr(getattr(context, "control_plane", None), "jobs", None)
        if store is not None and batch_id:
            try:
                matching = [
                    j
                    for j in store.list(kind="pikpak_download", worker=name, limit=50)
                    if str((j.payload or {}).get("batch_id") or "").strip() == batch_id
                ]
            except Exception:
                matching = []
            if matching and not matching[0].status.terminal:
                control_pikpak_job(
                    context,
                    matching[0],
                    action,
                    dispatch_fn=_dispatch_worker_pikpak,
                )
                return {"batch_id": batch_id, "action": action, "updated": 1}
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
            "/internal/v1/pikpak/terabox/batches/{batch_id}/files/{file_id}/link",
            include_in_schema=False,
            dependencies=[Depends(require_internal)],
        )
        def internal_mint_terabox_download_link(batch_id: str, file_id: str):
            return _terabox_service(context).resolve_download_link(batch_id, file_id)

        @app.post(
            "/internal/v1/pikpak/yandex/batches/{batch_id}/link",
            include_in_schema=False,
            dependencies=[Depends(require_internal)],
        )
        def internal_mint_yandex_download_link(
            batch_id: str,
            body: dict[str, Any] = Body(...),
        ):
            file_id = str((body or {}).get("file_id") or "").strip()
            return _yandex_service(context).resolve_download_link(batch_id, file_id)

        @app.post(
            "/internal/v1/pikpak/accounts/{account_id}/files/{file_id}/link",
            include_in_schema=False,
            dependencies=[Depends(require_internal)],
        )
        def internal_mint_pikpak_download_link(account_id: str, file_id: str):
            return _service(context).mint_download_link(account_id, file_id)

        @app.post(
            "/internal/v1/pikpak/accounts/{account_id}/files/trash",
            include_in_schema=False,
            dependencies=[Depends(require_internal)],
        )
        def internal_trash_pikpak_entries(
            account_id: str,
            body: InternalPikpakTrashRequest,
        ):
            svc = _service(context)
            if body.only_if_empty:
                return svc.trash_entries_if_empty(account_id, body.ids)
            return svc.trash_entries(account_id, body.ids, ignore_missing=True)
