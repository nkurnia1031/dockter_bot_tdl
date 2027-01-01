"""HTTP client used by tme3bot Gateway to communicate with web-recorder service."""

from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class WebRecorderClientError(RuntimeError):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class WebRecorderClient:
    def __init__(self, base_url: str, *, token: str = "", timeout: float = 10.0) -> None:
        self.base_url = str(base_url or "").rstrip("/")
        self.token = str(token or "").strip()
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.base_url:
            raise WebRecorderClientError("WEB_RECORDER_URL belum dikonfigurasi.", status_code=503)
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            detail = ""
            try:
                body = json.loads(exc.read().decode("utf-8", errors="replace"))
                if isinstance(body, dict):
                    detail = str(body.get("error") or "")
            except Exception:
                pass
            raise WebRecorderClientError(
                detail or f"Web Recorder menolak permintaan (HTTP {exc.code}).",
                status_code=exc.code if 400 <= exc.code < 600 else 502,
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise WebRecorderClientError("Layanan Web Recorder tidak dapat dijangkau.", status_code=503) from exc

    def status(self) -> dict[str, Any]:
        try:
            data = self._request("GET", "/jobs")
            return {"available": True, **data}
        except WebRecorderClientError as exc:
            if exc.status_code == 503:
                return {"available": False, "tor_ready": False, "active_jobs": 0, "jobs": [], "error": str(exc)}
            raise

    def submit_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/jobs", payload)

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        return self._request("POST", f"/jobs/{quote(str(job_id), safe='')}/cancel", {})

    def retry_job(self, job_id: str) -> dict[str, Any]:
        return self._request("POST", f"/jobs/{quote(str(job_id), safe='')}/retry", {})

    def remove_job(self, job_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/jobs/{quote(str(job_id), safe='')}")
