from __future__ import annotations

import logging
import base64
import binascii
import inspect
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, Header, Path as ApiPath, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from tme3bot.api.schemas import (
    GatewayOriginUpdateRequest,
    WorkerJobRequest,
    WorkerProgressSnapshotsRequest,
    WorkerRuntimeSettingsRequest,
)
from tme3bot.domain.models import DomainError
from tme3bot.domain.worker_contract import (
    CAP_DURABLE_COMMANDS_V1,
    CAP_SAFELINK_RESOLVE,
    CAP_SHARED_EXPORT_CURSOR,
    CAP_TTS,
    worker_contract_metadata,
)
from tme3bot.profile_diagnostics import PROFILE_TDL_DIAGNOSTIC_CODES
from tme3bot.profile_provisioning import MAX_PROFILE_BUNDLE_BYTES, MAX_SESSION_ARCHIVE_BYTES
from tme3bot.rclone import RcloneError
from tme3bot.names import normalize_profile_name
from tme3bot.worker_registry import valid_worker_name

LOGGER = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)


@dataclass
class WorkerContext:
    config: Any
    executor: Any
    gateway_origin: Any = None


def create_worker_app(context: WorkerContext) -> FastAPI:
    app = FastAPI(
        title="tme3bot Worker API",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    canary_operations = getattr(context.executor, "profile_readiness_canaries", None)
    close_canaries = getattr(canary_operations, "close", None)
    if callable(close_canaries):
        app.add_event_handler("shutdown", close_canaries)

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request.state.request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError):
        return _error(request, exc.code, exc.message, exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(request: Request, exc: RequestValidationError):
        del exc
        return _error(
            request,
            "VALIDATION_ERROR",
            "Payload runtime worker tidak valid.",
            422,
        )

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception):
        LOGGER.exception("Worker API failed")
        return _error(request, "INTERNAL_ERROR", "Worker gagal memproses request.", 500)

    def authorize(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> None:
        token = credentials.credentials if credentials is not None else ""
        matcher = getattr(context.executor, "worker_token_matches", None)
        valid = (
            matcher(token)
            if callable(matcher)
            else bool(context.config.worker_api_token)
            and token == context.config.worker_api_token
        )
        if not valid:
            raise DomainError(
                "WORKER_UNAUTHORIZED", "Worker token tidak valid.", status_code=401
            )

    def current_gateway_origin():
        origin = getattr(context.gateway_origin, "get", None)
        if not callable(origin):
            raise DomainError(
                "GATEWAY_ORIGIN_UNAVAILABLE",
                "Penyimpanan endpoint Gateway belum tersedia.",
                status_code=503,
            )
        return {"origin": origin()}

    @app.get("/internal/v1/gateway/origin", dependencies=[Depends(authorize)])
    def gateway_origin_status():
        return current_gateway_origin()

    @app.put("/internal/v1/gateway/origin", dependencies=[Depends(authorize)])
    def update_gateway_origin(body: GatewayOriginUpdateRequest):
        update = getattr(context.gateway_origin, "update", None)
        if not callable(update):
            raise DomainError(
                "GATEWAY_ORIGIN_UNAVAILABLE",
                "Penyimpanan endpoint Gateway belum tersedia.",
                status_code=503,
            )
        try:
            applied = update(body.origin)
        except ValueError as exc:
            raise DomainError(
                "GATEWAY_ORIGIN_INVALID",
                "Origin Gateway harus berupa FQDN HTTPS yang valid.",
                status_code=422,
            ) from exc
        return {"origin": applied, "applied": True}

    def profile_operation(callback, code: str, message: str):
        try:
            return callback()
        except DomainError:
            raise
        except ValueError as exc:
            raise DomainError("PROFILE_SESSION_INVALID", str(exc), status_code=422) from exc
        except KeyError as exc:
            raise DomainError("PROFILE_LOGIN_NOT_FOUND", "Sesi login worker tidak ditemukan.", status_code=404) from exc
        except Exception:
            # Do not log the exception text or traceback: filesystem errors can
            # include local paths, while login errors may include private TDL output.
            LOGGER.warning("Worker profile operation failed (%s)", code)
            raise DomainError(code, message, status_code=503) from None

    @app.get("/healthz")
    def healthz():
        return {"ok": True, "role": "worker"}

    @app.get("/public/download/{token}", include_in_schema=False)
    def public_storage_download(token: str = ApiPath(..., min_length=40, max_length=80)):
        if not re.fullmatch(r"[A-Za-z0-9_-]{40,80}", token):
            raise DomainError("PUBLIC_DOWNLOAD_NOT_FOUND", "Link unduhan tidak ditemukan.", status_code=404)
        lookup = getattr(context.executor, "storage_download_public_file", None)
        item = lookup(token) if callable(lookup) else None
        if not isinstance(item, dict) or not item.get("path") or not item.get("file_name"):
            raise DomainError("PUBLIC_DOWNLOAD_NOT_FOUND", "Link unduhan tidak ditemukan.", status_code=404)
        return FileResponse(
            str(item["path"]),
            media_type="application/octet-stream",
            filename=str(item["file_name"]),
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/internal/v1/capabilities", dependencies=[Depends(authorize)])
    def capabilities():
        from tme3bot.version import current_build_sha
        from tme3bot.worker.fleet_agent import rclone_config_sha256, read_upgrade_agent_status

        details = context.executor.capabilities()
        contract = worker_contract_metadata()
        capabilities = list(contract["capabilities"])
        durable_ready = getattr(context.executor, "durable_commands_ready", None)
        if callable(durable_ready) and durable_ready():
            capabilities.append(CAP_DURABLE_COMMANDS_V1)
        if details.get("tts"):
            capabilities.append(CAP_TTS)
        if details.get("safelink_resolver"):
            capabilities.append(CAP_SAFELINK_RESOLVE)
        cursor_ready = getattr(context.executor, "shared_export_cursor_ready", None)
        if callable(cursor_ready) and cursor_ready():
            capabilities.append(CAP_SHARED_EXPORT_CURSOR)
        contract["capabilities"] = sorted(set(capabilities))
        profile_root = Path(getattr(context.config, "profile_root", "/data")).resolve()
        rclone_config_path = Path(
            getattr(context.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        active_snapshot_fn = getattr(context.executor, "active_jobs_snapshot", None)
        active_jobs_count = 0
        if callable(active_snapshot_fn):
            try:
                snap = active_snapshot_fn()
                active_jobs_count = len(snap.get("active_job_ids") or [])
            except Exception:
                active_jobs_count = 0
        return {
            **details,
            **contract,
            "build_sha": current_build_sha(),
            "rclone_config_sha256": rclone_config_sha256(
                rclone_config_path, config_root=profile_root
            ),
            "active_jobs_count": active_jobs_count,
            "upgrade_agent": read_upgrade_agent_status(profile_root),
        }

    @app.post("/internal/v1/system/upgrade", dependencies=[Depends(authorize)], status_code=202)
    def request_system_upgrade(body: dict[str, Any]):
        from tme3bot.version import current_build_sha
        from tme3bot.worker.fleet_agent import queue_upgrade_request, read_upgrade_agent_status

        allowed = {"target_tag", "force"}
        if set(body) - allowed or not isinstance(body.get("target_tag"), str):
            raise DomainError(
                "WORKER_UPGRADE_REQUEST_INVALID",
                "Permintaan upgrade worker tidak valid.",
                status_code=422,
            )
        force = body.get("force", False)
        if type(force) is not bool:
            raise DomainError(
                "WORKER_UPGRADE_REQUEST_INVALID",
                "Parameter force harus boolean.",
                status_code=422,
            )
        profile_root = Path(getattr(context.config, "profile_root", "/data")).resolve()
        active_snapshot_fn = getattr(context.executor, "active_jobs_snapshot", None)
        active_jobs_count = 0
        if callable(active_snapshot_fn):
            try:
                snap = active_snapshot_fn()
                active_jobs_count = len(snap.get("active_job_ids") or [])
            except Exception:
                active_jobs_count = 0
        try:
            queued = queue_upgrade_request(
                profile_root,
                target_tag=body["target_tag"],
                current_sha=current_build_sha(),
                active_jobs_count=active_jobs_count,
                force=force,
            )
        except ValueError as exc:
            raise DomainError("WORKER_UPGRADE_TAG_INVALID", str(exc), status_code=422) from exc
        except RuntimeError as exc:
            raise DomainError("WORKER_BUSY", str(exc), status_code=409) from exc
        return {
            "ok": True,
            "queued": queued,
            "upgrade_agent": read_upgrade_agent_status(profile_root),
        }

    @app.post("/internal/v1/storage/rclone-config", dependencies=[Depends(authorize)])
    def update_rclone_config(body: dict[str, Any]):
        from tme3bot.worker.fleet_agent import write_rclone_config

        allowed = {"content_b64", "sha256"}
        if (
            set(body) != allowed
            or not isinstance(body.get("content_b64"), str)
            or not isinstance(body.get("sha256"), str)
        ):
            raise DomainError(
                "RCLONE_CONFIG_REQUEST_INVALID",
                "Permintaan sinkronisasi rclone.conf tidak valid.",
                status_code=422,
            )
        profile_root = Path(getattr(context.config, "profile_root", "/data")).resolve()
        rclone_config_path = Path(
            getattr(context.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        try:
            return write_rclone_config(
                rclone_config_path,
                config_root=profile_root,
                content_b64=body["content_b64"],
                expected_sha256=body["sha256"],
            )
        except ValueError as exc:
            raise DomainError("RCLONE_CONFIG_INVALID", str(exc), status_code=422) from exc

    @app.get("/internal/v1/utility/runtime-readiness", dependencies=[Depends(authorize)])
    def utility_runtime_readiness():
        probe = getattr(context.executor, "utility_runtime_readiness", None)
        if not callable(probe):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung pemeriksaan runtime Utility.",
                status_code=404,
            )
        return probe()

    @app.post("/internal/v1/quickmode/runtime-readiness", dependencies=[Depends(authorize)])
    def quickmode_runtime_readiness(body: dict[str, Any]):
        if set(body) != {"rclone_destination"} or not isinstance(
            body.get("rclone_destination"), str
        ):
            raise DomainError(
                "QUICK_MODE_READINESS_REQUEST_INVALID",
                "Tujuan rclone Quick Mode tidak valid.",
                status_code=422,
            )
        probe = getattr(context.executor, "quickmode_runtime_readiness", None)
        if not callable(probe):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung pemeriksaan runtime Quick Mode.",
                status_code=404,
            )
        return probe(body["rclone_destination"])

    @app.post("/internal/v1/storage/rclone-runtime-readiness", dependencies=[Depends(authorize)])
    def rclone_storage_runtime_readiness(body: dict[str, Any]):
        if set(body) != {"rclone_destination"} or not isinstance(
            body.get("rclone_destination"), str
        ):
            raise DomainError(
                "RCLONE_READINESS_REQUEST_INVALID",
                "Tujuan rclone Storage tidak valid.",
                status_code=422,
            )
        probe = getattr(context.executor, "rclone_storage_runtime_readiness", None)
        if not callable(probe):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung pemeriksaan akses Storage rclone.",
                status_code=404,
            )
        return probe(body["rclone_destination"])

    @app.get("/internal/v1/storage/rclone-remotes", dependencies=[Depends(authorize)])
    def rclone_storage_remotes():
        listing = getattr(context.executor, "rclone_storage_remotes", None)
        if not callable(listing):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung daftar remote rclone.",
                status_code=404,
            )
        try:
            return listing()
        except RcloneError as exc:
            raise DomainError(
                exc.code or "RCLONE_REMOTES_FAILED",
                "Worker tidak dapat membaca daftar remote rclone.",
                status_code=503,
            ) from exc

    @app.post("/internal/v1/storage/rclone-browser", dependencies=[Depends(authorize)])
    def rclone_storage_browser(body: dict[str, Any]):
        allowed = {"rclone_destination", "path", "q", "sort", "order", "limit", "offset"}
        if set(body) - allowed or not isinstance(body.get("rclone_destination"), str):
            raise DomainError("RCLONE_BROWSER_REQUEST_INVALID", "Permintaan browser rclone tidak valid.", status_code=422)
        for key in ("path", "q", "sort", "order"):
            if key in body and not isinstance(body[key], str):
                raise DomainError("RCLONE_BROWSER_REQUEST_INVALID", "Permintaan browser rclone tidak valid.", status_code=422)
        for key, minimum, maximum in (("limit", 1, 200), ("offset", 0, 2_000_000)):
            value = body.get(key, 100 if key == "limit" else 0)
            if type(value) is not int or not minimum <= value <= maximum:
                raise DomainError("RCLONE_BROWSER_REQUEST_INVALID", "Permintaan browser rclone tidak valid.", status_code=422)
        browse = getattr(context.executor, "rclone_storage_browse", None)
        if not callable(browse):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung browser rclone Storage.", status_code=404)
        try:
            return browse(
                body["rclone_destination"], body.get("path", ""), query=body.get("q", ""),
                sort=body.get("sort", "name"), order=body.get("order", "asc"),
                limit=body.get("limit", 100), offset=body.get("offset", 0),
            )
        except RcloneError as exc:
            status = 422 if "PATH" in exc.code or "path" in str(exc).casefold() else 503
            code = "RCLONE_BROWSER_PATH_INVALID" if status == 422 else (exc.code or "RCLONE_BROWSER_FAILED")
            raise DomainError(code, "Path rclone tidak valid." if status == 422 else "Worker tidak dapat membaca folder rclone.", status_code=status) from exc

    @app.post("/internal/v1/storage/rclone-folder-summaries", dependencies=[Depends(authorize)])
    def rclone_storage_folder_summaries(body: dict[str, Any]):
        if set(body) - {"rclone_destination", "path"} or not isinstance(
            body.get("rclone_destination"), str
        ) or not isinstance(body.get("path", ""), str):
            raise DomainError(
                "RCLONE_BROWSER_REQUEST_INVALID",
                "Permintaan ringkasan folder rclone tidak valid.",
                status_code=422,
            )
        summarize = getattr(context.executor, "rclone_storage_folder_summaries", None)
        if not callable(summarize):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung ringkasan folder rclone.",
                status_code=404,
            )
        try:
            return summarize(body["rclone_destination"], body.get("path", ""))
        except RcloneError as exc:
            status = 422 if "PATH" in exc.code or "path" in str(exc).casefold() else 503
            code = "RCLONE_BROWSER_PATH_INVALID" if status == 422 else (exc.code or "RCLONE_BROWSER_FAILED")
            raise DomainError(
                code,
                "Path rclone tidak valid." if status == 422 else "Worker tidak dapat menghitung isi folder rclone.",
                status_code=status,
            ) from exc

    @app.post("/internal/v1/storage/rclone-mutate", dependencies=[Depends(authorize)])
    def rclone_storage_mutate(body: dict[str, Any]):
        required = {"rclone_destination", "action", "path", "name"}
        if (
            set(body) != required
            or not all(isinstance(body.get(key), str) for key in required)
            or body.get("action") not in {"create_folder", "rename"}
            or len(body.get("path", "")) > 2048
            or not body.get("name", "").strip()
            or len(body.get("name", "")) > 120
            or any(char in body.get("name", "") for char in ("/", "\\", ":"))
            or body.get("name", "").strip() in {".", ".."}
            or any(ord(char) < 32 for char in body.get("name", ""))
        ):
            raise DomainError(
                "RCLONE_ACTION_REQUEST_INVALID",
                "Permintaan pengelolaan rclone tidak valid.",
                status_code=422,
            )
        mutate = getattr(context.executor, "rclone_storage_mutate", None)
        if not callable(mutate):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung pengelolaan Storage rclone.",
                status_code=404,
            )
        try:
            return mutate(
                body["rclone_destination"], body["action"], body["path"], body["name"]
            )
        except RcloneError as exc:
            status_by_code = {
                "RCLONE_BROWSER_PATH_INVALID": 422,
                "RCLONE_ACTION_INVALID": 422,
                "RCLONE_TARGET_EXISTS": 409,
                "RCLONE_SOURCE_NOT_FOUND": 404,
            }
            status = status_by_code.get(exc.code, 503)
            message_by_code = {
                "RCLONE_BROWSER_PATH_INVALID": "Path atau nama rclone tidak valid.",
                "RCLONE_ACTION_INVALID": "Operasi Storage rclone tidak didukung.",
                "RCLONE_TARGET_EXISTS": "Nama tujuan rclone sudah ada.",
                "RCLONE_SOURCE_NOT_FOUND": "File atau folder rclone tidak ditemukan.",
            }
            raise DomainError(
                exc.code or "RCLONE_ACTION_FAILED",
                message_by_code.get(exc.code, "Worker tidak dapat mengubah remote rclone."),
                status_code=status,
            ) from exc

    @app.post("/internal/v1/storage/rclone-trash", dependencies=[Depends(authorize)])
    def rclone_storage_trash(body: dict[str, Any]):
        allowed = {"rclone_destination", "limit", "offset"}
        if (
            set(body) - allowed
            or not isinstance(body.get("rclone_destination"), str)
            or type(body.get("limit", 100)) is not int
            or not 1 <= body.get("limit", 100) <= 200
            or type(body.get("offset", 0)) is not int
            or not 0 <= body.get("offset", 0) <= 2_000_000
        ):
            raise DomainError(
                "RCLONE_TRASH_REQUEST_INVALID",
                "Permintaan daftar Trash rclone tidak valid.",
                status_code=422,
            )
        listing = getattr(context.executor, "rclone_storage_trash", None)
        if not callable(listing):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung daftar Trash rclone.",
                status_code=404,
            )
        try:
            return listing(
                body["rclone_destination"],
                limit=body.get("limit", 100),
                offset=body.get("offset", 0),
            )
        except RcloneError as exc:
            status = 422 if "PATH" in exc.code else 503
            raise DomainError(
                exc.code or "RCLONE_TRASH_LIST_FAILED",
                "Path rclone tidak valid." if status == 422 else "Worker tidak dapat memuat Trash rclone.",
                status_code=status,
            ) from exc

    @app.post("/internal/v1/storage/download-links", dependencies=[Depends(authorize)])
    def create_storage_download_link(body: dict[str, Any]):
        allowed = {"file_path", "public_base_url", "job_id", "provider"}
        if set(body) != allowed or any(not isinstance(body.get(key), str) for key in allowed):
            raise DomainError("PUBLIC_DOWNLOAD_REQUEST_INVALID", "Permintaan link publik tidak valid.", status_code=422)
        create = getattr(context.executor, "create_storage_download_link", None)
        if not callable(create):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung link publik Storage.", status_code=409)
        try:
            return create(
                body["file_path"],
                public_base_url=body["public_base_url"],
                job_id=body["job_id"],
                provider=body["provider"],
            )
        except ValueError as exc:
            raise DomainError("PUBLIC_DOWNLOAD_CREATE_FAILED", "Link publik untuk file ini tidak dapat dibuat.", status_code=422) from exc

    @app.get("/internal/v1/storage/download-links", dependencies=[Depends(authorize)])
    def list_storage_download_links():
        listing = getattr(context.executor, "storage_download_links", None)
        if not callable(listing):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung link publik Storage.", status_code=409)
        return {"items": listing()}

    @app.get("/internal/v1/downloads/archive-link", dependencies=[Depends(authorize)])
    def get_download_archive_link_status(job_id: str, artifact_key: str, profile: str = ""):
        checker = getattr(context.executor, "download_archive_link_status", None)
        if not callable(checker):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung link arsip download.", status_code=409)
        params = inspect.signature(checker).parameters
        if "profile" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return checker(job_id, artifact_key, profile=profile or None)
        return checker(job_id, artifact_key)

    @app.post("/internal/v1/downloads/archive-link", dependencies=[Depends(authorize)])
    def create_download_archive_link(body: dict[str, Any]):
        required = {"job_id", "artifact_key", "public_base_url"}
        optional = {"profile"}
        keys = set(body)
        if not required.issubset(keys) or (keys - required - optional):
            raise DomainError("DOWNLOAD_ARCHIVE_REQUEST_INVALID", "Permintaan link arsip tidak valid.", status_code=422)
        if any(not isinstance(body.get(k), str) for k in keys):
            raise DomainError("DOWNLOAD_ARCHIVE_REQUEST_INVALID", "Permintaan link arsip tidak valid.", status_code=422)
        creator = getattr(context.executor, "create_download_archive_link", None)
        if not callable(creator):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung link arsip download.", status_code=409)
        profile = str(body.get("profile") or "").strip() or None
        params = inspect.signature(creator).parameters
        kwargs: dict[str, Any] = {
            "public_base_url": body["public_base_url"],
            "ttl_seconds": 3600,
        }
        if profile is not None and (
            "profile" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        ):
            kwargs["profile"] = profile
        try:
            return creator(
                body["job_id"],
                body["artifact_key"],
                **kwargs,
            )
        except FileNotFoundError as exc:
            raise DomainError("DOWNLOAD_ARCHIVE_UNAVAILABLE", str(exc), status_code=404) from exc
        except ValueError as exc:
            raise DomainError("DOWNLOAD_ARCHIVE_REQUEST_INVALID", str(exc), status_code=422) from exc

    @app.delete("/internal/v1/downloads/archive-link/{link_id}", dependencies=[Depends(authorize)])
    def revoke_download_archive_link(
        link_id: str,
        job_id: str = Query(..., min_length=1, max_length=200),
    ):
        if not re.fullmatch(r"[0-9a-f-]{36}", link_id):
            raise DomainError("PUBLIC_DOWNLOAD_NOT_FOUND", "Link unduhan tidak ditemukan.", status_code=404)
        revoke = getattr(context.executor, "revoke_download_archive_link", None)
        if not callable(revoke):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung pencabutan link arsip download.", status_code=409)
        result = revoke(job_id, link_id)
        if result.get("cleanup_status") == "not_found":
            raise DomainError("PUBLIC_DOWNLOAD_NOT_FOUND", "Link unduhan tidak ditemukan.", status_code=404)
        return result

    @app.delete("/internal/v1/storage/download-links/{link_id}", dependencies=[Depends(authorize)])
    def revoke_storage_download_link(link_id: str):
        if not re.fullmatch(r"[0-9a-f-]{36}", link_id):
            raise DomainError("PUBLIC_DOWNLOAD_NOT_FOUND", "Link unduhan tidak ditemukan.", status_code=404)
        revoke = getattr(context.executor, "revoke_storage_download_link", None)
        if not callable(revoke):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung pencabutan link Storage.", status_code=409)
        result = revoke(link_id)
        if result.get("cleanup_status") == "not_found":
            raise DomainError("PUBLIC_DOWNLOAD_NOT_FOUND", "Link unduhan tidak ditemukan.", status_code=404)
        return result

    @app.post("/internal/v1/storage/move-cleanup", dependencies=[Depends(authorize)])
    def storage_move_cleanup(body: dict[str, Any]):
        if set(body) != {"source_job_id", "folder_path", "relative_path"}:
            raise DomainError("STORAGE_MOVE_CLEANUP_INVALID", "Permintaan cleanup Move tidak valid.", status_code=422)
        if any(not isinstance(body.get(key), str) for key in ("source_job_id", "folder_path", "relative_path")):
            raise DomainError("STORAGE_MOVE_CLEANUP_INVALID", "Permintaan cleanup Move tidak valid.", status_code=422)
        cleanup = getattr(context.executor, "storage_move_cleanup_reconciled", None)
        if not callable(cleanup):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung cleanup Move Storage.", status_code=404)
        try:
            return cleanup(body["source_job_id"], body["folder_path"], body["relative_path"])
        except ValueError as exc:
            raise DomainError("STORAGE_MOVE_PATH_INVALID", "Path sumber Move tidak valid.", status_code=422) from exc

    @app.get("/internal/v1/safelink/runtime-readiness", dependencies=[Depends(authorize)])
    def safelink_runtime_readiness():
        probe = getattr(context.executor, "safelink_runtime_readiness", None)
        if not callable(probe):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung pemeriksaan runtime Resolver.",
                status_code=404,
            )
        return probe()

    @app.get("/internal/v1/profiles/local", dependencies=[Depends(authorize)])
    def local_profile_inventory():
        inventory = getattr(context.executor, "local_profile_inventory", None)
        if not callable(inventory):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung scan profil lokal.",
                status_code=404,
            )
        return profile_operation(
            inventory,
            "PROFILE_INVENTORY_FAILED",
            "Worker tidak dapat membaca inventaris profil lokal.",
        )

    @app.post(
        "/internal/v1/profiles/readiness-canaries",
        status_code=202,
        dependencies=[Depends(authorize)],
    )
    def start_profile_readiness_canary(body: dict[str, Any]):
        required = {"profile", "storage_target", "tts_target"}
        if not required.issubset(body) or set(body) - (required | {"checks"}) or any(
            not isinstance(body.get(key), str)
            for key in required
        ):
            raise DomainError(
                "PROFILE_CANARY_REQUEST_INVALID",
                "Target canary profil tidak valid.",
                status_code=422,
            )
        checks = body.get("checks")
        if checks is not None and (
            not isinstance(checks, list)
            or not checks
            or any(
                not isinstance(item, str)
                or item not in {"export", "download", "storage", "tts"}
                for item in checks
            )
        ):
            raise DomainError(
                "PROFILE_CANARY_REQUEST_INVALID",
                "Cakupan canary profil tidak valid.",
                status_code=422,
            )
        start = getattr(context.executor, "start_profile_readiness_canary", None)
        if not callable(start):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung canary kesiapan profil.",
                status_code=404,
            )
        try:
            if checks is None:
                return start(
                    body["profile"], body["storage_target"], body["tts_target"]
                )
            return start(
                body["profile"], body["storage_target"], body["tts_target"], checks
            )
        except ValueError:
            raise DomainError(
                "PROFILE_CANARY_REQUEST_INVALID",
                "Target canary profil tidak valid.",
                status_code=422,
            ) from None

    @app.get(
        "/internal/v1/profiles/readiness-canaries/{operation_id}",
        dependencies=[Depends(authorize)],
    )
    def get_profile_readiness_canary(operation_id: str):
        if not re.fullmatch(r"[0-9a-f-]{36}", operation_id):
            raise DomainError(
                "PROFILE_CANARY_NOT_FOUND",
                "Canary kesiapan profil tidak ditemukan.",
                status_code=404,
            )
        get_operation = getattr(context.executor, "profile_readiness_canary", None)
        if not callable(get_operation):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung canary kesiapan profil.",
                status_code=404,
            )
        operation = get_operation(operation_id)
        if operation is None:
            raise DomainError(
                "PROFILE_CANARY_NOT_FOUND",
                "Canary kesiapan profil tidak ditemukan.",
                status_code=404,
            )
        return operation

    @app.post("/internal/v1/profiles/local/scan", dependencies=[Depends(authorize)])
    def scan_local_profiles():
        inventory = getattr(context.executor, "local_profile_inventory", None)
        if not callable(inventory):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung scan profil lokal.",
                status_code=404,
            )
        return profile_operation(
            lambda: inventory(prepare_upload=True),
            "PROFILE_INVENTORY_FAILED",
            "Worker tidak dapat memulai pemeriksaan profil lokal.",
        )

    @app.delete(
        "/internal/v1/profiles/{profile}/local",
        dependencies=[Depends(authorize)],
    )
    def delete_local_profile(profile: str):
        raw = str(profile or "").strip().lower()
        normalized = normalize_profile_name(raw)
        if not normalized or raw != normalized:
            raise DomainError(
                "PROFILE_NAME_INVALID", "Nama profil lokal tidak valid.", status_code=422
            )
        delete = getattr(context.executor, "delete_local_profile", None)
        if not callable(delete):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung penghapusan profil lokal.",
                status_code=409,
            )
        return profile_operation(
            lambda: delete(normalized),
            "PROFILE_DELETE_FAILED",
            "Worker gagal menghapus profil lokal.",
        )

    @app.get("/internal/v1/tts/health", dependencies=[Depends(authorize)])
    def tts_health():
        return context.executor.tts_health()

    @app.get("/internal/v1/aria2/health", dependencies=[Depends(authorize)])
    def aria2_health():
        probe = getattr(context.executor, "aria2_health", None)
        if not callable(probe):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung health Aria2.",
                status_code=404,
            )
        return probe()

    @app.get("/internal/v1/aria2/recovery-settings", dependencies=[Depends(authorize)])
    def aria2_recovery_settings():
        probe = getattr(context.executor, "aria2_recovery_settings", None)
        if not callable(probe):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung pengaturan pemulihan Aria2.",
                status_code=404,
            )
        return probe()

    @app.put("/internal/v1/aria2/recovery-settings", dependencies=[Depends(authorize)])
    def update_aria2_recovery_settings(body: dict[str, Any]):
        if not isinstance(body, dict) or set(body) != {"speed_threshold_bytes_per_second"}:
            raise DomainError(
                "ARIA2_RECOVERY_SETTINGS_INVALID",
                "Hanya ambang pemulihan yang dapat diubah.",
                status_code=422,
            )
        threshold = body.get("speed_threshold_bytes_per_second")
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, int)
            or threshold < 0
            or threshold > 1_073_741_824
        ):
            raise DomainError(
                "ARIA2_RECOVERY_SETTINGS_INVALID",
                "Ambang harus berupa bilangan bulat 0–1.073.741.824 B/s.",
                status_code=422,
            )
        update = getattr(context.executor, "update_aria2_recovery_settings", None)
        if not callable(update):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung pengaturan pemulihan Aria2.",
                status_code=404,
            )
        try:
            return update(body)
        except ValueError as exc:
            raise DomainError(
                "ARIA2_RECOVERY_SETTINGS_INVALID", str(exc), status_code=422
            ) from exc

    @app.post("/internal/v1/aria2/jsonrpc", dependencies=[Depends(authorize)])
    def aria2_jsonrpc(body: dict[str, Any]):
        if len(json.dumps(body, separators=(",", ":")).encode("utf-8")) > 16 * 1024 * 1024:
            return {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32600, "message": "Request is too large."}}
        call = getattr(context.executor, "aria2_rpc", None)
        if not callable(call):
            return {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32000, "message": "Aria2 bridge is unavailable."}}
        return call(body)

    @app.post("/internal/v1/aria2/jsonrpc-cookie", dependencies=[Depends(authorize)])
    def aria2_jsonrpc_cookie(body: dict[str, Any]):
        request_payload = body.get("request") if isinstance(body, dict) else None
        request_id = request_payload.get("id") if isinstance(request_payload, dict) else None
        encoded = body.get("cookies_b64") if isinstance(body, dict) else None
        if (
            not isinstance(request_payload, dict)
            or request_payload.get("method") != "aria2.addUri"
            or not isinstance(encoded, str)
            or len(encoded) > 3 * 1024 * 1024
        ):
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Cookie task request is invalid."}}
        try:
            cookie_bytes = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Cookie file encoding is invalid."}}
        if not cookie_bytes or len(cookie_bytes) > 2 * 1024 * 1024:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Cookie file is empty or too large."}}
        call = getattr(context.executor, "aria2_rpc_with_cookie", None)
        if not callable(call):
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": "Cookie task support is unavailable."}}
        return call(request_payload, cookie_bytes)

    @app.post("/internal/v1/aria2/links/preview", dependencies=[Depends(authorize)])
    def aria2_links_preview(body: dict[str, Any]):
        call = getattr(context.executor, "aria2_bunkr_links_preview", None)
        if not callable(call):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung resolusi link Aria2.", status_code=404)
        try:
            return call(body)
        except ValueError as exc:
            raise DomainError("ARIA2_LINK_REQUEST_INVALID", str(exc)[:240], status_code=422) from exc
        except Exception:
            raise DomainError("ARIA2_LINK_PREVIEW_FAILED", "Link tidak dapat diperiksa pada worker.", status_code=502) from None

    @app.post("/internal/v1/aria2/links/enqueue", dependencies=[Depends(authorize)])
    def aria2_links_enqueue(body: dict[str, Any]):
        call = getattr(context.executor, "aria2_bunkr_links_enqueue", None)
        if not callable(call):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung pengiriman link Aria2.", status_code=404)
        try:
            return call(body)
        except ValueError as exc:
            raise DomainError("ARIA2_LINK_REQUEST_INVALID", str(exc)[:240], status_code=422) from exc
        except Exception:
            raise DomainError("ARIA2_LINK_ENQUEUE_FAILED", "Task Aria2 tidak dapat dibuat.", status_code=502) from None

    @app.get("/internal/v1/aria2/links/tasks", dependencies=[Depends(authorize)])
    def aria2_links_tasks():
        call = getattr(context.executor, "aria2_bunkr_links_tasks", None)
        if not callable(call):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung daftar task Links.", status_code=404)
        return call()

    @app.post("/internal/v1/aria2/links/tasks/{gid}/{action}", dependencies=[Depends(authorize)])
    def aria2_link_task_control(gid: str, action: str, body: dict[str, Any] | None = None):
        if action not in {"pause", "route", "resume", "cancel", "remove", "retry"}:
            raise DomainError("ARIA2_TASK_ACTION_INVALID", "Aksi task Aria2 tidak dikenal.", status_code=404)
        call = getattr(context.executor, "aria2_bunkr_link_task_control", None)
        if not callable(call):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung kontrol task Links.", status_code=404)
        try:
            return call(gid, action, body or {})
        except ValueError as exc:
            code = "ARIA2_TOR_UNAVAILABLE" if "ARIA2_TOR_UNAVAILABLE" in str(exc) else "ARIA2_TASK_ACTION_INVALID"
            raise DomainError(code, str(exc)[:240], status_code=409 if code == "ARIA2_TOR_UNAVAILABLE" else 422) from exc
        except Exception:
            raise DomainError("ARIA2_TASK_ACTION_FAILED", "Aksi task Aria2 gagal.", status_code=502) from None

    @app.post("/internal/v1/aria2/pikpak/enqueue", dependencies=[Depends(authorize)])
    def aria2_pikpak_enqueue(body: dict[str, Any]):
        call = getattr(context.executor, "aria2_pikpak_enqueue", None)
        if not callable(call):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung Unduhan PikPak.", status_code=404)
        try:
            return call(body)
        except ValueError as exc:
            raise DomainError("PIKPAK_DOWNLOAD_INVALID", str(exc)[:240], status_code=422) from exc
        except Exception:
            raise DomainError("PIKPAK_DOWNLOAD_FAILED", "Task Unduhan PikPak tidak dapat dibuat.", status_code=502) from None

    @app.get("/internal/v1/aria2/pikpak/batches", dependencies=[Depends(authorize)])
    def aria2_pikpak_batches():
        call = getattr(context.executor, "aria2_pikpak_batches", None)
        if not callable(call):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung ringkasan batch PikPak.", status_code=404)
        return call()

    @app.get("/internal/v1/aria2/pikpak/tasks", dependencies=[Depends(authorize)])
    def aria2_pikpak_tasks(batch_id: str | None = None):
        call = getattr(context.executor, "aria2_pikpak_tasks", None)
        if not callable(call):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung daftar task PikPak.", status_code=404)
        return call(batch_id=batch_id) if batch_id else call()

    @app.post("/internal/v1/aria2/pikpak/batches/{action}", dependencies=[Depends(authorize)])
    def aria2_pikpak_batch_control(action: str, body: dict[str, Any] = Body(...)):
        if action not in {"pause", "resume", "cancel"}:
            raise DomainError("PIKPAK_TASK_ACTION_INVALID", "Aksi batch PikPak tidak dikenal.", status_code=404)
        call = getattr(context.executor, "aria2_pikpak_batch_control", None)
        if not callable(call):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung kontrol batch PikPak.", status_code=404)
        batch_id = str((body or {}).get("batch_id") or "").strip()
        try:
            return call(batch_id, action)
        except ValueError as exc:
            raise DomainError("PIKPAK_TASK_ACTION_INVALID", str(exc)[:240], status_code=422) from exc
        except Exception:
            raise DomainError("PIKPAK_TASK_ACTION_FAILED", "Aksi batch PikPak gagal.", status_code=502) from None

    @app.post("/internal/v1/aria2/pikpak/tasks/{task_key}/{action}", dependencies=[Depends(authorize)])
    def aria2_pikpak_task_control(task_key: str, action: str):
        if action not in {"pause", "resume", "cancel"}:
            raise DomainError("PIKPAK_TASK_ACTION_INVALID", "Aksi task PikPak tidak dikenal.", status_code=404)
        call = getattr(context.executor, "aria2_pikpak_task_control", None)
        if not callable(call):
            raise DomainError("WORKER_UPDATE_REQUIRED", "Worker belum mendukung kontrol task PikPak.", status_code=404)
        try:
            return call(task_key, action)
        except ValueError as exc:
            raise DomainError("PIKPAK_TASK_ACTION_INVALID", str(exc)[:240], status_code=422) from exc
        except Exception:
            raise DomainError("PIKPAK_TASK_ACTION_FAILED", "Aksi task PikPak gagal.", status_code=502) from None

    @app.get("/internal/v1/aria2/ui/{asset_path:path}", dependencies=[Depends(authorize)])
    def aria2_ui_asset(asset_path: str):
        lookup = getattr(context.executor, "aria2_ui_asset_path", None)
        path = lookup(asset_path) if callable(lookup) else None
        if path is None:
            raise DomainError("ARIA2_UI_ASSET_NOT_FOUND", "AriaNg asset tidak ditemukan.", status_code=404)
        return FileResponse(str(path), headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})

    @app.post("/internal/v1/tts/helpers/{slot}/recover", dependencies=[Depends(authorize)])
    def recover_tts_helper(slot: int = ApiPath(ge=1, le=3)):
        try:
            result = context.executor.recover_tts_helper(slot)
        except Exception as exc:
            status = getattr(exc, "status", None)
            code = str(getattr(exc, "code", "TTS_HELPER_UNAVAILABLE"))
            allowed = {
                "TTS_HELPER_BUSY", "TTS_HELPER_ALREADY_READY", "TTS_RECOVERY_COOLDOWN",
                "TTS_HELPER_RECOVERING", "TTS_HELPER_UNAVAILABLE", "TTS_HELPER_SLOT_INVALID",
                "TTS_RECOVERY_REJECTED",
            }
            if code not in allowed:
                code = "TTS_HELPER_UNAVAILABLE"
            details = {}
            retry_after = getattr(exc, "retry_after_seconds", None)
            if code == "TTS_RECOVERY_COOLDOWN" and isinstance(retry_after, int):
                details["retry_after_seconds"] = retry_after
            raise DomainError(
                code,
                {
                    "TTS_HELPER_BUSY": "Helper sedang memproses sintesis.",
                    "TTS_HELPER_ALREADY_READY": "Helper sudah siap.",
                    "TTS_RECOVERY_COOLDOWN": "Tunggu sebelum meminta pemulihan lagi.",
                    "TTS_HELPER_RECOVERING": "Pemulihan helper sedang berlangsung.",
                    "TTS_HELPER_SLOT_INVALID": "Slot helper tidak valid.",
                    "TTS_RECOVERY_REJECTED": "Helper menolak permintaan pemulihan.",
                }.get(code, "Helper TTS tidak dapat dihubungi."),
                status_code=int(status) if isinstance(status, int) and 400 <= status <= 599 else 503,
                details=details,
            ) from None
        return {"accepted": True, "status": str(result.get("status") or "restarting")}

    @app.post("/internal/v1/profiles/validate", dependencies=[Depends(authorize)])
    async def validate_profile_session(request: Request):
        data = await request.body()
        if len(data) > MAX_SESSION_ARCHIVE_BYTES:
            raise DomainError("PROFILE_ARCHIVE_TOO_LARGE", "ZIP sesi melebihi batas 128 MiB.", status_code=413)
        return profile_operation(
            lambda: context.executor.validate_profile_session(data),
            "PROFILE_VALIDATION_FAILED",
            "Worker tidak dapat memvalidasi sesi TDL.",
        )

    @app.post("/internal/v1/profiles/login/{operation_id}", dependencies=[Depends(authorize)])
    def start_profile_login(operation_id: str, body: dict[str, Any]):
        method = str(body.get("method") or "")
        phone = str(body.get("phone") or "")
        return profile_operation(
            lambda: context.executor.start_profile_login(operation_id, method, phone),
            "PROFILE_LOGIN_FAILED",
            "Worker tidak dapat memulai login TDL.",
        )

    @app.post("/internal/v1/profiles/login/{operation_id}/input", dependencies=[Depends(authorize)])
    def profile_login_input(operation_id: str, body: dict[str, Any]):
        return profile_operation(
            lambda: context.executor.profile_login_input(
                operation_id, str(body.get("field") or ""), str(body.get("value") or "")
            ),
            "PROFILE_LOGIN_INPUT_FAILED",
            "Worker tidak dapat menerima input login.",
        )

    @app.get("/internal/v1/profiles/login/{operation_id}", dependencies=[Depends(authorize)])
    def profile_login_state(operation_id: str):
        state = dict(profile_operation(
            lambda: context.executor.profile_login_state(operation_id),
            "PROFILE_LOGIN_STATUS_FAILED",
            "Worker tidak dapat membaca status login.",
        ))
        # The account identifier is returned separately by the validation
        # endpoint after the web flow completes, never in the login poll.
        state.pop("telegram_user_id", None)
        return state

    @app.get("/internal/v1/profiles/login/{operation_id}/bundle", dependencies=[Depends(authorize)])
    def profile_login_bundle(operation_id: str):
        state = profile_operation(
            lambda: context.executor.profile_login_state(operation_id),
            "PROFILE_LOGIN_STATUS_FAILED",
            "Worker tidak dapat membaca status login.",
        )
        path = profile_operation(
            lambda: context.executor.profile_login_bundle_path(operation_id),
            "PROFILE_LOGIN_BUNDLE_FAILED",
            "Worker tidak dapat mengambil sesi login.",
        )
        if path is None or not path.is_file():
            raise DomainError("PROFILE_LOGIN_NOT_READY", "Sesi login belum siap.", status_code=409)
        headers = {}
        if state.get("telegram_user_id") is not None:
            headers["X-Telegram-User-ID"] = str(int(state["telegram_user_id"]))
        data = profile_operation(
            path.read_bytes,
            "PROFILE_LOGIN_BUNDLE_FAILED",
            "Worker tidak dapat mengambil sesi login.",
        )
        return Response(data, media_type="application/zip", headers=headers)

    @app.delete("/internal/v1/profiles/login/{operation_id}", dependencies=[Depends(authorize)])
    def cancel_profile_login(operation_id: str):
        return {"cancelled": context.executor.cancel_profile_login(operation_id)}

    @app.put("/internal/v1/profiles/{profile}/session", dependencies=[Depends(authorize)])
    async def install_profile_bundle(
        profile: str,
        request: Request,
        telegram_user_id: int = Header(alias="X-Telegram-User-ID"),
        provisioning_id: str = Header(default="", alias="X-Provisioning-ID"),
        install_run_id: str = Header(default="", alias="X-Profile-Install-Run-ID"),
        install_revision: int = Header(default=0, alias="X-Profile-Install-Revision"),
    ):
        data = await request.body()
        if len(data) > MAX_PROFILE_BUNDLE_BYTES:
            raise DomainError("PROFILE_ARCHIVE_TOO_LARGE", "Bundle profil melebihi batas.", status_code=413)
        install_kwargs = {}
        if install_run_id and install_revision > 0:
            install_kwargs = {"install_run_id": install_run_id, "install_revision": install_revision}
        return profile_operation(
            lambda: context.executor.install_profile_bundle(
                profile,
                telegram_user_id,
                data,
                provisioning_id,
                **install_kwargs,
            ),
            "PROFILE_INSTALL_FAILED",
            "Worker tidak dapat memasang sesi profil.",
        )

    @app.post(
        "/internal/v1/profiles/distributions/{operation_id}",
        dependencies=[Depends(authorize)],
    )
    def distribute_vault_profile(operation_id: str, body: dict[str, Any]):
        allowed = {
            "worker", "profile", "revision", "telegram_user_id", "message_ids",
            "archive_sha256", "bundle_sha256",
            "event_sequence_start",
            "channel_ref",
        }
        if (
            set(body) != allowed
            or not re.fullmatch(r"[0-9a-fA-F-]{36}", operation_id)
            or not valid_worker_name(str(body.get("worker") or ""))
            or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", str(body.get("profile") or ""))
            or type(body.get("revision")) is not int or int(body["revision"]) < 1
            or type(body.get("telegram_user_id")) is not int or int(body["telegram_user_id"]) < 1
            or not isinstance(body.get("message_ids"), list) or not body["message_ids"]
            or len(body["message_ids"]) > 100
            or any(type(message_id) is not int or message_id < 1 for message_id in body["message_ids"])
            or len(set(body["message_ids"])) != len(body["message_ids"])
            or not re.fullmatch(r"[a-f0-9]{64}", str(body.get("archive_sha256") or ""))
            or not re.fullmatch(r"[a-f0-9]{64}", str(body.get("bundle_sha256") or ""))
            or type(body.get("event_sequence_start")) is not int or int(body["event_sequence_start"]) < 0
            or not isinstance(body.get("channel_ref"), str) or not body["channel_ref"].strip() or len(body["channel_ref"]) > 200
        ):
            raise DomainError(
                "PROFILE_DISTRIBUTION_METADATA_INVALID",
                "Metadata distribusi profil tidak valid.",
                status_code=422,
            )
        expected_worker = str(getattr(context.config, "backup_node_name", "") or "").strip().lower()
        if str(body["worker"]) != expected_worker:
            raise DomainError(
                "PROFILE_DISTRIBUTION_WORKER_MISMATCH",
                "Operasi ini ditujukan ke worker lain.",
                status_code=403,
            )
        distribute = getattr(context.executor, "distribute_profile_bundle", None)
        if not callable(distribute):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung distribusi Vault.",
                status_code=409,
            )
        try:
            result = distribute(operation_id, body)
        except Exception as exc:
            raw = str(getattr(exc, "code", "") or str(exc))
            code = (
                raw
                if re.fullmatch(r"(?:PROFILE|BACKUP_CHANNEL)_[A-Z0-9_-]{1,56}", raw)
                else "PROFILE_DISTRIBUTION_FAILED"
            )
            raise DomainError(
                code,
                "Worker gagal memasang revision Vault secara aman.",
                status_code=409,
            ) from None
        if not isinstance(result, dict) or result.get("ready") is not True:
            raise DomainError(
                "PROFILE_DISTRIBUTION_NOT_CONFIRMED",
                "Worker tidak mengonfirmasi pemasangan revision Vault.",
                status_code=409,
            )
        return result

    @app.put(
        "/internal/v1/profiles/distributions/{operation_id}/artifact",
        dependencies=[Depends(authorize)],
    )
    async def distribute_vault_profile_artifact(
        operation_id: str,
        request: Request,
        profile: str = Header(alias="X-Profile-Name"),
        worker: str = Header(alias="X-Profile-Worker"),
        revision: int = Header(alias="X-Profile-Revision"),
        telegram_user_id: int = Header(alias="X-Telegram-User-ID"),
        archive_sha256: str = Header(alias="X-Archive-SHA256"),
        bundle_sha256: str = Header(alias="X-Bundle-SHA256"),
        event_sequence_start: int = Header(default=0, alias="X-Event-Sequence-Start"),
    ):
        if (
            not re.fullmatch(r"[0-9a-fA-F-]{36}", operation_id)
            or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", profile)
            or not valid_worker_name(worker)
            or revision < 1
            or telegram_user_id < 1
            or event_sequence_start < 0
            or not re.fullmatch(r"[a-f0-9]{64}", archive_sha256)
            or not re.fullmatch(r"[a-f0-9]{64}", bundle_sha256)
        ):
            raise DomainError(
                "PROFILE_DISTRIBUTION_METADATA_INVALID",
                "Metadata distribusi profil tidak valid.",
                status_code=422,
            )
        expected_worker = str(
            getattr(context.config, "backup_node_name", "") or ""
        ).strip().lower()
        if worker != expected_worker:
            raise DomainError(
                "PROFILE_DISTRIBUTION_WORKER_MISMATCH",
                "Operasi ini ditujukan ke worker lain.",
                status_code=403,
            )
        content_length = request.headers.get("content-length", "")
        if content_length:
            try:
                if int(content_length) > MAX_PROFILE_BUNDLE_BYTES + 28:
                    raise DomainError(
                        "PROFILE_ARCHIVE_TOO_LARGE",
                        "Bundle profil melebihi batas.",
                        status_code=413,
                    )
            except ValueError:
                raise DomainError(
                    "PROFILE_DISTRIBUTION_METADATA_INVALID",
                    "Metadata distribusi profil tidak valid.",
                    status_code=422,
                ) from None
        encrypted_artifact = await request.body()
        if not encrypted_artifact or len(encrypted_artifact) > MAX_PROFILE_BUNDLE_BYTES + 28:
            raise DomainError(
                "PROFILE_ARCHIVE_TOO_LARGE",
                "Bundle profil melebihi batas.",
                status_code=413,
            )
        distribute = getattr(context.executor, "distribute_profile_bundle", None)
        if not callable(distribute):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung distribusi Vault.",
                status_code=409,
            )
        payload = {
            "worker": worker,
            "profile": profile,
            "revision": revision,
            "telegram_user_id": telegram_user_id,
            "message_ids": [],
            "archive_sha256": archive_sha256,
            "bundle_sha256": bundle_sha256,
            "channel_ref": "",
            "event_sequence_start": event_sequence_start,
        }
        try:
            result = distribute(
                operation_id, payload, encrypted_artifact=encrypted_artifact
            )
        except Exception as exc:
            raw = str(getattr(exc, "code", "") or str(exc))
            code = (
                raw
                if re.fullmatch(r"PROFILE_[A-Z0-9_-]{1,56}", raw)
                else "PROFILE_DISTRIBUTION_FAILED"
            )
            raise DomainError(
                code,
                "Worker gagal memasang revision Vault secara aman.",
                status_code=409,
            ) from None
        if not isinstance(result, dict) or result.get("ready") is not True:
            raise DomainError(
                "PROFILE_DISTRIBUTION_NOT_CONFIRMED",
                "Worker tidak mengonfirmasi pemasangan revision Vault.",
                status_code=409,
            )
        return result

    @app.get("/internal/v1/profiles/{profile}/session", dependencies=[Depends(authorize)])
    def export_profile_bundle(profile: str):
        try:
            user_id, data = profile_operation(
                lambda: context.executor.export_profile_bundle(profile),
                "PROFILE_EXPORT_FAILED",
                "Worker tidak dapat mengekspor sesi profil.",
            )
        except DomainError as exc:
            if exc.code == "PROFILE_SESSION_INVALID":
                raise DomainError("PROFILE_SESSION_UNAVAILABLE", exc.message, status_code=409) from exc
            raise
        return Response(
            data,
            media_type="application/zip",
            headers={"X-Telegram-User-ID": str(user_id)},
        )

    @app.get("/internal/v1/profiles/{profile}/session/diagnostics", dependencies=[Depends(authorize)])
    def diagnose_profile_export(profile: str):
        diagnose = getattr(context.executor, "diagnose_profile_export", None)
        if not callable(diagnose):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung diagnosis sesi profil.",
                status_code=404,
            )
        try:
            result = diagnose(profile)
        except ValueError as exc:
            known_codes = {
                "PROFILE_IDENTITY_MISSING", "PROFILE_IDENTITY_INVALID", "PROFILE_IDENTITY_UNSAFE",
                "PROFILE_ROOT_SESSION_MISSING", "PROFILE_USER1_SESSION_MISSING",
                "PROFILE_ROOT_SESSION_EMPTY", "PROFILE_USER1_SESSION_EMPTY",
                "PROFILE_SESSION_UNSAFE", "PROFILE_SESSION_UNREADABLE", "PROFILE_SESSION_BUSY",
                "PROFILE_SESSION_UNAVAILABLE",
            }
            code = str(exc) if str(exc) in known_codes else "PROFILE_SESSION_UNAVAILABLE"
            return {
                "ready": False,
                "reason_codes": [code],
                "checks": [{"name": "profile_session", "ready": False, "code": code}],
            }
        except Exception:
            LOGGER.warning("Worker profile diagnosis failed")
            raise DomainError(
                "PROFILE_DIAGNOSTICS_FAILED",
                "Worker tidak dapat memeriksa sesi profil.",
                status_code=503,
            ) from None
        if not isinstance(result, dict):
            raise DomainError(
                "PROFILE_DIAGNOSTICS_FAILED",
                "Worker tidak dapat memeriksa sesi profil.",
                status_code=503,
            )
        return result

    @app.get("/internal/v1/profiles/{profile}/tdl-diagnostics", dependencies=[Depends(authorize)])
    def diagnose_profile_tdl(profile: str):
        normalized = normalize_profile_name(profile)
        if not normalized:
            raise DomainError("PROFILE_NAME_INVALID", "Nama profil tidak valid.", status_code=422)
        diagnose = getattr(context.executor, "diagnose_profile_tdl", None)
        if not callable(diagnose):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung diagnosis TDL.",
                status_code=404,
            )
        try:
            result = diagnose(normalized)
        except Exception:
            LOGGER.warning("Worker TDL profile diagnosis failed")
            raise DomainError(
                "PROFILE_TDL_DIAGNOSTICS_FAILED",
                "Worker tidak dapat memeriksa sesi TDL.",
                status_code=503,
            ) from None
        if not isinstance(result, dict):
            raise DomainError(
                "PROFILE_TDL_DIAGNOSTICS_FAILED",
                "Worker tidak dapat memeriksa sesi TDL.",
                status_code=503,
            )
        allowed_codes = PROFILE_TDL_DIAGNOSTIC_CODES
        sessions = []
        raw_sessions = result.get("sessions")
        if isinstance(raw_sessions, list):
            for item in raw_sessions:
                if not isinstance(item, dict) or item.get("name") not in {"root", "user1"}:
                    continue
                raw_code = str(item.get("code") or "PROFILE_SESSION_UNAVAILABLE")
                code = raw_code if raw_code in allowed_codes else "PROFILE_SESSION_UNAVAILABLE"
                sessions.append({
                    "name": item["name"],
                    "ready": bool(item.get("ready")),
                    "code": code,
                    "identity_matches_metadata": bool(item.get("identity_matches_metadata")),
                })
        reasons = result.get("reason_codes")
        safe_reasons = [
            str(code) for code in reasons
            if isinstance(reasons, list) and str(code) in allowed_codes
        ] if isinstance(reasons, list) else []
        raw_worker_name = str(getattr(context.config, "backup_node_name", "worker") or "worker")
        worker_name = raw_worker_name if valid_worker_name(raw_worker_name) else "worker"
        fingerprint = str(result.get("fingerprint") or "").strip().lower()
        if not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            fingerprint = ""
        return {
            "worker": worker_name,
            "profile": normalized,
            "checked_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "ready": bool(result.get("ready")),
            "identity_match": bool(result.get("identity_match")),
            "reason_codes": safe_reasons,
            "sessions": sessions,
            "fingerprint": fingerprint,
        }

    @app.post("/internal/v1/profiles/{profile}/session/commit", dependencies=[Depends(authorize)])
    def commit_profile_bundle(profile: str, body: dict[str, Any]):
        install_kwargs = {}
        if body.get("install_run_id") and type(body.get("revision")) is int and body.get("revision", 0) > 0:
            install_kwargs = {
                "install_run_id": str(body["install_run_id"]),
                "install_revision": int(body["revision"]),
            }
        return {
            "committed": context.executor.commit_profile_bundle(
                profile,
                str(body.get("operation_id") or ""),
                **install_kwargs,
            )
        }

    @app.delete("/internal/v1/profiles/{profile}/session", dependencies=[Depends(authorize)])
    def rollback_profile_bundle(profile: str, operation_id: str = Query(..., min_length=1, max_length=64)):
        return {"rolled_back": context.executor.rollback_profile_bundle(profile, operation_id)}

    @app.get("/internal/v1/runtime-settings", dependencies=[Depends(authorize)])
    def runtime_settings():
        return context.executor.worker_settings()

    @app.put("/internal/v1/runtime-settings", dependencies=[Depends(authorize)])
    def update_runtime_settings(body: WorkerRuntimeSettingsRequest):
        values = body.model_dump(exclude_unset=True) if hasattr(body, "model_dump") else body.dict(exclude_unset=True)
        return context.executor.update_worker_settings(values)

    @app.get(
        "/internal/v1/tts/artifacts/{job_id}/{artifact_ref}",
        dependencies=[Depends(authorize)],
        include_in_schema=False,
    )
    def tts_artifact(job_id: str, artifact_ref: str):
        path = context.executor.tts_artifact_path(job_id, artifact_ref)
        if path is None:
            raise DomainError("TTS_ARTIFACT_NOT_FOUND", "Audio artifact tidak ditemukan.", status_code=404)
        return FileResponse(path, media_type="audio/mpeg", filename=path.name)

    @app.get("/internal/v1/workspace/tree", dependencies=[Depends(authorize)])
    def workspace_tree(path: str = Query("/workspace", min_length=1, max_length=4096)):
        return context.executor.workspace_tree(path)

    @app.get("/internal/v1/workspace/disk", dependencies=[Depends(authorize)])
    def workspace_disk():
        return context.executor.workspace_disk()

    @app.get("/internal/v1/quickmode/scan", dependencies=[Depends(authorize)])
    def quickmode_scan():
        return context.executor.quickmode_scan()

    @app.post("/internal/v1/quickmode/verify", dependencies=[Depends(authorize)])
    def quickmode_verify(body: dict[str, Any]):
        stage_job_id = str(body.get("stage_job_id") or "").strip()
        if not stage_job_id:
            raise DomainError(
                "STAGE_JOB_ID_REQUIRED",
                "stage_job_id wajib diisi.",
                status_code=422,
            )
        return context.executor.quickmode_verify(
            stage_job_id,
            str(body.get("expected_phase") or "uploading"),
        )

    @app.delete(
        "/internal/v1/quickmode/staging/{stage_job_id}",
        dependencies=[Depends(authorize)],
    )
    def quickmode_delete_stage(stage_job_id: str):
        return context.executor.quickmode_delete(stage_job_id)

    @app.post("/internal/v1/commands", dependencies=[Depends(authorize)])
    def accept_command(body: dict[str, Any]):
        accept = getattr(context.executor, "accept_durable_command", None)
        if not callable(accept):
            raise DomainError(
                "DURABLE_COMMANDS_NOT_READY",
                "Jurnal command worker belum siap.",
                status_code=503,
            )
        return accept(body)

    @app.get(
        "/internal/v1/commands/{command_id}", dependencies=[Depends(authorize)]
    )
    def durable_command_status(
        command_id: str = ApiPath(min_length=1, max_length=160),
    ):
        lookup = getattr(context.executor, "durable_command_status", None)
        snapshot = lookup(command_id) if callable(lookup) else None
        if snapshot is None:
            raise DomainError(
                "WORKER_COMMAND_NOT_FOUND",
                "Command worker tidak ditemukan.",
                status_code=404,
            )
        return snapshot

    @app.post("/internal/v1/jobs", dependencies=[Depends(authorize)])
    def submit_job(body: WorkerJobRequest):
        payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
        if not payload.get("execution"):
            payload.pop("execution", None)
        if payload.get("event_sequence_start") is None:
            payload.pop("event_sequence_start", None)
        if payload.get("attempt") is None:
            payload.pop("attempt", None)
        if payload.get("worker") is None:
            payload.pop("worker", None)
        return {"position": context.executor.enqueue(payload), "job_id": body.job_id}

    @app.get(
        "/internal/v1/jobs/active",
        dependencies=[Depends(authorize)],
    )
    def active_jobs():
        snapshot = getattr(context.executor, "active_jobs_snapshot", None)
        if not callable(snapshot):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung daftar job aktif.",
                status_code=404,
            )
        return snapshot()

    @app.post(
        "/internal/v1/jobs/orphan-scan",
        dependencies=[Depends(authorize)],
    )
    def orphan_scan(body: dict[str, Any] | None = None):
        scanner = getattr(context.executor, "scan_orphan_jobs", None)
        if not callable(scanner):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung pemindaian job orphan.",
                status_code=404,
            )
        payload = body if isinstance(body, dict) else {}
        ignore_grace = bool(payload.get("ignore_grace", True))
        worker_name = str(payload.get("worker") or "").strip() or None
        return scanner(
            worker_name=worker_name,
            ignore_grace=ignore_grace,
            skip_if_idle=False,
        )

    @app.post(
        "/internal/v1/jobs/progress-snapshots",
        dependencies=[Depends(authorize)],
    )
    def job_progress_snapshots(body: WorkerProgressSnapshotsRequest):
        job_ids = [str(job_id or "").strip() for job_id in body.job_ids]
        if any(not job_id or len(job_id) > 160 for job_id in job_ids):
            raise DomainError(
                "JOB_PROGRESS_SNAPSHOT_REQUEST_INVALID",
                "Daftar job untuk refresh tidak valid.",
                status_code=422,
            )
        lookup = getattr(context.executor, "durable_job_progress_snapshots", None)
        if not callable(lookup):
            raise DomainError(
                "WORKER_UPDATE_REQUIRED",
                "Worker belum mendukung refresh progres job.",
                status_code=404,
            )
        return {"items": lookup(job_ids)}

    @app.post(
        "/internal/v1/jobs/{job_id}/cancel", dependencies=[Depends(authorize)]
    )
    def cancel_job(job_id: str, body: dict[str, Any] | None = None):
        raw_attempt = body.get("attempt") if isinstance(body, dict) else None
        try:
            attempt = max(1, int(raw_attempt)) if raw_attempt is not None else None
        except (TypeError, ValueError):
            raise DomainError(
                "JOB_ATTEMPT_INVALID",
                "Attempt job untuk pembatalan tidak valid.",
                status_code=422,
            ) from None
        accepted = bool(
            context.executor.cancel(job_id, attempt=attempt)
            if attempt is not None
            else context.executor.cancel(job_id)
        )
        return {"accepted": accepted}

    @app.post(
        "/internal/v1/jobs/{job_id}/pause", dependencies=[Depends(authorize)]
    )
    def pause_job(job_id: str):
        return {"paused": context.executor.pause(job_id)}

    @app.post(
        "/internal/v1/jobs/{job_id}/resume", dependencies=[Depends(authorize)]
    )
    def resume_job(job_id: str, body: dict[str, Any]):
        return {
            "resumed": context.executor.resume(
                job_id, body.get("event_sequence_start")
            )
        }

    @app.get(
        "/internal/v1/jobs/{job_id}/log-snapshot",
        dependencies=[Depends(authorize)],
    )
    def job_log_snapshot(job_id: str):
        snapshot = context.executor.job_log_snapshot(job_id)
        if snapshot is None:
            raise DomainError(
                "JOB_LOG_NOT_ACTIVE",
                "Snapshot log aktif tidak ditemukan.",
                status_code=404,
            )
        return {"log": snapshot}

    return app


def _error(
    request: Request, code: str, message: str, status_code: int
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": {},
                "request_id": getattr(request.state, "request_id", ""),
            }
        },
    )
