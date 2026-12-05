"""Local fake PikPak drive API and JWT helpers for tests (no network)."""

from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


def make_jwt(sub: str = "user-abc", *, exp_in: int = 86400, scope: str = "files:read") -> str:
    def part(value: dict) -> str:
        raw = json.dumps(value).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    claims = {"sub": sub, "exp": int(time.time()) + exp_in, "scope": scope}
    return f"{part({'alg': 'none'})}.{part(claims)}.fake-signature"


class FakePikpakServer:
    """Behaviour is driven by ``about_response`` / ``files_response`` / ``link_response``.

    Each response is a ``(status, json_body)`` tuple.
    """

    def __init__(self) -> None:
        self.about_response = (
            200,
            {"kind": "drive#about", "user_type": 3, "quota": {"limit": "1000", "usage": "10"}},
        )
        self.files_response = (200, {"files": [{"id": "f1", "kind": "drive#file", "name": "a.bin"}]})
        self.link_response = (
            200,
            {"web_content_link": "https://dl.example.test/a.bin", "links": {}},
        )
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):  # noqa: N802
                path = urlsplit(self.path).path
                outer.requests.append(
                    {
                        "path": path,
                        "authorization": self.headers.get("Authorization", ""),
                        "device_id": self.headers.get("X-Device-Id", ""),
                        "client_id": self.headers.get("X-Client-Id", ""),
                    }
                )
                if path == "/drive/v1/about":
                    status, body = outer.about_response
                elif path == "/drive/v1/files":
                    status, body = outer.files_response
                elif path.startswith("/drive/v1/files/"):
                    status, body = outer.link_response
                else:
                    status, body = 404, {}
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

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
