from __future__ import annotations

import json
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


class WebRecorderServerAndGatewayTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.started_ev = threading.Event()
        self.release_ev = threading.Event()

        def fake_runner(**kwargs):
            on_progress = kwargs["on_progress"]
            cancel_event = kwargs["cancel_event"]
            on_progress({"state": "recording", "title": "Demo Clip", "width": 1280, "height": 720, "duration": 60.0})
            self.started_ev.set()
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

        for _ in range(40):
            st = self.api.get("/api/v1/web-recorder/status").json()
            if st["jobs"] and st["jobs"][0]["state"] == "completed":
                break
            time.sleep(0.05)

        st = self.api.get("/api/v1/web-recorder/status").json()
        self.assertTrue(st["available"])
        self.assertEqual(st["jobs"][0]["state"], "completed")
        self.assertEqual(st["jobs"][0]["filename"], "Demo_Clip.mp4")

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

        for _ in range(40):
            st = self.api.get("/api/v1/web-recorder/status").json()
            if st["jobs"] and st["jobs"][0]["state"] == "cancelled":
                break
            time.sleep(0.05)

        st = self.api.get("/api/v1/web-recorder/status").json()
        self.assertEqual(st["jobs"][0]["state"], "cancelled")

    def test_rejects_invalid_url_and_traversal(self) -> None:
        bad_url = self.api.post("/api/v1/web-recorder/jobs", json={"url": "file:///etc/passwd"})
        self.assertEqual(bad_url.status_code, 400)
        bad_dir = self.api.post(
            "/api/v1/web-recorder/jobs",
            json={"url": "https://example.com/v", "output_subdir": "../escape"},
        )
        self.assertEqual(bad_dir.status_code, 400)


if __name__ == "__main__":
    unittest.main()
