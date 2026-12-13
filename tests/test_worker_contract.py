import io
import json
import threading
import urllib.error
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, call, patch

from fastapi.testclient import TestClient

from tme3bot.api.schemas import WorkerEventRequest
from tme3bot.api.worker import WorkerContext, create_worker_app
from tme3bot.domain.models import DomainError
from tme3bot.domain.worker_contract import (
    CAP_BACKUP_VERIFY,
    CAP_DURABLE_COMMANDS_V1,
    CAP_QUICKMODE_DELETE,
    CAP_QUICKMODE_STAGING,
    CAP_SAFELINK_RESOLVE,
    WORKER_API_CAPABILITIES,
    WORKER_API_CONTRACT_VERSION,
    worker_contract_metadata,
)
from tme3bot.infrastructure.http_client import JsonHttpError, WorkerHttpDispatcher
from tme3bot.worker.executor import WorkerJobExecutor
from tme3bot.worker.executor_support import WorkerEventPublisher
from tme3bot.worker.safelink_resolver import SafelinkResolveError, SafelinkRuntimeUnavailable


class ContractWorkerExecutor:
    def __init__(self):
        self.commands = []
        self.durable_ready = True
        self.progress_snapshot_requests = []
        self.progress_snapshot_items = []

    def capabilities(self):
        return {"profiles": ["default"], "workspace": True}

    def durable_commands_ready(self):
        return self.durable_ready

    def enqueue(self, command):
        self.commands.append(command)
        return 1

    def durable_job_progress_snapshots(self, job_ids):
        self.progress_snapshot_requests.append(list(job_ids))
        requested = set(job_ids)
        return [
            dict(item)
            for item in self.progress_snapshot_items
            if item.get("job_id") in requested
        ]


class ContractWorkerRegistry:
    def get(self, name):
        if name != "remote":
            return None
        return {"url": "http://worker.test", "token": "worker-token"}


class CapturingPublisher:
    def __init__(self):
        self.events = []

    def emit(self, *args, **kwargs):
        self.events.append((args, kwargs))


class WorkerContractTests(unittest.TestCase):
    def test_gateway_origin_update_uses_authenticated_worker_contract(self):
        captured = {}

        class WorkerHandler(BaseHTTPRequestHandler):
            def do_PUT(self):
                captured["path"] = self.path
                captured["authorization"] = self.headers.get("Authorization")
                captured["user_agent"] = self.headers.get("User-Agent")
                body_size = int(self.headers.get("Content-Length", "0"))
                captured["payload"] = json.loads(self.rfile.read(body_size))
                response = json.dumps(
                    {"origin": captured["payload"]["origin"], "applied": True}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, _format, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), WorkerHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        class LocalRegistry:
            def get(self, name):
                if name != "worker-api.example":
                    return None
                return {
                    "url": f"http://127.0.0.1:{server.server_port}",
                    "token": "worker-test-token",
                }

        try:
            dispatcher = WorkerHttpDispatcher(LocalRegistry())
            result = dispatcher.update_gateway_origin(
                "worker-api.example", "https://gateway-new.example"
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(
            result,
            {"origin": "https://gateway-new.example", "applied": True},
        )
        self.assertEqual(captured["path"], "/internal/v1/gateway/origin")
        self.assertEqual(captured["authorization"], "Bearer worker-test-token")
        self.assertEqual(captured["user_agent"], "tme3bot-worker-client/1")
        self.assertEqual(
            captured["payload"], {"origin": "https://gateway-new.example"}
        )

    def test_authenticated_worker_request_uses_application_user_agent_and_preserves_payload(self):
        captured = {}

        class WorkerHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                captured["path"] = self.path
                captured["authorization"] = self.headers.get("Authorization")
                captured["user_agent"] = self.headers.get("User-Agent")
                captured["content_type"] = self.headers.get("Content-Type")
                body_size = int(self.headers.get("Content-Length", "0"))
                captured["payload"] = json.loads(self.rfile.read(body_size))
                response = json.dumps({"accepted": True, "task_ids": ["task-1"]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, _format, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), WorkerHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        class LocalRegistry:
            def get(self, name):
                if name != "remote":
                    return None
                return {
                    "url": f"http://127.0.0.1:{server.server_port}",
                    "token": "worker-test-token",
                }

        try:
            payload = {"urls": ["https://example.test/file.zip"], "route": "tor"}
            result = WorkerHttpDispatcher(LocalRegistry()).aria2_links_enqueue(
                "remote", payload
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(result, {"accepted": True, "task_ids": ["task-1"]})
        self.assertEqual(captured["path"], "/internal/v1/aria2/links/enqueue")
        self.assertEqual(captured["authorization"], "Bearer worker-test-token")
        self.assertEqual(captured["user_agent"], "tme3bot-worker-client/1")
        self.assertEqual(captured["content_type"], "application/json")
        self.assertEqual(captured["payload"], payload)

    @patch("tme3bot.infrastructure.http_client.build_opener")
    def test_fast_worker_health_probe_uses_cloudflare_accepted_user_agent(self, build_opener):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok": true, "role": "worker"}'
        opener = Mock()
        opener.open.return_value = response
        build_opener.return_value = opener
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        result = dispatcher.check_worker_fast("remote")

        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://worker.test/healthz")
        self.assertEqual(request.get_header("User-agent"), "tme3bot-worker-health/1.0")
        self.assertTrue(result["healthy"])

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_progress_snapshot_dispatch_is_one_authenticated_worker_request(self, request):
        response = {"items": [{"job_id": "job-1", "progress": {"phase": "extracting"}}]}
        request.return_value = response
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        snapshots = dispatcher.job_progress_snapshots("remote", ["job-1"])

        self.assertEqual(snapshots, response["items"])
        request.assert_called_once_with(
            "http://worker.test",
            "worker-token",
            "POST",
            "/internal/v1/jobs/progress-snapshots",
            {"job_ids": ["job-1"]},
            timeout=8,
        )

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_resolver_readiness_uses_authenticated_internal_probe(self, request):
        request.return_value = {"ready": True, "fingerprint": "a" * 64}
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        result = dispatcher.safelink_runtime_readiness("remote")

        self.assertTrue(result["ready"])
        request.assert_called_once_with(
            "http://worker.test",
            "worker-token",
            "GET",
            "/internal/v1/safelink/runtime-readiness",
            timeout=15,
        )

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_rclone_storage_readiness_uses_worker_and_configured_root(self, request):
        request.return_value = {"ready": True, "fingerprint": "d" * 64}
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        result = dispatcher.rclone_storage_runtime_readiness(
            "remote", "googledrive:storage"
        )

        self.assertTrue(result["ready"])
        request.assert_called_once_with(
            "http://worker.test",
            "worker-token",
            "POST",
            "/internal/v1/storage/rclone-runtime-readiness",
            {"rclone_destination": "googledrive:storage"},
            timeout=45,
        )

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_rclone_folder_summary_dispatch_uses_one_recursive_worker_request(self, request):
        request.return_value = {"path": "docs", "summaries": []}
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        result = dispatcher.rclone_storage_folder_summaries(
            "remote", "googledrive:storage", path="docs",
        )

        self.assertEqual(result["path"], "docs")
        request.assert_called_once_with(
            "http://worker.test",
            "worker-token",
            "POST",
            "/internal/v1/storage/rclone-folder-summaries",
            {"rclone_destination": "googledrive:storage", "path": "docs"},
            timeout=180,
        )

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_public_download_link_dispatch_uses_authenticated_worker_routes(self, request):
        request.return_value = {"items": []}
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        self.assertEqual(dispatcher.public_download_links("remote"), {"items": []})
        dispatcher.revoke_public_download_link("remote", "link id/with spaces")

        self.assertEqual(request.call_args_list, [
            call(
                "http://worker.test",
                "worker-token",
                "GET",
                "/internal/v1/storage/download-links",
                timeout=30,
            ),
            call(
                "http://worker.test",
                "worker-token",
                "DELETE",
                "/internal/v1/storage/download-links/link%20id%2Fwith%20spaces",
                timeout=30,
            ),
        ])

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_download_archive_link_dispatch_uses_public_url_and_scoped_delete(self, request):
        from tme3bot.domain.models import DomainError

        class RegistryWithPublicUrl(ContractWorkerRegistry):
            def get(self, name):
                if name == "http-only":
                    return {"name": "http-only", "url": "http://worker-local:8080", "token": "worker-token", "public_url": ""}
                return {
                    "name": "remote",
                    "url": "http://worker-local:8080",
                    "public_url": "https://files.worker.test/",
                    "token": "worker-token",
                }

        request.return_value = {"available": True, "file_count": 1, "link": None}
        dispatcher = WorkerHttpDispatcher(RegistryWithPublicUrl())

        with self.assertRaises(DomainError) as exc_ctx:
            dispatcher.create_download_archive_link("http-only", "job-1", "a.json", profile="default")
        self.assertEqual(exc_ctx.exception.status_code, 409)
        self.assertEqual(exc_ctx.exception.code, "PUBLIC_DOWNLOAD_ORIGIN_UNAVAILABLE")
        request.assert_not_called()

        dispatcher.download_archive_link_status("remote", "job-1", "a b.json", profile="archive")
        dispatcher.create_download_archive_link("remote", "job-1", "a b.json", profile="archive")
        dispatcher.revoke_download_archive_link("remote", "job-1", "11111111-1111-1111-1111-111111111111")

        self.assertEqual(request.call_args_list, [
            call(
                "http://worker-local:8080",
                "worker-token",
                "GET",
                "/internal/v1/downloads/archive-link?job_id=job-1&artifact_key=a%20b.json&profile=archive",
                timeout=30,
            ),
            call(
                "http://worker-local:8080",
                "worker-token",
                "POST",
                "/internal/v1/downloads/archive-link",
                {
                    "job_id": "job-1",
                    "artifact_key": "a b.json",
                    "public_base_url": "https://files.worker.test",
                    "profile": "archive",
                },
                timeout=300,
            ),
            call(
                "http://worker-local:8080",
                "worker-token",
                "DELETE",
                "/internal/v1/downloads/archive-link/11111111-1111-1111-1111-111111111111?job_id=job-1",
                timeout=30,
            ),
        ])

    def test_local_profile_inventory_dispatch_classifies_timeout_network_and_worker_error(self):
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())
        with patch(
            "tme3bot.infrastructure.http_client.profile_transfer_is_secure",
            return_value=True,
        ), patch("tme3bot.infrastructure.http_client.build_opener") as build_opener:
            opener = build_opener.return_value
            cases = (
                (urllib.error.URLError(TimeoutError("slow")), 504, "timeout"),
                (urllib.error.URLError(ConnectionError("offline")), 503, "network"),
                (
                    urllib.error.HTTPError(
                        "https://worker.test/internal/v1/profiles/local",
                        500,
                        "Internal Server Error",
                        {},
                        io.BytesIO(b'{"error":{"message":"private detail"}}'),
                    ),
                    500,
                    "response",
                ),
            )
            for error, expected_status, expected_kind in cases:
                with self.subTest(kind=expected_kind):
                    opener.open.side_effect = error
                    with self.assertRaises(JsonHttpError) as raised:
                        dispatcher.profile_local_inventory("remote")
                    self.assertEqual(raised.exception.status, expected_status)
                    self.assertEqual(raised.exception.kind, expected_kind)
                    self.assertNotIn("private detail", str(raised.exception))

            opener.open.side_effect = urllib.error.HTTPError(
                "https://worker.test/internal/v1/profiles/local",
                409,
                "Conflict",
                {},
                io.BytesIO(
                    b'{"error":{"code":"BACKUP_CHANNEL_EXPORT_FAILED",'
                    b'"message":"private path and session detail"}}'
                ),
            )
            with self.assertRaises(JsonHttpError) as raised:
                dispatcher.profile_local_inventory("remote")
            self.assertEqual(
                raised.exception.payload,
                {"error": {"code": "BACKUP_CHANNEL_EXPORT_FAILED"}},
            )
            self.assertNotIn("private path", repr(raised.exception.payload))

    def test_encrypted_vault_artifact_dispatch_uses_binary_worker_route(self):
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())
        payload = {
            "profile": "archive",
            "revision": 7,
            "telegram_user_id": 123,
            "archive_sha256": "a" * 64,
            "bundle_sha256": "b" * 64,
            "event_sequence_start": 3,
        }
        with patch(
            "tme3bot.infrastructure.http_client.profile_transfer_is_secure",
            return_value=True,
        ), patch.object(
            dispatcher, "_profile_request", return_value=(b'{"ready":true}', {})
        ) as request:
            result = dispatcher.distribute_profile_bundle_artifact(
                "remote", "a36b11cb-2135-4fce-89c2-772b0eb25792", payload, b"ciphertext"
            )
        self.assertEqual(result, {"ready": True})
        args = request.call_args.args
        self.assertEqual(args[:3], (
            "remote",
            "PUT",
            "/internal/v1/profiles/distributions/a36b11cb-2135-4fce-89c2-772b0eb25792/artifact",
        ))
        self.assertEqual(args[3], b"ciphertext")
        self.assertEqual(request.call_args.kwargs["content_type"], "application/octet-stream")
        self.assertEqual(
            request.call_args.kwargs["extra_headers"],
            {
                "X-Profile-Name": "archive",
                "X-Profile-Worker": "remote",
                "X-Profile-Revision": "7",
                "X-Telegram-User-ID": "123",
                "X-Archive-SHA256": "a" * 64,
                "X-Bundle-SHA256": "b" * 64,
                "X-Event-Sequence-Start": "3",
            },
        )

    def test_profile_scan_dispatch_starts_upload_lane_preparation(self):
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())
        with patch.object(dispatcher, "_profile_json", return_value={"items": []}) as profile_json:
            dispatcher.scan_local_profiles("remote")
        profile_json.assert_called_once_with(
            "remote", "POST", "/internal/v1/profiles/local/scan", timeout=45
        )

    def test_profile_inventory_allows_slow_worker_diagnostics_to_finish(self):
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())
        with patch.object(dispatcher, "_profile_json", return_value={"items": []}) as profile_json:
            dispatcher.profile_local_inventory("remote")

        profile_json.assert_called_once_with(
            "remote", "GET", "/internal/v1/profiles/local", timeout=45
        )

    def test_tts_health_waits_for_slow_helper_probes(self):
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())
        with patch(
            "tme3bot.infrastructure.http_client.request_json",
            return_value={"ready": True},
        ) as request:
            result = dispatcher.tts_health("remote")

        self.assertEqual(result, {"ready": True})
        request.assert_called_once_with(
            "http://worker.test",
            "worker-token",
            "GET",
            "/internal/v1/tts/health",
            timeout=30,
        )

    def test_resolver_readiness_uses_private_http_addon_health(self):
        executor = WorkerJobExecutor.__new__(WorkerJobExecutor)
        with patch("tme3bot.worker.resolver_client.resolver_addon_ready", return_value=True) as ready:
            self.assertTrue(executor._safelink_resolver_ready())
        ready.assert_called_once_with()

    def test_executor_capabilities_do_not_probe_resolver_addon_for_each_job(self):
        executor = WorkerJobExecutor.__new__(WorkerJobExecutor)
        executor.config = type("Config", (), {"utility_workspace_root": "/workspace"})()
        executor.available_export_profiles = lambda: []
        executor.available_download_profiles = lambda: []
        executor.available_storage_profiles = lambda: []
        executor.available_storage_session_fingerprints = lambda _profiles: {}
        executor.storage_profile = lambda: "default"
        executor.tts_health = lambda: {"ready": False, "tts_profiles": [], "helpers": []}
        executor._safelink_resolver_ready = lambda: self.fail(
            "capability negotiation must not perform the Resolver health probe"
        )

        details = executor.capabilities()

        self.assertTrue(details["safelink_resolver"])

    def test_only_resolver_addon_runtime_failure_has_specific_job_error_code(self):
        executor = WorkerJobExecutor.__new__(WorkerJobExecutor)
        publisher = CapturingPublisher()
        executor.publisher = publisher
        command = {"job_id": "resolver-job", "kind": "safelink_resolve"}

        executor._failed(command, SafelinkRuntimeUnavailable("Addon offline."))
        self.assertEqual(publisher.events[-1][1]["error"]["code"], "RESOLVER_RUNTIME_UNAVAILABLE")

        executor._failed(command, SafelinkResolveError("Shortlink tidak dapat diproses."))
        self.assertEqual(publisher.events[-1][1]["error"]["code"], "WORKER_JOB_FAILED")

    def test_worker_capability_endpoint_advertises_versioned_wire_features(self):
        executor = ContractWorkerExecutor()
        app = create_worker_app(
            WorkerContext(
                type("Config", (), {"worker_api_token": "worker-token"})(),
                executor,
            )
        )
        response = TestClient(app).get(
            "/internal/v1/capabilities",
            headers={"Authorization": "Bearer worker-token"},
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["contract_version"], WORKER_API_CONTRACT_VERSION)
        self.assertEqual(
            set(body["capabilities"]),
            WORKER_API_CAPABILITIES | {CAP_DURABLE_COMMANDS_V1},
        )
        self.assertEqual(CAP_BACKUP_VERIFY, "backup_channel_verify.v2")
        self.assertIn(CAP_BACKUP_VERIFY, body["capabilities"])
        self.assertEqual(body["profiles"], ["default"])

    def test_worker_progress_snapshot_endpoint_uses_authenticated_durable_executor(self):
        executor = ContractWorkerExecutor()
        executor.progress_snapshot_items = [{
            "job_id": "active-job",
            "attempt": 2,
            "status": "running",
            "phase": "uploading",
            "updated_at": "2026-11-23T09:00:00+00:00",
            "progress": {"item": {"name": "episode.zip"}},
        }]
        app = create_worker_app(
            WorkerContext(
                type("Config", (), {"worker_api_token": "worker-token"})(),
                executor,
            )
        )

        response = TestClient(app).post(
            "/internal/v1/jobs/progress-snapshots",
            headers={"Authorization": "Bearer worker-token"},
            json={"job_ids": ["active-job", "missing-job"]},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(executor.progress_snapshot_requests, [["active-job", "missing-job"]])
        self.assertEqual(response.json()["items"], executor.progress_snapshot_items)

    def test_durable_capability_is_hidden_until_journal_and_sender_are_ready(self):
        executor = ContractWorkerExecutor()
        executor.durable_ready = False
        app = create_worker_app(
            WorkerContext(
                type("Config", (), {"worker_api_token": "worker-token"})(),
                executor,
            )
        )
        response = TestClient(app).get(
            "/internal/v1/capabilities",
            headers={"Authorization": "Bearer worker-token"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(CAP_DURABLE_COMMANDS_V1, response.json()["capabilities"])

    def test_worker_capability_endpoint_advertises_declared_resolver_support(self):
        executor = ContractWorkerExecutor()
        executor.capabilities = lambda: {
            "profiles": ["default"],
            "workspace": True,
            "safelink_resolver": True,
        }
        app = create_worker_app(
            WorkerContext(
                type("Config", (), {"worker_api_token": "worker-token"})(),
                executor,
            )
        )
        response = TestClient(app).get(
            "/internal/v1/capabilities",
            headers={"Authorization": "Bearer worker-token"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(CAP_SAFELINK_RESOLVE, response.json()["capabilities"])

        executor.capabilities = lambda: {
            "profiles": ["default"],
            "workspace": True,
            "safelink_resolver": False,
        }
        response = TestClient(create_worker_app(
            WorkerContext(
                type("Config", (), {"worker_api_token": "worker-token"})(),
                executor,
            )
        )).get(
            "/internal/v1/capabilities",
            headers={"Authorization": "Bearer worker-token"},
        )
        self.assertNotIn(CAP_SAFELINK_RESOLVE, response.json()["capabilities"])

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_worker_runtime_settings_use_authenticated_internal_endpoints(self, request):
        request.side_effect = [
            {"storage_profile": "default", "available_storage_profiles": ["default"]},
            {"storage_profile": "archive", "available_storage_profiles": ["archive"]},
        ]
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        current = dispatcher.worker_settings("remote")
        updated = dispatcher.update_worker_settings(
            "remote", {"storage_profile": "archive"}
        )

        self.assertEqual(current["storage_profile"], "default")
        self.assertEqual(updated["storage_profile"], "archive")
        self.assertEqual(request.call_args_list[0].args[2:4], (
            "GET",
            "/internal/v1/runtime-settings",
        ))
        self.assertEqual(request.call_args_list[1].args[2:5], (
            "PUT",
            "/internal/v1/runtime-settings",
            {"storage_profile": "archive"},
        ))

    def test_worker_job_endpoint_accepts_dispatch_contract_payload(self):
        executor = ContractWorkerExecutor()
        app = create_worker_app(
            WorkerContext(
                type("Config", (), {"worker_api_token": "worker-token"})(),
                executor,
            )
        )
        payload = {
            "job_id": "job-contract",
            "kind": "export",
            "profile": "default",
            "actor_user_id": 42,
            "event_sequence_start": 17,
            "attempt": 2,
            "execution": {"lane": "export"},
            "payload": {"url": "https://t.me/c/1/2"},
        }

        response = TestClient(app).post(
            "/internal/v1/jobs",
            headers={"Authorization": "Bearer worker-token"},
            json=payload,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"position": 1, "job_id": "job-contract"})
        self.assertEqual(executor.commands, [payload])

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_dispatch_negotiates_contract_and_sends_stable_job_payload(self, request):
        request.side_effect = [
            worker_contract_metadata(),
            {"position": 1, "job_id": "job-1"},
        ]
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())
        payload = {
            "job_id": "job-1",
            "kind": "export",
            "profile": "default",
            "actor_user_id": 42,
            "event_sequence_start": 9,
            "attempt": 2,
            "execution": {"lane": "export"},
            "payload": {"url": "https://t.me/c/1/2"},
        }

        self.assertEqual(dispatcher.dispatch("remote", payload)["position"], 1)
        self.assertEqual(
            request.call_args_list,
            [
                call(
                    "http://worker.test",
                    "worker-token",
                    "GET",
                    "/internal/v1/capabilities",
                    timeout=15,
                ),
                call(
                    "http://worker.test",
                    "worker-token",
                    "POST",
                    "/internal/v1/jobs",
                    payload,
                ),
            ],
        )

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_dispatch_rejects_mismatched_contract_before_sending_job(self, request):
        request.return_value = {"contract_version": 0, "capabilities": []}
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        with self.assertRaises(DomainError) as raised:
            dispatcher.dispatch("remote", {"job_id": "job-2", "payload": {}})

        self.assertEqual(raised.exception.code, "WORKER_INCOMPATIBLE")
        self.assertEqual(request.call_count, 1)

    @patch(
        "tme3bot.infrastructure.http_client.time.monotonic",
        side_effect=[0.0, 1.0, 2.0],
    )
    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_high_latency_cancel_shares_one_response_deadline(self, request, _clock):
        request.side_effect = [worker_contract_metadata(), {"accepted": False}]
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        self.assertFalse(
            dispatcher.cancel_attempt_with_timeout(
                "remote", "job-1", 3, timeout_seconds=2.5
            )
        )

        self.assertEqual(
            request.call_args_list,
            [
                call(
                    "http://worker.test",
                    "worker-token",
                    "GET",
                    "/internal/v1/capabilities",
                    timeout=1.5,
                ),
                call(
                    "http://worker.test",
                    "worker-token",
                    "POST",
                    "/internal/v1/jobs/job-1/cancel",
                    {"attempt": 3},
                    timeout=0.5,
                ),
            ],
        )

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_shared_cursor_dispatch_requires_worker_capability(self, request):
        request.return_value = worker_contract_metadata()
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())
        with self.assertRaises(DomainError) as raised:
            dispatcher.dispatch(
                "remote",
                {
                    "job_id": "job-1",
                    "kind": "export",
                    "profile": "default",
                    "actor_user_id": 42,
                    "worker": "remote",
                    "payload": {
                        "url": "https://t.me/c/1/2",
                        "_shared_export_cursor": True,
                    },
                },
            )
        self.assertEqual(raised.exception.code, "WORKER_INCOMPATIBLE")
        self.assertEqual(request.call_count, 1)

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_durable_dispatch_queries_status_before_posting_stable_command(self, request):
        capabilities = worker_contract_metadata()
        capabilities["capabilities"].append(CAP_DURABLE_COMMANDS_V1)
        request.side_effect = [
            capabilities,
            JsonHttpError(404, "missing"),
            {"status": "accepted"},
        ]
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())
        envelope = {
            "command_id": "command-1",
            "dispatch_token": "stable-token",
            "job": {"kind": "export", "payload": {}},
        }

        result = dispatcher.dispatch_command("remote", envelope)

        self.assertTrue(result["accepted"])
        self.assertEqual(request.call_args_list[1].args[2:4], (
            "GET", "/internal/v1/commands/command-1",
        ))
        self.assertEqual(request.call_args_list[2].args[2:5], (
            "POST", "/internal/v1/commands", envelope,
        ))

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_durable_dispatch_resolves_timeout_by_requerying_same_command(self, request):
        capabilities = worker_contract_metadata()
        capabilities["capabilities"].append(CAP_DURABLE_COMMANDS_V1)
        request.side_effect = [
            capabilities,
            JsonHttpError(404, "missing"),
            TimeoutError("response lost"),
            {"status": "running"},
        ]
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())
        envelope = {
            "command_id": "command-timeout",
            "dispatch_token": "same-token",
            "job": {"kind": "export", "payload": {}},
        }

        result = dispatcher.dispatch_command("remote", envelope)

        self.assertTrue(result["accepted"])
        self.assertTrue(result["replayed"])
        self.assertEqual(request.call_args_list[2].args[4], envelope)
        self.assertEqual(request.call_args_list[3].args[3], "/internal/v1/commands/command-timeout")

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_durable_dispatch_does_not_resend_a_known_terminal_command(self, request):
        capabilities = worker_contract_metadata()
        capabilities["capabilities"].append(CAP_DURABLE_COMMANDS_V1)
        request.side_effect = [capabilities, {"status": "failed"}]
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        result = dispatcher.dispatch_command(
            "remote",
            {"command_id": "known-failed", "job": {"kind": "export", "payload": {}}},
        )

        self.assertTrue(result["accepted"])
        self.assertTrue(result["replayed"])
        self.assertEqual(request.call_count, 2)

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_durable_dispatch_rejects_worker_without_durable_capability(self, request):
        request.return_value = worker_contract_metadata()
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        with self.assertRaises(DomainError) as raised:
            dispatcher.dispatch_command(
                "remote",
                {"command_id": "legacy-worker", "job": {"kind": "export", "payload": {}}},
            )

        self.assertEqual(raised.exception.code, "WORKER_INCOMPATIBLE")
        self.assertIn(CAP_DURABLE_COMMANDS_V1, raised.exception.details["missing_capabilities"])
        self.assertEqual(request.call_count, 1)

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_quickmode_dispatch_requires_quickmode_stage_capability(self, request):
        capabilities = worker_contract_metadata()
        capabilities["capabilities"].remove(CAP_QUICKMODE_STAGING)
        request.return_value = capabilities
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        with self.assertRaises(DomainError) as raised:
            dispatcher.dispatch(
                "remote",
                {"job_id": "quick-1", "payload": {"quick_mode": True}},
            )

        self.assertEqual(raised.exception.code, "WORKER_INCOMPATIBLE")
        self.assertIn(CAP_QUICKMODE_STAGING, raised.exception.details["missing_capabilities"])
        self.assertEqual(request.call_count, 1)

    @patch("tme3bot.infrastructure.http_client.request_json")
    def test_quickmode_stage_delete_negotiates_delete_capability(self, request):
        request.side_effect = [worker_contract_metadata(), {"deleted": True}]
        dispatcher = WorkerHttpDispatcher(ContractWorkerRegistry())

        result = dispatcher.quickmode_delete("remote", "stage-delete")

        self.assertTrue(result["deleted"])
        self.assertEqual(request.call_args_list[1].args[2:4], (
            "DELETE",
            "/internal/v1/quickmode/staging/stage-delete",
        ))
        capabilities = worker_contract_metadata()
        capabilities["capabilities"].remove(CAP_QUICKMODE_DELETE)
        request.reset_mock()
        request.side_effect = None
        request.return_value = capabilities
        with self.assertRaises(DomainError) as raised:
            dispatcher.quickmode_delete("remote", "stage-delete")
        self.assertEqual(raised.exception.code, "WORKER_INCOMPATIBLE")
        self.assertIn(CAP_QUICKMODE_DELETE, raised.exception.details["missing_capabilities"])
        self.assertEqual(request.call_count, 1)

    @patch("tme3bot.worker.executor_support.request_json")
    def test_worker_progress_event_matches_backend_event_schema(self, request):
        request.return_value = {"accepted": True}
        publisher = WorkerEventPublisher("http://backend.test", "backend-token")
        publisher.begin("job-3", 40)
        publisher.emit(
            "job-3",
            "running",
            "progress.snapshot",
            transient=True,
            progress={"phase": "downloading", "percent": 25},
        )

        args, kwargs = request.call_args
        event_payload = args[4]
        event = (
            WorkerEventRequest.model_validate(event_payload)
            if hasattr(WorkerEventRequest, "model_validate")
            else WorkerEventRequest.parse_obj(event_payload)
        )
        self.assertEqual(args[3], "/internal/v1/jobs/job-3/events")
        self.assertEqual(event.sequence, 41)
        self.assertEqual(event.status, "running")
        self.assertTrue(event.transient)
        self.assertEqual(event.progress["percent"], 25)
        self.assertEqual(kwargs["timeout"], 5.0)

    @patch("tme3bot.worker.executor_support.request_json")
    def test_interleaved_job_events_keep_worker_and_sequence_ownership(self, request):
        request.return_value = {"accepted": True}
        publisher = WorkerEventPublisher("http://backend.test", "backend-token")
        publisher.begin("job-local", 10)
        publisher.bind_job_worker("job-local", "local")
        publisher.begin("job-remote", 30)
        publisher.bind_job_worker("job-remote", "remote-1")

        publisher.emit("job-local", "running", "progress.snapshot", transient=True)
        publisher.emit("job-remote", "running", "progress.snapshot", transient=True)

        local_call, remote_call = request.call_args_list
        self.assertEqual(local_call.args[3], "/internal/v1/jobs/job-local/events")
        self.assertEqual(local_call.args[4]["worker"], "local")
        self.assertEqual(local_call.args[4]["sequence"], 11)
        self.assertEqual(remote_call.args[3], "/internal/v1/jobs/job-remote/events")
        self.assertEqual(remote_call.args[4]["worker"], "remote-1")
        self.assertEqual(remote_call.args[4]["sequence"], 31)


if __name__ == "__main__":
    unittest.main()
