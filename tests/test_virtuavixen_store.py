from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tme3bot.infrastructure.virtuavixen_store import (
    MAX_VIRTUAVIXEN_COOKIE_BYTES,
    SqliteVirtuaVixenSessionStore,
    normalize_virtuavixen_cookie,
)


class VirtuaVixenCookieNormalizationTests(unittest.TestCase):
    def test_strips_whitespace_and_optional_cookie_prefix(self) -> None:
        self.assertEqual(
            normalize_virtuavixen_cookie("  session=abc; cf=123  "),
            "session=abc; cf=123",
        )
        self.assertEqual(
            normalize_virtuavixen_cookie("Cookie: session=abc; cf=123"),
            "session=abc; cf=123",
        )
        self.assertEqual(
            normalize_virtuavixen_cookie("  cOoKiE:   session=abc  "),
            "session=abc",
        )

    def test_rejects_empty_and_non_string(self) -> None:
        for bad in (None, 123, "", "   ", "Cookie:", "Cookie:   "):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_virtuavixen_cookie(bad)

    def test_rejects_cr_and_lf(self) -> None:
        for bad in ("a=1\nb=2", "a=1\rb=2", "a=1\r\nX-Inject: 1", "a=1\n"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_virtuavixen_cookie(bad)

    def test_enforces_16kib_limit(self) -> None:
        exact = "a=" + "x" * (MAX_VIRTUAVIXEN_COOKIE_BYTES - 2)
        self.assertEqual(normalize_virtuavixen_cookie(exact), exact)
        too_large = "a=" + "x" * (MAX_VIRTUAVIXEN_COOKIE_BYTES - 1)
        with self.assertRaises(ValueError):
            normalize_virtuavixen_cookie(too_large)


class SqliteVirtuaVixenSessionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.db_path = self.root / "storage.sqlite3"
        self.key_path = self.root / "virtuavixen" / "virtuavixen.key"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_roundtrip_encrypted_at_rest_status_and_delete(self) -> None:
        store = SqliteVirtuaVixenSessionStore(self.db_path, self.key_path)
        self.assertEqual(store.status(), {"configured": False, "needs_replacement": False})
        self.assertIsNone(store.get_cookie())

        store.save("Cookie: vv_auth=super_secret_token_999; cf_clearance=xyz")
        self.assertEqual(
            store.get_cookie(),
            "vv_auth=super_secret_token_999; cf_clearance=xyz",
        )
        self.assertEqual(store.status(), {"configured": True, "needs_replacement": False})

        raw_db = self.db_path.read_bytes()
        self.assertNotIn(b"super_secret_token_999", raw_db)
        self.assertNotIn(b"cf_clearance", raw_db)

        store.mark_needs_replacement()
        self.assertEqual(store.status(), {"configured": True, "needs_replacement": True})

        store.save("vv_auth=rotated_token_111")
        self.assertEqual(store.status(), {"configured": True, "needs_replacement": False})
        self.assertEqual(store.get_cookie(), "vv_auth=rotated_token_111")

        store.delete()
        self.assertEqual(store.status(), {"configured": False, "needs_replacement": False})
        self.assertIsNone(store.get_cookie())

    def test_require_existing_key_when_encrypted_session_exists(self) -> None:
        store = SqliteVirtuaVixenSessionStore(self.db_path, self.key_path)
        store.save("vv_auth=persist_check_token")
        self.key_path.unlink()
        with self.assertRaises(RuntimeError):
            SqliteVirtuaVixenSessionStore(self.db_path, self.key_path)


class _FakeApp:
    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], object] = {}

    def _register(self, method: str, path: str):
        def decorator(fn):
            self.routes[(method, path)] = fn
            return fn

        return decorator

    def get(self, path: str, **_kwargs):
        return self._register("GET", path)

    def post(self, path: str, **_kwargs):
        return self._register("POST", path)

    def put(self, path: str, **_kwargs):
        return self._register("PUT", path)

    def patch(self, path: str, **_kwargs):
        return self._register("PATCH", path)

    def delete(self, path: str, **_kwargs):
        return self._register("DELETE", path)


class VirtuaVixenGatewayRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        from tme3bot.api.routes.workers import register_workers

        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = SqliteVirtuaVixenSessionStore(
            self.root / "storage.sqlite3",
            self.root / "virtuavixen" / "virtuavixen.key",
        )
        self.dispatched: list[tuple[str, tuple]] = []

        class FakeDispatcher:
            def __init__(self, calls: list[tuple[str, tuple]]) -> None:
                self._calls = calls

            def aria2_links_preview(self, worker: str, body: dict) -> dict:
                self._calls.append(("preview", (worker, body)))
                return {"items": []}

            def aria2_links_enqueue(self, worker: str, body: dict) -> dict:
                self._calls.append(("enqueue", (worker, body)))
                return {"items": []}

            def aria2_link_task_control(self, worker: str, gid: str, action: str, payload: dict) -> dict:
                self._calls.append(("control", (worker, gid, action, payload)))
                return {"gid": gid, "status": "waiting"}

        class FakeRegistry:
            def list(self) -> dict:
                return {"local": {"name": "local", "enabled": True}}

            def get(self, name: str) -> dict | None:
                return {"name": "local", "enabled": True} if name == "local" else None

            def resolve_name(self, name: str) -> str:
                return name

        self.actor = SimpleNamespace(telegram_user_id=1, profile="default")
        self.context = SimpleNamespace(
            config=SimpleNamespace(gateway_mode="full"),
            worker_registry=FakeRegistry(),
            worker_dispatcher=FakeDispatcher(self.dispatched),
            virtuavixen_session_store=self.store,
        )
        self.app = _FakeApp()
        register_workers(self.app, self.context, current_actor=lambda: self.actor)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_session_crud_and_auto_injection(self) -> None:
        from tme3bot.domain.models import DomainError

        get_session = self.app.routes[("GET", "/api/v1/aria2/links/virtuavixen/session")]
        put_session = self.app.routes[("PUT", "/api/v1/aria2/links/virtuavixen/session")]
        del_session = self.app.routes[("DELETE", "/api/v1/aria2/links/virtuavixen/session")]
        preview = self.app.routes[("POST", "/api/v1/workers/{name}/aria2/links/preview")]
        enqueue = self.app.routes[("POST", "/api/v1/workers/{name}/aria2/links/enqueue")]
        control = self.app.routes[("POST", "/api/v1/workers/{name}/aria2/links/tasks/{gid}/{action}")]

        self.assertEqual(get_session(actor=self.actor), {"configured": False, "needs_replacement": False})

        with self.assertRaises(DomainError) as bad_ctx:
            put_session({"cookie": "bad\ncookie"}, actor=self.actor)
        self.assertEqual(bad_ctx.exception.status_code, 422)
        self.assertEqual(bad_ctx.exception.code, "VIRTUAVIXEN_COOKIE_INVALID")

        saved = put_session({"cookie": "Cookie: vv_saved=top_secret_vv"}, actor=self.actor)
        self.assertEqual(saved, {"configured": True, "needs_replacement": False})
        self.assertEqual(get_session(actor=self.actor), {"configured": True, "needs_replacement": False})

        # VirtuaVixen preview auto-injects saved cookie without mutating caller dict
        preview_body = {"sources": ["https://virtuavixen.com/roni-1/"]}
        preview("local", preview_body, actor=self.actor)
        self.assertNotIn("optional_cookie", preview_body)
        self.assertEqual(self.dispatched[-1][0], "preview")
        self.assertEqual(self.dispatched[-1][1][1]["optional_cookie"], "vv_saved=top_secret_vv")

        # Explicit optional_cookie overrides saved cookie
        preview(
            "local",
            {"sources": ["https://www.virtuavixen.com/roni-1/"], "optional_cookie": "vv_explicit=1"},
            actor=self.actor,
        )
        self.assertEqual(self.dispatched[-1][1][1]["optional_cookie"], "vv_explicit=1")

        # Non-VirtuaVixen, spoofed-host, non-HTTP scheme, and explicit non-VirtuaVixen resolver
        # requests must NEVER receive the saved cookie
        for bad_body in (
            {"sources": ["https://bunkr.cr/a/example"]},
            {"sources": ["https://evil-virtuavixen.com/a"]},
            {"sources": ["https://virtuavixen.com.evil.com/a"]},
            {"sources": ["https://virtuavixen.com@evil.com/a"]},
            {"sources": ["ftp://virtuavixen.com/a"]},
            {"sources": ["https://virtuavixen.com/wp-content/a.jpg"], "resolver": "direct"},
        ):
            preview("local", bad_body, actor=self.actor)
            self.assertNotIn("optional_cookie", self.dispatched[-1][1][1], bad_body)

        # VirtuaVixen enqueue auto-injects via resolver="virtuavixen"
        enqueue_body = {"sources": ["https://example.com/item"], "resolver": "virtuavixen"}
        enqueue("local", enqueue_body, actor=self.actor)
        self.assertNotIn("optional_cookie", enqueue_body)
        self.assertEqual(self.dispatched[-1][1][1]["optional_cookie"], "vv_saved=top_secret_vv")

        # vv-* resume and retry auto-inject; non-vv gid and pause do not
        ctrl_body: dict = {}
        control("local", "vv-abcdef012345", "resume", ctrl_body, actor=self.actor)
        self.assertNotIn("optional_cookie", ctrl_body)
        self.assertEqual(self.dispatched[-1][1][3]["optional_cookie"], "vv_saved=top_secret_vv")

        control("local", "vv-abcdef012345", "retry", {}, actor=self.actor)
        self.assertEqual(self.dispatched[-1][1][3]["optional_cookie"], "vv_saved=top_secret_vv")

        control("local", "vv-abcdef012345", "pause", {}, actor=self.actor)
        self.assertNotIn("optional_cookie", self.dispatched[-1][1][3])

        control("local", "0123456789abcdef", "retry", {}, actor=self.actor)
        self.assertNotIn("optional_cookie", self.dispatched[-1][1][3])

        # Delete session clears it
        self.assertEqual(del_session(actor=self.actor), {"configured": False, "needs_replacement": False})
        self.assertEqual(get_session(actor=self.actor), {"configured": False, "needs_replacement": False})

    def test_session_routes_when_store_unavailable(self) -> None:
        from tme3bot.domain.models import DomainError

        self.context.virtuavixen_session_store = None
        get_session = self.app.routes[("GET", "/api/v1/aria2/links/virtuavixen/session")]
        put_session = self.app.routes[("PUT", "/api/v1/aria2/links/virtuavixen/session")]
        del_session = self.app.routes[("DELETE", "/api/v1/aria2/links/virtuavixen/session")]

        self.assertEqual(get_session(actor=self.actor), {"configured": False, "needs_replacement": False})
        with self.assertRaises(DomainError) as err_ctx:
            put_session({"cookie": "vv_saved=1"}, actor=self.actor)
        self.assertEqual(err_ctx.exception.status_code, 503)
        self.assertEqual(del_session(actor=self.actor), {"configured": False, "needs_replacement": False})


if __name__ == "__main__":
    unittest.main()
