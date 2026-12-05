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


if __name__ == "__main__":
    unittest.main()
