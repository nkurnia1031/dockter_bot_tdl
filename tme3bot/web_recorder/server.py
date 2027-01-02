"""Lightweight HTTP service for the Web Video Recorder add-on container."""

from __future__ import annotations

import hmac
import json
import os
import socket
import threading
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from tme3bot.web_recorder.engine import (
    DEFAULT_PROXY_BYPASS,
    record_web_video,
    warmup_standby_browser,
    redact_url_for_log,
    redact_urls_in_text,
    resolve_output_dir,
    utc_now_iso,
    validate_http_url,
)

MAX_RETAINED_JOBS = 100
ACTIVE_STATES = frozenset(("queued", "opening", "starting_player", "recording", "remuxing"))


class JobCancelConflictError(RuntimeError):
    """Raised when attempting to cancel a job that has already completed."""


class JobRetryConflictError(RuntimeError):
    """Raised when attempting to retry a job that is still active."""


class JobRemoveConflictError(RuntimeError):
    """Raised when attempting to remove a job that is still active."""


class WebRecorderJobStore:
    """In-memory job tracker + single-worker (or configurable) background runner."""

    def __init__(
        self,
        *,
        workspace_root: str | Path = "/workspace",
        brave_path: str = "/usr/bin/brave-browser",
        tor_socks_url: str = "socks5://127.0.0.1:9050",
        max_concurrent: int = 1,
        runner: Callable[..., dict[str, Any]] = record_web_video,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.brave_path = brave_path
        self.tor_socks_url = tor_socks_url
        self._max_concurrent = max(1, int(max_concurrent))
        self._executor = ThreadPoolExecutor(
            max_workers=self._max_concurrent,
            thread_name_prefix="web-recorder-worker",
        )
        self._runner = runner
        self._lock = threading.Lock()
        self._jobs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cancel_events: dict[str, threading.Event] = {}
        self._retry_params: dict[str, dict[str, Any]] = {}

    def _prune_locked(self) -> None:
        while len(self._jobs) > MAX_RETAINED_JOBS:
            oldest_id = next(iter(self._jobs))
            if self._jobs[oldest_id].get("state") in ACTIVE_STATES:
                break
            self._jobs.pop(oldest_id, None)
            self._cancel_events.pop(oldest_id, None)
            self._retry_params.pop(oldest_id, None)

    def submit(
        self,
        *,
        url: str,
        output_subdir: str = "web-recordings",
        filename: str | None = None,
        cookies: str | None = None,
        use_tor: bool = True,
        proxy_bypass: str | None = None,
        stall_timeout_sec: int = 30,
        max_duration_sec: int = 3600,
    ) -> dict[str, Any]:
        clean_url = validate_http_url(url)
        output_dir = resolve_output_dir(self.workspace_root, output_subdir)
        rel_subdir = str(output_dir.relative_to(self.workspace_root))
        clean_stall_timeout = max(10, min(300, int(stall_timeout_sec)))
        clean_max_duration = max(60, min(14400, int(max_duration_sec)))
        job_id = uuid.uuid4().hex[:12]
        cancel_ev = threading.Event()
        now = utc_now_iso()
        job: dict[str, Any] = {
            "id": job_id,
            "url": redact_url_for_log(clean_url),
            "output_subdir": rel_subdir,
            "use_tor": bool(use_tor),
            "has_cookies": bool(str(cookies or "").strip()),
            "state": "queued",
            "title": "",
            "current_time": 0.0,
            "duration": 0.0,
            "percent": 0.0,
            "width": 0,
            "height": 0,
            "size_bytes": 0,
            "output_file": "",
            "filename": "",
            "stopped_by": "",
            "message": "Menunggu antrean...",
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        retry_params: dict[str, Any] = {
            "url": clean_url,
            "output_subdir": rel_subdir,
            "filename": filename,
            "cookies": cookies,
            "use_tor": bool(use_tor),
            "proxy_bypass": proxy_bypass,
            "stall_timeout_sec": clean_stall_timeout,
            "max_duration_sec": clean_max_duration,
        }
        with self._lock:
            self._jobs[job_id] = job
            self._cancel_events[job_id] = cancel_ev
            self._retry_params[job_id] = retry_params
            self._prune_locked()
            snapshot = dict(job)

        bypass = DEFAULT_PROXY_BYPASS if proxy_bypass is None else str(proxy_bypass)
        self._executor.submit(
            self._run_job,
            job_id=job_id,
            url=clean_url,
            output_dir=output_dir,
            filename=filename,
            cookies=cookies,
            use_tor=bool(use_tor),
            proxy_bypass=bypass,
            stall_timeout_sec=clean_stall_timeout,
            max_duration_sec=clean_max_duration,
            cancel_event=cancel_ev,
        )
        return snapshot

    def _update(self, job_id: str, fields: dict[str, Any]) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.update(fields)
            job["updated_at"] = utc_now_iso()

    def _run_job(
        self,
        *,
        job_id: str,
        url: str,
        output_dir: Path,
        filename: str | None,
        cookies: str | None,
        use_tor: bool,
        proxy_bypass: str,
        stall_timeout_sec: int,
        max_duration_sec: int,
        cancel_event: threading.Event,
    ) -> None:
        if cancel_event.is_set():
            self._update(job_id, {"state": "cancelled", "stopped_by": "cancelled", "message": "Dibatalkan."})
            return
        try:
            self._runner(
                url=url,
                output_dir=output_dir,
                filename_override=filename,
                cookies_raw=cookies,
                use_tor=use_tor,
                tor_socks_url=self.tor_socks_url,
                proxy_bypass=proxy_bypass,
                brave_path=self.brave_path,
                stall_timeout_sec=stall_timeout_sec,
                max_duration_sec=max_duration_sec,
                cancel_event=cancel_event,
                on_progress=lambda fields: self._update(job_id, fields),
            )
        except Exception as exc:
            state = "cancelled" if cancel_event.is_set() else "failed"
            self._update(
                job_id,
                {
                    "state": state,
                    "stopped_by": "cancelled" if state == "cancelled" else "error",
                    "error": "" if state == "cancelled" else redact_urls_in_text(str(exc))[:400],
                    "message": "Dibatalkan." if state == "cancelled" else "Rekaman gagal.",
                },
            )

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in reversed(list(self._jobs.values()))]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job is not None else None

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.get("state") == "completed":
                raise JobCancelConflictError("Job sudah selesai dan tidak dapat dibatalkan.")
            if job.get("state") in ("failed", "cancelled"):
                return dict(job)
            ev = self._cancel_events.get(job_id)
            if ev is not None:
                ev.set()
            job["message"] = "Membatalkan rekaman..."
            job["updated_at"] = utc_now_iso()
            return dict(job)

    def retry_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.get("state") in ACTIVE_STATES:
                raise JobRetryConflictError("Job rekaman masih aktif dan tidak dapat dicoba ulang.")
            saved = self._retry_params.get(job_id)
            if saved is None:
                return None
            params = dict(saved)
        return self.submit(**params)

    def remove_job(self, job_id: str, *, force: bool = True) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            was_active = job.get("state") in ACTIVE_STATES
            if was_active and not force:
                raise JobRemoveConflictError("Hentikan job rekaman terlebih dahulu sebelum menghapus.")
            if was_active:
                ev = self._cancel_events.get(job_id)
                if ev is not None:
                    ev.set()
            self._jobs.pop(job_id, None)
            self._cancel_events.pop(job_id, None)
            self._retry_params.pop(job_id, None)
            return {"removed": True, "id": job_id, "cancelled": was_active}

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.get("state") in ACTIVE_STATES)


def _check_tor_port(tor_socks_url: str = "socks5://127.0.0.1:9050") -> bool:
    parts = urlsplit(str(tor_socks_url or ""))
    host = parts.hostname or "127.0.0.1"
    port = parts.port or 9050
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def create_server(
    *,
    host: str = "0.0.0.0",
    port: int = 8092,
    store: WebRecorderJobStore | None = None,
    auth_token: str = "",
) -> ThreadingHTTPServer:
    job_store = store or WebRecorderJobStore(
        workspace_root=os.getenv("UTILITY_WORKSPACE_ROOT", "/workspace"),
        brave_path=os.getenv("WEB_RECORDER_BRAVE_PATH", "/usr/bin/brave-browser"),
        tor_socks_url=os.getenv("WEB_RECORDER_TOR_SOCKS", "socks5://127.0.0.1:9050"),
        max_concurrent=int(os.getenv("WEB_RECORDER_MAX_CONCURRENT", "1")),
    )
    expected_token = str(auth_token or "").strip()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: object) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            if not expected_token:
                return True
            header = self.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return False
            token = header[7:].strip()
            if not hmac.compare_digest(token, expected_token):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return False
            return True

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length > 256 * 1024:
                raise ValueError("Payload terlalu besar.")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Payload harus berupa JSON object.")
            return data

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/healthz":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "tor_ready": _check_tor_port(job_store.tor_socks_url),
                        "active_jobs": job_store.active_count(),
                    },
                )
                return
            if not self._check_auth():
                return
            if path == "/jobs":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "tor_ready": _check_tor_port(job_store.tor_socks_url),
                        "active_jobs": job_store.active_count(),
                        "jobs": job_store.list_jobs(),
                    },
                )
                return
            if path.startswith("/jobs/"):
                job_id = path[len("/jobs/") :]
                job = job_store.get_job(job_id)
                if job is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "job not found"})
                    return
                self._send_json(HTTPStatus.OK, {"job": job})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/jobs":
                try:
                    data = self._read_json()
                    job = job_store.submit(
                        url=str(data.get("url") or ""),
                        output_subdir=str(data.get("output_subdir") or "web-recordings"),
                        filename=str(data["filename"]) if data.get("filename") else None,
                        cookies=str(data["cookies"]) if data.get("cookies") else None,
                        use_tor=bool(data.get("use_tor", True)),
                        proxy_bypass=str(data["proxy_bypass"]) if "proxy_bypass" in data and data["proxy_bypass"] is not None else None,
                        stall_timeout_sec=int(data.get("stall_timeout_sec", 30)),
                        max_duration_sec=int(data.get("max_duration_sec", 3600)),
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.ACCEPTED, {"job": job})
                return

            if path.startswith("/jobs/") and path.endswith("/cancel"):
                job_id = path[len("/jobs/") : -len("/cancel")].strip("/")
                try:
                    job = job_store.cancel_job(job_id)
                except JobCancelConflictError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                if job is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "job not found"})
                    return
                self._send_json(HTTPStatus.OK, {"job": job})
                return

            if path.startswith("/jobs/") and path.endswith("/retry"):
                job_id = path[len("/jobs/") : -len("/retry")].strip("/")
                try:
                    job = job_store.retry_job(job_id)
                except JobRetryConflictError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                if job is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "job not found"})
                    return
                self._send_json(HTTPStatus.ACCEPTED, {"job": job})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_DELETE(self) -> None:
            if not self._check_auth():
                return
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path.startswith("/jobs/"):
                job_id = path[len("/jobs/") :].strip("/")
                if not job_id or "/" in job_id:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                try:
                    removed = job_store.remove_job(job_id, force=True)
                except JobRemoveConflictError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
                    return
                if removed is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "job not found"})
                    return
                self._send_json(HTTPStatus.OK, removed)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.job_store = job_store  # type: ignore[attr-defined]
    return srv


def main() -> None:
    host = os.getenv("WEB_RECORDER_HOST", "0.0.0.0")
    port = int(os.getenv("WEB_RECORDER_PORT", "8092"))
    token = os.getenv("WEB_RECORDER_TOKEN", "")
    server = create_server(host=host, port=port, auth_token=token)
    job_store = getattr(server, "job_store", None)
    if job_store is not None and job_store._runner is record_web_video:
        job_store._executor.submit(
            warmup_standby_browser,
            brave_path=job_store.brave_path,
            use_tor=True,
            tor_socks_url=job_store.tor_socks_url,
        )
    print(f"web-recorder listening on {host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
