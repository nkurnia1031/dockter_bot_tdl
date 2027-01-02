from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from tme3bot.application.getlink_runner import GetlinkBackgroundRunner
from tme3bot.domain.models import Job, JobStatus, utc_now
from tme3bot.infrastructure.getlink_job_store import SqliteGetlinkJobStore
from tme3bot.infrastructure.job_store import SqliteJobRepository
from tme3bot.infrastructure.secret_store import AesGcmSecretStore
from tme3bot.worker.aria2_bunkr import Aria2BunkrLinks, BunkrLinkError
from tme3bot.worker.executor import WorkerJobExecutor


class ForceDeleteBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        from tests.test_backend_api import BackendApiTests

        self._harness = BackendApiTests()
        self._harness.setUp()
        self.context = self._harness.context
        self.client = self._harness.client
        self.root = Path(self._harness.temp.name)
        self.headers = self._harness.login(42)
        self.internal_headers = {"Authorization": "Bearer internal"}

    def tearDown(self) -> None:
        self._harness.tearDown()
        self._harness.doCleanups()

    def _insert_job(
        self,
        job_id: str,
        *,
        kind: str = "download",
        worker: str = "worker1",
        status: JobStatus = JobStatus.RUNNING,
        payload: dict | None = None,
        progress: dict | None = None,
    ) -> Job:
        now = utc_now()
        job = Job(
            id=job_id,
            kind=kind,
            profile="default",
            actor_user_id=42,
            worker=worker,
            status=status,
            payload=payload or {},
            progress=progress or {},
            created_at=now,
            updated_at=now,
        )
        self.context.control_plane.jobs.create(job)
        return job

    def test_job_store_purge_strict_by_default_and_unconditional_with_force(self) -> None:
        self._insert_job("job-active-1", status=JobStatus.RUNNING)
        store: SqliteJobRepository = self.context.control_plane.jobs
        with self.assertRaises(ValueError):
            store.purge("job-active-1")
        self.assertIsNotNone(store.get("job-active-1"))
        self.assertTrue(store.purge("job-active-1", force=True))
        self.assertIsNone(store.get("job-active-1"))
        self.assertFalse(store.purge("job-active-1", force=True))

    def test_delete_gateway_job_succeeds_even_when_worker_cancel_fails(self) -> None:
        self._insert_job("job-offline-worker", worker="worker1", status=JobStatus.RUNNING)
        self.context.control_plane._cancel_worker_attempt = MagicMock(
            side_effect=RuntimeError("connection refused")
        )
        res = self.client.delete("/api/v1/jobs/job-offline-worker", headers=self.headers)
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["purged"])
        self.assertTrue(body["cancelled"])
        self.assertTrue(body["worker_cancel_warning"])
        self.assertIsNone(self.context.control_plane.jobs.get("job-offline-worker"))

    def test_delete_pikpak_terabox_job_cleans_context_even_when_worker_offline(self) -> None:
        self._insert_job(
            "job-terabox-1",
            kind="pikpak_download",
            worker="worker1",
            status=JobStatus.RUNNING,
            payload={"batch_id": "tb-batch-99", "provider": "terabox"},
            progress={"pikpak": {"batch_id": "tb-batch-99"}},
        )
        mock_tb_store = MagicMock()
        self.context.terabox_share_service = SimpleNamespace(store=mock_tb_store)
        self.context.worker_dispatcher.aria2_pikpak_batch_control = MagicMock(
            side_effect=RuntimeError("worker offline")
        )

        res = self.client.delete("/api/v1/jobs/job-terabox-1", headers=self.headers)
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["purged"])
        self.assertTrue(body["cancelled"])
        self.assertIsNone(self.context.control_plane.jobs.get("job-terabox-1"))
        mock_tb_store.delete_download_context.assert_called_once_with("tb-batch-99")

    def test_delete_getlink_job_cancels_active_and_enforces_actor_isolation(self) -> None:
        key_path = self.root / "getlink-test.key"
        AesGcmSecretStore(key_path, require_existing_key=False)
        store = SqliteGetlinkJobStore(self.root / "getlink-test.sqlite3", key_path)
        started = threading.Event()
        closed = threading.Event()

        class _BlockingStream:
            def read(self, _n: int = 4096) -> bytes:
                started.set()
                closed.wait(timeout=3.0)
                return b""

            def close(self) -> None:
                closed.set()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        runner = GetlinkBackgroundRunner(
            store,
            base_url="http://getlink.local",
            upstream_opener=lambda _url, _timeout: _BlockingStream(),
        )
        self.context.getlink_job_store = store
        self.context.getlink_runner = runner
        try:
            created = runner.submit_batch(42, ["https://example.com/short/abc"])
            job_id = created[0]["id"]
            self.assertTrue(started.wait(timeout=3.0))

            # Another actor cannot delete it
            other_headers = self._harness.login(43)
            forbidden = self.client.delete(
                f"/api/v1/decrypt/getlink/jobs/{job_id}",
                headers=other_headers,
            )
            self.assertEqual(forbidden.status_code, 404)

            # Owner deletes active job unconditionally
            res = self.client.delete(
                f"/api/v1/decrypt/getlink/jobs/{job_id}",
                headers=self.headers,
            )
            self.assertEqual(res.status_code, 200, res.text)
            body = res.json()
            self.assertEqual(body, {"deleted": True, "id": job_id, "cancelled": True})
            self.assertTrue(closed.wait(timeout=2.0))
            self.assertIsNone(store.get_for_actor(42, job_id))

            # Deleting again returns 404
            again = self.client.delete(
                f"/api/v1/decrypt/getlink/jobs/{job_id}",
                headers=self.headers,
            )
            self.assertEqual(again.status_code, 404)
        finally:
            runner.shutdown(wait=False)

    def test_internal_authoritative_active_jobs_endpoint(self) -> None:
        self.context.worker_registry.upsert(
            "worker1",
            "https://worker1-node.example.test",
            "tok-1",
            enabled=True,
        )
        self._insert_job("job-w1-run", worker="worker1", status=JobStatus.RUNNING)
        self._insert_job("job-w1-pause", worker="worker1", status=JobStatus.PAUSED)
        self._insert_job(
            "job-w1-pikpak",
            kind="pikpak_download",
            worker="worker1",
            status=JobStatus.RUNNING,
            payload={"batch_id": "pp-batch-1"},
        )
        self._insert_job("job-w1-done", worker="worker1", status=JobStatus.SUCCEEDED)
        self._insert_job("job-w2-run", worker="worker2", status=JobStatus.RUNNING)

        # Requires internal auth
        unauth = self.client.get("/internal/v1/workers/worker1/active-jobs")
        self.assertIn(unauth.status_code, (401, 403))

        # Unknown / mismatched worker name fails closed with 404 so worker never cancels healthy jobs
        unknown = self.client.get(
            "/internal/v1/workers/unregistered-node/active-jobs",
            headers=self.internal_headers,
        )
        self.assertEqual(unknown.status_code, 404)

        res = self.client.get(
            "/internal/v1/workers/worker1/active-jobs",
            headers=self.internal_headers,
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["authoritative"])
        self.assertEqual(body["worker"], "worker1")
        self.assertEqual(
            body["active_job_ids"],
            ["job-w1-pause", "job-w1-pikpak", "job-w1-run"],
        )
        self.assertEqual(body["active_pikpak_batch_ids"], ["pp-batch-1"])

        # Worker querying with its URL hostname (e.g. BACKUP_NODE_NAME) also resolves to worker1
        by_host = self.client.get(
            "/internal/v1/workers/worker1-node.example.test/active-jobs",
            headers=self.internal_headers,
        )
        self.assertEqual(by_host.status_code, 200, by_host.text)
        self.assertEqual(
            by_host.json()["active_job_ids"],
            ["job-w1-pause", "job-w1-pikpak", "job-w1-run"],
        )
        self.assertEqual(by_host.json()["active_pikpak_batch_ids"], ["pp-batch-1"])

    def test_gateway_orphan_scan_endpoints_single_and_all(self) -> None:
        self.context.worker_registry.upsert(
            "worker1",
            "https://worker1.example",
            "tok-1",
            enabled=True,
        )
        self.context.worker_registry.upsert(
            "worker2",
            "https://worker2.example",
            "tok-2",
            enabled=True,
        )

        def _fake_scan(worker: str, *, ignore_grace: bool = True):
            if worker == "worker1":
                return {
                    "worker": "worker1",
                    "checked": True,
                    "cancelled_job_ids": ["orphan-1"],
                    "cancelled_pikpak_batch_ids": ["orphan-batch-1"],
                }
            raise RuntimeError("worker2 offline")

        self.context.worker_dispatcher.orphan_scan = _fake_scan

        single = self.client.post(
            "/api/v1/workers/worker1/orphan-scan",
            headers=self.headers,
        )
        self.assertEqual(single.status_code, 200, single.text)
        self.assertTrue(single.json()["ok"])
        self.assertEqual(single.json()["cancelled_job_ids"], ["orphan-1"])

        all_res = self.client.post(
            "/api/v1/workers/orphan-scan",
            headers=self.headers,
        )
        self.assertEqual(all_res.status_code, 200, all_res.text)
        summary = all_res.json()
        self.assertEqual(summary["total_cancelled_jobs"], 1)
        self.assertEqual(summary["total_cancelled_pikpak_batches"], 1)
        self.assertIn("worker2", summary["unavailable"])


class Aria2LinksForceRemoveTests(unittest.TestCase):
    def test_force_remove_cancels_active_and_ignores_rpc_errors_while_strict_rejects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            ws.mkdir(parents=True, exist_ok=True)
            rpc_calls: list[tuple[str, tuple]] = []

            def _fake_rpc(method: str, *args):
                rpc_calls.append((method, args))
                if method == "tellStatus":
                    return {"gid": args[0], "status": "active"}
                if method == "forceRemove":
                    raise RuntimeError("aria2 rpc temporarily down")
                return "OK"

            manager = Aria2BunkrLinks(
                workspace_root=ws,
                state_root=root,
                rpc=_fake_rpc,
            )
            gid = "0123456789abcdef"
            placeholder = manager.store.reserve(
                {
                    "destination": str(ws / "file.mp4"),
                    "kind": "direct",
                    "source_url": "https://example.com/file.mp4",
                    "item_id": "item-1",
                    "file_name": "file.mp4",
                    "album_name": "",
                    "route": "non",
                    "total_length": 1000,
                },
                destination_exists=False,
            )
            manager.store.set_gid(placeholder, gid, status="active")

            # Default non-force remove MUST keep rejecting active tasks (CODING_STANDARDS.md)
            with self.assertRaises(BunkrLinkError):
                manager.remove(gid)
            self.assertIsNotNone(manager.store.get(gid))

            # Force remove stops best-effort (even if RPC throws) and deletes row
            result = manager.remove(gid, force=True)
            self.assertTrue(result["removed"])
            self.assertTrue(result["cancelled"])
            self.assertIsNone(manager.store.get(gid))
            self.assertTrue(any(m == "forceRemove" for m, _ in rpc_calls))


class WorkerOrphanScannerTests(unittest.TestCase):
    def _make_stub_executor(self) -> WorkerJobExecutor:
        executor = WorkerJobExecutor.__new__(WorkerJobExecutor)
        executor.config = SimpleNamespace(backup_node_name="worker1")
        executor._lock = threading.RLock()
        executor._orphan_scan_lock = threading.Lock()
        executor._orphan_scan_grace = 30.0
        executor._job_first_seen = {}
        executor._batch_first_seen = {}
        executor._last_dispatched_worker_name = "worker1"
        executor.aria2_runtime = None
        return executor

    def test_cancels_orphans_past_grace_and_preserves_healthy_and_fresh_jobs(self) -> None:
        executor = self._make_stub_executor()
        now_mono = time.monotonic()
        now_wall = time.time()
        executor._job_first_seen = {
            "job-healthy": now_mono - 120.0,
            "job-orphan-old": now_mono - 120.0,
            "job-orphan-fresh": now_mono - 5.0,
        }
        executor.active_jobs_snapshot = MagicMock(
            return_value={
                "authoritative": True,
                "active_job_ids": ["job-healthy", "job-orphan-old", "job-orphan-fresh"],
                "pending_outbox_job_ids": [],
            }
        )
        executor.aria2_runtime = SimpleNamespace(
            pikpak_downloads_batches=MagicMock(
                return_value={
                    "items": [
                        {
                            "batch_id": "pp-healthy",
                            "all_terminal": False,
                            "has_active": True,
                            "cancellable_count": 1,
                            "created_at": now_wall - 120.0,
                        },
                        {
                            "batch_id": "pp-orphan-old",
                            "all_terminal": False,
                            "has_active": True,
                            "cancellable_count": 2,
                            "created_at": now_wall - 120.0,
                        },
                        {
                            "batch_id": "pp-orphan-fresh",
                            "all_terminal": False,
                            "has_active": True,
                            "cancellable_count": 1,
                            "created_at": now_wall - 5.0,
                        },
                        {
                            "batch_id": "pp-done",
                            "all_terminal": True,
                            "has_active": False,
                            "cancellable_count": 0,
                            "created_at": now_wall - 500.0,
                        },
                    ]
                }
            ),
            bunkr_links=MagicMock(),
        )
        executor.cancel = MagicMock(return_value=True)
        executor.aria2_pikpak_batch_control = MagicMock(return_value={"ok": True})
        executor._fetch_gateway_active_jobs = MagicMock(
            return_value={
                "authoritative": True,
                "worker": "worker1",
                "active_job_ids": ["job-healthy"],
                "active_pikpak_batch_ids": ["pp-healthy"],
            }
        )

        # Periodic sweep respects 30s grace window
        periodic = executor.scan_orphan_jobs(ignore_grace=False, skip_if_idle=True)
        self.assertTrue(periodic["checked"])
        self.assertEqual(periodic["cancelled_job_ids"], ["job-orphan-old"])
        self.assertEqual(periodic["skipped_grace_job_ids"], ["job-orphan-fresh"])
        self.assertEqual(periodic["cancelled_pikpak_batch_ids"], ["pp-orphan-old"])
        self.assertEqual(periodic["skipped_grace_pikpak_batch_ids"], ["pp-orphan-fresh"])
        executor.cancel.assert_called_once_with("job-orphan-old")
        executor.aria2_pikpak_batch_control.assert_called_once_with("pp-orphan-old", "cancel")
        # Aria2 Links (bunkr_links) is NEVER touched!
        executor.aria2_runtime.bunkr_links.cancel.assert_not_called()
        executor.aria2_runtime.bunkr_links.remove.assert_not_called()

        # Manual scan ignores grace window and cancels fresh orphans too
        executor.cancel.reset_mock()
        executor.aria2_pikpak_batch_control.reset_mock()
        manual = executor.scan_orphan_jobs(ignore_grace=True, skip_if_idle=False)
        self.assertTrue(manual["checked"])
        self.assertEqual(manual["cancelled_job_ids"], ["job-orphan-old", "job-orphan-fresh"])
        self.assertEqual(manual["cancelled_pikpak_batch_ids"], ["pp-orphan-old", "pp-orphan-fresh"])

    def test_fail_safe_skips_cancellation_on_gateway_error_or_non_authoritative_response(self) -> None:
        executor = self._make_stub_executor()
        executor._job_first_seen = {"job-1": time.monotonic() - 120.0}
        executor.active_jobs_snapshot = MagicMock(
            return_value={
                "authoritative": True,
                "active_job_ids": ["job-1"],
                "pending_outbox_job_ids": [],
            }
        )
        executor.aria2_runtime = SimpleNamespace(
            pikpak_downloads_batches=MagicMock(
                return_value={
                    "items": [
                        {
                            "batch_id": "pp-1",
                            "all_terminal": False,
                            "has_active": True,
                            "cancellable_count": 1,
                            "created_at": time.time() - 120.0,
                        }
                    ]
                }
            )
        )
        executor.cancel = MagicMock(return_value=True)
        executor.aria2_pikpak_batch_control = MagicMock(return_value={"ok": True})

        # Case 1: Gateway unreachable
        executor._fetch_gateway_active_jobs = MagicMock(side_effect=RuntimeError("timeout"))
        res1 = executor.scan_orphan_jobs(ignore_grace=True)
        self.assertFalse(res1["checked"])
        self.assertEqual(res1["cancelled_job_ids"], [])
        self.assertEqual(res1["cancelled_pikpak_batch_ids"], [])
        executor.cancel.assert_not_called()
        executor.aria2_pikpak_batch_control.assert_not_called()

        # Case 2: Non-authoritative response
        executor._fetch_gateway_active_jobs = MagicMock(
            return_value={
                "authoritative": False,
                "active_job_ids": [],
                "active_pikpak_batch_ids": [],
            }
        )
        res2 = executor.scan_orphan_jobs(ignore_grace=True)
        self.assertFalse(res2["checked"])
        self.assertEqual(res2["skipped_reason"], "gateway_non_authoritative")
        executor.cancel.assert_not_called()
        executor.aria2_pikpak_batch_control.assert_not_called()

    def test_background_sweep_loop_cancels_orphans_and_zero_interval_disables_loop(self) -> None:
        executor = self._make_stub_executor()
        executor._orphan_scan_stop = threading.Event()
        executor._orphan_scan_interval = 0.05
        executor._orphan_scan_grace = 0.0
        executor._job_first_seen = {"job-bg-orphan": time.monotonic() - 10.0}
        cancelled_ev = threading.Event()

        def _fake_cancel(job_id: str) -> bool:
            if job_id == "job-bg-orphan":
                cancelled_ev.set()
            return True

        executor.active_jobs_snapshot = MagicMock(
            return_value={
                "authoritative": True,
                "active_job_ids": ["job-bg-orphan"],
                "pending_outbox_job_ids": [],
            }
        )
        executor._fetch_gateway_active_jobs = MagicMock(
            return_value={
                "authoritative": True,
                "worker": "worker1",
                "active_job_ids": [],
                "active_pikpak_batch_ids": [],
            }
        )
        executor.cancel = MagicMock(side_effect=_fake_cancel)

        t = threading.Thread(target=executor._orphan_scan_loop, daemon=True)
        t.start()
        try:
            self.assertTrue(cancelled_ev.wait(timeout=2.0))
        finally:
            executor.stop_orphan_scanner()
            t.join(timeout=2.0)

        # Verify env parser accepts 0 to disable periodic sweep
        with unittest.mock.patch.dict("os.environ", {"TME3_ORPHAN_SCAN_INTERVAL_SECONDS": "0"}):
            self.assertEqual(
                WorkerJobExecutor._parse_env_float(
                    "TME3_ORPHAN_SCAN_INTERVAL_SECONDS", default=60.0, minimum=0.0
                ),
                0.0,
            )

    def test_worker_http_orphan_scan_endpoint_requires_auth_and_forwards_args(self) -> None:
        from fastapi.testclient import TestClient
        from tme3bot.api.worker import WorkerContext, create_worker_app

        executor = self._make_stub_executor()
        executor.runtime_settings = SimpleNamespace(
            worker_token_matches=lambda tok: tok == "worker-secret"
        )
        executor.scan_orphan_jobs = MagicMock(
            return_value={
                "worker": "worker1",
                "checked": True,
                "skipped_reason": None,
                "scanned_jobs": 2,
                "scanned_pikpak_batches": 0,
                "cancelled_job_ids": ["orphan-http-1"],
                "cancelled_pikpak_batch_ids": [],
                "skipped_grace_job_ids": [],
                "skipped_grace_pikpak_batch_ids": [],
                "errors": [],
            }
        )
        ctx = WorkerContext(
            config=SimpleNamespace(worker_api_token="worker-secret", backup_node_name="worker1"),
            executor=executor,
        )
        client = TestClient(create_worker_app(ctx))

        unauth = client.post("/internal/v1/jobs/orphan-scan", json={})
        self.assertIn(unauth.status_code, (401, 403))

        ok = client.post(
            "/internal/v1/jobs/orphan-scan",
            headers={"Authorization": "Bearer worker-secret"},
            json={"worker": "worker1", "ignore_grace": True},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["cancelled_job_ids"], ["orphan-http-1"])
        executor.scan_orphan_jobs.assert_called_once_with(
            worker_name="worker1",
            ignore_grace=True,
            skip_if_idle=False,
        )


if __name__ == "__main__":
    unittest.main()
