from __future__ import annotations

import http.server
import json
import os
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from tme3bot.infrastructure.http_client import (
    JsonHttpError,
    gateway_client_ssl_context,
    gateway_https_handlers,
    request_json,
)
from tme3bot.state import HttpStateStore


def _generate_mtls_fixture(root: Path) -> dict[str, Path]:
    ca_key = root / "ca.key"
    ca_crt = root / "ca.crt"
    srv_key = root / "server.key"
    srv_csr = root / "server.csr"
    srv_crt = root / "server.crt"
    srv_ext = root / "server.ext"
    cli_key = root / "client.key"
    cli_csr = root / "client.csr"
    cli_crt = root / "client.crt"

    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", str(ca_key), "-out", str(ca_crt),
            "-days", "1", "-subj", "/CN=test-ca",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    srv_ext.write_text("subjectAltName=IP:127.0.0.1,DNS:localhost\n", encoding="utf-8")
    subprocess.run(
        [
            "openssl", "req", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", str(srv_key), "-out", str(srv_csr),
            "-subj", "/CN=127.0.0.1",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "openssl", "x509", "-req", "-in", str(srv_csr),
            "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
            "-out", str(srv_crt), "-days", "1", "-extfile", str(srv_ext),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "openssl", "req", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", str(cli_key), "-out", str(cli_csr),
            "-subj", "/CN=worker-test",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "openssl", "x509", "-req", "-in", str(cli_csr),
            "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
            "-out", str(cli_crt), "-days", "1",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return {
        "ca_crt": ca_crt,
        "srv_key": srv_key,
        "srv_crt": srv_crt,
        "cli_key": cli_key,
        "cli_crt": cli_crt,
    }


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"ok": True, "sources": {}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        del format, args


class GatewayMtlsClientTests(unittest.TestCase):
    def test_unset_env_returns_none_context_and_empty_handlers(self):
        with patch.dict(
            os.environ,
            {"GATEWAY_CLIENT_CERT": "", "GATEWAY_CLIENT_KEY": "", "GATEWAY_CA_CERT": ""},
            clear=False,
        ):
            self.assertIsNone(gateway_client_ssl_context())
            self.assertEqual(gateway_https_handlers(), [])

    def test_request_json_and_http_state_store_present_client_cert_over_mtls(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = _generate_mtls_fixture(Path(tmp))

            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(certfile=str(files["srv_crt"]), keyfile=str(files["srv_key"]))
            server_ctx.load_verify_locations(cafile=str(files["ca_crt"]))
            server_ctx.verify_mode = ssl.CERT_REQUIRED

            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
            httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"https://127.0.0.1:{port}"
                # Without client cert, mTLS server rejects handshake
                with patch.dict(
                    os.environ,
                    {
                        "GATEWAY_CLIENT_CERT": "",
                        "GATEWAY_CLIENT_KEY": "",
                        "GATEWAY_CA_CERT": str(files["ca_crt"]),
                    },
                    clear=False,
                ):
                    with self.assertRaises(JsonHttpError):
                        request_json(base_url, "tok", "GET", "/internal/v1/ping", timeout=5)

                # With client cert + key, both request_json and HttpStateStore succeed
                with patch.dict(
                    os.environ,
                    {
                        "GATEWAY_CLIENT_CERT": str(files["cli_crt"]),
                        "GATEWAY_CLIENT_KEY": str(files["cli_key"]),
                        "GATEWAY_CA_CERT": str(files["ca_crt"]),
                    },
                    clear=False,
                ):
                    resp = request_json(base_url, "tok", "GET", "/internal/v1/ping", timeout=5)
                    self.assertTrue(resp.get("ok"))

                    store = HttpStateStore(base_url, "tok", "default")
                    self.assertEqual(store.list_sources(), [])
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
