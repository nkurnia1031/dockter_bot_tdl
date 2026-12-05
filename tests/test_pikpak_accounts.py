import sqlite3
import tempfile
import unittest
from pathlib import Path

from tme3bot.domain.models import DomainError
from tme3bot.infrastructure.pikpak_store import SqlitePikpakAccountStore
from tme3bot.pikpak import PikpakAccountService, PikpakClient
from tests.pikpak_fake import FakePikpakServer, make_jwt


class PikpakAccountServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.server = FakePikpakServer().start()
        self.addCleanup(self.server.stop)
        self.store = SqlitePikpakAccountStore(
            self.root / "app.db", self.root / "pikpak" / "pikpak.key"
        )
        self.service = PikpakAccountService(
            self.store, PikpakClient(self.server.base_url, timeout=5)
        )

    def test_add_account_validates_and_hides_token(self):
        token = make_jwt("pp-user-1")
        account = self.service.add_account(token, "Utama")

        self.assertEqual(account["id"], "pp-user-1")
        self.assertEqual(account["label"], "Utama")
        self.assertEqual(account["status"], "valid")
        self.assertEqual(account["scope"], ["files:read"])
        self.assertEqual(account["user_type"], 3)
        self.assertTrue(account["link_check"]["ok"])
        self.assertNotIn(token, repr(account))
        self.assertNotIn("token", " ".join(account.keys()))
        listed = self.service.list_accounts()
        self.assertEqual([item["id"] for item in listed], ["pp-user-1"])
        self.assertNotIn(token, repr(listed))
        # Requests use the standard headers and a stable 32-hex device id.
        first = self.server.requests[0]
        self.assertEqual(first["authorization"], f"Bearer {token}")
        self.assertEqual(first["client_id"], "YUMx5nI8ZU8Ap8pm")
        self.assertRegex(first["device_id"], r"^[0-9a-f]{32}$")

    def test_token_is_encrypted_at_rest_and_bound_to_account(self):
        token = make_jwt("pp-user-1")
        self.service.add_account(token, "Utama")
        raw = sqlite3.connect(self.root / "app.db").execute(
            "SELECT token_ciphertext FROM pikpak_accounts"
        ).fetchone()[0]
        self.assertNotIn(token.encode(), bytes(raw))
        self.assertEqual(self.store.get_token("pp-user-1"), token)
        # Ciphertext moved to another account id must not decrypt.
        db = sqlite3.connect(self.root / "app.db")
        db.execute("UPDATE pikpak_accounts SET id='other'")
        db.commit()
        with self.assertRaises(Exception):
            self.store.get_token("other")

    def test_same_user_id_updates_instead_of_duplicating_and_keeps_device_id(self):
        self.service.add_account(make_jwt("pp-user-1"), "Lama")
        device_before = self.store.get_device_id("pp-user-1")
        self.service.add_account(make_jwt("pp-user-1"), "Baru")

        accounts = self.service.list_accounts()
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["label"], "Baru")
        self.assertEqual(self.store.get_device_id("pp-user-1"), device_before)

    def test_definitive_rejection_is_not_saved(self):
        self.server.about_response = (401, {"error_code": 16, "error": "unauthenticated"})
        with self.assertRaises(DomainError) as ctx:
            self.service.add_account(make_jwt("pp-user-1"), "X")
        self.assertEqual(ctx.exception.code, "PIKPAK_TOKEN_REJECTED")
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(self.service.list_accounts(), [])

    def test_rate_limit_and_server_errors_are_transient_not_rejection(self):
        for status in (429, 503):
            self.server.about_response = (status, {"error": "busy"})
            with self.assertRaises(DomainError) as ctx:
                self.service.add_account(make_jwt("pp-user-1"), "X")
            self.assertEqual(ctx.exception.code, "PIKPAK_UNAVAILABLE", status)
            self.assertEqual(ctx.exception.status_code, 502)
        self.assertEqual(self.service.list_accounts(), [])

    def test_network_failure_is_transient(self):
        service = PikpakAccountService(
            self.store, PikpakClient("http://127.0.0.1:9", timeout=1)
        )
        with self.assertRaises(DomainError) as ctx:
            service.add_account(make_jwt("pp-user-1"), "X")
        self.assertEqual(ctx.exception.code, "PIKPAK_UNAVAILABLE")

    def test_captcha_block_is_reported_clearly(self):
        self.server.about_response = (
            400,
            {"error_code": 9, "error": "captcha_invalid", "error_url": "https://x.test/c"},
        )
        with self.assertRaises(DomainError) as ctx:
            self.service.add_account(make_jwt("pp-user-1"), "X")
        self.assertEqual(ctx.exception.code, "PIKPAK_CAPTCHA_REQUIRED")
        self.assertEqual(self.service.list_accounts(), [])

    def test_malformed_and_expired_tokens_are_rejected_without_network(self):
        for bad in ("not-a-jwt", "a.b.c", make_jwt("u", exp_in=-10)):
            with self.assertRaises(DomainError) as ctx:
                self.service.add_account(bad, "X")
            self.assertEqual(ctx.exception.code, "PIKPAK_TOKEN_INVALID")
            self.assertNotIn(bad, str(ctx.exception))
        self.assertEqual(self.server.requests, [])

    def test_link_check_failure_is_reported_but_account_saved(self):
        self.server.link_response = (500, {})
        account = self.service.add_account(make_jwt("pp-user-1"), "X")
        self.assertFalse(account["link_check"]["ok"])
        self.assertEqual(account["status"], "valid")

    def test_expired_saved_account_lists_as_needs_new_token(self):
        self.service.add_account(make_jwt("pp-user-1", exp_in=3600), "X")
        db = sqlite3.connect(self.root / "app.db")
        db.execute("UPDATE pikpak_accounts SET expires_at=1")
        db.commit()
        self.assertEqual(self.service.list_accounts()[0]["status"], "needs_new_token")

    def test_missing_key_fails_closed_when_encrypted_accounts_exist(self):
        self.service.add_account(make_jwt("pp-user-1"), "Utama")
        (self.root / "pikpak" / "pikpak.key").unlink()
        with self.assertRaises(RuntimeError):
            SqlitePikpakAccountStore(
                self.root / "app.db", self.root / "pikpak" / "pikpak.key"
            )

    def test_error_code_9_without_captcha_prefix_is_not_captcha_block(self):
        self.server.about_response = (
            400,
            {"error_code": 9, "error": "file_in_recycle_bin"},
        )
        with self.assertRaises(DomainError) as ctx:
            self.service.add_account(make_jwt("pp-user-1"), "X")
        self.assertNotEqual(ctx.exception.code, "PIKPAK_CAPTCHA_REQUIRED")

    def test_link_check_accepts_octet_stream_link_without_web_content_link(self):
        self.server.link_response = (
            200,
            {
                "web_content_link": "",
                "links": {"application/octet-stream": {"url": "https://dl.example.test/raw.bin"}},
            },
        )
        account = self.service.add_account(make_jwt("pp-user-1"), "Utama")
        self.assertTrue(account["link_check"]["ok"])

    def test_switch_active_account_and_fallback_on_delete(self):
        self.service.add_account(make_jwt("pp-user-1"), "Satu")
        self.service.add_account(make_jwt("pp-user-2"), "Dua")
        self.assertEqual(self.service.active_account_id(), "pp-user-1")

        activated = self.service.activate_account("pp-user-2")
        self.assertEqual(activated["id"], "pp-user-2")
        self.assertEqual(self.service.active_account_id(), "pp-user-2")

        self.service.delete_account("pp-user-2")
        self.assertEqual([a["id"] for a in self.service.list_accounts()], ["pp-user-1"])
        self.assertEqual(self.service.active_account_id(), "pp-user-1")

        self.service.delete_account("pp-user-1")
        self.assertIsNone(self.service.active_account_id())

    def test_rename_account_label_updates_label_and_validates_bounds(self):
        self.service.add_account(make_jwt("pp-user-1"), "Lama")
        updated = self.service.rename_account("pp-user-1", "Baru Banget")
        self.assertEqual(updated["label"], "Baru Banget")
        self.assertEqual(self.service.list_accounts()[0]["label"], "Baru Banget")

        with self.assertRaises(DomainError) as empty:
            self.service.rename_account("pp-user-1", "   ")
        self.assertEqual(empty.exception.code, "PIKPAK_LABEL_INVALID")

        with self.assertRaises(DomainError) as missing:
            self.service.rename_account("pp-unknown", "Valid")
        self.assertEqual(missing.exception.code, "PIKPAK_ACCOUNT_NOT_FOUND")
        self.assertEqual(missing.exception.status_code, 404)

    def test_replace_token_enforces_matching_user_and_preserves_label(self):
        self.service.add_account(make_jwt("pp-user-1"), "Drive Utama")
        # A rejected unsaved candidate token must NOT invalidate an already-valid saved account
        self.server.about_response = (401, {"error_code": 16, "error": "unauthenticated"})
        with self.assertRaises(DomainError) as rejected:
            self.service.replace_token("pp-user-1", make_jwt("pp-user-1"))
        self.assertEqual(rejected.exception.code, "PIKPAK_TOKEN_REJECTED")
        saved = self.service.list_accounts()[0]
        self.assertEqual(saved["status"], "valid")
        self.assertEqual(saved["label"], "Drive Utama")

        # Definitive rejection on stored token (during list_files) marks needs_new_token
        self.server.files_pages[("", "")] = (401, {"error_code": 16, "error": "unauthenticated"})
        with self.assertRaises(DomainError):
            self.service.list_files("pp-user-1")
        self.assertEqual(self.service.list_accounts()[0]["status"], "needs_new_token")
        self.server.files_pages.clear()

        # Mismatched user id must be rejected without touching the account
        self.server.about_response = (
            200,
            {"kind": "drive#about", "user_type": 3, "quota": {"limit": "1000", "usage": "10"}},
        )
        with self.assertRaises(DomainError) as mismatch:
            self.service.replace_token("pp-user-1", make_jwt("pp-user-other"))
        self.assertEqual(mismatch.exception.code, "PIKPAK_ACCOUNT_MISMATCH")
        self.assertEqual(self.service.list_accounts()[0]["status"], "needs_new_token")

        # Valid matching token restores status to valid and keeps label
        fresh = make_jwt("pp-user-1", exp_in=172800)
        restored = self.service.replace_token("pp-user-1", fresh)
        self.assertEqual(restored["status"], "valid")
        self.assertEqual(restored["label"], "Drive Utama")
        self.assertEqual(self.store.get_token("pp-user-1"), fresh)

        # Transient error during replace_token must NOT mark account needs_new_token
        self.server.about_response = (429, {"error": "rate_limited"})
        with self.assertRaises(DomainError) as busy:
            self.service.replace_token("pp-user-1", make_jwt("pp-user-1"))
        self.assertEqual(busy.exception.code, "PIKPAK_UNAVAILABLE")
        self.assertEqual(self.service.list_accounts()[0]["status"], "valid")

    def test_captcha_init_signs_and_retries_once_when_non_interactive_token_issued(self):
        # First call returns captcha_invalid; once X-Captcha-Token is sent, succeed
        original_get = self.service.client._raw_get
        calls = {"n": 0}

        def guarded_raw_get(path, token, device_id, *, captcha_token="", query):
            if path == "/drive/v1/about" and not captcha_token:
                calls["n"] += 1
                self.server.about_response = (
                    400,
                    {"error_code": 9, "error": "captcha_invalid"},
                )
            elif path == "/drive/v1/about" and captcha_token == "fresh-cap-tok":
                self.server.about_response = (
                    200,
                    {"kind": "drive#about", "user_type": 1, "quota": {"limit": "1000", "usage": "10"}},
                )
            return original_get(path, token, device_id, captcha_token=captcha_token, query=query)

        self.server.captcha_init_response = (200, {"captcha_token": "fresh-cap-tok", "expires_in": 300, "url": ""})
        self.service.client._raw_get = guarded_raw_get
        account = self.service.add_account(make_jwt("pp-cap-1"), "VIP")
        self.assertEqual(account["user_type"], 1)
        self.assertEqual(calls["n"], 1)
        init_reqs = [r for r in self.server.requests if r.get("path") == "/v1/shield/captcha/init"]
        self.assertEqual(len(init_reqs), 1)
        meta = init_reqs[0]["body"]["meta"]
        self.assertRegex(meta["captcha_sign"], r"^1\.[0-9a-f]{32}$")
        self.assertEqual(meta["user_id"], "pp-cap-1")
        self.assertEqual(init_reqs[0]["client_version"], "2.0.0")

    def test_netscape_cookie_file_is_rejected_with_guidance_and_no_echo(self):
        cookie_text = (
            "# Netscape HTTP Cookie File\n"
            ".mypikpak.com\tTRUE\t/\tTRUE\t1900000000\tsession_secret\tsuper-secret-cookie\n"
        )
        with self.assertRaises(DomainError) as ctx:
            self.service.add_account(cookie_text, "Cookie")
        self.assertEqual(ctx.exception.code, "PIKPAK_COOKIE_NOT_SUPPORTED")
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("Token pribadi PikPak", str(ctx.exception))
        self.assertNotIn("super-secret-cookie", str(ctx.exception))
        self.assertEqual(self.server.requests, [])

        # Also rejected when replacing token on existing account
        self.service.add_account(make_jwt("pp-user-1"), "Utama")
        with self.assertRaises(DomainError) as ctx2:
            self.service.replace_token("pp-user-1", cookie_text)
        self.assertEqual(ctx2.exception.code, "PIKPAK_COOKIE_NOT_SUPPORTED")
        self.assertNotIn("super-secret-cookie", str(ctx2.exception))

    def test_list_files_normalizes_root_paginates_all_and_filters_trashed_and_incomplete(self):
        self.service.add_account(make_jwt("pp-user-1"), "Utama")
        self.server.requests.clear()
        self.server.files_pages[("", "")] = (
            200,
            {
                "next_page_token": "page-2",
                "files": [
                    {
                        "id": "dir-1",
                        "kind": "drive#folder",
                        "name": "Anime",
                        "parent_id": "",
                        "size": "0",
                        "trashed": False,
                        "phase": "PHASE_TYPE_COMPLETE",
                    },
                    {
                        "id": "file-trashed",
                        "kind": "drive#file",
                        "name": "Deleted.mkv",
                        "size": "123",
                        "trashed": True,
                        "phase": "PHASE_TYPE_COMPLETE",
                    },
                    {
                        "id": "file-pending",
                        "kind": "drive#file",
                        "name": "Downloading.mkv",
                        "size": "500",
                        "trashed": False,
                        "phase": "PHASE_TYPE_RUNNING",
                    },
                ],
            },
        )
        self.server.files_pages[("", "page-2")] = (
            200,
            {
                "next_page_token": "",
                "files": [
                    {
                        "id": "file-ok",
                        "kind": "drive#file",
                        "name": "Episode01.mkv",
                        "parent_id": "",
                        "size": "2048",
                        "trashed": False,
                        "phase": "PHASE_TYPE_COMPLETE",
                        "mime_type": "video/x-matroska",
                        "file_extension": "mkv",
                        "modified_time": "2026-12-01T10:00:00Z",
                    }
                ],
            },
        )

        result = self.service.list_files("pp-user-1", parent_id="root")
        self.assertEqual(result["parent_id"], "")
        self.assertEqual([item["id"] for item in result["items"]], ["dir-1", "file-ok"])
        self.assertEqual(result["items"][1]["size"], 2048)

        # Verify query params: parent_id="", limit=500, no server-side name/q search
        self.assertEqual(len(self.server.requests), 2)
        first_q = self.server.requests[0]["query"]
        self.assertEqual(first_q["parent_id"], "")
        self.assertEqual(first_q["limit"], "500")
        self.assertEqual(first_q["filters"], '{"trashed":{"eq":false}}')
        self.assertNotIn("q", first_q)
        self.assertNotIn("search_text", first_q)
        self.assertEqual(self.server.requests[1]["query"]["page_token"], "page-2")

    def test_list_files_marks_needs_new_token_only_on_definitive_rejection(self):
        self.service.add_account(make_jwt("pp-user-1"), "Utama")
        self.server.files_pages[("folder-1", "")] = (503, {"error": "unavailable"})
        with self.assertRaises(DomainError) as transient:
            self.service.list_files("pp-user-1", parent_id="folder-1")
        self.assertEqual(transient.exception.code, "PIKPAK_UNAVAILABLE")
        self.assertEqual(self.service.list_accounts()[0]["status"], "valid")

        self.server.files_pages[("folder-1", "")] = (401, {"error_code": 16, "error": "unauthenticated"})
        with self.assertRaises(DomainError) as rejected:
            self.service.list_files("pp-user-1", parent_id="folder-1")
        self.assertEqual(rejected.exception.code, "PIKPAK_TOKEN_REJECTED")
        self.assertEqual(self.service.list_accounts()[0]["status"], "needs_new_token")
        self.assertEqual(self.service.list_accounts()[0]["label"], "Utama")

    def test_build_download_manifest_walks_nested_folders_handles_cycles_and_skips_incomplete(self):
        self.service.add_account(make_jwt("pp-user-1"), "Utama")
        self.server.files_pages[("dir-show", "")] = (
            200,
            {
                "files": [
                    {"id": "dir-s1", "kind": "drive#folder", "name": "Season 01", "size": "0"},
                    {"id": "dir-empty", "kind": "drive#folder", "name": "EmptySub", "size": "0"},
                    {"id": "f-pending", "kind": "drive#file", "name": "NotReady.mkv", "size": "99", "phase": "PHASE_TYPE_RUNNING"},
                    {"id": "f-trash", "kind": "drive#file", "name": "Trash.mkv", "size": "99", "trashed": True},
                ]
            },
        )
        self.server.files_pages[("dir-s1", "")] = (
            200,
            {
                "files": [
                    {"id": "f-ep1", "kind": "drive#file", "name": "Ep01.mkv", "size": "2048", "phase": "PHASE_TYPE_COMPLETE"},
                    {"id": "dir-show", "kind": "drive#folder", "name": "LoopBack", "size": "0"},
                    {"id": "dir-evil", "kind": "drive#folder", "name": "../../Extras", "size": "0"},
                ]
            },
        )
        self.server.files_pages[("dir-evil", "")] = (
            200,
            {
                "files": [
                    {"id": "f-bonus", "kind": "drive#file", "name": "Bonus.mp4", "size": "512", "phase": "PHASE_TYPE_COMPLETE"},
                ]
            },
        )
        self.server.files_pages[("dir-empty", "")] = (200, {"files": []})

        manifest = self.service.build_download_manifest(
            "pp-user-1",
            [
                {"id": "dir-show", "kind": "drive#folder", "name": "Show Name", "size": 0},
                {"id": "f-root", "kind": "drive#file", "name": "README.txt", "size": 10},
            ],
        )
        self.assertEqual(manifest["empty_dirs"], ["Show Name/EmptySub"])
        by_id = {item["file_id"]: item for item in manifest["items"]}
        self.assertEqual(set(by_id), {"f-ep1", "f-bonus", "f-root"})
        self.assertEqual(by_id["f-ep1"]["relative_dir"], "Show Name/Season 01")
        self.assertEqual(by_id["f-root"]["relative_dir"], "")
        self.assertNotIn("..", by_id["f-bonus"]["relative_dir"])
        self.assertTrue(by_id["f-bonus"]["relative_dir"].startswith("Show Name/Season 01/"))


if __name__ == "__main__":
    unittest.main()
