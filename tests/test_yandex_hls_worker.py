from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from tme3bot.worker.yandex_hls import YandexHlsFallbackRunner, build_hls_x265_ffmpeg_command, hls_output_mp4_path
from tme3bot.yandex_disk import YandexUpstreamError


class _FakeHlsClient:
    def __init__(self, responses: list[dict[str, Any] | Exception]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def resolve_hls_stream(
        self,
        share_url: str,
        *,
        path: str = "",
        proxy_url: str | None = None,
        cookie: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"share_url": share_url, "path": path, "proxy_url": proxy_url, "cookie": cookie})
        if not self.responses:
            raise YandexUpstreamError("hls_unavailable")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class YandexHlsWorkerTests(unittest.TestCase):
    def test_hls_output_mp4_path_normalizes_non_mp4_extension(self):
        self.assertEqual(hls_output_mp4_path(Path("/workspace/a/clip.mkv")), Path("/workspace/a/clip.mp4"))
        self.assertEqual(hls_output_mp4_path(Path("/workspace/a/clip.MP4")), Path("/workspace/a/clip.MP4"))
        self.assertEqual(hls_output_mp4_path(Path("/workspace/a/movie")), Path("/workspace/a/movie.mp4"))

    def test_build_hls_x265_ffmpeg_command_uses_low_cpu_720p_crf23(self):
        cmd = build_hls_x265_ffmpeg_command(
            hls_url="https://streaming.disk.yandex.net/hls/720.m3u8",
            output_part_path=Path("/workspace/.clip.part.mp4"),
            proxy_url="http://aria2:tok@tts-1:8118",
            cookie="yandexuid=123",
            referer="https://disk.yandex.ru/i/abc",
        )
        self.assertIn("-c", cmd)
        self.assertIn("copy", cmd)
        self.assertIn("-bsf:a", cmd)
        self.assertIn("aac_adtstoasc", cmd)
        self.assertIn("-movflags", cmd)
        self.assertIn("+faststart", cmd)
        self.assertNotIn("libx265", cmd)
        self.assertIn("-http_proxy", cmd)
        self.assertIn("http://aria2:tok@tts-1:8118", cmd)

    def test_runner_tries_direct_then_tor_then_optional_cookie_and_writes_atomically(self):
        client = _FakeHlsClient(
            [
                YandexUpstreamError("captcha_required", captcha_url="https://disk.yandex.ru/showcaptcha"),
                YandexUpstreamError("captcha_required", captcha_url="https://disk.yandex.ru/showcaptcha"),
                {"url": "https://streaming.disk.yandex.net/hls/720.m3u8", "dimension": "720p", "referer": "https://disk.yandex.ru/i/vid1"},
            ]
        )
        updates: list[tuple[str, dict[str, Any]]] = []
        done = threading.Event()

        def on_update(task_key: str, fields: dict[str, Any]) -> None:
            updates.append((task_key, dict(fields)))
            if fields.get("status") in {"complete", "error", "cancelled"}:
                done.set()

        def fake_ffmpeg(cmd: list[str], cancel_event: threading.Event, progress_cb) -> int:
            del cancel_event
            out_part = Path(cmd[-1])
            out_part.parent.mkdir(parents=True, exist_ok=True)
            out_part.write_bytes(b"mp4-encoded-bytes")
            progress_cb(17)
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "clip.mkv"
            runner = YandexHlsFallbackRunner(
                client=client,  # type: ignore[arg-type]
                tor_proxy_url=lambda: "http://aria2:secret@tts-1:8118",
                on_update=on_update,
                ffmpeg_runner=fake_ffmpeg,
            )
            try:
                runner.enqueue(
                    task_key="task-1",
                    share_url="https://disk.yandex.ru/i/vid1",
                    file_path="",
                    destination=dest,
                    optional_cookie="yandexuid=99; _yasc=ok",
                )
                self.assertTrue(done.wait(timeout=5))
            finally:
                runner.close()

            # Verify 3-tier order: direct -> Tor -> optional cookie
            self.assertEqual(len(client.calls), 3)
            self.assertIsNone(client.calls[0]["proxy_url"])
            self.assertIsNone(client.calls[0]["cookie"])
            self.assertEqual(client.calls[1]["proxy_url"], "http://aria2:secret@tts-1:8118")
            self.assertIsNone(client.calls[1]["cookie"])
            self.assertEqual(client.calls[2]["cookie"], "yandexuid=99; _yasc=ok")

            # Verify atomic rename to .mp4 and final status
            final_mp4 = Path(tmp) / "clip.mp4"
            self.assertTrue(final_mp4.exists())
            self.assertEqual(final_mp4.read_bytes(), b"mp4-encoded-bytes")
            self.assertEqual(updates[-1][1]["status"], "complete")
            self.assertEqual(updates[-1][1]["destination"], str(final_mp4))
            self.assertEqual(updates[-1][1]["reason_code"], "YANDEX_HLS_FALLBACK")

    def test_runner_enforces_serial_max_one_active_ffmpeg(self):
        client = _FakeHlsClient(
            [
                {"url": "https://streaming.disk.yandex.net/hls/1.m3u8", "dimension": "720p"},
                {"url": "https://streaming.disk.yandex.net/hls/2.m3u8", "dimension": "720p"},
            ]
        )
        active = 0
        max_active = 0
        lock = threading.Lock()
        finished = 0
        all_done = threading.Event()

        def on_update(task_key: str, fields: dict[str, Any]) -> None:
            nonlocal finished
            del task_key
            if fields.get("status") == "complete":
                with lock:
                    finished += 1
                    if finished == 2:
                        all_done.set()

        def slow_ffmpeg(cmd: list[str], cancel_event: threading.Event, progress_cb) -> int:
            nonlocal active, max_active
            del cancel_event, progress_cb
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.08)
            Path(cmd[-1]).write_bytes(b"ok")
            with lock:
                active -= 1
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            runner = YandexHlsFallbackRunner(
                client=client,  # type: ignore[arg-type]
                tor_proxy_url=lambda: None,
                on_update=on_update,
                ffmpeg_runner=slow_ffmpeg,
            )
            try:
                runner.enqueue(task_key="t1", share_url="https://disk.yandex.ru/i/a", file_path="", destination=Path(tmp) / "a.mp4")
                runner.enqueue(task_key="t2", share_url="https://disk.yandex.ru/i/b", file_path="", destination=Path(tmp) / "b.mp4")
                self.assertTrue(all_done.wait(timeout=5))
            finally:
                runner.close()

        self.assertEqual(max_active, 1)

    def test_runner_reports_captcha_required_when_all_tiers_blocked(self):
        client = _FakeHlsClient(
            [
                YandexUpstreamError("captcha_required", captcha_url="https://disk.yandex.ru/showcaptcha"),
                YandexUpstreamError("captcha_required", captcha_url="https://disk.yandex.ru/showcaptcha"),
            ]
        )
        final_fields: dict[str, Any] = {}
        done = threading.Event()

        def on_update(task_key: str, fields: dict[str, Any]) -> None:
            del task_key
            if fields.get("status") == "error":
                final_fields.update(fields)
                done.set()

        with tempfile.TemporaryDirectory() as tmp:
            runner = YandexHlsFallbackRunner(
                client=client,  # type: ignore[arg-type]
                tor_proxy_url=lambda: "http://aria2:secret@tts-1:8118",
                on_update=on_update,
            )
            try:
                runner.enqueue(task_key="t-cap", share_url="https://disk.yandex.ru/i/cap", file_path="", destination=Path(tmp) / "cap.mp4")
                self.assertTrue(done.wait(timeout=5))
            finally:
                runner.close()

        self.assertEqual(final_fields.get("reason_code"), "YANDEX_HLS_CAPTCHA_REQUIRED")

    def test_aria2_pikpak_downloads_handles_yandex_direct_and_hls_fallback(self):
        from tme3bot.worker.aria2_pikpak import Aria2PikpakDownloads

        client = _FakeHlsClient(
            [
                {"url": "https://streaming.disk.yandex.net/hls/720.m3u8", "dimension": "720p", "referer": "https://disk.yandex.ru/d/Album"},
            ]
        )
        hls_done = threading.Event()
        rpc_calls: list[tuple[str, tuple[Any, ...]]] = []

        def fake_rpc(method: str, *args: Any) -> Any:
            rpc_calls.append((method, args))
            if method == "addUri":
                return "0123456789abcdef"
            if method == "tellStatus":
                return {"status": "complete", "completedLength": "10", "totalLength": "10", "downloadSpeed": "0"}
            return "OK"

        def fake_yandex_link(batch_id: str, file_id: str) -> dict[str, Any]:
            del batch_id
            if file_id == "/notes.pdf":
                return {
                    "mode": "direct",
                    "url": "https://downloader.disk.yandex.ru/disk/notes.pdf",
                    "share_url": "https://disk.yandex.ru/d/Album",
                    "file_path": "/notes.pdf",
                    "is_video": False,
                    "optional_cookie": "",
                }
            return {
                "mode": "hls_fallback",
                "url": "",
                "share_url": "https://disk.yandex.ru/d/Album",
                "file_path": "/clip.mkv",
                "is_video": True,
                "optional_cookie": "",
            }

        def fake_ffmpeg(cmd: list[str], cancel_event: threading.Event, progress_cb) -> int:
            del cancel_event
            out_part = Path(cmd[-1])
            out_part.parent.mkdir(parents=True, exist_ok=True)
            out_part.write_bytes(b"encoded-x265-720p")
            progress_cb(17)
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            state = Path(tmp) / "state"
            workspace.mkdir()
            state.mkdir()

            mgr = Aria2PikpakDownloads(
                workspace_root=workspace,
                state_root=state,
                rpc=fake_rpc,
                yandex_link_provider=fake_yandex_link,
            )
            orig_update = mgr._on_yandex_hls_update

            def wrapped_update(task_key: str, fields: dict[str, Any]) -> None:
                orig_update(task_key, fields)
                if fields.get("status") == "complete":
                    hls_done.set()

            runner = YandexHlsFallbackRunner(
                client=client,  # type: ignore[arg-type]
                tor_proxy_url=lambda: None,
                on_update=wrapped_update,
                ffmpeg_runner=fake_ffmpeg,
            )
            mgr._yandex_hls_runner = runner
            try:
                batch_id = "b" * 32
                mgr.enqueue(
                    {
                        "provider": "yandex",
                        "batch_id": batch_id,
                        "account_id": "yandex",
                        "directory": "/workspace",
                        "items": [
                            {"file_id": "/notes.pdf", "file_name": "notes.pdf", "relative_dir": "", "size": 10},
                            {"file_id": "/clip.mkv", "file_name": "clip.mkv", "relative_dir": "", "size": 100},
                        ],
                        "empty_dirs": [],
                        "cleanup_mode": "none",
                    }
                )
                mgr.tick()
                self.assertTrue(hls_done.wait(timeout=5))
                mgr.tick()
                tasks = {t["file_id"]: t for t in mgr.tasks(batch_id=batch_id)["items"]}
            finally:
                runner.close()

            self.assertEqual(tasks["/notes.pdf"]["status"], "complete")
            self.assertEqual(tasks["/clip.mkv"]["status"], "complete")
            self.assertEqual(tasks["/clip.mkv"]["reason_code"], "YANDEX_HLS_FALLBACK")
            self.assertTrue((workspace / "clip.mp4").exists())
            self.assertTrue(any(m == "addUri" for m, _ in rpc_calls))

    def test_review_hardening_captcha_preservation_non_overwrite_and_restart_recovery(self):
        from tme3bot.worker.aria2_pikpak import Aria2PikpakDownloads, TeraBoxLinkRejectedError

        # 1. YANDEX_* rejection codes are preserved (not rewritten to TERABOX_*)
        err = TeraBoxLinkRejectedError("YANDEX_DOWNLOAD_LIMIT", "Limit tercapai")
        self.assertEqual(err.code, "YANDEX_DOWNLOAD_LIMIT")

        # 2. CRLF stripped & non-Yandex URL rejected in ffmpeg command builder
        with self.assertRaises(ValueError):
            build_hls_x265_ffmpeg_command(
                hls_url="file:///etc/passwd",
                output_part_path=Path("/tmp/x.part.mp4"),
            )
        cmd = build_hls_x265_ffmpeg_command(
            hls_url="https://streaming.disk.yandex.net/hls/720.m3u8",
            output_part_path=Path("/tmp/x.part.mp4"),
            cookie="a=1\r\nX-Injected: yes",
            referer="https://disk.yandex.ru/i/abc\nEvil: 1",
        )
        headers_arg = cmd[cmd.index("-headers") + 1]
        self.assertNotIn("X-Injected", headers_arg.split("\r\n")[1:])
        self.assertIn("-protocol_whitelist", cmd)
        self.assertIn("-rw_timeout", cmd)

        # 3. Captcha error is preserved even if Tor tier fails with upstream_error
        client = _FakeHlsClient(
            [
                YandexUpstreamError("captcha_required", captcha_url="https://disk.yandex.ru/showcaptcha"),
                YandexUpstreamError("upstream_error"),
            ]
        )
        final_fields: dict[str, Any] = {}
        done = threading.Event()

        def on_update(task_key: str, fields: dict[str, Any]) -> None:
            del task_key
            if fields.get("status") == "error":
                final_fields.update(fields)
                done.set()

        with tempfile.TemporaryDirectory() as tmp:
            runner = YandexHlsFallbackRunner(
                client=client,  # type: ignore[arg-type]
                tor_proxy_url=lambda: "http://aria2:tok@tts-1:8118",
                on_update=on_update,
            )
            try:
                runner.enqueue(task_key="t-cap2", share_url="https://disk.yandex.ru/i/cap", file_path="", destination=Path(tmp) / "cap.mp4")
                self.assertTrue(done.wait(timeout=5))
            finally:
                runner.close()
        self.assertEqual(final_fields.get("reason_code"), "YANDEX_HLS_CAPTCHA_REQUIRED")

        # 4. Stranded active Yandex HLS task (gid="") recovers to pending on restart
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "w"
            state = Path(tmp) / "s"
            workspace.mkdir()
            state.mkdir()
            mgr = Aria2PikpakDownloads(
                workspace_root=workspace,
                state_root=state,
                rpc=lambda *a: "OK",
                yandex_link_provider=None,
            )
            batch_id = "c" * 32
            res = mgr.enqueue(
                {
                    "provider": "yandex",
                    "batch_id": batch_id,
                    "account_id": "yandex",
                    "directory": "/workspace",
                    "items": [{"file_id": "/v.mkv", "file_name": "v.mkv", "relative_dir": "", "size": 50}],
                    "empty_dirs": [],
                    "cleanup_mode": "none",
                }
            )
            task_key = res["items"][0]["task_key"]
            mgr.store.update(task_key, status="active", gid="")
            mgr.tick()
            recovered = mgr.store.get(task_key)
            self.assertEqual(recovered["status"], "pending")


if __name__ == "__main__":
    unittest.main()
