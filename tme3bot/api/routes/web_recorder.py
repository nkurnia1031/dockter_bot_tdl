"""Gateway API routes for the Web Video Recorder add-on service."""

from __future__ import annotations

import os
from typing import Any

from fastapi import Depends
from pydantic import BaseModel, Field

from tme3bot.domain.models import Actor, DomainError
from tme3bot.web_recorder.client import WebRecorderClient, WebRecorderClientError
from tme3bot.web_recorder.engine import validate_http_url


class WebRecorderJobCreateRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    output_subdir: str = Field(default="web-recordings", max_length=200)
    filename: str | None = Field(default=None, max_length=160)
    cookies: str | None = Field(default=None, max_length=16384)
    use_tor: bool = True
    proxy_bypass: str | None = Field(default=None, max_length=512)
    stall_timeout_sec: int = Field(default=30, ge=10, le=300)
    max_duration_sec: int = Field(default=3600, ge=60, le=14400)


def _build_client(client_override: WebRecorderClient | None = None) -> WebRecorderClient:
    if client_override is not None:
        return client_override
    base_url = os.getenv("WEB_RECORDER_URL", "http://web-recorder:8092").strip()
    token = os.getenv("WEB_RECORDER_TOKEN", "").strip()
    return WebRecorderClient(base_url, token=token)


def _normalize_output_subdir(raw: str | None) -> str:
    subdir = str(raw or "").strip().replace("\\", "/")
    if not subdir:
        return "web-recordings"
    if ".." in subdir.split("/"):
        raise DomainError(
            "WEB_RECORDER_INVALID_OUTPUT",
            "Folder output harus berada di dalam workspace.",
            status_code=400,
        )
    if subdir.startswith("/"):
        if subdir == "/workspace" or subdir.startswith("/workspace/"):
            subdir = subdir[len("/workspace") :].strip("/")
        else:
            raise DomainError(
                "WEB_RECORDER_INVALID_OUTPUT",
                "Folder output harus berada di dalam workspace.",
                status_code=400,
            )
    else:
        subdir = subdir.strip("/")
    clean_parts = [part for part in subdir.split("/") if part and part != "."]
    return "/".join(clean_parts) or "web-recordings"


def _validate_job_id(job_id: str) -> str:
    clean_id = str(job_id or "").strip()
    if not clean_id or not all(ch.isalnum() or ch in "_-" for ch in clean_id) or len(clean_id) > 64:
        raise DomainError("WEB_RECORDER_INVALID_JOB", "ID job tidak valid.", status_code=400)
    return clean_id



def _resolve_workspace_worker(context: Any = None) -> str:
    explicit = os.getenv("WEB_RECORDER_WORKSPACE_WORKER", "").strip()
    if explicit:
        return explicit
    if context is None:
        return ""
    registry = getattr(context, "worker_registry", None)
    if registry is None:
        return ""
    try:
        registered = registry.list()
    except Exception:
        return ""
    if not isinstance(registered, dict):
        return ""
    enabled_names = [
        str(name)
        for name, record in registered.items()
        if isinstance(record, dict) and record.get("enabled", True) is not False
    ]
    if not enabled_names:
        return ""
    config = getattr(context, "config", None)
    bootstrap_endpoints = getattr(config, "worker_endpoints", None)
    if isinstance(bootstrap_endpoints, dict):
        for name in bootstrap_endpoints:
            if name in enabled_names:
                return str(name)
    for preferred in ("worker-local", "local"):
        if preferred in enabled_names:
            return preferred
    return enabled_names[0]


def register_web_recorder_routes(
    app,
    *,
    current_actor,
    context: Any = None,
    client_override: WebRecorderClient | None = None,
) -> None:
    @app.get("/api/v1/web-recorder/status")
    def web_recorder_status(actor: Actor = Depends(current_actor)):
        del actor
        client = _build_client(client_override)
        try:
            payload = client.status()
        except WebRecorderClientError as exc:
            raise DomainError("WEB_RECORDER_ERROR", str(exc), status_code=exc.status_code) from exc
        if isinstance(payload, dict) and not payload.get("workspace_worker"):
            workspace_worker = _resolve_workspace_worker(context)
            if workspace_worker:
                payload = {**payload, "workspace_worker": workspace_worker}
        return payload

    @app.post("/api/v1/web-recorder/jobs", status_code=202)
    def web_recorder_submit(
        body: WebRecorderJobCreateRequest,
        actor: Actor = Depends(current_actor),
    ):
        del actor
        try:
            clean_url = validate_http_url(body.url)
        except ValueError as exc:
            raise DomainError("WEB_RECORDER_INVALID_URL", str(exc), status_code=400) from exc

        subdir = _normalize_output_subdir(body.output_subdir)

        payload: dict[str, Any] = {
            "url": clean_url,
            "output_subdir": subdir,
            "use_tor": body.use_tor,
            "stall_timeout_sec": body.stall_timeout_sec,
            "max_duration_sec": body.max_duration_sec,
        }
        if body.filename:
            payload["filename"] = body.filename.strip()
        if body.cookies:
            payload["cookies"] = body.cookies.strip()
        if body.proxy_bypass is not None:
            payload["proxy_bypass"] = body.proxy_bypass.strip()

        client = _build_client(client_override)
        try:
            return client.submit_job(payload)
        except WebRecorderClientError as exc:
            raise DomainError("WEB_RECORDER_ERROR", str(exc), status_code=exc.status_code) from exc

    @app.post("/api/v1/web-recorder/jobs/{job_id}/cancel")
    def web_recorder_cancel(
        job_id: str,
        actor: Actor = Depends(current_actor),
    ):
        del actor
        clean_id = _validate_job_id(job_id)
        client = _build_client(client_override)
        try:
            return client.cancel_job(clean_id)
        except WebRecorderClientError as exc:
            raise DomainError("WEB_RECORDER_ERROR", str(exc), status_code=exc.status_code) from exc

    @app.post("/api/v1/web-recorder/jobs/{job_id}/retry", status_code=202)
    def web_recorder_retry(
        job_id: str,
        actor: Actor = Depends(current_actor),
    ):
        del actor
        clean_id = _validate_job_id(job_id)
        client = _build_client(client_override)
        try:
            return client.retry_job(clean_id)
        except WebRecorderClientError as exc:
            raise DomainError("WEB_RECORDER_ERROR", str(exc), status_code=exc.status_code) from exc

    @app.delete("/api/v1/web-recorder/jobs/{job_id}")
    def web_recorder_remove(
        job_id: str,
        actor: Actor = Depends(current_actor),
    ):
        del actor
        clean_id = _validate_job_id(job_id)
        client = _build_client(client_override)
        try:
            return client.remove_job(clean_id)
        except WebRecorderClientError as exc:
            raise DomainError("WEB_RECORDER_ERROR", str(exc), status_code=exc.status_code) from exc
