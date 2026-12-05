"""Local fake PikPak drive API and JWT helpers for tests (no network)."""

from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def make_jwt(sub: str = "user-abc", *, exp_in: int = 86400, scope: str = "files:read") -> str:
    def part(value: dict) -> str:
        raw = json.dumps(value).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    claims = {"sub": sub, "exp": int(time.time()) + exp_in, "scope": scope}
    return f"{part({'alg': 'none'})}.{part(claims)}.fake-signature"


class FakePikpakServer:
    """Behaviour is driven by ``about_response`` / ``files_response`` / ``link_response``
    and optional ``files_pages[(parent_id, page_token)]`` / ``file_details[file_id]``.

    Each response is a ``(status, json_body)`` tuple.
    """

    def __init__(self) -> None:
        self.about_response = (
            200,
            {"kind": "drive#about", "user_type": 3, "quota": {"limit": "1000", "usage": "10"}},
        )
        self.files_response = (200, {"files": [{"id": "f1", "kind": "drive#file", "name": "a.bin"}]})
        self.files_pages: dict[tuple[str, str], tuple[int, dict]] = {}
        self.link_response = (
            200,
            {"web_content_link": "https://dl.example.test/a.bin", "links": {}},
        )
        self.file_details: dict[str, tuple[int, dict]] = {}
        self.captcha_init_response: tuple[int, dict] = (200, {"captcha_token": "", "url": ""})
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send_json(self, status: int, body: dict) -> None:
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):  # noqa: N802
                split = urlsplit(self.path)
                path = split.path
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    req_body = json.loads(raw)
                except ValueError:
                    req_body = {}
                outer.requests.append(
                    {
                        "method": "POST",
                        "path": path,
                        "body": req_body,
                        "device_id": self.headers.get("X-Device-Id", ""),
                        "client_id": self.headers.get("X-Client-Id", ""),
                        "client_version": self.headers.get("X-Client-Version", ""),
                    }
                )
                if path == "/v1/shield/captcha/init":
                    status, body = outer.captcha_init_response
                else:
                    status, body = 404, {}
                self._send_json(status, body)

            def do_GET(self):  # noqa: N802
                split = urlsplit(self.path)
                path = split.path
                query = {k: v[0] for k, v in parse_qs(split.query, keep_blank_values=True).items()}
                outer.requests.append(
                    {
                        "method": "GET",
                        "path": path,
                        "query": query,
                        "authorization": self.headers.get("Authorization", ""),
                        "device_id": self.headers.get("X-Device-Id", ""),
                        "client_id": self.headers.get("X-Client-Id", ""),
                        "client_version": self.headers.get("X-Client-Version", ""),
                        "captcha_token": self.headers.get("X-Captcha-Token", ""),
                    }
                )
                if path == "/drive/v1/about":
                    status, body = outer.about_response
                elif path == "/drive/v1/files":
                    key = (query.get("parent_id", ""), query.get("page_token", ""))
                    if key in outer.files_pages:
                        status, body = outer.files_pages[key]
                    else:
                        status, body = outer.files_response
                elif path.startswith("/drive/v1/files/"):
                    file_id = path.split("/drive/v1/files/", 1)[1]
                    if file_id in outer.file_details:
                        status, body = outer.file_details[file_id]
                    else:
                        status, body = outer.link_response
                else:
                    status, body = 404, {}
                self._send_json(status, body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> "FakePikpakServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
