from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tme3bot.api.routes.web_recorder import register_web_recorder_routes
from tme3bot.domain.models import Actor, DomainError
from tme3bot.web_recorder.client import WebRecorderClient
from tme3bot.web_recorder.engine import (
    parse_cookies_for_url,
    redact_url_for_log,
    redact_urls_in_text,
    resolve_output_dir,
    sanitize_filename,
    validate_http_url,
)
from tme3bot.web_recorder.server import WebRecorderJobStore, create_server


class WebRecorderEngineHelpersTest(unittest.TestCase):
    def test_validate_http_url(self) -> None:
        self.assertEqual(validate_http_url("https://example.com/v/1?sig=abc"), "https://example.com/v/1?sig=abc")
        with self.assertRaises(ValueError):
            validate_http_url("file:///etc/passwd")
        with self.assertRaises(ValueError):
            validate_http_url("javascript:alert(1)")

    def test_redact_url_strips_query_and_fragment(self) -> None:
        self.assertEqual(
            redact_url_for_log("https://example.com/watch/123?token=secret&exp=999#frag"),
            "https://example.com/watch/123",
        )
        self.assertEqual(
            redact_urls_in_text("Timeout navigating to https://example.com/v?sig=abc123#top failed"),
            "Timeout navigating to https://example.com/v failed",
        )

    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename("Sample Episode 2 – Clip!"), "Sample_Episode_2_-_Clip")
        self.assertEqual(sanitize_filename("   "), "web-recording")

    def test_resolve_output_dir_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok_dir = resolve_output_dir(root, "web-recordings/sub")
            self.assertEqual(ok_dir, (root / "web-recordings" / "sub").resolve())
            with self.assertRaises(ValueError):
                resolve_output_dir(root, "../../etc")

    def test_parse_cookies_header_and_json(self) -> None:
        header_cookies = parse_cookies_for_url("Cookie: sid=abc; vv_hd=1", "https://example.com/video")
        self.assertEqual(len(header_cookies), 2)
        self.assertEqual(header_cookies[0]["name"], "sid")
        self.assertEqual(header_cookies[0]["value"], "abc")
        self.assertEqual(header_cookies[0]["domain"], "example.com")
        self.assertTrue(header_cookies[0]["secure"])

        json_cookies = parse_cookies_for_url(
            json.dumps([{"name": "auth", "value": "tok", "domain": ".example.com"}]),
            "https://example.com/video",
        )
        self.assertEqual(len(json_cookies), 1)
        self.assertEqual(json_cookies[0]["domain"], ".example.com")


    def test_hls_playlist_parsing_and_local_rewrite(self) -> None:
        from tme3bot.web_recorder.engine import (
            is_hls_master_playlist,
            is_hls_media_playlist,
            parse_hls_media_playlist,
            pick_best_hls_variant,
            rewrite_hls_playlist_local,
        )

        master = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n"
            "360p/index.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\n"
            "720p/index.m3u8\n"
        )
        self.assertTrue(is_hls_master_playlist(master))
        self.assertFalse(is_hls_media_playlist(master))
        self.assertEqual(
            pick_best_hls_variant(master, "https://cdn.example/video/master.m3u8"),
            "https://cdn.example/video/720p/index.m3u8",
        )

        media = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="https://site.example/key?t=1"\n'
            "#EXTINF:4.0,\n"
            "https://cdn.example/seg-0.ts?tok=a\n"
            "#EXTINF:4.5,\n"
            "seg-1.ts?tok=b\n"
            "#EXT-X-ENDLIST\n"
        )
        self.assertTrue(is_hls_media_playlist(media))
        parsed = parse_hls_media_playlist(media, "https://cdn.example/hls/index.m3u8")
        self.assertFalse(parsed["unsupported_drm"])
        self.assertEqual(parsed["total_duration"], 8.5)
        self.assertEqual(parsed["key_urls"], ["https://site.example/key?t=1"])
        self.assertEqual(
            parsed["segments"],
            ["https://cdn.example/seg-0.ts?tok=a", "https://cdn.example/hls/seg-1.ts?tok=b"],
        )

        rewritten = rewrite_hls_playlist_local(
            media,
            "https://cdn.example/hls/index.m3u8",
            {"https://site.example/key?t=1": "key_0.bin"},
            {},
            ["seg_00000.ts", "seg_00001.ts"],
        )
        self.assertIn('URI="key_0.bin"', rewritten)
        self.assertIn("seg_00000.ts", rewritten)
        self.assertIn("seg_00001.ts", rewritten)
        self.assertNotIn("https://cdn.example", rewritten)


class WebRecorderServerAndGatewayTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.started_ev = threading.Event()
        self.release_ev = threading.Event()
        self.runner_calls: list[dict[str, object]] = []
        self.fail_next = False

        def fake_runner(**kwargs):
            self.runner_calls.append(
                {
                    "url": kwargs["url"],
                    "cookies_raw": kwargs["cookies_raw"],
                    "output_dir": kwargs["output_dir"],
                    "use_tor": kwargs["use_tor"],
                }
            )
            on_progress = kwargs["on_progress"]
            cancel_event = kwargs["cancel_event"]
            on_progress({"state": "recording", "title": "Demo Clip", "width": 1280, "height": 720, "duration": 60.0})
            self.started_ev.set()
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("Simulasi gagal merekam.")
            while not self.release_ev.wait(timeout=0.05):
                if cancel_event.is_set():
                    raise RuntimeError("Dibatalkan oleh pengguna.")
            out_file = kwargs["output_dir"] / "Demo_Clip.mp4"
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(b"0" * 2048)
            on_progress(
                {
                    "state": "completed",
                    "percent": 100.0,
                    "current_time": 60.0,
                    "duration": 60.0,
                    "output_file": str(out_file),
                    "filename": out_file.name,
                    "size_bytes": 2048,
                    "stopped_by": "ended",
                }
            )
            return {"output_file": str(out_file)}

        self.store = WebRecorderJobStore(workspace_root=self.workspace, runner=fake_runner)
        self.server = create_server(host="127.0.0.1", port=0, store=self.store, auth_token="secret-token")
        self.port = self.server.server_address[1]
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

        app = FastAPI()

        @app.exception_handler(DomainError)
        async def _domain_error(_request, exc: DomainError):
            from fastapi.responses import JSONResponse

            return JSONResponse(status_code=exc.status_code, content={"code": exc.code, "message": exc.message})

        def fake_actor() -> Actor:
            return Actor(telegram_user_id=12345, profile="default", authorized=True)

        self.client = WebRecorderClient(f"http://127.0.0.1:{self.port}", token="secret-token")
        register_web_recorder_routes(app, current_actor=fake_actor, client_override=self.client)
        self.api = TestClient(app)

    def tearDown(self) -> None:
        self.release_ev.set()
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _wait_for_job_state(self, job_id: str, expected_state: str) -> dict:
        for _ in range(60):
            st = self.api.get("/api/v1/web-recorder/status").json()
            for item in st["jobs"]:
                if item["id"] == job_id and item["state"] == expected_state:
                    return item
            time.sleep(0.05)
        self.fail(f"Job {job_id} did not reach state {expected_state!r}")

    def test_submit_progress_and_complete_redacts_query_and_cookies(self) -> None:
        res = self.api.post(
            "/api/v1/web-recorder/jobs",
            json={
                "url": "https://example.com/watch/99?token=supersecret",
                "output_subdir": "web-recordings",
                "cookies": "session=my-secret-cookie",
                "use_tor": True,
            },
        )
        self.assertEqual(res.status_code, 202)
        job = res.json()["job"]
        self.assertEqual(job["url"], "https://example.com/watch/99")
        self.assertTrue(job["has_cookies"])
        self.assertNotIn("my-secret-cookie", json.dumps(job))
        self.assertNotIn("supersecret", json.dumps(job))

        self.assertTrue(self.started_ev.wait(timeout=3.0))
        self.release_ev.set()

        done_job = self._wait_for_job_state(job["id"], "completed")
        self.assertEqual(done_job["filename"], "Demo_Clip.mp4")

        st = self.api.get("/api/v1/web-recorder/status").json()
        self.assertTrue(st["available"])
        self.assertEqual(st["jobs"][0]["state"], "completed")

        # Completed jobs must reject cancel with HTTP 409
        cancel_done = self.api.post(f"/api/v1/web-recorder/jobs/{job['id']}/cancel")
        self.assertEqual(cancel_done.status_code, 409)

    def test_cancel_active_job(self) -> None:
        res = self.api.post(
            "/api/v1/web-recorder/jobs",
            json={"url": "https://example.com/watch/100", "use_tor": False},
        )
        self.assertEqual(res.status_code, 202)
        job_id = res.json()["job"]["id"]
        self.assertTrue(self.started_ev.wait(timeout=3.0))

        cancel_res = self.api.post(f"/api/v1/web-recorder/jobs/{job_id}/cancel")
        self.assertEqual(cancel_res.status_code, 200)

        cancelled = self._wait_for_job_state(job_id, "cancelled")
        self.assertEqual(cancelled["state"], "cancelled")

    def test_retry_failed_and_cancelled_preserves_cookies_and_blocks_active(self) -> None:
        # 1. Submit an active job with cookies and verify retry returns 409 while active
        res = self.api.post(
            "/api/v1/web-recorder/jobs",
            json={
                "url": "https://example.com/watch/retry-me?sig=secret123",
                "output_subdir": "/workspace/movies",
                "cookies": "sid=top-secret-cookie",
                "use_tor": False,
            },
        )
        self.assertEqual(res.status_code, 202)
        first_job = res.json()["job"]
        first_id = first_job["id"]
        self.assertEqual(first_job["output_subdir"], "movies")
        self.assertTrue(self.started_ev.wait(timeout=3.0))

        active_retry = self.api.post(f"/api/v1/web-recorder/jobs/{first_id}/retry")
        self.assertEqual(active_retry.status_code, 409)

        # Cancel it so we can retry a cancelled job
        self.assertEqual(self.api.post(f"/api/v1/web-recorder/jobs/{first_id}/cancel").status_code, 200)
        self._wait_for_job_state(first_id, "cancelled")

        # 2. Retry the cancelled job and make this attempt fail
        self.started_ev.clear()
        self.fail_next = True
        retry_res = self.api.post(f"/api/v1/web-recorder/jobs/{first_id}/retry")
        self.assertEqual(retry_res.status_code, 202)
        second_job = retry_res.json()["job"]
        second_id = second_job["id"]
        self.assertNotEqual(second_id, first_id)
        self.assertTrue(second_job["has_cookies"])
        self.assertEqual(second_job["output_subdir"], "movies")
        self.assertNotIn("top-secret-cookie", json.dumps(second_job))
        self.assertNotIn("secret123", json.dumps(second_job))

        self._wait_for_job_state(second_id, "failed")
        self.assertEqual(len(self.runner_calls), 2)
        self.assertEqual(self.runner_calls[1]["cookies_raw"], "sid=top-secret-cookie")
        self.assertEqual(self.runner_calls[1]["url"], "https://example.com/watch/retry-me?sig=secret123")
        self.assertEqual(self.runner_calls[1]["output_dir"], (self.workspace / "movies").resolve())

        # 3. Retry the failed job and let it complete
        self.started_ev.clear()
        self.release_ev.set()
        retry_failed_res = self.api.post(f"/api/v1/web-recorder/jobs/{second_id}/retry")
        self.assertEqual(retry_failed_res.status_code, 202)
        third_id = retry_failed_res.json()["job"]["id"]
        self._wait_for_job_state(third_id, "completed")
        self.assertEqual(len(self.runner_calls), 3)
        self.assertEqual(self.runner_calls[2]["cookies_raw"], "sid=top-secret-cookie")

        # Unknown job returns 404
        missing_retry = self.api.post("/api/v1/web-recorder/jobs/nonexistent/retry")
        self.assertEqual(missing_retry.status_code, 404)

    def test_remove_job_cancels_active_and_deletes_terminal(self) -> None:
        from tme3bot.web_recorder.server import JobRemoveConflictError

        res = self.api.post(
            "/api/v1/web-recorder/jobs",
            json={"url": "https://example.com/watch/remove-me", "cookies": "sid=clean-me", "use_tor": False},
        )
        self.assertEqual(res.status_code, 202)
        job_id = res.json()["job"]["id"]
        self.assertTrue(self.started_ev.wait(timeout=3.0))

        # Non-force store call still rejects active jobs
        with self.assertRaises(JobRemoveConflictError):
            self.store.remove_job(job_id, force=False)

        # HTTP DELETE force-cancels active job and removes it immediately
        active_del = self.api.delete(f"/api/v1/web-recorder/jobs/{job_id}")
        self.assertEqual(active_del.status_code, 200)
        self.assertEqual(active_del.json(), {"removed": True, "id": job_id, "cancelled": True})
        self.assertNotIn(job_id, self.store._retry_params)
        self.assertIsNone(self.store.get_job(job_id))

        # Removing again returns 404
        del_again = self.api.delete(f"/api/v1/web-recorder/jobs/{job_id}")
        self.assertEqual(del_again.status_code, 404)

        # Completed, failed, and cancelled jobs can also be removed with cancelled=False
        self.started_ev.clear()
        self.release_ev.set()
        done_res = self.api.post(
            "/api/v1/web-recorder/jobs",
            json={"url": "https://example.com/watch/done-remove", "use_tor": False},
        )
        done_id = done_res.json()["job"]["id"]
        self._wait_for_job_state(done_id, "completed")
        del_done = self.api.delete(f"/api/v1/web-recorder/jobs/{done_id}")
        self.assertEqual(del_done.status_code, 200)
        self.assertEqual(del_done.json(), {"removed": True, "id": done_id, "cancelled": False})

        self.started_ev.clear()
        self.fail_next = True
        fail_res = self.api.post(
            "/api/v1/web-recorder/jobs",
            json={"url": "https://example.com/watch/fail-remove", "use_tor": False},
        )
        fail_id = fail_res.json()["job"]["id"]
        self._wait_for_job_state(fail_id, "failed")
        self.assertEqual(self.api.delete(f"/api/v1/web-recorder/jobs/{fail_id}").status_code, 200)

        self.started_ev.clear()
        self.release_ev.clear()
        cancel_submit = self.api.post(
            "/api/v1/web-recorder/jobs",
            json={"url": "https://example.com/watch/cancel-remove", "use_tor": False},
        )
        cancel_id = cancel_submit.json()["job"]["id"]
        self.assertTrue(self.started_ev.wait(timeout=3.0))
        self.assertEqual(self.api.post(f"/api/v1/web-recorder/jobs/{cancel_id}/cancel").status_code, 200)
        self._wait_for_job_state(cancel_id, "cancelled")
        self.assertEqual(self.api.delete(f"/api/v1/web-recorder/jobs/{cancel_id}").status_code, 200)

    def test_rejects_invalid_url_and_normalizes_or_rejects_output_paths(self) -> None:
        bad_url = self.api.post("/api/v1/web-recorder/jobs", json={"url": "file:///etc/passwd"})
        self.assertEqual(bad_url.status_code, 400)

        for bad_path in ("../escape", "/etc/passwd", "/workspace/../etc", "/workspace2/movies"):
            bad_dir = self.api.post(
                "/api/v1/web-recorder/jobs",
                json={"url": "https://example.com/v", "output_subdir": bad_path},
            )
            self.assertEqual(bad_dir.status_code, 400, f"Expected 400 for {bad_path!r}")
            self.assertEqual(bad_dir.json()["code"], "WEB_RECORDER_INVALID_OUTPUT")

        self.release_ev.set()
        ok_ws = self.api.post(
            "/api/v1/web-recorder/jobs",
            json={"url": "https://example.com/v", "output_subdir": "/workspace/movies"},
        )
        self.assertEqual(ok_ws.status_code, 202)
        self.assertEqual(ok_ws.json()["job"]["output_subdir"], "movies")


    def test_resolve_workspace_worker_prefers_gateway_host_over_remote_workers(self) -> None:
        import os
        from types import SimpleNamespace
        from tme3bot.api.routes.web_recorder import _resolve_workspace_worker

        ctx = SimpleNamespace(
            config=SimpleNamespace(
                worker_endpoints={"bot.utama.naufix.space": "https://bot.utama.naufix.space"}
            ),
            worker_registry=SimpleNamespace(
                list=lambda: {
                    "bot.worker3.naufix.space": {"enabled": True},
                    "bot.utama.naufix.space": {"enabled": True},
                }
            ),
        )
        self.assertEqual(_resolve_workspace_worker(ctx), "bot.utama.naufix.space")

        os.environ["WEB_RECORDER_WORKSPACE_WORKER"] = "custom-host"
        try:
            self.assertEqual(_resolve_workspace_worker(ctx), "custom-host")
        finally:
            os.environ.pop("WEB_RECORDER_WORKSPACE_WORKER", None)


class WebRecorderTier1DirectDownloadTest(unittest.TestCase):
    def setUp(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.received_headers: list[dict[str, str]] = []
        self.payloads = {
            "/seg-0.ts": b"SEG0" * 512,
            "/seg-1.ts": b"SEG1" * 768,
            "/seg-2.ts": b"SEG2" * 256,
        }
        self.status_overrides: dict[str, int] = {}
        test_case = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                test_case.received_headers.append(
                    {k.lower(): v for k, v in self.headers.items()}
                )
                override = test_case.status_overrides.get(self.path)
                if override is not None:
                    self.send_response(override)
                    self.end_headers()
                    return
                body = test_case.payloads.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.urls = [f"{self.base_url}/seg-{i}.ts" for i in range(3)]
        self.names = [f"seg_{i:05d}.ts" for i in range(3)]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="test-tier1-"))

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_downloads_segments_in_parallel_with_headers_and_progress(self) -> None:
        from tme3bot.web_recorder.engine import download_hls_segments_direct

        progress_events: list[tuple[int, int, int]] = []
        total = download_hls_segments_direct(
            segment_urls=self.urls,
            segment_names=self.names,
            output_dir=self.tmp_dir,
            headers={
                "User-Agent": "TestBrave/1.0",
                "Referer": "https://origin.example/watch",
                "Origin": "https://origin.example",
                "Cookie": "sid=test-cookie",
            },
            max_workers=3,
            on_segment_done=lambda done, count, nbytes: progress_events.append((done, count, nbytes)),
        )

        expected_total = sum(len(v) for v in self.payloads.values())
        self.assertEqual(total, expected_total)
        for idx, name in enumerate(self.names):
            self.assertEqual((self.tmp_dir / name).read_bytes(), self.payloads[f"/seg-{idx}.ts"])
        self.assertEqual(len(progress_events), 3)
        self.assertEqual(progress_events[-1], (3, 3, expected_total))
        self.assertTrue(all(h.get("referer") == "https://origin.example/watch" for h in self.received_headers))
        self.assertTrue(all(h.get("origin") == "https://origin.example" for h in self.received_headers))
        self.assertTrue(all(h.get("cookie") == "sid=test-cookie" for h in self.received_headers))
        self.assertTrue(all(h.get("user-agent") == "TestBrave/1.0" for h in self.received_headers))

    def test_returns_none_on_http_403_to_signal_tier2_fallback(self) -> None:
        from tme3bot.web_recorder.engine import download_hls_segments_direct

        self.status_overrides["/seg-0.ts"] = 403
        result = download_hls_segments_direct(
            segment_urls=self.urls,
            segment_names=self.names,
            output_dir=self.tmp_dir,
            headers={"User-Agent": "TestBrave/1.0"},
            max_workers=3,
        )

        self.assertIsNone(result)
        self.assertEqual(len(self.received_headers), 1)

    def test_raises_cancelled_immediately_when_cancel_requested(self) -> None:
        from tme3bot.web_recorder.engine import download_hls_segments_direct

        with self.assertRaisesRegex(RuntimeError, "Dibatalkan"):
            download_hls_segments_direct(
                segment_urls=self.urls[:2],
                segment_names=self.names[:2],
                output_dir=self.tmp_dir,
                is_cancelled=lambda: True,
            )
        self.assertEqual(len(self.received_headers), 0)

if __name__ == "__main__":
    unittest.main()
