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
            self.assertEqual(by_name["sibling.bin"]["relative_dir"], "A/B")
            self.assertEqual(by_name["child.bin"]["relative_dir"], "A/B/Sub")


if __name__ == "__main__":
    unittest.main()
