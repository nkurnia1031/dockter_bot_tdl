from __future__ import annotations

import base64
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tme3bot.worker.aria2_bunkr import Aria2BunkrLinks, redact_sensitive_urls_in_text
from tme3bot.worker.fileu import FileuLinkError, is_fileu_uri, parse_fileu_uri


def _encode_fileu(payload: dict[str, object], *, prefix: str = "fileu:0") -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return prefix + base64.b64encode(raw).decode("ascii")


class FileuDecoderTests(unittest.TestCase):
    def test_is_fileu_uri(self) -> None:
        self.assertTrue(is_fileu_uri("fileu:0abc"))
        self.assertTrue(is_fileu_uri("  FILEU:0abc  "))
        self.assertFalse(is_fileu_uri("https://example.com/a.mp4"))

    def test_parse_extension_payload_with_crlf_headers_and_cookies(self) -> None:
        uri = _encode_fileu(
            {
                "@": "task_add",
                "-": "01",
                "uri": "https://cdn.example.com/video.mp4?token=secret123",
                "user_agent": "Mozilla/5.0 TestBrowser",
                "cookies": "sid=super-secret-cookie; theme=dark",
                "headers": (
                    "Referer: https://origin.example.com/watch/1\r\n"
                    "Origin: https://origin.example.com\r\n"
                    "sec-ch-ua: \"Chromium\";v=\"130\"\r\n"
                    "Accept: */*\r\n"
                ),
                "file_name": "Demo%20Video%20%28720p%29.mp4",
            }
        )
        parsed = parse_fileu_uri(uri)
        self.assertEqual(parsed.uri, "https://cdn.example.com/video.mp4?token=secret123")
        self.assertEqual(parsed.file_name, "Demo Video (720p).mp4")
        self.assertEqual(parsed.headers["Referer"], "https://origin.example.com/watch/1")
        self.assertEqual(parsed.headers["Origin"], "https://origin.example.com")
        self.assertEqual(parsed.headers["User-Agent"], "Mozilla/5.0 TestBrowser")
        self.assertEqual(parsed.headers["Accept"], "*/*")
        self.assertEqual(parsed.cookies, "sid=super-secret-cookie; theme=dark")

    def test_parse_dict_headers_and_fallback_filename_and_header_cookie(self) -> None:
        uri = _encode_fileu(
            {
                "url": "https://cdn.example.com/files/archive%20part1.zip",
                "header": {
                    "referer": "https://example.com/page",
                    "cookie": "auth=xyz",
                    "x-ignored": "value",
                },
            }
        )
        parsed = parse_fileu_uri(uri)
        self.assertEqual(parsed.file_name, "archive part1.zip")
        self.assertEqual(parsed.headers, {"Referer": "https://example.com/page"})
        self.assertEqual(parsed.cookies, "auth=xyz")

    def test_rejects_encrypted_stream_invalid_base64_and_bad_target(self) -> None:
        with self.assertRaisesRegex(FileuLinkError, "terenkripsi"):
            parse_fileu_uri("fileu:1abcdef==")

        with self.assertRaisesRegex(FileuLinkError, "stream"):
            parse_fileu_uri(
                _encode_fileu({"@": "task_add_stream", "uri": "https://cdn.example.com/index.m3u8"})
            )

        with self.assertRaisesRegex(FileuLinkError, "Base64"):
            parse_fileu_uri("fileu:0!!!not-base64!!!")

        with self.assertRaisesRegex(FileuLinkError, "HTTP"):
            parse_fileu_uri(_encode_fileu({"@": "task_add", "uri": "file:///etc/passwd"}))

        with self.assertRaisesRegex(FileuLinkError, "HTTP"):
            parse_fileu_uri(_encode_fileu({"@": "task_add", "uri": "https://user:pass@example.com/a.bin"}))

    def test_sanitizes_path_traversal_and_drops_crlf_headers(self) -> None:
        uri = _encode_fileu(
            {
                "@": "task_add",
                "uri": "https://cdn.example.com/file.bin",
                "file_name": "../../etc/passwd",
                "user_agent": "Bad\r\nInjected: yes",
                "cookies": "ok=1\r\nEvil: 2",
                "headers": "Referer: javascript:alert(1)\r\nOrigin: https://ok.example.com\r\n",
            }
        )
        parsed = parse_fileu_uri(uri)
        self.assertNotIn("/", parsed.file_name)
        self.assertNotIn("..", parsed.file_name)
        self.assertEqual(parsed.headers, {"Origin": "https://ok.example.com"})
        self.assertEqual(parsed.cookies, "")


class Aria2FileuIntegrationTests(unittest.TestCase):
    def test_preview_and_enqueue_fileu_keeps_secrets_out_of_preview_and_sqlite(self) -> None:
        calls: list[tuple[str, tuple[object, ...]]] = []

        def fake_rpc(method: str, *args: object):
            calls.append((method, args))
            if method == "addUri":
                return "0123456789abcdef"
            return {}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            state = root / "state"
            workspace.mkdir()
            state.mkdir()

            links = Aria2BunkrLinks(workspace_root=workspace, state_root=state, rpc=fake_rpc)
            fileu_uri = _encode_fileu(
                {
                    "@": "task_add",
                    "uri": "https://cdn.example.com/clips/ep1.mp4?token=TOP_SECRET_TOKEN",
                    "file_name": "Episode%201.mp4",
                    "user_agent": "Mozilla/5.0 FileuTest",
                    "cookies": "session=TOP_SECRET_COOKIE",
                    "headers": "Referer: https://site.example.com/watch\r\nOrigin: https://site.example.com\r\n",
                }
            )

            preview = links.preview({"sources": [fileu_uri], "resolver": "auto"})
            self.assertEqual(len(preview["items"]), 1)
            item = preview["items"][0]
            self.assertEqual(item["kind"], "direct")
            self.assertEqual(item["title"], "Episode 1.mp4")
            self.assertEqual(item["files"][0]["file_name"], "Episode 1.mp4")
            # Preview must never echo signed query URLs or cookies back to the browser.
            preview_blob = json.dumps(preview)
            self.assertNotIn("TOP_SECRET_TOKEN", preview_blob)
            self.assertNotIn("TOP_SECRET_COOKIE", preview_blob)
            self.assertNotIn("fileu:0", preview_blob)

            enq = links.enqueue(
                {
                    "sources": [fileu_uri],
                    "selections": {"0": [""]},
                    "directory": str(workspace / "dl"),
                    "route": "non",
                }
            )
            self.assertEqual(enq["items"][0]["status"], "queued")
            self.assertEqual(enq["items"][0]["file_name"], "Episode 1.mp4")

            self.assertEqual(len(calls), 1)
            method, rpc_args = calls[0]
            self.assertEqual(method, "addUri")
            uris, opts = rpc_args
            self.assertEqual(uris, ["https://cdn.example.com/clips/ep1.mp4?token=TOP_SECRET_TOKEN"])
            self.assertEqual(opts["out"], "Episode 1.mp4")
            self.assertEqual(opts["referer"], "https://site.example.com/watch")
            self.assertIn("User-Agent: Mozilla/5.0 FileuTest", opts["header"])
            self.assertIn("Origin: https://site.example.com", opts["header"])
            self.assertIn("Cookie: session=TOP_SECRET_COOKIE", opts["header"])

            # Verify SQLite row never persists raw fileu:0, signed URL, or cookies.
            con = sqlite3.connect(str(state / "aria2-link-tasks.sqlite3"))
            rows = con.execute("SELECT source_url, file_name FROM aria2_link_tasks").fetchall()
            con.close()
            self.assertEqual(rows, [("", "Episode 1.mp4")])
            db_dump = (state / "aria2-link-tasks.sqlite3").read_bytes()
            self.assertNotIn(b"TOP_SECRET_TOKEN", db_dump)
            self.assertNotIn(b"TOP_SECRET_COOKIE", db_dump)
            self.assertNotIn(b"fileu:0", db_dump)

    def test_preview_and_enqueue_error_paths_and_log_redaction(self) -> None:
        self.assertEqual(
            redact_sensitive_urls_in_text("Failed on fileu:0eyJ1cmkiOiJzZWNyZXQifQ== now"),
            "Failed on fileu:[payload disembunyikan] now",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            state = root / "state"
            workspace.mkdir()
            state.mkdir()
            links = Aria2BunkrLinks(
                workspace_root=workspace,
                state_root=state,
                rpc=lambda *_args: "0123456789abcdef",
            )
            stream_uri = _encode_fileu({"@": "task_add_stream", "uri": "https://cdn.example.com/a.m3u8"})
            preview_err = links.preview({"sources": ["fileu:1encrypted", stream_uri], "resolver": "direct"})
            self.assertEqual(preview_err["items"][0]["kind"], "error")
            self.assertIn("terenkripsi", preview_err["items"][0]["error"])
            self.assertEqual(preview_err["items"][1]["kind"], "error")
            self.assertIn("stream", preview_err["items"][1]["error"])

            enq_err = links.enqueue(
                {
                    "sources": ["fileu:1encrypted", stream_uri],
                    "selections": {"0": [""], "1": [""]},
                    "directory": str(workspace / "dl"),
                    "route": "non",
                    "resolver": "direct",
                }
            )
            self.assertEqual(enq_err["items"][0]["status"], "failed")
            self.assertIn("terenkripsi", enq_err["items"][0]["reason_code"])
            self.assertEqual(enq_err["items"][1]["status"], "failed")
            self.assertIn("stream", enq_err["items"][1]["reason_code"])


if __name__ == "__main__":
    unittest.main()
