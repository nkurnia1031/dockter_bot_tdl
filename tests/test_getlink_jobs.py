from __future__ import annotations

import io
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tme3bot.api.routes.decrypt_history import register_decrypt_history
from tme3bot.application.getlink_runner import (
    GetlinkBackgroundRunner,
    extract_last_http_url,
    sanitize_getlink_chunk,
)
from tme3bot.domain.models import DomainError
from tme3bot.infrastructure.getlink_job_store import SqliteGetlinkJobStore
from tme3bot.infrastructure.secret_store import AesGcmSecretStore


class _FakeChunkStream:
    def __init__(self, chunks: list[bytes], *, gate: threading.Event | None = None, started: threading.Event | None = None) -> None:
        self._chunks = list(chunks)
        self._gate = gate
        self._started = started
        self.closed = False

    def readline(self, _limit: int = -1) -> bytes:
        if self._started is not None:
            self._started.set()
        if self._gate is not None:
            self._gate.wait(timeout=5.0)
        if self.closed:
            raise OSError("stream closed")
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def close(self) -> None:
        self.closed = True
        if self._gate is not None:
            self._gate.set()


class GetlinkJobStoreAndRunnerTests(unittest.TestCase):
    def _make_store(self, temp_dir: str, *, retention_limit: int = 1000) -> tuple[SqliteGetlinkJobStore, Path, Path]:
        db_path = Path(temp_dir) / "storage.db"
        key_path = Path(temp_dir) / "settings.key"
        AesGcmSecretStore(key_path)
        store = SqliteGetlinkJobStore(db_path, key_path, retention_limit=retention_limit)
        return store, db_path, key_path

    def test_store_encrypts_payload_scopes_actor_recovers_on_restart_and_prunes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store, db_path, key_path = self._make_store(temp_dir, retention_limit=3)
            created = store.create_many(42, ["https://short.example/secret-1", "https://short.example/secret-2"])
            self.assertEqual(len(created), 2)
            store.mark_running(created[0]["id"], last_log_line="Step 1 checking")

            # Raw SQLite bytes must not contain plaintext URL or log line
            raw_bytes = db_path.read_bytes()
            self.assertNotIn(b"secret-1", raw_bytes)
            self.assertNotIn(b"Step 1 checking", raw_bytes)

            # Actor isolation
            self.assertIsNone(store.get_for_actor(99, created[0]["id"]))
            self.assertEqual(store.count_active(42), 2)
            self.assertEqual(store.count_active(99), 0)

            # Simulate Gateway restart -> queued & running jobs become failed
            restarted_store = SqliteGetlinkJobStore(db_path, key_path, retention_limit=3)
            self.assertEqual(restarted_store.count_active(42), 0)
            self.assertEqual(restarted_store.count_history(42), 2)
            recovered = restarted_store.get_for_actor(42, created[0]["id"])
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered["status"], "failed")
            self.assertIn("restart", recovered["error_message"].lower())
            self.assertEqual(recovered["error_log"], "Step 1 checking")

            # Add 3 more succeeded jobs -> total 5 terminal, pruned down to retention_limit=3
            more = restarted_store.create_many(
                42,
                ["https://short.example/s3", "https://short.example/s4", "https://short.example/s5"],
            )
            for idx, item in enumerate(more, start=3):
                restarted_store.mark_succeeded(item["id"], f"https://dest.example/file-{idx}.zip")
            self.assertEqual(restarted_store.count_history(42), 3)
            history = restarted_store.list_history(42, limit=10, offset=0)
            self.assertEqual(len(history), 3)
            self.assertTrue(all(item["status"] == "succeeded" for item in history))
            self.assertTrue(all(item["error_log"] is None for item in history))

    def test_runner_executes_multijob_single_line_live_log_success_failure_cancel_and_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store, _, _ = self._make_store(temp_dir)
            gate = threading.Event()
            started = threading.Event()
            attempts: dict[str, int] = {}

            def fake_opener(upstream_url: str, _timeout: int):
                attempts[upstream_url] = attempts.get(upstream_url, 0) + 1
                if "ok-link" in upstream_url:
                    return _FakeChunkStream(
                        [
                            b"<p>Step 1: opening page</p>\n",
                            b"<p>Step 2: bypass done</p>\n",
                            b"<p>Final: https://cdn.example/download/file.mkv</p>\n",
                        ]
                    )
                if "no-url" in upstream_url:
                    if attempts[upstream_url] == 1:
                        return _FakeChunkStream([b"Step 1: failed captcha\n", b"No link found\n"])
                    return _FakeChunkStream([b"Retry ok: https://cdn.example/recovered.mkv\n"])
                if "slow-cancel" in upstream_url:
                    return _FakeChunkStream([b"Working...\n", b"Still working...\n"], gate=gate, started=started)
                return io.BytesIO(b"")

            runner = GetlinkBackgroundRunner(store, max_concurrency=3, upstream_opener=fake_opener)
            try:
                jobs = runner.submit_batch(
                    7,
                    [
                        "https://short.example/ok-link",
                        "https://short.example/no-url",
                        "https://short.example/slow-cancel",
                    ],
                )
                self.assertEqual(len(jobs), 3)
                self.assertTrue(started.wait(timeout=3.0))

                # Cancel the slow job while running
                cancelled = runner.cancel(7, jobs[2]["id"])
                self.assertIsNotNone(cancelled)
                self.assertEqual(cancelled["status"], "cancelled")

                # Wait for ok-link and no-url to finish
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and store.count_active(7) > 0:
                    time.sleep(0.05)

                ok_job = store.get_for_actor(7, jobs[0]["id"])
                self.assertEqual(ok_job["status"], "succeeded")
                self.assertEqual(ok_job["final_url"], "https://cdn.example/download/file.mkv")
                self.assertIsNone(ok_job["error_log"])
                self.assertIsNone(ok_job["last_log_line"])

                failed_job = store.get_for_actor(7, jobs[1]["id"])
                self.assertEqual(failed_job["status"], "failed")
                self.assertIsNone(failed_job["final_url"])
                self.assertIn("Tidak ada URL tujuan", failed_job["error_message"])
                self.assertIn("failed captcha", failed_job["error_log"])

                # Retry the failed job -> should succeed on attempt 2
                retried = runner.retry(7, failed_job["id"])
                self.assertIsNotNone(retried)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    current = store.get_for_actor(7, failed_job["id"])
                    if current and current["status"] == "succeeded":
                        break
                    time.sleep(0.05)
                retried_done = store.get_for_actor(7, failed_job["id"])
                self.assertEqual(retried_done["status"], "succeeded")
                self.assertEqual(retried_done["final_url"], "https://cdn.example/recovered.mkv")
                self.assertIsNone(retried_done["error_log"])
            finally:
                runner.shutdown(wait=True)

    def test_api_routes_submit_list_cancel_retry_and_validate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store, _, _ = self._make_store(temp_dir)
            runner = GetlinkBackgroundRunner(
                store,
                max_concurrency=2,
                upstream_opener=lambda url, _t: _FakeChunkStream(
                    [b"Resolving...\n", b"Done https://files.example/out.zip\n"]
                    if "good" in url
                    else [b"Upstream error detail\n"]
                ),
            )
            app = FastAPI()

            @app.exception_handler(DomainError)
            def _handle_domain(_req, exc: DomainError):
                from fastapi.responses import JSONResponse

                return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

            context = SimpleNamespace(
                decrypt_history_store=None,
                getlink_job_store=store,
                getlink_runner=runner,
            )
            register_decrypt_history(
                app,
                context,
                current_actor=lambda: SimpleNamespace(telegram_user_id=101, profile="default"),
            )
            client = TestClient(app)
            try:
                # Reject invalid line
                bad = client.post("/api/v1/decrypt/getlink/jobs", json={"url": "https://good.example/a\nftp://bad.example/b"})
                self.assertEqual(bad.status_code, 422)
                self.assertEqual(bad.json()["error"]["code"], "GETLINK_URL_INVALID")

                # Submit multi-line batch
                res = client.post(
                    "/api/v1/decrypt/getlink/jobs",
                    json={"url": "https://good.example/1\nhttps://fail.example/2"},
                )
                self.assertEqual(res.status_code, 202)
                items = res.json()["items"]
                self.assertEqual(len(items), 2)

                # Wait until terminal
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    active = client.get("/api/v1/decrypt/getlink/jobs?scope=active").json()
                    if active["active_count"] == 0:
                        break
                    time.sleep(0.05)

                hist = client.get("/api/v1/decrypt/getlink/jobs?scope=history&limit=5&offset=0").json()
                self.assertEqual(hist["total"], 2)
                by_url = {item["target_url"]: item for item in hist["items"]}
                self.assertEqual(by_url["https://good.example/1"]["status"], "succeeded")
                self.assertEqual(by_url["https://good.example/1"]["final_url"], "https://files.example/out.zip")
                self.assertEqual(by_url["https://fail.example/2"]["status"], "failed")
                self.assertIn("Upstream error detail", by_url["https://fail.example/2"]["error_log"])

                # Cannot retry succeeded job
                retry_ok = client.post(f"/api/v1/decrypt/getlink/jobs/{by_url['https://good.example/1']['id']}/retry")
                self.assertEqual(retry_ok.status_code, 409)

                # Can retry failed job
                retry_fail = client.post(f"/api/v1/decrypt/getlink/jobs/{by_url['https://fail.example/2']['id']}/retry")
                self.assertEqual(retry_fail.status_code, 202)
            finally:
                runner.shutdown(wait=True)

    def test_sanitize_and_extract_last_http_url_helpers(self) -> None:
        cleaned = sanitize_getlink_chunk("<script>bad()</script><p>Line 1<br>https://a.example/x.</p>")
        self.assertNotIn("bad()", cleaned)
        self.assertEqual(extract_last_http_url(cleaned), "https://a.example/x")
        self.assertEqual(
            extract_last_http_url(
                "Ditemukan! Mengalihkan ke https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A…"
            ),
            "https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A",
        )
        self.assertEqual(
            extract_last_http_url(
                "Final: https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A%E2%80%A6"
            ),
            "https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A",
        )

    def test_list_getlink_history_marks_terabox_downloaded_with_file_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store, _, _ = self._make_store(temp_dir)

            class _FakeJobs:
                def __init__(self, jobs):
                    self._jobs = jobs

                def list(self, *, kind=None, status=None, limit=200, offset=0):
                    filtered = [
                        job
                        for job in self._jobs
                        if (kind is None or job.kind == kind)
                        and (status is None or job.status == status)
                    ]
                    return filtered[offset : offset + limit]

            jobs = [
                SimpleNamespace(
                    kind="pikpak_download",
                    status="succeeded",
                    payload={
                        "source": "share_import",
                        "provider": "terabox",
                        "share_id": "1EH00si-gz1IIQVxT7FQw4A",
                        "selected_names": ["Video A.mp4", "Sub B.srt"],
                    },
                ),
                SimpleNamespace(
                    kind="pikpak_download",
                    status="succeeded",
                    payload={
                        "source": "share_import",
                        "provider": "terabox",
                        "share_id": "1EH00si-gz1IIQVxT7FQw4A",
                        "selected_names": ["Sub B.srt", "Bonus.mkv"],
                    },
                ),
                SimpleNamespace(
                    kind="pikpak_download",
                    status="failed",
                    payload={
                        "source": "share_import",
                        "provider": "terabox",
                        "share_id": "1FAILED999",
                        "selected_names": ["ShouldNotShow.mp4"],
                    },
                ),
            ]
            created = store.create_many(
                101,
                [
                    "https://short.example/tb-done",
                    "https://short.example/tb-failed-only",
                    "https://short.example/other",
                ],
            )
            store.mark_succeeded(
                created[0]["id"],
                "https://www.1024tera.com/sharing/link?surl=1EH00si-gz1IIQVxT7FQw4A",
            )
            store.mark_succeeded(
                created[1]["id"],
                "https://1024terabox.com/s/1FAILED999",
            )
            store.mark_succeeded(
                created[2]["id"],
                "https://cdn.example.com/archive.zip",
            )

            app = FastAPI()
            context = SimpleNamespace(
                getlink_job_store=store,
                getlink_runner=SimpleNamespace(submit_batch=lambda *_: [], cancel=lambda *_: None, retry=lambda *_: None),
                control_plane=SimpleNamespace(jobs=_FakeJobs(jobs)),
            )
            register_decrypt_history(
                app,
                context,
                current_actor=lambda: SimpleNamespace(telegram_user_id=101, profile="default"),
            )
            client = TestClient(app)

            res = client.get("/api/v1/decrypt/getlink/jobs?scope=history&limit=10&offset=0")
            self.assertEqual(res.status_code, 200)
            by_url = {item["target_url"]: item for item in res.json()["items"]}
            self.assertEqual(
                by_url["https://short.example/tb-done"]["terabox_download"],
                {
                    "downloaded": True,
                    "status": "succeeded",
                    "label": "Sudah diunduh",
                    "job_id": "",
                    "file_names": ["Video A.mp4", "Sub B.srt", "Bonus.mkv"],
                    "total_files": 3,
                },
            )
            self.assertEqual(
                by_url["https://short.example/tb-failed-only"]["terabox_download"],
                {
                    "downloaded": False,
                    "status": "failed",
                    "label": "Gagal",
                    "job_id": "",
                    "file_names": [],
                    "total_files": 0,
                },
            )
            self.assertIsNone(by_url["https://short.example/other"]["terabox_download"])


    def test_getlink_retries_intermediate_hosts_and_succeeds_on_final_url(self) -> None:
        import io
        import tempfile
        import time
        from tme3bot.application.getlink_runner import GetlinkBackgroundRunner
        from tme3bot.infrastructure.getlink_job_store import SqliteGetlinkJobStore

        responses = [
            b"step 1\nhttps://sub.droplink.co/abc\n",
            b"step 2\nhttps://vuotlink.im/xyz\n",
            b"done\nhttps://cdn.example.com/final.zip\n",
        ]
        calls: list[str] = []

        def fake_opener(upstream_url: str, timeout: int):
            calls.append(upstream_url)
            payload = responses[len(calls) - 1]
            return io.BytesIO(payload)

        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "getlink.key"; key_path.write_bytes(b"0" * 32); store = SqliteGetlinkJobStore(Path(tmp) / "getlink.db", key_path)
            runner = GetlinkBackgroundRunner(store, upstream_opener=fake_opener, max_concurrency=1)
            try:
                job = runner.submit_batch(101, ["https://ouo.io/start"])[0]
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur = store.get(job["id"])
                    if cur and cur["status"] in {"succeeded", "failed", "cancelled"}:
                        break
                    time.sleep(0.02)
                cur = store.get(job["id"])
                assert cur is not None
                self.assertEqual(cur["status"], "succeeded")
                self.assertEqual(cur["final_url"], "https://cdn.example.com/final.zip")
                self.assertEqual(len(calls), 3)
            finally:
                runner.shutdown(wait=True)

    def test_getlink_fails_after_two_retries_when_still_intermediate_and_retains_last_url(self) -> None:
        import io
        import tempfile
        import time
        from tme3bot.application.getlink_runner import GetlinkBackgroundRunner
        from tme3bot.infrastructure.getlink_job_store import SqliteGetlinkJobStore

        calls: list[str] = []

        def fake_opener(upstream_url: str, timeout: int):
            calls.append(upstream_url)
            return io.BytesIO(f"attempt {len(calls)}\nhttps://go.ez4short.com/step{len(calls)}\n".encode())

        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "getlink.key"; key_path.write_bytes(b"0" * 32); store = SqliteGetlinkJobStore(Path(tmp) / "getlink.db", key_path)
            runner = GetlinkBackgroundRunner(store, upstream_opener=fake_opener, max_concurrency=1)
            try:
                job = runner.submit_batch(101, ["https://ouo.io/stuck"])[0]
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur = store.get(job["id"])
                    if cur and cur["status"] in {"succeeded", "failed", "cancelled"}:
                        break
                    time.sleep(0.02)
                cur = store.get(job["id"])
                assert cur is not None
                self.assertEqual(cur["status"], "failed")
                self.assertEqual(len(calls), 3)
                self.assertIn("https://go.ez4short.com/step3", str(cur.get("error_message") or "") + str(cur.get("error_log") or ""))
            finally:
                runner.shutdown(wait=True)

    def test_getlink_does_not_retry_unrelated_hostnames_with_similar_suffix(self) -> None:
        import io
        import tempfile
        import time
        from tme3bot.application.getlink_runner import GetlinkBackgroundRunner
        from tme3bot.infrastructure.getlink_job_store import SqliteGetlinkJobStore

        calls: list[str] = []

        def fake_opener(upstream_url: str, timeout: int):
            calls.append(upstream_url)
            return io.BytesIO(b"https://notdroplink.co/file\n")

        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "getlink.key"; key_path.write_bytes(b"0" * 32); store = SqliteGetlinkJobStore(Path(tmp) / "getlink.db", key_path)
            runner = GetlinkBackgroundRunner(store, upstream_opener=fake_opener, max_concurrency=1)
            try:
                job = runner.submit_batch(101, ["https://ouo.io/other"])[0]
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur = store.get(job["id"])
                    if cur and cur["status"] in {"succeeded", "failed", "cancelled"}:
                        break
                    time.sleep(0.02)
                cur = store.get(job["id"])
                assert cur is not None
                self.assertEqual(cur["status"], "succeeded")
                self.assertEqual(cur["final_url"], "https://notdroplink.co/file")
                self.assertEqual(len(calls), 1)
            finally:
                runner.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
