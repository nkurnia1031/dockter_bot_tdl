from __future__ import annotations

import base64
import json
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener, urlopen

from tme3bot.domain.worker_contract import (
    CAP_DURABLE_COMMANDS_V1,
    CAP_PROFILE_READINESS_CANARY,
    CAP_JOB_CONTROL,
    CAP_JOB_CANCEL_ATTEMPT,
    CAP_JOB_LOG_SNAPSHOT,
    CAP_QUICKMODE_SCAN,
    CAP_QUICKMODE_STAGING,
    CAP_SAFELINK_RESOLVE,
    CAP_SHARED_EXPORT_CURSOR,
    CAP_QUICKMODE_DELETE,
    CAP_QUICKMODE_VERIFY,
    CAP_TTS,
    CAP_BACKUP_VERIFY,
    CAP_WORKSPACE_TREE,
    WORKER_JOB_CAPABILITIES,
    require_worker_contract,
)
from tme3bot.domain.models import DomainError
from tme3bot.profile_provisioning import profile_transfer_is_secure
from tme3bot.worker_registry import WorkerRegistry


# Cloudflare rejects urllib's generic Python-urllib value on worker hostnames.
WORKER_CLIENT_USER_AGENT = "tme3bot-worker-client/1"


_DEFAULT_MTLS_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("/data/mtls/client.crt", "/data/mtls/client.key"),
    ("/database/mtls/client.crt", "/database/mtls/client.key"),
)


def gateway_client_ssl_context(
    *,
    default_candidates: tuple[tuple[str, str], ...] = _DEFAULT_MTLS_CANDIDATES,
) -> ssl.SSLContext | None:
    """Return an SSLContext with mTLS client cert/key when configured via env or persistent volume."""
    cert_path = os.environ.get("GATEWAY_CLIENT_CERT", "").strip()
    key_path = os.environ.get("GATEWAY_CLIENT_KEY", "").strip()
    ca_path = os.environ.get("GATEWAY_CA_CERT", "").strip()
    if not cert_path and not key_path and os.environ.get("BACKEND_API_URL", "").strip():
        for cand_cert, cand_key in default_candidates:
            if (
                os.path.isfile(cand_cert)
                and os.path.isfile(cand_key)
                and os.access(cand_cert, os.R_OK)
                and os.access(cand_key, os.R_OK)
            ):
                cert_path, key_path = cand_cert, cand_key
                break
    if not cert_path and not key_path and not ca_path:
        return None
    context = ssl.create_default_context(cafile=ca_path or None)
    if cert_path and key_path:
        context.load_cert_chain(certfile=cert_path, keyfile=key_path)
    return context


def gateway_https_handlers() -> list[HTTPSHandler]:
    """Return urllib HTTPSHandler list configured for Gateway mTLS, if enabled."""
    context = gateway_client_ssl_context()
    return [HTTPSHandler(context=context)] if context is not None else []


class JsonHttpError(RuntimeError):
    def __init__(
        self,
        status: int,
        message: str,
        payload: dict[str, Any] | None = None,
        *,
        kind: str | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.payload = payload or {}
        self.kind = kind


class _RejectRedirects(HTTPRedirectHandler):
    """Keep authenticated profile bundle transfers on the configured URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        del req, fp, code, msg, headers, newurl
        return None


def request_worker_bytes(
    base_url: str,
    token: str,
    path: str,
    *,
    timeout: float = 30,
) -> tuple[bytes, str]:
    request = Request(
        base_url.rstrip("/") + path,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "*/*",
            "User-Agent": WORKER_CLIENT_USER_AGENT,
        },
        method="GET",
    )
    opener = build_opener(ProxyHandler({}), _RejectRedirects(), *gateway_https_handlers())
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.read(), str(response.headers.get("Content-Type") or "application/octet-stream")
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = {}
        message = (
            body.get("error", {}).get("message")
            if isinstance(body.get("error"), dict)
            else body.get("detail")
        ) or "Worker request failed."
        raise JsonHttpError(exc.code, str(message), body) from exc
    except (urllib.error.URLError, ssl.SSLError, TimeoutError) as exc:
        raise JsonHttpError(503, "Worker request failed.") from exc


def request_json(
    base_url: str,
    token: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 30,
) -> dict[str, Any]:
    data = json.dumps(payload or {}).encode("utf-8") if method != "GET" else None
    request = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": WORKER_CLIENT_USER_AGENT,
        },
    )
    ssl_context = gateway_client_ssl_context()
    urlopen_kwargs: dict[str, Any] = {"timeout": timeout}
    if ssl_context is not None:
        urlopen_kwargs["context"] = ssl_context
    try:
        with urllib.request.urlopen(request, **urlopen_kwargs) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = {}
        message = (
            body.get("error", {}).get("message")
            if isinstance(body.get("error"), dict)
            else body.get("detail")
        ) or str(exc)
        raise JsonHttpError(exc.code, str(message), body, kind="response") from exc
    except (urllib.error.URLError, ssl.SSLError) as exc:
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise JsonHttpError(
                504, "API tidak dapat dihubungi.", kind="timeout"
            ) from exc
        raise JsonHttpError(503, "API tidak dapat dihubungi.", kind="network") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise JsonHttpError(504, "API tidak dapat dihubungi.", kind="timeout") from exc
    except json.JSONDecodeError as exc:
        raise JsonHttpError(502, "Worker mengembalikan respons tidak valid.", kind="response") from exc


class WorkerHttpDispatcher:
    def __init__(self, worker_registry) -> None:
        self.worker_registry = worker_registry

    def _profile_request(
        self,
        worker: str,
        method: str,
        path: str,
        data: bytes = b"",
        *,
        content_type: str = "application/json",
        timeout: float = 90,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[bytes, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        if not profile_transfer_is_secure(str(record["url"])):
            raise RuntimeError("Provisioning sesi hanya diizinkan melalui HTTPS untuk worker remote.")
        headers = {
            "Authorization": f"Bearer {record['token']}",
            "Accept": "application/json, application/zip",
            "Content-Type": content_type,
            "User-Agent": WORKER_CLIENT_USER_AGENT,
        }
        headers.update(extra_headers or {})
        request = Request(
            str(record["url"]).rstrip("/") + path,
            data=data if method.upper() not in {"GET", "HEAD"} else None,
            headers=headers,
            method=method.upper(),
        )
        try:
            # Session archives and worker bearer tokens must not follow an
            # unexpected redirect, especially an HTTPS-to-HTTP downgrade.
            opener = build_opener(ProxyHandler({}), _RejectRedirects(), *gateway_https_handlers())
            with opener.open(request, timeout=timeout) as response:
                return response.read(), response.headers
        except urllib.error.HTTPError as exc:
            # Preserve only a stable reason code. Worker messages can contain
            # TDL output or filesystem details and must remain private.
            payload: dict[str, Any] = {}
            try:
                error_body = json.loads(exc.read().decode("utf-8"))
                error = error_body.get("error") if isinstance(error_body, dict) else None
                code = error.get("code") if isinstance(error, dict) else None
                if isinstance(code, str) and re.fullmatch(
                    r"(?:PROFILE|BACKUP_CHANNEL)_[A-Z0-9_-]{1,56}", code
                ):
                    payload = {"error": {"code": code}}
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                pass
            raise JsonHttpError(
                exc.code,
                "Worker menolak operasi provisioning profil.",
                payload,
                kind="response",
            ) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise JsonHttpError(504, "Worker request timed out.", kind="timeout") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise JsonHttpError(504, "Worker request timed out.", kind="timeout") from exc
            raise JsonHttpError(
                503,
                "Worker provisioning tidak dapat dihubungi.",
                kind="network",
            ) from exc

    def _profile_json(
        self,
        worker: str,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 8,
    ) -> dict[str, Any]:
        data, _ = self._profile_request(
            worker, method, path,
            json.dumps(payload or {}).encode("utf-8") if method.upper() != "GET" else b"",
            timeout=timeout,
        )
        if not data:
            return {}
        try:
            return json.loads(data.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise JsonHttpError(
                502,
                "Worker mengembalikan respons yang tidak valid.",
                kind="protocol",
            ) from exc

    def update_gateway_origin(self, worker: str, origin: str) -> dict[str, Any]:
        return self._profile_json(
            worker,
            "PUT",
            "/internal/v1/gateway/origin",
            {"origin": origin},
            timeout=8,
        )

    def validate_profile_session(self, worker: str, archive_data: bytes) -> int:
        data, _ = self._profile_request(
            worker, "POST", "/internal/v1/profiles/validate", archive_data,
            content_type="application/zip", timeout=180,
        )
        result = json.loads(data.decode("utf-8")) if data else {}
        return int(result["telegram_user_id"])

    def start_profile_login(self, worker: str, operation_id: str, method: str, phone: str) -> dict[str, Any]:
        return self._profile_json(
            worker, "POST", f"/internal/v1/profiles/login/{quote(operation_id, safe='')}",
            {"method": method, "phone": phone},
        )

    def profile_login_input(self, worker: str, operation_id: str, field: str, value: str) -> dict[str, Any]:
        return self._profile_json(
            worker, "POST", f"/internal/v1/profiles/login/{quote(operation_id, safe='')}/input",
            {"field": field, "value": value},
        )

    def profile_login_state(self, worker: str, operation_id: str) -> dict[str, Any]:
        return self._profile_json(worker, "GET", f"/internal/v1/profiles/login/{quote(operation_id, safe='')}")

    def profile_login_bundle(self, worker: str, operation_id: str) -> bytes:
        data, _ = self._profile_request(
            worker, "GET", f"/internal/v1/profiles/login/{quote(operation_id, safe='')}/bundle", timeout=180
        )
        return data

    def cancel_profile_login(self, worker: str, operation_id: str) -> None:
        self._profile_json(worker, "DELETE", f"/internal/v1/profiles/login/{quote(operation_id, safe='')}")

    def profile_local_inventory(self, worker: str) -> dict[str, Any]:
        return self._profile_json(worker, "GET", "/internal/v1/profiles/local", timeout=45)

    def scan_local_profiles(self, worker: str) -> dict[str, Any]:
        return self._profile_json(
            worker, "POST", "/internal/v1/profiles/local/scan", timeout=45
        )

    def delete_local_profile(self, worker: str, profile: str) -> dict[str, Any]:
        normalized = str(profile or "").strip().lower()
        return self._profile_json(
            worker,
            "DELETE",
            f"/internal/v1/profiles/{quote(normalized, safe='')}/local",
            timeout=45,
        )

    def check_worker_fast(self, worker: str, *, timeout: float = 2.5) -> dict[str, Any]:
        """Check worker availability without loading its full capabilities."""
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        request = Request(
            str(record["url"]).rstrip("/") + "/healthz",
            headers={
                "Accept": "application/json",
                # Cloudflare rejects urllib's default Python-urllib user agent
                # on this public health route, making a healthy worker look
                # offline to the gateway.
                "User-Agent": "tme3bot-worker-health/1.0",
            },
            method="GET",
        )
        try:
            opener = build_opener(ProxyHandler({}), _RejectRedirects(), *gateway_https_handlers())
            with opener.open(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise JsonHttpError(503, "Worker tidak dapat dihubungi.") from exc
        return {"healthy": isinstance(result, dict) and result.get("ok") is True and result.get("role") == "worker"}

    def install_profile_bundle(
        self,
        worker: str,
        profile: str,
        telegram_user_id: int,
        bundle: bytes,
        operation_id: str,
        *,
        install_run_id: str = "",
        revision: int = 0,
    ) -> dict[str, Any]:
        extra_headers = {
            "X-Telegram-User-ID": str(int(telegram_user_id)),
            "X-Provisioning-ID": operation_id,
        }
        if install_run_id:
            extra_headers["X-Profile-Install-Run-ID"] = str(install_run_id)
        if revision > 0:
            extra_headers["X-Profile-Install-Revision"] = str(int(revision))
        data, _ = self._profile_request(
            worker,
            "PUT",
            f"/internal/v1/profiles/{quote(profile, safe='')}/session",
            bundle,
            content_type="application/zip",
            timeout=180,
            extra_headers=extra_headers,
        )
        return json.loads(data.decode("utf-8")) if data else {"ready": True}

    def distribute_profile_bundle(
        self, worker: str, operation_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Send only correlation metadata; encrypted archive bytes stay in Telegram."""
        result = self._profile_json(
            worker,
            "POST",
            f"/internal/v1/profiles/distributions/{quote(operation_id, safe='')}",
            {**payload, "worker": worker},
            timeout=600,
        )
        return result

    def distribute_profile_bundle_artifact(
        self,
        worker: str,
        operation_id: str,
        payload: dict[str, Any],
        encrypted_archive: bytes,
    ) -> dict[str, Any]:
        """Send worker-bound ciphertext over the authenticated worker API."""
        headers = {
            "X-Profile-Name": str(payload["profile"]),
            "X-Profile-Worker": str(worker),
            "X-Profile-Revision": str(int(payload["revision"])),
            "X-Telegram-User-ID": str(int(payload["telegram_user_id"])),
            "X-Archive-SHA256": str(payload["archive_sha256"]),
            "X-Bundle-SHA256": str(payload["bundle_sha256"]),
            "X-Event-Sequence-Start": str(int(payload.get("event_sequence_start", 0))),
        }
        raw, _ = self._profile_request(
            worker,
            "PUT",
            f"/internal/v1/profiles/distributions/{quote(operation_id, safe='')}/artifact",
            encrypted_archive,
            content_type="application/octet-stream",
            timeout=600,
            extra_headers=headers,
        )
        return json.loads(raw.decode("utf-8")) if raw else {"ready": True}

    def commit_profile_bundle(
        self, worker: str, profile: str, operation_id: str, *, install_run_id: str = "", revision: int = 0
    ) -> None:
        payload: dict[str, Any] = {"operation_id": operation_id}
        if install_run_id:
            payload["install_run_id"] = str(install_run_id)
        if revision > 0:
            payload["revision"] = int(revision)
        result = self._profile_json(
            worker, "POST",
            f"/internal/v1/profiles/{quote(profile, safe='')}/session/commit",
            payload,
        )
        if result.get("committed") is not True:
            raise RuntimeError("PROFILE_INSTALL_COMMIT_FAILED")

    def remove_profile_bundle(self, worker: str, profile: str, operation_id: str) -> None:
        self._profile_json(
            worker, "DELETE",
            f"/internal/v1/profiles/{quote(profile, safe='')}/session?operation_id={quote(operation_id, safe='')}",
        )

    def export_profile_bundle(self, worker: str, profile: str) -> tuple[int, bytes]:
        data, headers = self._profile_request(
            worker, "GET", f"/internal/v1/profiles/{quote(profile, safe='')}/session", timeout=180
        )
        return int(headers.get("X-Telegram-User-ID") or 0), data

    def profile_export_diagnostics(self, worker: str, profile: str) -> dict[str, Any]:
        return self._profile_json(
            worker,
            "GET",
            f"/internal/v1/profiles/{quote(profile, safe='')}/session/diagnostics",
            timeout=20,
        )

    def profile_tdl_diagnostics(self, worker: str, profile: str) -> dict[str, Any]:
        """Run read-only identity checks for both TDL sessions on a worker."""
        return self._profile_json(
            worker,
            "GET",
            f"/internal/v1/profiles/{quote(profile, safe='')}/tdl-diagnostics",
            timeout=130,
        )

    def dispatch(self, worker: str, payload: dict[str, Any]) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        required = set(WORKER_JOB_CAPABILITIES)
        job_payload = payload.get("payload")
        if isinstance(job_payload, dict) and bool(job_payload.get("quick_mode")):
            required.add(CAP_QUICKMODE_STAGING)
        if isinstance(job_payload, dict) and bool(job_payload.get("_shared_export_cursor")):
            required.add(CAP_SHARED_EXPORT_CURSOR)
        if str(payload.get("kind") or "") == "tts":
            required.add(CAP_TTS)
        self._require_capabilities(worker, required, record=record)
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            "/internal/v1/jobs",
            payload,
        )

    def dispatch_command(self, worker: str, envelope: dict[str, Any]) -> dict[str, Any]:
        """Send a durable command using a stable ID and reconcile lost ACKs."""
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        command_id = str(envelope.get("command_id") or "").strip()
        if not command_id or len(command_id) > 160:
            raise ValueError("Command ID tidak valid.")
        required = set(WORKER_JOB_CAPABILITIES) | {CAP_DURABLE_COMMANDS_V1}
        job = envelope.get("job") if isinstance(envelope.get("job"), dict) else {}
        job_payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
        if str(job.get("kind") or "") == "tts":
            required.add(CAP_TTS)
        if str(job.get("kind") or "") == "safelink_resolve":
            required.add(CAP_SAFELINK_RESOLVE)
        if str(job.get("kind") or "") == "backup_verify":
            required.add(CAP_BACKUP_VERIFY)
        if str(job.get("kind") or "") == "export" and bool(
            job_payload.get("_shared_export_cursor")
        ):
            required.add(CAP_SHARED_EXPORT_CURSOR)
        if bool(job_payload.get("quick_mode")):
            required.add(CAP_QUICKMODE_STAGING)
        self._require_capabilities(worker, required, record=record)

        status_path = f"/internal/v1/commands/{quote(command_id, safe='')}"
        base_url = str(record["url"]).rstrip("/")
        token = str(record["token"])

        def current_receipt() -> dict[str, Any] | None:
            try:
                return request_json(base_url, token, "GET", status_path, timeout=8)
            except JsonHttpError as exc:
                if exc.status == 404:
                    return None
                raise

        def accepted(receipt: dict[str, Any] | None) -> bool:
            if not isinstance(receipt, dict):
                return False
            status = str(receipt.get("status") or "").strip().lower()
            return receipt.get("accepted") is True or status in {
                "accepted", "queued", "running", "succeeded", "failed",
                "cancelled", "completed", "terminal",
            }

        receipt = current_receipt()
        if accepted(receipt):
            return {**(receipt or {}), "accepted": True, "replayed": True}
        try:
            receipt = request_json(
                base_url, token, "POST", "/internal/v1/commands", envelope,
                timeout=10,
            )
        except Exception:
            # The POST may have reached the worker even if its response was
            # lost. Resolve that ambiguity by querying the same stable ID;
            # callers retry this envelope unchanged if the status is unknown.
            try:
                receipt = current_receipt()
            except Exception:
                receipt = None
            if accepted(receipt):
                return {**(receipt or {}), "accepted": True, "replayed": True}
            raise
        if not accepted(receipt):
            raise JsonHttpError(
                503, "Worker belum mengonfirmasi penerimaan command.",
                kind="no_ack",
            )
        return {**receipt, "accepted": True}

    def active_jobs_snapshot(self, worker: str) -> dict[str, Any] | None:
        """Query the worker's authoritative set of active and outbox-flushing jobs."""
        record = self.worker_registry.get(worker)
        if not record:
            return None
        base_url = str(record["url"])
        token = str(record["token"])
        try:
            response = request_json(
                base_url,
                token,
                "GET",
                "/internal/v1/jobs/active",
                timeout=6,
            )
        except JsonHttpError as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(response, dict) or response.get("authoritative") is not True:
            return None
        active = response.get("active_job_ids")
        outbox = response.get("pending_outbox_job_ids")
        if not isinstance(active, list) or not isinstance(outbox, list):
            return None
        return {
            "authoritative": True,
            "boot_id": str(response.get("boot_id") or ""),
            "started_at": str(response.get("started_at") or ""),
            "active_job_ids": [str(item) for item in active if str(item)],
            "pending_outbox_job_ids": [str(item) for item in outbox if str(item)],
        }

    def orphan_scan(
        self, worker: str, *, ignore_grace: bool = True
    ) -> dict[str, Any]:
        """Trigger a fail-safe orphan job scan on a worker."""
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            "/internal/v1/jobs/orphan-scan",
            {"worker": str(worker), "ignore_grace": bool(ignore_grace)},
            timeout=25,
        )

    def job_progress_snapshots(
        self, worker: str, job_ids: list[str]
    ) -> list[dict[str, Any]]:
        """Ask the assigned worker for the last durable checkpoint of each job."""
        selected = list(dict.fromkeys(str(job_id or "").strip() for job_id in job_ids))
        selected = [job_id for job_id in selected if job_id]
        if not selected:
            return []
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        base_url = str(record["url"])
        token = str(record["token"])
        snapshots: list[dict[str, Any]] = []
        for offset in range(0, len(selected), 200):
            response = request_json(
                base_url,
                token,
                "POST",
                "/internal/v1/jobs/progress-snapshots",
                {"job_ids": selected[offset : offset + 200]},
                timeout=8,
            )
            items = response.get("items") if isinstance(response, dict) else None
            if not isinstance(items, list):
                raise JsonHttpError(
                    502,
                    "Worker mengembalikan snapshot progres yang tidak valid.",
                    kind="protocol",
                )
            snapshots.extend(
                dict(item)
                for item in items
                if isinstance(item, dict)
                and str(item.get("job_id") or "") in selected[offset : offset + 200]
            )
        return snapshots

    def cancel(self, worker: str, job_id: str) -> bool:
        return self.cancel_with_timeout(worker, job_id, timeout_seconds=30)

    def cancel_with_timeout(
        self, worker: str, job_id: str, *, timeout_seconds: float
    ) -> bool:
        record = self.worker_registry.get(worker)
        if not record:
            return False
        deadline = time.monotonic() + max(0.1, float(timeout_seconds))
        self._require_capabilities(
            worker,
            {CAP_JOB_CONTROL},
            record=record,
            timeout_seconds=self._remaining_timeout(deadline),
        )
        result = request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            f"/internal/v1/jobs/{job_id}/cancel",
            timeout=self._remaining_timeout(deadline),
        )
        # ``accepted`` means the worker recorded the request. It does not
        # claim the child process has stopped; older workers only returned
        # ``cancelled`` so retain that response as a rolling-upgrade fallback.
        return bool(result.get("accepted", result.get("cancelled", False)))

    def cancel_attempt(self, worker: str, job_id: str, attempt: int) -> bool:
        """Cancel one durable attempt without affecting a later retry."""
        return self.cancel_attempt_with_timeout(
            worker, job_id, attempt, timeout_seconds=30
        )

    def cancel_attempt_with_timeout(
        self,
        worker: str,
        job_id: str,
        attempt: int,
        *,
        timeout_seconds: float,
    ) -> bool:
        """Cancel one durable attempt with a caller-selected response bound."""
        record = self.worker_registry.get(worker)
        if not record:
            return False
        deadline = time.monotonic() + max(0.1, float(timeout_seconds))
        self._require_capabilities(
            worker,
            {CAP_JOB_CONTROL, CAP_JOB_CANCEL_ATTEMPT},
            record=record,
            timeout_seconds=self._remaining_timeout(deadline),
        )
        result = request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            f"/internal/v1/jobs/{job_id}/cancel",
            {"attempt": max(1, int(attempt))},
            timeout=self._remaining_timeout(deadline),
        )
        return bool(result.get("accepted", result.get("cancelled", False)))

    @staticmethod
    def _remaining_timeout(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Worker cancel response deadline elapsed.")
        return max(0.05, remaining)

    def pause(self, worker: str, job_id: str) -> bool:
        record = self.worker_registry.get(worker)
        if not record:
            return False
        self._require_capabilities(worker, {CAP_JOB_CONTROL}, record=record)
        result = request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            f"/internal/v1/jobs/{job_id}/pause",
        )
        return bool(result.get("paused"))

    def resume(self, worker: str, job_id: str, event_sequence_start: int) -> bool:
        record = self.worker_registry.get(worker)
        if not record:
            return False
        self._require_capabilities(worker, {CAP_JOB_CONTROL}, record=record)
        result = request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            f"/internal/v1/jobs/{job_id}/resume",
            {"event_sequence_start": int(event_sequence_start)},
        )
        return bool(result.get("resumed"))

    def workspace_tree(self, worker: str, path: str = "/workspace") -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        self._require_capabilities(worker, {CAP_WORKSPACE_TREE}, record=record)
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/workspace/tree?path=" + quote(path, safe=""),
        )

    def workspace_disk(self, worker: str, *, timeout: float = 5.0) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/workspace/disk",
            timeout=timeout,
        )

    def quickmode_scan(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        self._require_capabilities(worker, {CAP_QUICKMODE_SCAN}, record=record)
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/quickmode/scan",
            timeout=30,
        )

    def quickmode_verify(self, worker: str, stage_job_id: str, expected_phase: str = "uploading") -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        self._require_capabilities(worker, {CAP_QUICKMODE_VERIFY}, record=record)
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            "/internal/v1/quickmode/verify",
            {"stage_job_id": stage_job_id, "expected_phase": expected_phase},
            timeout=120,
        )

    def quickmode_delete(self, worker: str, stage_job_id: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        self._require_capabilities(worker, {CAP_QUICKMODE_DELETE}, record=record)
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "DELETE",
            "/internal/v1/quickmode/staging/" + quote(str(stage_job_id), safe=""),
            timeout=180,
        )

    def capabilities(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/capabilities",
            timeout=15,
        )

    def utility_runtime_readiness(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/utility/runtime-readiness",
            timeout=15,
        )

    def quickmode_runtime_readiness(
        self, worker: str, rclone_destination: str
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            "/internal/v1/quickmode/runtime-readiness",
            {"rclone_destination": str(rclone_destination or "")},
            timeout=15,
        )

    def rclone_storage_runtime_readiness(
        self, worker: str, rclone_destination: str
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            "/internal/v1/storage/rclone-runtime-readiness",
            {"rclone_destination": str(rclone_destination or "")},
            timeout=45,
        )

    def request_worker_upgrade(
        self, worker: str, target_tag: str, *, force: bool = False
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            "/internal/v1/system/upgrade",
            {"target_tag": str(target_tag or "").strip().lower(), "force": bool(force)},
            timeout=20,
        )

    def sync_worker_rclone_config(
        self, worker: str, content_b64: str, sha256: str
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            "/internal/v1/storage/rclone-config",
            {"content_b64": str(content_b64 or ""), "sha256": str(sha256 or "").strip().lower()},
            timeout=30,
        )

    def rclone_storage_remotes(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/storage/rclone-remotes",
            timeout=30,
        )

    def rclone_storage_browse(
        self, worker: str, rclone_destination: str, *, path: str = "", q: str = "",
        sort: str = "name", order: str = "asc", limit: int = 100, offset: int = 0,
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/storage/rclone-browser",
            {"rclone_destination": str(rclone_destination or ""), "path": str(path or ""),
             "q": str(q or ""), "sort": str(sort or "name"), "order": str(order or "asc"),
             "limit": int(limit), "offset": int(offset)},
            timeout=45,
        )

    def rclone_storage_folder_summaries(
        self, worker: str, rclone_destination: str, *, path: str = "",
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/storage/rclone-folder-summaries",
            {"rclone_destination": str(rclone_destination or ""), "path": str(path or "")},
            timeout=180,
        )

    def rclone_storage_mutate(
        self, worker: str, rclone_destination: str, *, action: str, path: str, name: str,
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/storage/rclone-mutate",
            {"rclone_destination": str(rclone_destination or ""),
             "action": str(action or ""), "path": str(path or ""), "name": str(name or "")},
            timeout=45,
        )

    def rclone_storage_trash(
        self, worker: str, rclone_destination: str, *, limit: int = 100, offset: int = 0,
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/storage/rclone-trash",
            {"rclone_destination": str(rclone_destination or ""),
             "limit": int(limit), "offset": int(offset)},
            timeout=180,
        )

    def public_download_links(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "GET",
            "/internal/v1/storage/download-links", timeout=30,
        )

    def revoke_public_download_link(self, worker: str, link_id: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "DELETE",
            "/internal/v1/storage/download-links/" + quote(str(link_id), safe=""),
            timeout=30,
        )

    def _resolve_worker_public_base_url(
        self, record: dict[str, Any], override: str = ""
    ) -> str:
        normalize = getattr(self.worker_registry, "_normalize_public_url", None)
        if not callable(normalize):
            normalize = WorkerRegistry._normalize_public_url
        candidates: list[str] = []
        if str(override or "").strip():
            candidates.append(str(override).strip())
        elif str(record.get("public_url") or "").strip():
            candidates.append(str(record["public_url"]).strip())
        elif str(record.get("url") or "").strip():
            candidates.append(str(record["url"]).strip())
        for raw in candidates:
            try:
                normalized = normalize(raw)
            except ValueError:
                continue
            if normalized:
                return normalized
        raise DomainError(
            "PUBLIC_DOWNLOAD_ORIGIN_UNAVAILABLE",
            "Domain HTTPS publik belum diatur untuk worker yang dipilih.",
            status_code=409,
        )

    def download_archive_link_status(
        self, worker: str, job_id: str, artifact_key: str, *, profile: str = ""
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        qs = f"job_id={quote(str(job_id), safe='')}&artifact_key={quote(str(artifact_key), safe='')}"
        clean_profile = str(profile or "").strip()
        if clean_profile:
            qs += f"&profile={quote(clean_profile, safe='')}"
        return request_json(
            str(record["url"]), str(record["token"]), "GET",
            f"/internal/v1/downloads/archive-link?{qs}",
            timeout=30,
        )

    def create_download_archive_link(
        self,
        worker: str,
        job_id: str,
        artifact_key: str,
        public_base_url: str = "",
        *,
        profile: str = "",
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        base = self._resolve_worker_public_base_url(record, public_base_url)
        payload: dict[str, Any] = {
            "job_id": str(job_id),
            "artifact_key": str(artifact_key),
            "public_base_url": base,
        }
        clean_profile = str(profile or "").strip()
        if clean_profile:
            payload["profile"] = clean_profile
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/downloads/archive-link",
            payload,
            timeout=300,
        )

    def revoke_download_archive_link(
        self, worker: str, job_id: str, link_id: str
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "DELETE",
            f"/internal/v1/downloads/archive-link/{quote(str(link_id), safe='')}?job_id={quote(str(job_id), safe='')}",
            timeout=30,
        )

    def storage_move_cleanup(
        self, worker: str, source_job_id: str, folder_path: str, relative_path: str,
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/storage/move-cleanup",
            {"source_job_id": str(source_job_id), "folder_path": str(folder_path),
             "relative_path": str(relative_path)},
            timeout=30,
        )

    def safelink_runtime_readiness(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/safelink/runtime-readiness",
            timeout=15,
        )

    def start_profile_readiness_canary(
        self,
        worker: str,
        profile: str,
        storage_target: str,
        tts_target: str,
        checks: list[str] | None = None,
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        self._require_capabilities(
            worker, {CAP_PROFILE_READINESS_CANARY}, record=record
        )
        payload = {
            "profile": str(profile),
            "storage_target": str(storage_target or ""),
            "tts_target": str(tts_target or ""),
        }
        if checks is not None:
            payload["checks"] = list(checks)
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            "/internal/v1/profiles/readiness-canaries",
            payload,
            timeout=15,
        )

    def profile_readiness_canary(
        self, worker: str, operation_id: str
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        self._require_capabilities(
            worker, {CAP_PROFILE_READINESS_CANARY}, record=record
        )
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            f"/internal/v1/profiles/readiness-canaries/{quote(str(operation_id), safe='')}",
            timeout=15,
        )

    def tts_health(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/tts/health",
            timeout=30,
        )

    def aria2_health(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/aria2/health",
            timeout=8,
        )

    def aria2_recovery_settings(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "GET",
            "/internal/v1/aria2/recovery-settings", timeout=8,
        )

    def update_aria2_recovery_settings(
        self, worker: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "PUT",
            "/internal/v1/aria2/recovery-settings", payload, timeout=8,
        )

    def aria2_rpc(self, worker: str, request_payload: dict[str, Any]) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/aria2/jsonrpc", request_payload, timeout=35,
        )

    def aria2_rpc_with_cookie(
        self, worker: str, request_payload: dict[str, Any], cookie_file: bytes
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        payload = {
            "request": request_payload,
            "cookies_b64": base64.b64encode(cookie_file).decode("ascii"),
        }
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/aria2/jsonrpc-cookie", payload, timeout=35,
        )

    def aria2_links_preview(self, worker: str, payload: dict[str, Any]) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/aria2/links/preview", payload, timeout=90,
        )

    def aria2_links_enqueue(self, worker: str, payload: dict[str, Any]) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/aria2/links/enqueue", payload, timeout=120,
        )

    def aria2_links_tasks(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "GET",
            "/internal/v1/aria2/links/tasks", timeout=20,
        )

    def aria2_link_task_control(
        self, worker: str, gid: str, action: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if action not in {"pause", "route", "resume", "cancel", "remove", "retry"}:
            raise ValueError("Aksi task Aria2 tidak valid.")
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            f"/internal/v1/aria2/links/tasks/{quote(str(gid), safe='')}/{action}",
            payload or {}, timeout=20,
        )

    def aria2_pikpak_enqueue(self, worker: str, payload: dict[str, Any]) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            "/internal/v1/aria2/pikpak/enqueue", payload, timeout=120,
        )

    def aria2_pikpak_batches(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "GET",
            "/internal/v1/aria2/pikpak/batches", timeout=20,
        )

    def aria2_pikpak_tasks(self, worker: str, batch_id: str | None = None) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        path = "/internal/v1/aria2/pikpak/tasks"
        if batch_id:
            path += f"?batch_id={quote(str(batch_id), safe='')}"
        return request_json(
            str(record["url"]), str(record["token"]), "GET",
            path, timeout=20,
        )

    def aria2_pikpak_batch_control(
        self, worker: str, batch_id: str, action: str
    ) -> dict[str, Any]:
        if action not in {"pause", "resume", "cancel"}:
            raise ValueError("Aksi batch PikPak tidak valid.")
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            f"/internal/v1/aria2/pikpak/batches/{action}",
            {"batch_id": str(batch_id)}, timeout=20,
        )

    def aria2_pikpak_task_control(
        self, worker: str, task_key: str, action: str
    ) -> dict[str, Any]:
        if action not in {"pause", "resume", "cancel"}:
            raise ValueError("Aksi task PikPak tidak valid.")
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]), str(record["token"]), "POST",
            f"/internal/v1/aria2/pikpak/tasks/{quote(str(task_key), safe='')}/{action}",
            {}, timeout=20,
        )

    def aria2_ui_asset(self, worker: str, asset_path: str) -> tuple[bytes, str]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        safe_path = quote(str(asset_path or "index.html"), safe="/")
        return request_worker_bytes(
            str(record["url"]), str(record["token"]),
            f"/internal/v1/aria2/ui/{safe_path}", timeout=30,
        )

    def recover_tts_helper(self, worker: str, slot: int) -> dict[str, Any]:
        if isinstance(slot, bool) or int(slot) < 1 or int(slot) > 3:
            raise ValueError("Slot helper TTS tidak valid.")
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "POST",
            f"/internal/v1/tts/helpers/{int(slot)}/recover",
            timeout=8,
        )

    def worker_settings(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/runtime-settings",
            timeout=15,
        )

    def update_worker_settings(
        self, worker: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "PUT",
            "/internal/v1/runtime-settings",
            payload,
            timeout=15,
        )

    def open_tts_artifact(self, worker: str, job_id: str, artifact_ref: str):
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        self._require_capabilities(worker, {CAP_TTS}, record=record)
        request = Request(
            str(record["url"]).rstrip("/")
            + f"/internal/v1/tts/artifacts/{quote(job_id, safe='')}/{quote(artifact_ref, safe='')}",
            headers={
                "Authorization": f"Bearer {record['token']}",
                "Accept": "audio/mpeg",
                "User-Agent": WORKER_CLIENT_USER_AGENT,
            },
            method="GET",
        )
        try:
            return urlopen(request, timeout=90)
        except urllib.error.HTTPError as exc:
            raise JsonHttpError(exc.code, "Worker tidak dapat menyediakan audio TTS.") from exc
        except urllib.error.URLError as exc:
            raise JsonHttpError(503, "Worker audio TTS tidak dapat dihubungi.") from exc

    def check_worker(self, worker: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        capabilities = require_worker_contract(
            self.capabilities(worker),
            worker,
            required_capabilities=WORKER_JOB_CAPABILITIES,
        )
        return {"healthy": True, **capabilities}

    def _require_capabilities(
        self,
        worker: str,
        required: set[str],
        *,
        record: dict[str, Any] | None = None,
        timeout_seconds: float = 15,
    ) -> dict[str, Any]:
        if record is None:
            record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        response = request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            "/internal/v1/capabilities",
            timeout=max(0.05, float(timeout_seconds)),
        )
        return require_worker_contract(
            response, worker, required_capabilities=required
        )

    def job_log(self, worker: str, job_id: str) -> dict[str, Any]:
        record = self.worker_registry.get(worker)
        if not record:
            raise RuntimeError(f"Worker tidak ditemukan: {worker}.")
        self._require_capabilities(worker, {CAP_JOB_LOG_SNAPSHOT}, record=record)
        return request_json(
            str(record["url"]),
            str(record["token"]),
            "GET",
            f"/internal/v1/jobs/{quote(job_id, safe='')}/log-snapshot",
        )
