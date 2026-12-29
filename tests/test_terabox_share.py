from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tme3bot.domain.models import DomainError
from tme3bot.infrastructure.terabox_store import SqliteTeraBoxSessionStore
from tme3bot.terabox import TeraBoxClient, TeraBoxShareService, TeraBoxUpstreamError


class FakeTeraBoxApi:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []
        self.response: dict = {
            "title": "Contoh share",
            "owner": "Pengguna",
            "file_count": 3,
            "items": [
                {"id": "fs-root", "kind": "drive#folder", "name": "Folder", "size": 0},
                {"id": "fs-video", "kind": "drive#file", "name": "Video.mp4", "size": 2048},
            ],
        }
        self.error: TeraBoxUpstreamError | None = None
        self.responses: dict[str, dict] = {}
        self.resolve_result = "https://d.terabox.com/file?sign=signed-secret"
        self.resolve_calls: list[dict[str, str]] = []

    def inspect_share(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        return dict(self.responses.get(str(kwargs.get("parent_id") or ""), self.response))

    def resolve_download_link(self, **kwargs):
        self.resolve_calls.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        return self.resolve_result


class TeraBoxShareServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.store = SqliteTeraBoxSessionStore(
            root / "app.db", root / "terabox" / "terabox.key"
        )
        self.api = FakeTeraBoxApi()
        self.service = TeraBoxShareService(self.store, self.api)

    def test_session_is_encrypted_replaceable_and_removable(self) -> None:
        cookie = "ndus=private-session-value-123456789"
        self.service.save_session(cookie)
        self.assertEqual(self.service.session_status(), {"configured": True, "needs_replacement": False})
        with sqlite3.connect(self.store.database) as db:
            ciphertext = db.execute(
                "SELECT cookie_ciphertext FROM terabox_session WHERE id=1"
            ).fetchone()[0]
        self.assertNotIn(cookie.encode(), bytes(ciphertext))
        self.assertEqual(self.store.get_cookie(), "private-session-value-123456789")

        replacement = "ndus=replacement-session-value-123456789"
        self.service.save_session(replacement)
        self.assertEqual(self.store.get_cookie(), "replacement-session-value-123456789")
        self.service.remove_session()
        self.assertEqual(self.service.session_status(), {"configured": False, "needs_replacement": False})
        self.assertIsNone(self.store.get_cookie())

    def test_malformed_and_unsupported_share_links_are_rejected_before_upstream(self) -> None:
        self.service.save_session("ndus=private-session-value-123456789")
        for url in (
            "https://terabox.com.evil.example/s/1ABCDEF",
            "http://terabox.com/s/1ABCDEF",
            "https://terabox.com:8443/s/1ABCDEF",
            "https://terabox.com/s/../1ABCDEF",
            "https://user@terabox.com/s/1ABCDEF",
        ):
            with self.subTest(url=url), self.assertRaises(DomainError) as caught:
                self.service.inspect_share(url)
            self.assertEqual(caught.exception.code, "TERABOX_SHARE_URL_INVALID")
        self.assertEqual(self.api.calls, [])

    def test_supported_share_browses_nested_folder_and_hides_cookie_and_download_urls(self) -> None:
        self.service.save_session("ndus=private-session-value-123456789")
        self.api.response["items"] = [
            {
                "id": "fs-nested",
                "kind": "drive#file",
                "name": "Nested.bin",
                "size": "42",
                "dlink": "https://download.example.test/signed-secret",
            }
        ]
        result = self.service.inspect_share(
            "https://www.terabox.com/s/1ShareKey?pwd=abcd",
            parent_id="/Folder",
        )
        self.assertEqual(result["provider"], "terabox")
        self.assertEqual(result["share_id"], "1ShareKey")
        self.assertEqual(result["parent_id"], "/Folder")
        self.assertEqual(result["items"][0]["id"], "fs-nested")
        self.assertEqual(result["items"][0]["size"], 42)
        self.assertNotIn("dlink", str(result))
        self.assertNotIn("signed-secret", str(result))
        self.assertNotIn("private-session-value", str(result))
        self.assertEqual(self.api.calls[0]["share_id"], "1ShareKey")
        self.assertEqual(self.api.calls[0]["parent_id"], "/Folder")
        self.assertEqual(self.api.calls[0]["pass_code"], "abcd")
        self.assertEqual(self.api.calls[0]["cookie"], "private-session-value-123456789")

    def test_expired_session_is_marked_for_replacement_without_echoing_cookie(self) -> None:
        secret = "ndus=private-session-value-123456789"
        self.service.save_session(secret)
        self.api.error = TeraBoxUpstreamError("session_invalid")
        with self.assertRaises(DomainError) as caught:
            self.service.inspect_share("https://terabox.com/s/1ShareKey")
        self.assertEqual(caught.exception.code, "TERABOX_SESSION_INVALID")
        self.assertNotIn(secret, str(caught.exception))
        self.assertEqual(self.service.session_status(), {"configured": True, "needs_replacement": True})

    def test_passcode_and_verification_errors_are_sanitized(self) -> None:
        self.service.save_session("ndus=private-session-value-123456789")
        for outcome, expected in (
            ("passcode_required", "TERABOX_SHARE_PASSCODE_REQUIRED"),
            ("passcode_invalid", "TERABOX_SHARE_PASSCODE_INVALID"),
            ("verification_required", "TERABOX_VERIFICATION_REQUIRED"),
        ):
            self.api.error = TeraBoxUpstreamError(outcome)
            with self.subTest(outcome=outcome), self.assertRaises(DomainError) as caught:
                self.service.inspect_share("https://terabox.com/s/1ShareKey")
            self.assertEqual(caught.exception.code, expected)
            self.assertNotIn("private-session-value", str(caught.exception))

    def test_invalid_session_input_is_not_echoed(self) -> None:
        secret = "ndus=bad session value"
        with self.assertRaises(DomainError) as caught:
            self.service.save_session(secret)
        self.assertEqual(caught.exception.code, "TERABOX_SESSION_INVALID")
        self.assertNotIn(secret, str(caught.exception))

    def test_missing_encryption_key_fails_closed_when_cookie_ciphertext_exists(self) -> None:
        self.service.save_session("ndus=private-session-value-123456789")
        key_path = self.store._secrets.key_path
        key_path.unlink()
        with self.assertRaises(RuntimeError):
            SqliteTeraBoxSessionStore(self.store.database, key_path)

    def test_download_manifest_expands_nested_folders_and_encrypts_refresh_context(self) -> None:
        self.service.save_session("ndus=private-session-value-123456789")
        self.api.responses = {
            "": {"items": [{"id": "folder", "kind": "drive#folder", "name": "Folder", "path": "/Folder"}]},
            "/Folder": {
                "items": [
                    {"id": "root-file", "kind": "drive#file", "name": "a.bin", "size": 10, "path": "/Folder/a.bin"},
                    {"id": "nested", "kind": "drive#folder", "name": "Nested", "path": "/Folder/Nested"},
                ]
            },
            "/Folder/Nested": {
                "items": [{"id": "nested-file", "kind": "drive#file", "name": "b.bin", "size": 20, "path": "/Folder/Nested/b.bin"}]
            },
        }
        prepared = self.service.prepare_download_manifest(
            "1ShareKey",
            pass_code="secret-passcode",
            selections=[{"id": "folder", "kind": "drive#folder", "name": "Folder", "path": "/Folder"}],
        )
        self.assertEqual(
            [(item["file_id"], item["relative_dir"]) for item in prepared["items"]],
            [("root-file", ""), ("nested-file", "Nested")],
        )
        prepared_with_root = self.service.prepare_download_manifest(
            "1ShareKey",
            pass_code="secret-passcode",
            selections=[{"id": "folder", "kind": "drive#folder", "name": "Folder", "path": "/Folder"}],
            include_share_root=True,
        )
        self.assertEqual(
            [(item["file_id"], item["relative_dir"]) for item in prepared_with_root["items"]],
            [("root-file", "Folder"), ("nested-file", "Folder/Nested")],
        )
        self.assertEqual(prepared["context"]["files"]["nested-file"]["parent_id"], "/Folder/Nested")
        batch_id = "a" * 32
        self.store.save_download_context(batch_id, prepared["context"])
        with sqlite3.connect(self.store.database) as db:
            context_ciphertext = db.execute(
                "SELECT context_ciphertext FROM terabox_download_context WHERE batch_id=?", (batch_id,)
            ).fetchone()[0]
        self.assertNotIn(b"secret-passcode", bytes(context_ciphertext))
        resolved = self.service.resolve_download_link(batch_id, "nested-file")
        self.assertEqual(resolved["url"], self.api.resolve_result)
        self.assertEqual(resolved["cookie"], "private-session-value-123456789")
        self.assertEqual(self.api.resolve_calls[0]["parent_id"], "/Folder/Nested")
        self.store.delete_download_context(batch_id)
        with self.assertRaises(DomainError) as caught:
            self.service.resolve_download_link(batch_id, "nested-file")
        self.assertEqual(caught.exception.code, "TERABOX_DOWNLOAD_CONTEXT_NOT_FOUND")


class TeraBoxClientTests(unittest.TestCase):
    def test_fake_upstream_response_is_normalized_without_signed_urls(self) -> None:
        client = TeraBoxClient()
        page = b'<script>window.jsToken = "page-token";</script>'
        body = (
            b'{"errno":0,"title":"Share","file_num":"1","list":'
            b'[{"fs_id":123,"isdir":"0","server_filename":"a.bin","size":"42",'
            b'"path":"/a.bin","dlink":"https://download.example.test/signed-secret"}]}'
        )
        with patch.object(client, "_request", side_effect=[
            (page, "https://www.terabox.com/s/1ShareKey"),
            (body, "https://www.terabox.com/share/list"),
        ]) as request:
            result = client.inspect_share(
                share_id="1ShareKey",
                share_url="https://www.terabox.com/s/1ShareKey",
                parent_id="/Folder",
                pass_code="abcd",
                cookie="private-cookie-value",
            )
        self.assertEqual(result["items"][0]["id"], "123")
        self.assertEqual(result["items"][0]["size"], 42)
        self.assertNotIn("dlink", str(result))
        self.assertNotIn("signed-secret", str(result))
        listing_url = request.call_args_list[1].args[0]
        self.assertIn("jsToken=page-token", listing_url)
        self.assertIn("dir=%2FFolder", listing_url)
        self.assertIn("pwd=abcd", listing_url)

    def test_fake_upstream_errors_distinguish_session_passcode_and_challenge(self) -> None:
        client = TeraBoxClient()
        cases = (
            (b'{"errno":4000023,"errmsg":"session invalid"}', "", "session_invalid"),
            (b'{"errno":-12,"errmsg":"bad password"}', "abcd", "passcode_invalid"),
            (b'{"errno":400141,"errmsg":"need password"}', "", "passcode_required"),
            (b'{"errno":400141,"errmsg":"verification required"}', "abcd", "verification_required"),
            (b'{"errno":450016,"errmsg":"need verify"}', "", "verification_required"),
        )
        for payload, pass_code, expected in cases:
            with self.subTest(expected=expected), patch.object(
                client,
                "_request",
                side_effect=[
                    (b"<html></html>", "https://www.terabox.com/s/1ShareKey"),
                    (payload, "https://www.terabox.com/share/list"),
                ],
            ):
                with self.assertRaises(TeraBoxUpstreamError) as caught:
                    client.inspect_share(
                        share_id="1ShareKey",
                        share_url="https://www.terabox.com/s/1ShareKey",
                        parent_id="",
                        pass_code=pass_code,
                        cookie="private-cookie-value",
                    )
                self.assertEqual(caught.exception.outcome, expected)

    def test_download_link_is_resolved_from_share_listing_and_requires_terabox_https_host(self) -> None:
        client = TeraBoxClient()
        with patch.object(client, "_request", side_effect=[
            (b'<script>window.jsToken = "page-token";</script>', "https://www.terabox.com/s/1ShareKey"),
            (b'{"errno":0,"list":[{"fs_id":"42","isdir":"0","dlink":"https://d.terabox.com/file?sign=private-sign"}]}', "https://www.terabox.com/share/list"),
        ]):
            direct = client.resolve_download_link(
                share_id="1ShareKey",
                share_url="https://www.terabox.com/s/1ShareKey",
                parent_id="/Folder",
                pass_code="abcd",
                cookie="private-cookie-value",
                file_id="42",
            )
        self.assertEqual(direct, "https://d.terabox.com/file?sign=private-sign")

        with patch.object(client, "_request", side_effect=[
            (b"<html></html>", "https://www.terabox.com/s/1ShareKey"),
            (b'{"errno":0,"list":[{"fs_id":"42","isdir":"0","dlink":"https://127.0.0.1/private"}]}', "https://www.terabox.com/share/list"),
        ]):
            with self.assertRaises(TeraBoxUpstreamError):
                client.resolve_download_link(
                    share_id="1ShareKey", share_url="https://www.terabox.com/s/1ShareKey",
                    parent_id="", pass_code="", cookie="private-cookie-value", file_id="42",
                )

    def test_prepare_download_manifest_preserves_nested_folder_path(self) -> None:
        from unittest.mock import MagicMock

        with tempfile.TemporaryDirectory() as temp_dir:
            store = SqliteTeraBoxSessionStore(Path(temp_dir) / "storage.db", Path(temp_dir) / "terabox.key")
            store.save("ndus=valid-session-value")
            fake_client = MagicMock()
            fake_client.inspect_share.side_effect = lambda **kwargs: {
                "share_id": "1ShareKey",
                "items": {
                    "/A/B": [
                        {"id": "10", "kind": "drive#file", "name": "sibling.bin", "path": "/A/B/sibling.bin", "size": 100},
                        {"id": "11", "kind": "drive#folder", "name": "Sub", "path": "/A/B/Sub", "size": 0},
                    ],
                    "/A/B/Sub": [
                        {"id": "12", "kind": "drive#file", "name": "child.bin", "path": "/A/B/Sub/child.bin", "size": 200},
                    ],
                }[kwargs["parent_id"]],
            }
            service = TeraBoxShareService(store, fake_client)
            manifest = service.prepare_download_manifest(
                share_id="1ShareKey",
                pass_code="",
                selections=[
                    {"id": "10", "kind": "drive#file", "path": "/A/B/sibling.bin"},
                    {"id": "11", "kind": "drive#folder", "path": "/A/B/Sub"},
                ],
            )
            by_name = {item["file_name"]: item for item in manifest["items"]}
            self.assertEqual(by_name["sibling.bin"]["relative_dir"], "B")
            self.assertEqual(by_name["child.bin"]["relative_dir"], "B/Sub")

            manifest_with_root = service.prepare_download_manifest(
                share_id="1ShareKey",
                pass_code="",
                selections=[
                    {"id": "10", "kind": "drive#file", "path": "/A/B/sibling.bin"},
                    {"id": "11", "kind": "drive#folder", "path": "/A/B/Sub"},
                ],
                include_share_root=True,
            )
            by_name_with_root = {item["file_name"]: item for item in manifest_with_root["items"]}
            self.assertEqual(by_name_with_root["sibling.bin"]["relative_dir"], "A/B")
            self.assertEqual(by_name_with_root["child.bin"]["relative_dir"], "A/B/Sub")

    def test_parse_terabox_share_url_strips_trailing_ellipsis_and_uses_canonical_url(self) -> None:
        from tme3bot.terabox import parse_terabox_share_url

        for raw in (
            "https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A%E2%80%A6",
            "https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A%e2%80%a6",
            "https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A\u2026",
            "https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A%E2%80%A6?pwd=abcd",
        ):
            with self.subTest(raw=raw):
                parsed = parse_terabox_share_url(raw)
                self.assertEqual(parsed.share_id, "1EH00si-gz1IIQVxT7FQw4A")
                self.assertEqual(
                    parsed.canonical_url,
                    "https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A",
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            store = SqliteTeraBoxSessionStore(Path(temp_dir) / "storage.db", Path(temp_dir) / "terabox.key")
            store.save("ndus=valid-session-value")
            api = FakeTeraBoxApi()
            service = TeraBoxShareService(store, api)
            service.inspect_share("https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A%E2%80%A6")
            self.assertEqual(
                api.calls[0]["share_url"],
                "https://1024terabox.com/s/1EH00si-gz1IIQVxT7FQw4A",
            )

    def test_extracts_url_encoded_fn_js_token_and_uses_redirect_host_in_resolve(self) -> None:
        client = TeraBoxClient()
        token = "A" * 128
        page = (
            f"<script>eval(decodeURIComponent(`function%20fn%28a%29%7Bwindow.jsToken%20%3D%20a%7D%3B"
            f"fn%28%22{token}%22%29`));</script>"
        ).encode("utf-8")
        listing_body = (
            b'{"errno":0,"list":[{"fs_id":"1027180290032660","isdir":"0",'
            b'"server_filename":"sample.zip","size":"222735625","path":"/sample.zip",'
            b'"dlink":"https://d.1024tera.com/file?sign=private-sign"}]}'
        )

        with patch.object(
            client,
            "_request",
            side_effect=[
                (page, "https://www.1024tera.com/sharing/link?surl=EH00si-gz1IIQVxT7FQw4A"),
                (listing_body, "https://www.1024tera.com/share/list"),
            ],
        ) as req_inspect:
            inspected = client.inspect_share(
                share_id="EH00si-gz1IIQVxT7FQw4A",
                share_url="https://www.1024tera.com/sharing/link?surl=EH00si-gz1IIQVxT7FQw4A",
                parent_id="",
                pass_code="",
                cookie="private-cookie-value",
            )
        self.assertEqual(inspected["items"][0]["id"], "1027180290032660")
        inspect_list_url = req_inspect.call_args_list[1].args[0]
        self.assertTrue(inspect_list_url.startswith("https://www.1024tera.com/share/list?"))
        self.assertIn(f"jsToken={token}", inspect_list_url)

        with patch.object(
            client,
            "_request",
            side_effect=[
                (page, "https://www.1024tera.com/sharing/link?surl=EH00si-gz1IIQVxT7FQw4A"),
                (listing_body, "https://www.1024tera.com/share/list"),
            ],
        ) as req_resolve:
            direct = client.resolve_download_link(
                share_id="EH00si-gz1IIQVxT7FQw4A",
                share_url="https://www.1024tera.com/sharing/link?surl=EH00si-gz1IIQVxT7FQw4A",
                parent_id="",
                pass_code="",
                cookie="private-cookie-value",
                file_id="1027180290032660",
            )
        self.assertEqual(direct, "https://d.1024tera.com/file?sign=private-sign")
        resolve_list_url = req_resolve.call_args_list[1].args[0]
        self.assertTrue(resolve_list_url.startswith("https://www.1024tera.com/share/list?"))
        self.assertIn(f"jsToken={token}", resolve_list_url)

    def test_prepare_manifest_and_resolve_link_use_surl_url_when_share_id_has_no_leading_one(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SqliteTeraBoxSessionStore(Path(temp_dir) / "storage.db", Path(temp_dir) / "terabox.key")
            store.save("ndus=valid-session-value")
            api = FakeTeraBoxApi()
            api.responses = {
                "": {
                    "items": [
                        {
                            "id": "1027180290032660",
                            "kind": "drive#file",
                            "name": "sample.zip",
                            "size": 222735625,
                            "path": "/sample.zip",
                        }
                    ]
                }
            }
            service = TeraBoxShareService(store, api)
            prepared = service.prepare_download_manifest(
                "EH00si-gz1IIQVxT7FQw4A",
                selections=[
                    {"id": "1027180290032660", "kind": "drive#file", "path": "/sample.zip"}
                ],
            )
            self.assertEqual(
                api.calls[0]["share_url"],
                "https://www.terabox.com/sharing/link?surl=EH00si-gz1IIQVxT7FQw4A",
            )
            batch_id = "b" * 32
            store.save_download_context(batch_id, prepared["context"])
            service.resolve_download_link(batch_id, "1027180290032660")
            self.assertEqual(
                api.resolve_calls[0]["share_url"],
                "https://www.terabox.com/sharing/link?surl=EH00si-gz1IIQVxT7FQw4A",
            )

    def test_fetch_share_page_falls_back_to_surl_only_on_404_and_preserves_host(self) -> None:
        import urllib.error

        client = TeraBoxClient()
        not_found = urllib.error.HTTPError(
            "https://www.1024tera.com/s/1SurlId", 404, "Not Found", {}, None
        )
        with patch.object(
            client,
            "_request",
            side_effect=[
                not_found,
                (b"<html>ok</html>", "https://www.1024tera.com/sharing/link?surl=1SurlId"),
            ],
        ) as req:
            body, final_url = client._fetch_share_page(
                "https://www.1024tera.com/s/1SurlId", "1SurlId", "cookie-val"
            )
        self.assertEqual(body, b"<html>ok</html>")
        self.assertEqual(final_url, "https://www.1024tera.com/sharing/link?surl=1SurlId")
        self.assertEqual(
            req.call_args_list[1].args[0],
            "https://www.1024tera.com/sharing/link?surl=1SurlId",
        )

        forbidden = urllib.error.HTTPError(
            "https://www.1024tera.com/s/1SurlId", 403, "Forbidden", {}, None
        )
        with patch.object(client, "_request", side_effect=forbidden) as req_403:
            with self.assertRaises(urllib.error.HTTPError):
                client._fetch_share_page(
                    "https://www.1024tera.com/s/1SurlId", "1SurlId", "cookie-val"
                )
        self.assertEqual(req_403.call_count, 1)

    def test_retries_once_when_js_token_missing_and_errno_4000020_and_classifies_400141_verify(self) -> None:
        client = TeraBoxClient()
        token = "B" * 128
        page_ok = (
            f"<script>eval(decodeURIComponent(`function%20fn%28a%29%7Bwindow.jsToken%20%3D%20a%7D%3B"
            f"fn%28%22{token}%22%29`));</script>"
        ).encode("utf-8")
        with patch.object(
            client,
            "_request",
            side_effect=[
                (b"<html>no token</html>", "https://www.terabox.app/sharing/link?surl=dPIAnMo"),
                (b'{"errno":4000020,"errmsg":"need verify"}', "https://www.terabox.app/share/list"),
                (page_ok, "https://www.1024tera.com/sharing/link?surl=dPIAnMo"),
                (
                    b'{"errno":0,"list":[{"fs_id":"77","isdir":"0","server_filename":"devi.zip","size":"123","path":"/devi.zip"}]}',
                    "https://www.1024tera.com/share/list",
                ),
            ],
        ) as req:
            result = client.inspect_share(
                share_id="1dPIAnMo",
                share_url="https://1024terabox.com/s/1dPIAnMo",
                parent_id="",
                pass_code="",
                cookie="private-cookie-value",
            )
        self.assertEqual(req.call_count, 4)
        self.assertEqual(result["items"][0]["name"], "devi.zip")

        with patch.object(
            client,
            "_request",
            side_effect=[
                (page_ok, "https://www.terabox.app/sharing/link?surl=dPIAnMo"),
                (b'{"errno":400141,"errmsg":"need verify"}', "https://www.terabox.app/share/list"),
            ],
        ):
            with self.assertRaises(TeraBoxUpstreamError) as caught:
                client.inspect_share(
                    share_id="1dPIAnMo",
                    share_url="https://1024terabox.com/s/1dPIAnMo",
                    parent_id="",
                    pass_code="",
                    cookie="private-cookie-value",
                )
        self.assertEqual(caught.exception.outcome, "verification_required")

    def test_retry_failed_terabox_download_job_and_batch_summary_file_names(self) -> None:
        from types import SimpleNamespace
        from tme3bot.application.pikpak_jobs import (
            retry_pikpak_download_job,
            submit_terabox_share_download_job,
            sync_pikpak_worker_batches,
        )
        from tme3bot.infrastructure.job_store import SqliteJobRepository

        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "storage.db"
            job_store = SqliteJobRepository(db_path)
            tb_store = SqliteTeraBoxSessionStore(db_path, Path(temp_dir) / "terabox.key")
            tb_store.save("ndus=valid-session-value")
            api = FakeTeraBoxApi()
            api.error = TeraBoxUpstreamError("verification_required")
            service = TeraBoxShareService(tb_store, api)
            ctx = SimpleNamespace(control_plane=SimpleNamespace(jobs=job_store), terabox_share_service=service)
            actor = SimpleNamespace(profile="default", telegram_user_id=1234)
            dispatched: list[dict] = []

            def fake_dispatch(_ctx, worker, action, payload, **_kwargs):
                dispatched.append({"worker": worker, "action": action, "payload": payload})
                return {"items": payload.get("items", [])}

            first = submit_terabox_share_download_job(
                ctx,
                actor=actor,
                share_id="EH00si-gz1IIQVxT7FQw4A",
                share_url="https://www.1024tera.com/sharing/link?surl=EH00si-gz1IIQVxT7FQw4A&pwd=9999",
                pass_code="9999",
                selections=[{"id": "10", "kind": "drive#file", "name": "devi_@coszip.zip", "size": 500, "path": "/devi_@coszip.zip"}],
                worker_name="bot.utama.naufix.space",
                directory="/workspace/aria2",
                dispatch_fn=fake_dispatch,
                service=service,
                run_inline=True,
            )
            saved_job = job_store.get(first["job_id"])
            self.assertNotIn("share_url", saved_job.payload or {})
            self.assertNotIn("9999", repr(saved_job.payload or {}))
            batches_before = sync_pikpak_worker_batches(ctx, "bot.utama.naufix.space", [], service=None)
            self.assertEqual(len(batches_before), 1)
            self.assertEqual(batches_before[0]["sample_names"], ["devi_@coszip.zip"])
            self.assertTrue(batches_before[0]["retryable"])
            self.assertTrue(batches_before[0]["error"])

            # Clear upstream error and retry the failed job
            api.error = None
            api.responses = {
                "": {
                    "items": [
                        {"id": "10", "kind": "drive#file", "name": "devi_@coszip.zip", "size": 500, "path": "/devi_@coszip.zip"}
                    ]
                }
            }
            retried = retry_pikpak_download_job(
                ctx,
                job_id=first["job_id"],
                actor=actor,
                dispatch_fn=fake_dispatch,
                terabox_service=service,
                run_inline=True,
            )
            self.assertTrue(retried["accepted"])
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(api.calls[-1]["share_url"], "https://www.1024tera.com/sharing/link?surl=EH00si-gz1IIQVxT7FQw4A")
            self.assertEqual(api.calls[-1]["pass_code"], "9999")
            # Duplicate retry is rejected with 409 JOB_ALREADY_RETRIED
            with self.assertRaises(DomainError) as dup:
                retry_pikpak_download_job(
                    ctx,
                    job_id=first["job_id"],
                    actor=actor,
                    dispatch_fn=fake_dispatch,
                    terabox_service=service,
                    run_inline=True,
                )
            self.assertEqual(dup.exception.code, "JOB_ALREADY_RETRIED")
            # Old failed job is hidden once retried
            batches_after = sync_pikpak_worker_batches(ctx, "bot.utama.naufix.space", [], service=None)
            self.assertEqual([b["job_id"] for b in batches_after if b["error"]], [])

    def test_prepare_download_manifest_falls_back_to_root_for_single_file_share_with_sharer_subdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteTeraBoxSessionStore(Path(tmp) / "storage.db", key_path=Path(tmp) / "terabox.key")

            class _SingleFileShareClient:
                def inspect_share(self, *, share_url: str, share_id: str, pass_code: str, cookie: str, parent_id: str = "") -> dict[str, object]:
                    if parent_id:
                        raise TeraBoxUpstreamError("unavailable")
                    return {
                        "items": [
                            {
                                "id": "460188394598178",
                                "kind": "drive#file",
                                "name": "Ssnappy - Silver Wolf.rar",
                                "size": 63742302,
                                "path": "/Dari berbagi/Ssnappy - Silver Wolf.rar",
                            }
                        ]
                    }

            service = TeraBoxShareService(store, _SingleFileShareClient())
            service.save_session("DUMMY_NDUS_TOKEN_123456")
            manifest = service.prepare_download_manifest(
                "1ygk2u4zyQIDhTIiKylSb3w",
                selections=[
                    {
                        "id": "460188394598178",
                        "kind": "drive#file",
                        "name": "Ssnappy - Silver Wolf.rar",
                        "size": 63742302,
                        "path": "/Dari berbagi/Ssnappy - Silver Wolf.rar",
                    }
                ],
            )
            self.assertEqual(len(manifest["items"]), 1)
            self.assertEqual(manifest["items"][0]["file_id"], "460188394598178")
            self.assertEqual(manifest["context"]["files"]["460188394598178"]["parent_id"], "")

    def test_terabox_share_download_summaries_returns_latest_live_status_and_preserves_succeeded_files(self) -> None:
        from types import SimpleNamespace
        from tme3bot.application.pikpak_jobs import terabox_share_download_summaries

        jobs = [
            SimpleNamespace(
                id="j-old-ok",
                status="succeeded",
                created_at="2026-12-17T10:00:00+00:00",
                updated_at="2026-12-17T10:01:00+00:00",
                payload={"source": "share_import", "provider": "terabox", "share_id": "s-proc", "selected_names": ["old.rar"]},
            ),
            SimpleNamespace(
                id="j-new-run",
                status="running",
                created_at="2026-12-17T10:05:00+00:00",
                updated_at="2026-12-17T10:05:10+00:00",
                payload={"source": "share_import", "provider": "terabox", "share_id": "s-proc", "selected_names": ["new.rar"]},
            ),
            SimpleNamespace(
                id="j-fail",
                status="failed",
                created_at="2026-12-17T10:02:00+00:00",
                updated_at="2026-12-17T10:02:10+00:00",
                payload={"source": "share_import", "provider": "terabox", "share_id": "s-fail", "selected_names": ["bad.rar"]},
            ),
            SimpleNamespace(
                id="j-cancel",
                status="cancelled",
                created_at="2026-12-17T10:03:00+00:00",
                updated_at="2026-12-17T10:03:10+00:00",
                payload={"source": "share_import", "provider": "terabox", "share_id": "s-cancel", "selected_names": ["stop.rar"]},
            ),
            SimpleNamespace(
                id="j-done",
                status="succeeded",
                created_at="2026-12-17T10:04:00+00:00",
                updated_at="2026-12-17T10:04:10+00:00",
                payload={"source": "share_import", "provider": "terabox", "share_id": "s-done", "selected_names": ["done.rar"]},
            ),
        ]

        class _FakeJobStore:
            def list(self, *, kind=None, limit=200, offset=0, **_kw):
                return jobs[offset:offset + limit]

        ctx = SimpleNamespace(control_plane=SimpleNamespace(jobs=_FakeJobStore()))
        summaries = terabox_share_download_summaries(ctx, {"s-proc", "s-fail", "s-cancel", "s-done"})

        self.assertEqual(summaries["s-proc"]["status"], "processing")
        self.assertEqual(summaries["s-proc"]["label"], "Memproses")
        self.assertEqual(summaries["s-proc"]["job_id"], "j-new-run")
        self.assertEqual(summaries["s-proc"]["file_names"], ["old.rar"])
        self.assertEqual(summaries["s-fail"]["status"], "failed")
        self.assertEqual(summaries["s-fail"]["label"], "Gagal")
        self.assertEqual(summaries["s-cancel"]["status"], "cancelled")
        self.assertEqual(summaries["s-cancel"]["label"], "Dibatalkan")
        self.assertEqual(summaries["s-done"]["status"], "succeeded")
        self.assertEqual(summaries["s-done"]["label"], "Sudah diunduh")
        self.assertTrue(summaries["s-done"]["downloaded"])

    def test_prepare_download_manifest_optional_share_root_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SqliteTeraBoxSessionStore(Path(temp_dir) / "storage.db", Path(temp_dir) / "terabox.key")
            store.save("ndus=valid-session-value")
            api = FakeTeraBoxApi()
            api.responses = {
                "": {
                    "items": [
                        {"id": "top-file", "kind": "drive#file", "name": "top.mp4", "size": 100, "path": "/top.mp4"},
                        {"id": "root-dir", "kind": "drive#folder", "name": "RootFolder", "size": 0, "path": "/RootFolder"},
                    ]
                },
                "/RootFolder": {
                    "items": [
                        {"id": "direct-child", "kind": "drive#file", "name": "direct.mp4", "size": 200, "path": "/RootFolder/direct.mp4"},
                        {"id": "sub-dir", "kind": "drive#folder", "name": "SubA", "size": 0, "path": "/RootFolder/SubA"},
                        {"id": "empty-sub", "kind": "drive#folder", "name": "EmptySub", "size": 0, "path": "/RootFolder/EmptySub"},
                    ]
                },
                "/RootFolder/SubA": {
                    "items": [
                        {"id": "nested-file", "kind": "drive#file", "name": "file.mp4", "size": 300, "path": "/RootFolder/SubA/file.mp4"},
                    ]
                },
                "/RootFolder/EmptySub": {"items": []},
            }
            service = TeraBoxShareService(store, api)

            # 1. Top-level file stays at root in both modes
            for include_root in (False, True):
                res = service.prepare_download_manifest(
                    "1ShareKey",
                    selections=[{"id": "top-file", "kind": "drive#file", "path": "/top.mp4"}],
                    include_share_root=include_root,
                )
                self.assertEqual(res["items"][0]["relative_dir"], "")

            # 2. Nested file preserves SubA when root omitted, RootFolder/SubA when included
            nested_omitted = service.prepare_download_manifest(
                "1ShareKey",
                selections=[{"id": "nested-file", "kind": "drive#file", "path": "/RootFolder/SubA/file.mp4"}],
            )
            self.assertEqual(nested_omitted["items"][0]["relative_dir"], "SubA")
            nested_included = service.prepare_download_manifest(
                "1ShareKey",
                selections=[{"id": "nested-file", "kind": "drive#file", "path": "/RootFolder/SubA/file.mp4"}],
                include_share_root=True,
            )
            self.assertEqual(nested_included["items"][0]["relative_dir"], "RootFolder/SubA")

            # 3. Selected root folder expands children and empty subfolders consistently
            folder_omitted = service.prepare_download_manifest(
                "1ShareKey",
                selections=[{"id": "root-dir", "kind": "drive#folder", "name": "RootFolder", "path": "/RootFolder"}],
            )
            self.assertEqual(
                [(item["file_id"], item["relative_dir"]) for item in folder_omitted["items"]],
                [("direct-child", ""), ("nested-file", "SubA")],
            )
            self.assertEqual(folder_omitted["empty_dirs"], ["EmptySub"])

            folder_included = service.prepare_download_manifest(
                "1ShareKey",
                selections=[{"id": "root-dir", "kind": "drive#folder", "name": "RootFolder", "path": "/RootFolder"}],
                include_share_root=True,
            )
            self.assertEqual(
                [(item["file_id"], item["relative_dir"]) for item in folder_included["items"]],
                [("direct-child", "RootFolder"), ("nested-file", "RootFolder/SubA")],
            )
            self.assertEqual(folder_included["empty_dirs"], ["RootFolder/EmptySub"])

    def test_terabox_schema_and_control_plane_propagate_include_share_root_including_retry(self) -> None:
        from types import SimpleNamespace
        from tme3bot.api.schemas import TeraBoxShareDownloadRequest
        from tme3bot.application.pikpak_jobs import (
            retry_pikpak_download_job,
            submit_terabox_share_download_job,
        )
        from tme3bot.infrastructure.job_store import SqliteJobRepository

        req_default = TeraBoxShareDownloadRequest(
            share_id="1ShareKey",
            worker="bot.utama.naufix.space",
            directory="/workspace/aria2",
            selections=[
                {"id": "10", "kind": "drive#file", "name": "file.mp4", "size": 100, "path": "/RootFolder/SubA/file.mp4"}
            ],
        )
        self.assertFalse(req_default.include_share_root)

        req_true = TeraBoxShareDownloadRequest(
            share_id="1ShareKey",
            worker="bot.utama.naufix.space",
            directory="/workspace/aria2",
            selections=[
                {"id": "10", "kind": "drive#file", "name": "file.mp4", "size": 100, "path": "/RootFolder/SubA/file.mp4"}
            ],
            include_share_root=True,
        )
        self.assertTrue(req_true.include_share_root)

        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "storage.db"
            job_store = SqliteJobRepository(db_path)
            tb_store = SqliteTeraBoxSessionStore(db_path, Path(temp_dir) / "terabox.key")
            tb_store.save("ndus=valid-session-value")
            api = FakeTeraBoxApi()
            api.responses = {
                "/RootFolder/SubA": {
                    "items": [
                        {"id": "10", "kind": "drive#file", "name": "file.mp4", "size": 100, "path": "/RootFolder/SubA/file.mp4"}
                    ]
                }
            }
            service = TeraBoxShareService(tb_store, api)
            ctx = SimpleNamespace(control_plane=SimpleNamespace(jobs=job_store), terabox_share_service=service)
            actor = SimpleNamespace(profile="default", telegram_user_id=1234)
            dispatched: list[dict] = []

            def fake_dispatch(_ctx, worker, action, payload, **_kwargs):
                dispatched.append({"worker": worker, "action": action, "payload": payload})
                return {"items": payload.get("items", [])}

            # Default omits root segment
            default_res = submit_terabox_share_download_job(
                ctx,
                actor=actor,
                share_id="1ShareKey",
                pass_code="",
                selections=[{"id": "10", "kind": "drive#file", "name": "file.mp4", "size": 100, "path": "/RootFolder/SubA/file.mp4"}],
                worker_name="bot.utama.naufix.space",
                directory="/workspace/aria2",
                dispatch_fn=fake_dispatch,
                service=service,
                run_inline=True,
            )
            self.assertEqual(dispatched[-1]["payload"]["items"][0]["relative_dir"], "SubA")
            self.assertFalse(job_store.get(default_res["job_id"]).payload["include_share_root"])

            # include_share_root=True fails first, then retry preserves include_share_root=True
            api.error = TeraBoxUpstreamError("verification_required")
            failed_res = submit_terabox_share_download_job(
                ctx,
                actor=actor,
                share_id="1ShareKey",
                pass_code="",
                selections=[{"id": "10", "kind": "drive#file", "name": "file.mp4", "size": 100, "path": "/RootFolder/SubA/file.mp4"}],
                worker_name="bot.utama.naufix.space",
                directory="/workspace/aria2",
                include_share_root=True,
                dispatch_fn=fake_dispatch,
                service=service,
                run_inline=True,
            )
            self.assertTrue(job_store.get(failed_res["job_id"]).payload["include_share_root"])

            api.error = None
            retry_pikpak_download_job(
                ctx,
                job_id=failed_res["job_id"],
                actor=actor,
                dispatch_fn=fake_dispatch,
                terabox_service=service,
                run_inline=True,
            )
            self.assertEqual(dispatched[-1]["payload"]["items"][0]["relative_dir"], "RootFolder/SubA")


class TeraBoxClientResilienceTests(unittest.TestCase):
    def test_retries_direct_transient_unavailable_and_falls_back_to_tor_proxy(self):
        calls: list[str | None] = []
        sleeps: list[float] = []

        class StubClient(TeraBoxClient):
            def _fetch_share_listing_once(self, *, proxy_url=None, **_kwargs):
                calls.append(proxy_url)
                if proxy_url is None:
                    raise TeraBoxUpstreamError("unavailable")
                return {"errno": 0, "list": [{"fs_id": "1", "server_filename": "ok.mp4", "size": 10}]}

        client = StubClient(
            tor_proxy_url=lambda: "http://aria2:tok@tts-1:8118",
            sleep_fn=sleeps.append,
            direct_retries=2,
        )
        result = client.inspect_share(
            share_id="1Demo",
            share_url="https://www.terabox.com/s/1Demo",
            parent_id="",
            pass_code="",
            cookie="ndus=abc",
        )
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(calls, [None, None, None, "http://aria2:tok@tts-1:8118"])
        self.assertEqual(sleeps, [0.8, 1.6])

    def test_does_not_retry_or_use_tor_on_verification_required(self):
        calls: list[str | None] = []
        tor_probed = False

        def tor_provider():
            nonlocal tor_probed
            tor_probed = True
            return "http://aria2:tok@tts-1:8118"

        class StubClient(TeraBoxClient):
            def _fetch_share_listing_once(self, *, proxy_url=None, **_kwargs):
                calls.append(proxy_url)
                raise TeraBoxUpstreamError("verification_required")

        client = StubClient(
            tor_proxy_url=tor_provider,
            sleep_fn=lambda _s: None,
            direct_retries=2,
        )
        with self.assertRaises(TeraBoxUpstreamError) as ctx:
            client.inspect_share(
                share_id="1Demo",
                share_url="https://www.terabox.com/s/1Demo",
                parent_id="",
                pass_code="",
                cookie="ndus=abc",
            )
        self.assertEqual(ctx.exception.outcome, "verification_required")
        self.assertEqual(calls, [None])
        self.assertFalse(tor_probed)


if __name__ == "__main__":
    unittest.main()
