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

    def test_create_folder_and_rename_entry_validate_name_and_scope(self):
        # Read-only account cannot create folder or rename
        self.service.add_account(make_jwt("pp-ro", scope="files:read"), "ReadOnly")
        self.server.requests.clear()
        with self.assertRaises(DomainError) as ro_create:
            self.service.create_folder("pp-ro", "", "Baru")
        self.assertEqual(ro_create.exception.code, "PIKPAK_SCOPE_INSUFFICIENT")
        self.assertEqual(ro_create.exception.status_code, 403)
        with self.assertRaises(DomainError) as ro_rename:
            self.service.rename_entry("pp-ro", "f1", "Baru.mkv")
        self.assertEqual(ro_rename.exception.code, "PIKPAK_SCOPE_INSUFFICIENT")
        self.assertEqual(ro_rename.exception.status_code, 403)
        self.assertEqual(self.server.requests, [])

        # Account with files:write succeeds
        self.service.add_account(
            make_jwt("pp-rw", scope="files:read files:write"), "Write"
        )
        self.server.requests.clear()
        self.server.create_folder_response = (
            200,
            {
                "file": {
                    "id": "dir-created",
                    "kind": "drive#folder",
                    "name": "Koleksi Baru",
                    "parent_id": "dir-parent",
                    "size": "0",
                    "phase": "PHASE_TYPE_COMPLETE",
                }
            },
        )
        created = self.service.create_folder("pp-rw", "dir-parent", "  Koleksi Baru  ")
        self.assertEqual(created["id"], "dir-created")
        self.assertEqual(created["kind"], "drive#folder")
        self.assertEqual(created["name"], "Koleksi Baru")
        self.assertEqual(created["parent_id"], "dir-parent")
        create_req = self.server.requests[-1]
        self.assertEqual(create_req["method"], "POST")
        self.assertEqual(create_req["path"], "/drive/v1/files")
        self.assertEqual(
            create_req["body"],
            {"kind": "drive#folder", "name": "Koleksi Baru", "parent_id": "dir-parent"},
        )

        # Invalid names rejected locally without network calls
        self.server.requests.clear()
        for bad_name in ("", "   ", "a/b", "a\\b", ".", ".."):
            with self.assertRaises(DomainError) as bad:
                self.service.create_folder("pp-rw", "", bad_name)
            self.assertEqual(bad.exception.code, "PIKPAK_NAME_INVALID")
            self.assertEqual(bad.exception.status_code, 422)
        self.assertEqual(self.server.requests, [])

        # Rename sends PATCH /drive/v1/files/{id}
        renamed = self.service.rename_entry("pp-rw", "f1", "Episode 02.mkv")
        self.assertEqual(renamed["id"], "f1")
        self.assertEqual(renamed["name"], "Episode 02.mkv")
        patch_req = self.server.requests[-1]
        self.assertEqual(patch_req["method"], "PATCH")
        self.assertEqual(patch_req["path"], "/drive/v1/files/f1")
        self.assertEqual(patch_req["body"], {"name": "Episode 02.mkv"})

    def test_move_and_trash_entries_poll_async_tasks_and_enforce_scopes(self):
        self.service.task_wait_timeout = 0.05
        self.service.task_poll_interval = 0.01

        # files:write allows move, but NOT trash (requires files:manage)
        self.service.add_account(
            make_jwt("pp-rw", scope="files:read files:write"), "Write"
        )
        self.server.requests.clear()
        with self.assertRaises(DomainError) as no_trash:
            self.service.trash_entries("pp-rw", ["f1"])
        self.assertEqual(no_trash.exception.code, "PIKPAK_SCOPE_INSUFFICIENT")
        self.assertEqual(no_trash.exception.status_code, 403)

        # Cannot move a folder into itself
        with self.assertRaises(DomainError) as self_move:
            self.service.move_entries("pp-rw", ["dir-1", "f1"], "dir-1")
        self.assertEqual(self_move.exception.code, "PIKPAK_MOVE_INVALID")
        self.assertEqual(self_move.exception.status_code, 422)

        # Move polls task until PHASE_TYPE_COMPLETE
        self.server.move_response = (200, {"task_id": "t-move-ok"})
        self.server.task_responses["t-move-ok"] = [
            (200, {"id": "t-move-ok", "phase": "PHASE_TYPE_RUNNING"}),
            (200, {"id": "t-move-ok", "phase": "PHASE_TYPE_COMPLETE"}),
        ]
        moved = self.service.move_entries("pp-rw", ["f1", "f2"], "root")
        self.assertEqual(moved["status"], "complete")
        self.assertEqual(moved["task_id"], "t-move-ok")
        self.assertEqual(moved["parent_id"], "")
        move_reqs = [r for r in self.server.requests if r["path"] == "/drive/v1/files:batchMove"]
        self.assertEqual(len(move_reqs), 1)
        self.assertEqual(move_reqs[0]["body"], {"ids": ["f1", "f2"], "to": {"parent_id": ""}})

        # files:manage allows trash; timeout returns pending without error
        self.service.add_account(
            make_jwt("pp-mgr", scope="files:read files:write files:manage"), "Mgr"
        )
        self.server.trash_response = (200, {"task_id": "t-trash-slow"})
        self.server.task_responses["t-trash-slow"] = (
            200,
            {"id": "t-trash-slow", "phase": "PHASE_TYPE_RUNNING"},
        )
        trashed = self.service.trash_entries("pp-mgr", ["f1"])
        self.assertEqual(trashed["status"], "pending")
        self.assertEqual(trashed["task_id"], "t-trash-slow")
        self.assertEqual(trashed["ids"], ["f1"])

        # Upstream 403 on mutation does NOT mark account needs_new_token
        self.server.trash_response = (403, {"error": "permission_denied", "error_description": "Forbidden"})
        with self.assertRaises(DomainError) as forbidden:
            self.service.trash_entries("pp-mgr", ["f1"])
        self.assertEqual(forbidden.exception.code, "PIKPAK_FORBIDDEN")
        self.assertEqual(forbidden.exception.status_code, 403)
        mgr = next(a for a in self.service.list_accounts() if a["id"] == "pp-mgr")
        self.assertEqual(mgr["status"], "valid")

    def test_inspect_share_parses_urls_handles_passcode_and_browses_anonymously(self):
        # Invalid share URLs rejected without network calls
        self.server.requests.clear()
        for bad_url in (
            "",
            "http://mypikpak.com/s/ABC123",
            "https://evil.example/s/ABC123",
            "https://mypikpak.com/drive/all",
            "https://mypikpak.com/s/bad id!",
        ):
            with self.assertRaises(DomainError) as bad:
                self.service.inspect_share(bad_url)
            self.assertEqual(bad.exception.code, "PIKPAK_SHARE_URL_INVALID")
            self.assertEqual(bad.exception.status_code, 422)
        self.assertEqual(self.server.requests, [])

        # Share requiring passcode returns structured needs_pass_code=True
        self.server.share_pages[("SH_LOCKED", "", "")] = (
            200,
            {
                "share_id": "SH_LOCKED",
                "share_status": "PASS_CODE_EMPTY",
                "share_status_text": "Passcode required",
                "title": "Arsip Rahasia",
                "files": [],
            },
        )
        locked = self.service.inspect_share("https://mypikpak.com/s/SH_LOCKED")
        self.assertTrue(locked["needs_pass_code"])
        self.assertEqual(locked["status"], "PASS_CODE_EMPTY")
        self.assertEqual(locked["items"], [])
        self.assertEqual(self.server.requests[-1]["authorization"], "")

        # Share with extra path segment & pagination works anonymously
        self.server.requests.clear()
        self.server.share_pages[("SH_OK", "", "")] = (
            200,
            {
                "share_id": "SH_OK",
                "share_status": "OK",
                "title": "Koleksi Share",
                "user_info": {"nickname": "Uploader"},
                "file_num": "2",
                "pass_code_token": "pct-123",
                "next_page_token": "sp-2",
                "files": [
                    {
                        "id": "sf-dir",
                        "kind": "drive#folder",
                        "name": "Folder Share",
                        "size": "0",
                        "params": {"total_size": "120748604", "total_count": "13"},
                        "modified_time": "2026-12-05T10:00:00Z",
                    }
                ],
            },
        )
        self.server.share_pages[("SH_OK", "", "sp-2")] = (
            200,
            {
                "share_id": "SH_OK",
                "share_status": "OK",
                "pass_code_token": "pct-123",
                "next_page_token": "",
                "files": [
                    {
                        "id": "sf-file",
                        "kind": "drive#file",
                        "name": "Clip.mp4",
                        "size": "4096",
                        "modified_time": "2026-12-06T10:00:00Z",
                    }
                ],
            },
        )
        inspected = self.service.inspect_share(
            "https://www.mypikpak.com/s/SH_OK/ExtraSeg_VP-?pass_code=9999"
        )
        self.assertFalse(inspected["needs_pass_code"])
        self.assertEqual(inspected["share_id"], "SH_OK")
        self.assertEqual(inspected["title"], "Koleksi Share")
        self.assertEqual(inspected["owner"], "Uploader")
        self.assertEqual(inspected["pass_code_token"], "pct-123")
        self.assertEqual([i["id"] for i in inspected["items"]], ["sf-dir", "sf-file"])
        self.assertEqual(inspected["items"][0]["size"], 120748604)
        self.assertEqual(inspected["items"][0]["total_count"], 13)
        fallback_entry = self.service._normalize_entry(
            {"id": "d-fb", "kind": "drive#folder", "name": "FB", "size": "512", "params": {"total_size": "0"}}
        )
        self.assertEqual(fallback_entry["size"], 512)
        self.assertEqual(self.server.requests[0]["path"], "/drive/v1/share")
        self.assertEqual(self.server.requests[0]["authorization"], "")
        self.assertEqual(self.server.requests[0]["query"]["pass_code"], "9999")

        # Subfolder browse calls /drive/v1/share/detail anonymously with pass_code_token
        self.server.share_pages[("SH_OK", "sf-dir", "")] = (
            200,
            {
                "share_id": "SH_OK",
                "share_status": "OK",
                "pass_code_token": "pct-123",
                "files": [
                    {"id": "sf-nested", "kind": "drive#file", "name": "Nested.mkv", "size": "512"}
                ],
            },
        )
        sub = self.service.inspect_share(
            "https://mypikpak.com/s/SH_OK",
            parent_id="sf-dir",
            pass_code_token="pct-123",
        )
        self.assertEqual(sub["parent_id"], "sf-dir")
        self.assertEqual([i["id"] for i in sub["items"]], ["sf-nested"])
        self.assertEqual(self.server.requests[-1]["path"], "/drive/v1/share/detail")
        self.assertEqual(self.server.requests[-1]["authorization"], "")

        # Expired share raises 404 PIKPAK_SHARE_UNAVAILABLE
        self.server.share_pages[("SH_DEAD", "", "")] = (
            200,
            {"share_id": "SH_DEAD", "share_status": "DELETED", "share_status_text": "Link dihapus"},
        )
        with self.assertRaises(DomainError) as dead:
            self.service.inspect_share("https://mypikpak.com/s/SH_DEAD")
        self.assertEqual(dead.exception.code, "PIKPAK_SHARE_UNAVAILABLE")
        self.assertEqual(dead.exception.status_code, 404)

    def test_import_share_enforces_scope_and_handles_sync_and_async_restore(self):
        self.service.task_wait_timeout = 0.05
        self.service.task_poll_interval = 0.01

        self.service.add_account(make_jwt("pp-ro", scope="files:read"), "RO")
        with self.assertRaises(DomainError) as ro:
            self.service.import_share(
                "pp-ro",
                share_id="SH_OK",
                pass_code_token="pct-123",
                file_ids=["sf-file"],
                parent_id="",
            )
        self.assertEqual(ro.exception.code, "PIKPAK_SCOPE_INSUFFICIENT")
        self.assertEqual(ro.exception.status_code, 403)

        self.service.add_account(
            make_jwt("pp-full", scope="files:read files:write files:manage share"), "Full"
        )
        self.server.requests.clear()
        self.server.share_restore_response = (
            200,
            {
                "restore_status": "RESTORE_COMPLETE",
                "share_status": "OK",
                "file_id": "dir-dest",
                "restore_task_id": "",
            },
        )
        res = self.service.import_share(
            "pp-full",
            share_id="SH_OK",
            pass_code_token="pct-123",
            file_ids=["sf-dir", "sf-file"],
            parent_id="dir-dest",
        )
        self.assertEqual(res["status"], "complete")
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["parent_id"], "dir-dest")
        req = self.server.requests[-1]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["path"], "/drive/v1/share/restore")
        self.assertTrue(req["authorization"].startswith("Bearer "))
        self.assertEqual(req["body"]["share_id"], "SH_OK")
        self.assertEqual(req["body"]["parent_id"], "dir-dest")
        self.assertEqual(req["body"]["file_ids"], ["sf-dir", "sf-file"])
        self.assertTrue(req["body"]["specify_parent_id"])

        # Async restore polls restore_task_id
        self.server.share_restore_response = (
            200,
            {
                "restore_status": "RESTORE_START",
                "share_status": "OK",
                "file_id": "",
                "restore_task_id": "t-restore-1",
            },
        )
        self.server.task_responses["t-restore-1"] = [
            (200, {"id": "t-restore-1", "phase": "PHASE_TYPE_RUNNING"}),
            (200, {"id": "t-restore-1", "phase": "PHASE_TYPE_COMPLETE"}),
        ]
        res2 = self.service.import_share(
            "pp-full",
            share_id="SH_OK",
            pass_code_token="pct-123",
            file_ids=["sf-file"],
            parent_id="root",
        )
        self.assertEqual(res2["status"], "complete")
        self.assertEqual(res2["task_id"], "t-restore-1")
        self.assertEqual(res2["parent_id"], "")

    def test_manage_scope_staging_folder_bottom_up_manifest_and_conditional_empty_trash(self):
        self.service.add_account(make_jwt("pp-rw", scope="files:read files:write"), "RWOnly")
        with self.assertRaises(DomainError) as denied:
            self.service.require_manage_scope("pp-rw", action_label="hapus otomatis")
        self.assertEqual(denied.exception.code, "PIKPAK_SCOPE_INSUFFICIENT")
        self.assertEqual(denied.exception.status_code, 403)

        self.service.add_account(make_jwt("pp-mgr", scope="files:read files:write files:manage"), "Mgr")
        self.service.require_manage_scope("pp-mgr", action_label="hapus otomatis")

        # 1) ensure_import_staging_folder creates _tme3bot_import then imp-<batch[:12]>
        self.server.files_pages[("", "")] = (200, {"files": []})
        self.server.create_folder_by_key[("", "_tme3bot_import")] = (
            200,
            {"file": {"id": "stg-root", "kind": "drive#folder", "name": "_tme3bot_import", "parent_id": "", "size": "0"}},
        )
        self.server.create_folder_by_key[("stg-root", "imp-abcdef123456")] = (
            200,
            {"file": {"id": "stg-batch", "kind": "drive#folder", "name": "imp-abcdef123456", "parent_id": "stg-root", "size": "0"}},
        )
        staging1 = self.service.ensure_import_staging_folder("pp-mgr", "abcdef1234567890")
        self.assertEqual(staging1["id"], "stg-batch")
        self.assertEqual(staging1["parent_id"], "stg-root")

        # When _tme3bot_import already exists at root, reuse it without recreating
        self.server.files_pages[("", "")] = (
            200,
            {"files": [{"id": "stg-root", "kind": "drive#folder", "name": "_tme3bot_import", "parent_id": "", "size": "0"}]},
        )
        self.server.create_folder_by_key[("stg-root", "imp-999988887777")] = (
            200,
            {"file": {"id": "stg-batch-2", "kind": "drive#folder", "name": "imp-999988887777", "parent_id": "stg-root", "size": "0"}},
        )
        self.server.requests.clear()
        staging2 = self.service.ensure_import_staging_folder("pp-mgr", "9999888877776666")
        self.assertEqual(staging2["id"], "stg-batch-2")
        create_reqs = [r for r in self.server.requests if r["method"] == "POST" and r["path"] == "/drive/v1/files"]
        self.assertEqual(len(create_reqs), 1)
        self.assertEqual(create_reqs[0]["body"]["parent_id"], "stg-root")

        # 2) build_download_manifest collects folder_ids_bottom_up (deepest first, parents last)
        self.server.files_pages[("dir-top", "")] = (
            200,
            {
                "files": [
                    {"id": "dir-child", "kind": "drive#folder", "name": "Child", "size": "0"},
                    {"id": "dir-empty", "kind": "drive#folder", "name": "Empty", "size": "0"},
                ]
            },
        )
        self.server.files_pages[("dir-child", "")] = (
            200,
            {"files": [{"id": "f-deep", "kind": "drive#file", "name": "Deep.mp4", "size": "123", "phase": "PHASE_TYPE_COMPLETE"}]},
        )
        self.server.files_pages[("dir-empty", "")] = (200, {"files": []})
        manifest = self.service.build_download_manifest(
            "pp-mgr",
            [{"id": "dir-top", "kind": "drive#folder", "name": "Top"}],
        )
        self.assertEqual(manifest["folder_ids_bottom_up"], ["dir-child", "dir-empty", "dir-top"])

        # 3) trash_entries(ignore_missing=True) handles 404 idempotently
        self.server.trash_by_first_id["gone-1"] = (404, {"error": "file_not_found"})
        gone_res = self.service.trash_entries("pp-mgr", ["gone-1"], ignore_missing=True)
        self.assertEqual(gone_res["status"], "complete")

        # 4) trash_entries_if_empty checks bottom-up and protects non-empty folders
        self.server.files_pages[("dir-child", "")] = (200, {"files": []})
        self.server.files_pages[("dir-empty", "")] = (
            200,
            {"files": [{"id": "f-new", "kind": "drive#file", "name": "NewArrival.mp4", "size": "99", "phase": "PHASE_TYPE_RUNNING"}]},
        )
        # dir-top still lists dir-empty inside it
        self.server.files_pages[("dir-top", "")] = (
            200,
            {"files": [{"id": "dir-empty", "kind": "drive#folder", "name": "Empty", "size": "0"}]},
        )
        self.server.requests.clear()
        empty_res = self.service.trash_entries_if_empty("pp-mgr", ["dir-child", "dir-empty", "dir-top"])
        self.assertEqual(empty_res["trashed_ids"], ["dir-child"])
        self.assertEqual(empty_res["skipped_non_empty_ids"], ["dir-empty", "dir-top"])
        trash_reqs = [r for r in self.server.requests if r["path"] == "/drive/v1/files:batchTrash"]
        self.assertEqual(len(trash_reqs), 1)
        self.assertEqual(trash_reqs[0]["body"]["ids"], ["dir-child"])


if __name__ == "__main__":
    unittest.main()
