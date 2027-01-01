from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from tme3bot.worker.aria2_bunkr import (
    Aria2BunkrLinks,
    BunkrFile,
    BunkrLinkError,
    BunkrResolver,
    BunkrTaskStore,
    SliceDriveResolver,
    UCDriveResolver,
    VidoyEmbedResolver,
    redact_aria2_response,
)
from tme3bot.worker.slicedrive_embed import SliceDriveError
from tme3bot.worker.ucdrive_embed import UCDriveError
from tme3bot.worker.vidoy_embed import VidoyEmbedError


class FakeResolver:
    def __init__(self):
        self.size = 100
        self.ranges = True
        self.etag = '"stable-file-v1"'
        self.last_modified = ""
        self.fail_resolve = False
        self.direct = "https://cdn.example.invalid/file?token=secret"

    @staticmethod
    def normalize_source(source):
        return str(source).split("?", 1)[0]

    def preview(self, source):
        if "/a/" in source:
            return {
                "kind": "album",
                "title": "Album Test",
                "files": [
                    {"item_id": "one", "source_url": "https://bunkr.cr/f/one", "file_name": "one.bin", "thumbnail_url": "https://img.invalid/one.jpg"},
                    {"item_id": "two", "source_url": "https://bunkr.cr/f/two", "file_name": "two.bin", "thumbnail_url": ""},
                ],
            }
        return {
            "kind": "file",
            "title": "single.bin",
            "files": [{"item_id": "single", "source_url": source, "file_name": "single.bin", "thumbnail_url": ""}],
        }

    def resolve_file(self, source, item_id=None):
        if self.fail_resolve:
            raise RuntimeError("temporary resolver failure")
        identifier = item_id or "single"
        return BunkrFile(identifier, source, f"{identifier}.bin", direct_url=self.direct)

    def probe(self, _url):
        return self.size, self.ranges

    def probe_metadata(self, _url):
        return SimpleNamespace(
            size=self.size,
            range_supported=self.ranges,
            etag=self.etag,
            last_modified=self.last_modified,
        )


class FakeRpc:
    def __init__(self):
        self.calls = []
        self.gids = iter([f"{value:016x}" for value in range(1, 20)])
        self.status = {}
        self.uris = {}
        self.change_uri_result = [1, 1]

    def __call__(self, method, *params):
        self.calls.append((method, params))
        if method == "addUri":
            gid = next(self.gids)
            options = params[1] if len(params) > 1 else {}
            self.status[gid] = {
                "gid": gid,
                "status": "paused" if options.get("pause") == "true" else "waiting",
                "completedLength": "0",
                "totalLength": "100",
            }
            self.uris[gid] = [{"uri": "https://cdn.invalid/old?token=secret", "status": "used"}]
            return gid
        if method == "tellStatus":
            return dict(self.status.get(params[0], {}))
        if method == "getUris":
            return list(self.uris.get(params[0], []))
        if method in {"pause", "forcePause"}:
            self.status[params[0]]["status"] = "paused"
            return params[0]
        if method == "unpause":
            self.status[params[0]]["status"] = "active"
            return params[0]
        if method == "changeOption":
            return "OK"
        if method == "changeUri":
            return self.change_uri_result
        if method == "tellActive":
            return [dict(item) for item in self.status.values() if item.get("status") == "active"]
        if method == "tellWaiting":
            return [dict(item) for item in self.status.values() if item.get("status") == "waiting"]
        if method == "tellStopped":
            return []
        return "OK"


class FakeRecoveryEvents:
    def __init__(self, gids):
        self.gids = list(gids)
        self.consumed = []

    def read(self):
        return {"error_event_gids": list(self.gids)}

    def consume_error_events(self, gids):
        self.consumed.extend(gids)
        consumed = set(gids)
        self.gids = [gid for gid in self.gids if gid not in consumed]


class Aria2BunkrLinksTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.rpc = FakeRpc()
        self.resolver = FakeResolver()
        self.links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=self.resolver,
            tor_ready=lambda: True,
            tor_proxy_url=lambda: "http://aria2:test-proxy-token@tts-1:8118",
            clock=lambda: 1000.0,
        )

    def tearDown(self):
        self.temporary.cleanup()

    def test_preview_mixed_batch_returns_album_items_without_signed_urls(self):
        result = self.links.preview({"sources": [
            "https://example.invalid/direct.zip",
            "https://bunkr.cr/a/album?token=source-secret",
        ]})
        self.assertEqual([item["kind"] for item in result["items"]], ["direct", "album"])
        self.assertEqual(result["items"][1]["files"][0]["file_name"], "one.bin")
        self.assertNotIn("source-secret", repr(result))
        self.assertNotIn("cdn.example.invalid", repr(result))

    def test_existing_task_database_adds_validator_columns_in_place(self):
        path = self.root / "database" / "legacy-aria2-link-tasks.sqlite3"
        path.parent.mkdir(exist_ok=True)
        with sqlite3.connect(path) as connection:
            connection.execute(
                """CREATE TABLE aria2_link_tasks (
                    task_key TEXT PRIMARY KEY,
                    gid TEXT UNIQUE,
                    kind TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    album_name TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    route TEXT NOT NULL,
                    expected_size INTEGER,
                    range_supported INTEGER NOT NULL DEFAULT 0,
                    source_scheme TEXT NOT NULL DEFAULT 'https',
                    source_port INTEGER NOT NULL DEFAULT 443,
                    status TEXT NOT NULL,
                    reason_code TEXT NOT NULL DEFAULT '',
                    refresh_attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                )"""
            )

        store = BunkrTaskStore(path)
        store.reserve({
            "kind": "bunkr",
            "source_url": "https://bunkr.cr/f/one",
            "item_id": "one",
            "album_name": "",
            "file_name": "one.bin",
            "destination": str(self.workspace / "one.bin"),
            "route": "non",
            "expected_size": 100,
            "range_supported": True,
            "source_scheme": "https",
            "source_port": 443,
            "expected_etag": '"stable-file-v1"',
            "expected_last_modified": "Tue, 12 Nov 2024 10:00:00 GMT",
        }, destination_exists=False)

        row = store.tasks()[0]
        self.assertEqual(row["expected_etag"], '"stable-file-v1"')
        self.assertEqual(row["expected_last_modified"], "Tue, 12 Nov 2024 10:00:00 GMT")

    def test_album_enqueue_creates_one_task_per_selected_file_in_album_folder(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/a/album"],
            "selections": {"0": ["one", "two"]},
            "directory": str(self.workspace),
            "route": "non",
        })
        self.assertEqual([item["status"] for item in result["items"]], ["queued", "queued"])
        self.assertEqual(len([call for call in self.rpc.calls if call[0] == "addUri"]), 2)
        rows = self.links.store.tasks()
        self.assertEqual({Path(row["destination"]).parent.name for row in rows}, {"Album Test"})
        self.assertTrue(all("token=secret" not in row["source_url"] for row in rows))

    def test_explicit_empty_album_selection_does_not_enqueue_default_all(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/a/album"],
            "selections": {"0": []},
            "directory": str(self.workspace),
            "route": "non",
        })
        self.assertEqual(result["items"], [
            {"source_index": 0, "status": "skipped", "reason_code": "NO_ITEMS_SELECTED"}
        ])
        self.assertFalse(any(call[0] == "addUri" for call in self.rpc.calls))

    def test_filename_conflict_skips_that_item_without_overwrite(self):
        album = self.workspace / "Album Test"
        album.mkdir()
        (album / "one.bin").write_bytes(b"existing")
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/a/album"],
            "selections": {"0": ["one", "two"]},
            "directory": str(self.workspace),
            "route": "non",
        })
        self.assertEqual([item["reason_code"] for item in result["items"]], ["FILE_CONFLICT", ""])
        self.assertEqual(len([call for call in self.rpc.calls if call[0] == "addUri"]), 1)
        self.assertEqual((album / "one.bin").read_bytes(), b"existing")

    def test_album_folder_symlink_cannot_escape_workspace(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.workspace / "Album Test").symlink_to(outside, target_is_directory=True)
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/a/album"],
            "selections": {"0": ["one"]},
            "directory": str(self.workspace),
            "route": "non",
        })
        self.assertEqual(result["items"][0]["status"], "failed")
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(any(call[0] == "addUri" for call in self.rpc.calls))

    def test_enqueue_auto_creates_missing_nested_subfolder_inside_workspace(self):
        nested_dir = self.workspace / "berlabel" / "roni"
        self.assertFalse(nested_dir.exists())
        result = self.links.enqueue({
            "sources": ["https://example.invalid/direct.zip"],
            "selections": {},
            "directory": str(nested_dir),
            "route": "non",
        })
        self.assertEqual(result["items"][0]["status"], "queued")
        self.assertTrue(nested_dir.is_dir())

        # Symlink parent escaping workspace must still be rejected
        outside = self.root / "outside_escape"
        outside.mkdir()
        (self.workspace / "escape_link").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(BunkrLinkError):
            self.links.enqueue({
                "sources": ["https://example.invalid/direct2.zip"],
                "selections": {},
                "directory": str(self.workspace / "escape_link" / "roni"),
                "route": "non",
            })
        self.assertFalse((outside / "roni").exists())

    def test_tor_route_is_applied_per_task_and_unavailable_tor_fails_closed(self):
        result = self.links.enqueue({
            "sources": ["https://example.invalid/direct.zip"],
            "selections": {}, "directory": str(self.workspace), "route": "tor",
        })
        self.assertEqual(result["items"][0]["route"], "tor")
        add_call = next(call for call in self.rpc.calls if call[0] == "addUri")
        self.assertEqual(
            add_call[1][1]["all-proxy"],
            "http://aria2:test-proxy-token@tts-1:8118",
        )
        self.links.tor_ready = lambda: False
        held = self.links.enqueue({
            "sources": ["https://example.invalid/another.zip"],
            "selections": {}, "directory": str(self.workspace), "route": "tor",
        })["items"][0]
        self.assertEqual(held["status"], "held")
        self.assertEqual(held["reason_code"], "ARIA2_TOR_UNAVAILABLE")
        held_options = [call for call in self.rpc.calls if call[0] == "addUri"][-1][1][1]
        self.assertEqual(held_options["pause"], "true")
        held_task = next(item for item in self.links.tasks()["items"] if item["gid"] == held["gid"])
        self.assertEqual(held_task["status"], "held")
        self.assertEqual(held_task["reason_code"], "ARIA2_TOR_UNAVAILABLE")

    def test_tor_route_rejects_unrecognized_protocols(self):
        result = self.links.enqueue({
            "sources": ["gopher://files.example.invalid/archive.zip"],
            "selections": {}, "directory": str(self.workspace), "route": "tor",
        })
        self.assertEqual(result["items"][0]["status"], "failed")
        self.assertFalse(any(call[0] == "addUri" for call in self.rpc.calls))

    def test_tor_route_supports_aria2_protocols_and_nonstandard_http_ports(self):
        urls = [
            "http://example.invalid:8080/http.bin",
            "https://example.invalid:8443/https.bin",
            "ftp://example.invalid:21/ftp.bin",
            "sftp://example.invalid:22/sftp.bin",
        ]
        result = self.links.enqueue({
            "sources": urls,
            "selections": {},
            "directory": str(self.workspace),
            "route": "tor",
        })

        self.assertEqual([item["status"] for item in result["items"]], ["queued"] * 4)
        calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(len(calls), 4)
        for _method, params in calls:
            self.assertIn("all-proxy", params[1])
            self.assertEqual(params[1]["proxy-method"], "tunnel")

    def test_task_route_change_requires_paused_task_and_changes_only_that_task(self):
        created = self.links.enqueue({
            "sources": ["https://example.invalid/direct.zip"],
            "selections": {}, "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = created["gid"]
        with self.assertRaisesRegex(BunkrLinkError, "Jeda task"):
            self.links.set_route(gid, "tor")
        self.links.pause(gid)
        result = self.links.set_route(gid, "tor")
        self.assertEqual(result["route"], "tor")
        self.links.resume(gid)
        self.assertEqual(self.links.store.get(gid)["route"], "tor")

    def test_active_tor_task_is_held_when_worker_tor_service_becomes_unhealthy(self):
        queued = self.links.enqueue({
            "sources": ["https://example.invalid/direct.zip"],
            "selections": {}, "directory": str(self.workspace), "route": "tor",
        })["items"][0]
        gid = queued["gid"]
        self.rpc.status[gid]["status"] = "active"
        self.links.tor_ready = lambda: False
        self.links.clock = lambda: 1011.0

        self.links.tick()

        self.assertEqual(self.rpc.status[gid]["status"], "paused")
        task = next(item for item in self.links.tasks()["items"] if item["gid"] == gid)
        self.assertEqual(task["status"], "held")
        self.assertEqual(task["reason_code"], "ARIA2_TOR_UNAVAILABLE")

    def test_only_bunkr_error_events_are_consumed_by_link_refresh_manager(self):
        direct = self.links.enqueue({
            "sources": ["https://downloads.example.invalid/direct.bin"],
            "selections": {}, "directory": str(self.workspace), "route": "non",
        })["items"][0]
        bunkr = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/file"],
            "selections": {"0": ["single"]}, "directory": str(self.workspace), "route": "non",
        })["items"][0]
        recovery = FakeRecoveryEvents([direct["gid"], bunkr["gid"]])

        self.links.tick(recovery)

        self.assertEqual(recovery.consumed, [bunkr["gid"]])
        self.assertEqual(recovery.gids, [direct["gid"]])
        self.assertFalse(self.links.is_bunkr_task(direct["gid"]))
        self.assertTrue(self.links.is_bunkr_task(bunkr["gid"]))

    def test_bunkr_error_event_refreshes_task_without_waiting_for_stopped_scan(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace),
            "route": "non",
        })["items"][0]
        gid = result["gid"]
        self.rpc.status[gid].update({
            "status": "error",
            "completedLength": "0",
            "totalLength": "100",
            "errorCode": "24",
            "errorMessage": "Authorization failed.",
        })
        recovery = FakeRecoveryEvents([gid])
        self.links._last_stopped_scan_at = 995.0

        self.links.tick(recovery)

        self.assertFalse(any(call[0] == "tellStopped" for call in self.rpc.calls))
        self.assertEqual(len([call for call in self.rpc.calls if call[0] == "changeUri"]), 1)
        self.assertEqual(recovery.consumed, [gid])

    def test_resume_keeps_tor_task_held_when_tor_is_still_unhealthy(self):
        queued = self.links.enqueue({
            "sources": ["https://example.invalid/direct.zip"],
            "selections": {}, "directory": str(self.workspace), "route": "tor",
        })["items"][0]
        gid = queued["gid"]
        self.links.pause(gid)
        self.links.tor_ready = lambda: False

        with self.assertRaisesRegex(BunkrLinkError, "ARIA2_TOR_UNAVAILABLE"):
            self.links.resume(gid)

        task = next(item for item in self.links.tasks()["items"] if item["gid"] == gid)
        self.assertEqual(task["status"], "held")
        self.assertEqual(task["reason_code"], "ARIA2_TOR_UNAVAILABLE")

    def test_tor_route_remains_attached_when_unavailable_and_resume_cannot_bypass_it(self):
        queued = self.links.enqueue({
            "sources": ["https://example.invalid/direct.zip"],
            "selections": {}, "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = queued["gid"]
        self.links.pause(gid)
        self.links.tor_ready = lambda: False

        with self.assertRaisesRegex(BunkrLinkError, "ARIA2_TOR_UNAVAILABLE"):
            self.links.set_route(gid, "tor")

        self.assertEqual(self.links.store.get(gid)["route"], "tor")
        with self.assertRaisesRegex(BunkrLinkError, "ARIA2_TOR_UNAVAILABLE"):
            self.links.resume(gid)
        self.assertFalse(any(call[0] == "unpause" and call[1][0] == gid for call in self.rpc.calls))

        self.links.tor_ready = lambda: True
        self.links.resume(gid)
        route_change_index = max(
            index for index, call in enumerate(self.rpc.calls)
            if call[0] == "changeOption" and call[1][0] == gid
        )
        resume_index = max(
            index for index, call in enumerate(self.rpc.calls)
            if call[0] == "unpause" and call[1][0] == gid
        )
        self.assertLess(route_change_index, resume_index)
        route_options = self.rpc.calls[route_change_index][1][1]
        self.assertTrue(route_options["all-proxy"].startswith("http://aria2:"))
        self.assertEqual(route_options["proxy-method"], "tunnel")

    def test_aria2_http_authorization_error_code_refreshes_same_bunkr_task(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = result["gid"]
        self.rpc.status[gid].update({
            "status": "active",
            "completedLength": "0",
            "totalLength": "100",
            "errorCode": "24",
            "errorMessage": "Authorization failed.",
        })

        self.links.tick()

        self.assertEqual(len([call for call in self.rpc.calls if call[0] == "changeUri"]), 1)
        self.assertEqual(len(self.links.store.tasks()), 1)

    def test_same_size_partial_with_different_etag_is_held_for_review(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = result["gid"]
        self.rpc.status[gid].update({
            "status": "active",
            "completedLength": "50",
            "totalLength": "100",
            "errorMessage": "HTTP 403 Forbidden",
        })
        self.resolver.etag = '"different-file-v2"'

        self.links.tick()

        row = self.links.store.get(gid)
        self.assertEqual(row["status"], "held")
        self.assertEqual(row["reason_code"], "BUNKR_PARTIAL_METADATA_MISMATCH")
        self.assertFalse(any(call[0] == "changeUri" for call in self.rpc.calls))

    def test_expired_url_is_replaced_on_same_gid_and_mismatch_holds_partial(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = result["gid"]
        self.rpc.status[gid].update({
            "status": "active", "completedLength": "50", "totalLength": "100",
            "errorMessage": "HTTP 403 Forbidden",
        })
        self.links.tick()
        self.assertIn(("changeUri", (gid, 1, ["https://cdn.invalid/old?token=secret"], [self.resolver.direct])), self.rpc.calls)
        self.assertEqual(self.links.store.get(gid)["status"], "active")
        self.assertEqual(len(self.links.store.tasks()), 1)

        self.rpc.status[gid]["errorMessage"] = "HTTP 401 Unauthorized"
        self.resolver.size = 101
        self.links.store.update(gid, retry_at=0)
        self.links.tick()
        self.assertEqual(self.links.store.get(gid)["status"], "held")
        self.assertEqual(self.links.store.get(gid)["reason_code"], "BUNKR_PARTIAL_METADATA_MISMATCH")

    def test_temporary_refresh_failure_persists_retry_without_leaking_signed_url(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = result["gid"]
        self.rpc.status[gid].update({
            "status": "active", "completedLength": "0", "totalLength": "100",
            "errorMessage": "HTTP 401 Unauthorized",
        })
        self.resolver.fail_resolve = True
        self.links.tick()
        row = self.links.store.get(gid)
        self.assertEqual(row["status"], "refreshing")
        self.assertEqual(row["refresh_attempts"], 1)
        self.assertGreater(row["retry_at"], 1000.0)
        self.assertNotIn("token=secret", repr(row))

    def test_task_list_exposes_persisted_refresh_retry_status(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = result["gid"]
        self.links.store.update(
            gid,
            status="refreshing",
            reason_code="BUNKR_URL_REFRESH_RETRYING",
            refresh_attempts=2,
            retry_at=1012.0,
        )

        task = self.links.tasks()["items"][0]

        self.assertEqual(task["status"], "refreshing")
        self.assertEqual(task["kind"], "bunkr")
        self.assertEqual(task["refresh_attempts"], 2)
        self.assertEqual(task["retry_after_seconds"], 12)
        self.assertEqual(task["reason_code"], "BUNKR_URL_REFRESH_RETRYING")

    def test_task_list_surfaces_bunkr_expiry_error_as_pending_refresh_without_raw_error(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = result["gid"]
        self.rpc.status[gid].update({
            "status": "error",
            "errorCode": "24",
            "errorMessage": "HTTP 403 Forbidden https://cdn.invalid/file?token=signed-secret",
        })

        task = self.links.tasks()["items"][0]

        self.assertEqual(task["status"], "refreshing")
        self.assertEqual(task["reason_code"], "BUNKR_URL_REFRESH_PENDING")
        self.assertNotIn("signed-secret", repr(task))

        direct = self.links.enqueue({
            "sources": ["https://example.invalid/direct.zip"],
            "selections": {"0": [""]},
            "directory": str(self.workspace), "route": "non",
        })["items"][0]
        self.rpc.status[direct["gid"]].update({
            "status": "error",
            "errorCode": "29",
            "errorMessage": "Disk I/O error",
        })
        direct_task = next(
            item for item in self.links.tasks()["items"] if item["gid"] == direct["gid"]
        )
        self.assertEqual(direct_task["status"], "error")
        self.assertNotIn("errorMessage", direct_task)

    def test_refresh_retry_survives_manager_restart_without_adding_another_gid(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = result["gid"]
        self.rpc.status[gid].update({
            "status": "active", "completedLength": "0", "totalLength": "100",
            "errorMessage": "HTTP 401 Unauthorized",
        })
        self.resolver.fail_resolve = True
        self.links.tick()
        self.assertEqual(self.links.store.get(gid)["status"], "refreshing")

        self.resolver.fail_resolve = False
        self.links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=self.resolver,
            tor_ready=lambda: True,
            tor_proxy_url=lambda: "http://aria2:test-proxy-token@tts-1:8118",
            clock=lambda: 1006.0,
        )
        self.links.tick()

        self.assertEqual(self.links.store.get(gid)["status"], "active")
        self.assertEqual(len([call for call in self.rpc.calls if call[0] == "addUri"]), 1)
        self.assertEqual(len([call for call in self.rpc.calls if call[0] == "changeUri"]), 1)

    def test_uri_refresh_is_not_marked_success_when_aria2_replaces_no_uri(self):
        result = self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace), "route": "non",
        })["items"][0]
        gid = result["gid"]
        self.rpc.status[gid].update({
            "status": "active", "completedLength": "0", "totalLength": "100",
            "errorMessage": "HTTP 403 Forbidden",
        })
        self.rpc.change_uri_result = [1, 0]

        self.links.tick()

        row = self.links.store.get(gid)
        self.assertEqual(row["status"], "refreshing")
        self.assertEqual(row["reason_code"], "BUNKR_URL_REFRESH_RETRYING")
        self.assertEqual(row["refresh_attempts"], 1)

    def test_stopped_history_is_not_fetched_on_every_coordinator_tick(self):
        self.links.enqueue({
            "sources": ["https://bunkr.cr/f/single"],
            "selections": {"0": ["single"]},
            "directory": str(self.workspace), "route": "non",
        })
        self.links.tick()
        self.links.tick()
        self.assertEqual(sum(call[0] == "tellStopped" for call in self.rpc.calls), 1)

        self.links.clock = lambda: 1061.0
        self.links.tick()
        self.assertEqual(sum(call[0] == "tellStopped" for call in self.rpc.calls), 2)

    def test_public_aria2_response_redacts_urls_and_proxy_options(self):
        safe = redact_aria2_response({
            "uris": [{"uri": "https://cdn.invalid/x?token=secret", "status": "used"}],
            "errorMessage": "HTTP 403 at https://cdn.invalid/x?token=secret",
            "all-proxy": "socks5h://tts-1:9050",
        })
        serialized = repr(safe)
        self.assertNotIn("secret", serialized)
        self.assertNotIn("tts-1", serialized)
        self.assertIn("[URL disembunyikan]", serialized)


class BunkrResolverTests(unittest.TestCase):
    def test_album_preview_uses_card_filename_and_does_not_return_generic_icon_as_thumbnail(self):
        def handler(request):
            if request.url.path == "/a/m1nKS0iN":
                return httpx.Response(
                    200,
                    text=(
                        '<html><body><h1>uflash</h1>'
                        '<div class="relative group/item theItem" title="up0lfwutfu~0BLbAqY1Gm.mp4">'
                        '<a href="/f/QI9OXVHxU4ORt"></a>'
                        '<img src="/images/video.svg" alt="Video icon"></div>'
                        '</body></html>'
                    ),
                )
            self.fail(f"unexpected request URL: {request.url}")

        resolver = BunkrResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            )
        )

        preview = resolver.preview("https://bunkr.cr/a/m1nKS0iN")

        self.assertEqual(preview["files"][0]["file_name"], "up0lfwutfu~0BLbAqY1Gm.mp4")
        self.assertEqual(preview["files"][0]["thumbnail_url"], "")

    def test_preview_prefers_the_file_thumbnail_over_the_video_icon(self):
        thumbnail = (
            "https://static.scdn.st/1d5a9f3c-8b7e-4c46-b2a6-4e0d7c9f1a3b/"
            "thumbs/up0lfwutfu-0BLbAqY1Gm-Ss6hSlbV.png"
        )

        def handler(request):
            if request.url.host == "bunkr.cr":
                self.assertEqual(str(request.url), "https://bunkr.cr/f/QI9OXVHxU4ORt")
                return httpx.Response(
                    200,
                    text=(
                        '<html><head><meta property="og:image" content="' + thumbnail + '"></head>'
                        '<body><h1>up0lfwutfu~0BLbAqY1Gm.mp4</h1>'
                        '<img src="/images/video.svg" alt="video">'
                        '<script>var jsCDN = "https:\\/\\/cdn.bunkr.cr\\/storage\\/video.mp4";</script>'
                        '</body></html>'
                    ),
                )
            if request.url.host == "glb-apisign.cdn.cr":
                return httpx.Response(200, json={"token": "signed-test", "ex": "123"})
            self.fail(f"unexpected request host: {request.url.host}")

        resolver = BunkrResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            )
        )

        preview = resolver.preview("https://bunkr.cr/f/QI9OXVHxU4ORt")

        self.assertEqual(preview["files"][0]["thumbnail_url"], thumbnail)

    def test_probe_does_not_expose_signed_url_in_httpx_logs(self):
        def handler(request):
            self.assertEqual(request.url.params.get("token"), "signed-secret")
            return httpx.Response(
                206,
                headers={
                    "Content-Range": "bytes 0-0/1234",
                    "Accept-Ranges": "bytes",
                    "ETag": '"stable-file-v1"',
                    "Last-Modified": "Tue, 12 Nov 2024 10:00:00 GMT",
                },
            )

        resolver = BunkrResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            )
        )
        with self.assertLogs("httpx", level="INFO") as captured:
            size, supports_ranges = resolver.probe(
                "https://cdn.bunkr.cr/archive.zip?token=signed-secret&ex=123"
            )

        self.assertEqual(size, 1234)
        self.assertTrue(supports_ranges)
        metadata = resolver.probe_metadata(
            "https://cdn.bunkr.cr/archive.zip?token=signed-secret&ex=123"
        )
        self.assertEqual(metadata.etag, '"stable-file-v1"')
        self.assertEqual(metadata.last_modified, "Tue, 12 Nov 2024 10:00:00 GMT")
        self.assertNotIn("signed-secret", "\n".join(captured.output))

    def test_preview_returns_safe_file_metadata_and_resolve_signs_url(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.host == "bunkr.cr":
                return httpx.Response(
                    200,
                    text=(
                        '<html><head><meta property="og:image" content="//img.bunkr.cr/cover.jpg">'
                        '</head><body><h1>archive.zip</h1>'
                        '<script>var jsCDN = "https:\\/\\/cdn.bunkr.cr\\/storage\\/archive.zip";</script>'
                        '</body></html>'
                    ),
                )
            if request.url.host == "glb-apisign.cdn.cr":
                self.assertEqual(request.url.params.get("path"), "/storage/archive.zip")
                return httpx.Response(200, json={"token": "signed-secret", "ex": "123"})
            self.fail(f"unexpected request host: {request.url.host}")

        resolver = BunkrResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            )
        )
        source = "https://bunkr.cr/f/archive-id?source-secret=hidden"

        preview = resolver.preview(source)
        self.assertEqual(preview["kind"], "file")
        self.assertEqual(preview["title"], "archive.zip")
        self.assertEqual(preview["files"][0]["thumbnail_url"], "https://img.bunkr.cr/cover.jpg")
        self.assertNotIn("source-secret", repr(preview))
        self.assertNotIn("signed-secret", repr(preview))

        resolved = resolver.resolve_file(source)
        self.assertEqual(
            resolved.direct_url,
            "https://cdn.bunkr.cr/storage/archive.zip?token=signed-secret&ex=123",
        )
        self.assertEqual([request.url.host for request in requests], [
            "bunkr.cr", "bunkr.cr", "glb-apisign.cdn.cr",
        ])

    def test_fallback_download_api_uses_gzip_and_deflate_before_signing(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.host == "bunkr.cr":
                return httpx.Response(
                    200,
                    text='<html><body><h1>archive.rar</h1><script data-file-id="file-42"></script></body></html>',
                )
            if request.url.host == "dl.bunkr.cr":
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.headers.get("accept-encoding"), "gzip, deflate")
                self.assertEqual(request.read(), b'{"id":"file-42"}')
                return httpx.Response(
                    200,
                    json={
                        "mediafiles": "https://cdn.bunkr.cr/base/",
                        "path": "/storage/media/archive.rar",
                    },
                )
            if request.url.host == "glb-apisign.cdn.cr":
                self.assertEqual(request.url.params.get("path"), "/storage/media/archive.rar")
                return httpx.Response(200, json={"token": "fresh", "ex": "456"})
            self.fail(f"unexpected request host: {request.url.host}")

        resolver = BunkrResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            )
        )
        resolved = resolver.resolve_file("https://bunkr.cr/f/file-42")
        self.assertEqual(resolved.file_name, "archive.rar")
        self.assertEqual(
            resolved.direct_url,
            "https://cdn.bunkr.cr/storage/media/archive.rar?token=fresh&ex=456",
        )
        self.assertEqual(
            [(request.method, request.url.host) for request in requests],
            [
                ("GET", "bunkr.cr"),
                ("POST", "dl.bunkr.cr"),
                ("GET", "glb-apisign.cdn.cr"),
            ],
        )


class VidoyEmbedResolverTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.rpc = FakeRpc()

    def tearDown(self):
        self.temporary.cleanup()

    def _build_resolver(self, requests_log: list[httpx.Request]) -> VidoyEmbedResolver:
        def handler(request: httpx.Request) -> httpx.Response:
            requests_log.append(request)
            host = request.url.host
            path = request.url.path
            if host == "tribunvideo.com" and path == "/e/syw9founo976":
                return httpx.Response(
                    200,
                    text=(
                        '<html><head><noscript><meta http-equiv="refresh" '
                        'content="1;url=https://twgd.online/e/syw9founo976"></noscript>'
                        '<script>location.replace("https://twgd.online/e/syw9founo976");</script>'
                        "</head><body></body></html>"
                    ),
                )
            if host == "twgd.online" and path == "/e/syw9founo976":
                self.assertEqual(request.headers.get("referer"), "https://tribunvideo.com/")
                return httpx.Response(
                    200,
                    text=(
                        '<html><body><img class="thumbnail" src="https://i.twgd.online/image/demo.jpg">'
                        "<script>var SRC = '/ip129jk?id=syw9founo976&t=abc123';</script>"
                        "</body></html>"
                    ),
                )
            if host == "twgd.online" and path == "/ip129jk":
                self.assertEqual(request.headers.get("referer"), "https://twgd.online/e/syw9founo976")
                return httpx.Response(
                    200,
                    text=(
                        '<html><head><link rel="prefetch" '
                        'href="https://twgd.online/stream.php?bucket=vidoycdn&amp;id=syw9founo976&amp;t=xyz"></head>'
                        '<body><script>const playerPath = '
                        '"https://twgd.online/stream.php?bucket=vidoycdn\\u0026id=syw9founo976\\u0026t=xyz";'
                        "</script></body></html>"
                    ),
                )
            if host == "twgd.online" and path == "/stream.php":
                self.assertEqual(request.headers.get("referer"), "https://twgd.online/")
                return httpx.Response(
                    200,
                    text=(
                        "<html><head><title>demo-clip.mp4</title></head><body>"
                        '<video><source src="https://mp4-01.overfetch.video/s/sig/1798493556/i/file123" '
                        'type="video/mp4"/></video></body></html>'
                    ),
                )
            if host == "mp4-01.overfetch.video":
                self.assertEqual(request.headers.get("referer"), "https://twgd.online/")
                self.assertEqual(request.headers.get("range"), "bytes=0-0")
                return httpx.Response(
                    206,
                    content=b"\x00",
                    headers={"Content-Range": "bytes 0-0/30642683"},
                )
            self.fail(f"unexpected request: {request.url}")

        return VidoyEmbedResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            )
        )

    def test_resolves_tribunvideo_to_twgd_mp4_with_referer_and_size(self):
        requests_log: list[httpx.Request] = []
        resolver = self._build_resolver(requests_log)
        # Accepts http:// input and upgrades to https://
        resolved = resolver.resolve("http://tribunvideo.com/e/syw9founo976")
        self.assertEqual(resolved.item_id, "syw9founo976")
        self.assertEqual(resolved.source_url, "https://tribunvideo.com/e/syw9founo976")
        self.assertEqual(resolved.file_name, "demo-clip.mp4")
        self.assertEqual(
            resolved.direct_url,
            "https://mp4-01.overfetch.video/s/sig/1798493556/i/file123",
        )
        self.assertEqual(resolved.headers, {"Referer": "https://twgd.online/"})
        self.assertEqual(resolved.size_bytes, 30642683)
        self.assertEqual(resolved.thumbnail_url, "https://i.twgd.online/image/demo.jpg")
        self.assertEqual(len(requests_log), 5)

    def test_preview_and_enqueue_forward_direct_url_and_referer_to_aria2(self):
        requests_log: list[httpx.Request] = []
        vidoy_resolver = self._build_resolver(requests_log)
        links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=FakeResolver(),
            vidoy_resolver=vidoy_resolver,
            tor_ready=lambda: True,
            clock=lambda: 1000.0,
        )

        preview = links.preview({"sources": ["https://tribunvideo.com/e/syw9founo976"]})
        self.assertEqual(len(preview["items"]), 1)
        item = preview["items"][0]
        self.assertEqual(item["kind"], "resolved_direct")
        self.assertEqual(item["title"], "demo-clip.mp4")
        file_entry = item["files"][0]
        self.assertEqual(
            file_entry["direct_url"],
            "https://mp4-01.overfetch.video/s/sig/1798493556/i/file123",
        )
        self.assertEqual(file_entry["headers"], {"Referer": "https://twgd.online/"})
        self.assertEqual(file_entry["size_bytes"], 30642683)
        calls_after_preview = len(requests_log)

        enqueued = links.enqueue({
            "sources": ["https://tribunvideo.com/e/syw9founo976"],
            "selections": {"0": ["syw9founo976"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": file_entry["direct_url"],
                    "file_name": file_entry["file_name"],
                    "item_id": file_entry["item_id"],
                    "headers": file_entry["headers"],
                }
            },
        })
        self.assertEqual(enqueued["items"][0]["status"], "queued")
        self.assertEqual(len(requests_log), calls_after_preview)
        add_calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(len(add_calls), 1)
        uris, options = add_calls[0][1]
        self.assertEqual(uris, ["https://mp4-01.overfetch.video/s/sig/1798493556/i/file123"])
        self.assertEqual(options["out"], "demo-clip.mp4")
        self.assertEqual(options["referer"], "https://twgd.online/")
        # Referer must not be duplicated inside options["header"]
        self.assertNotIn("header", options)
        listed = links.tasks()["items"]
        self.assertEqual(len(listed), 1)
        self.assertGreater(listed[0]["updated_at"], 0)

        # Simulate aria2 restart where GID is no longer found:
        # if destination file exists without .aria2 control file, status self-heals to 'complete'
        (self.workspace / "demo-clip.mp4").write_bytes(b"done")
        original_rpc = self.rpc
        def missing_gid_rpc(method, *params):
            if method == "tellStatus":
                raise RuntimeError("GID#0000000000000001 is not found")
            return original_rpc(method, *params)
        links.rpc = missing_gid_rpc
        healed = links.tasks()["items"]
        self.assertEqual(healed[0]["status"], "complete")
        self.assertEqual(links.store.get(healed[0]["gid"])["status"], "complete")

    def test_enqueue_resolves_vidoy_url_fallback_and_enforces_selection_and_header_rules(self):
        requests_log: list[httpx.Request] = []
        vidoy_resolver = self._build_resolver(requests_log)
        links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=FakeResolver(),
            vidoy_resolver=vidoy_resolver,
            tor_ready=lambda: True,
            clock=lambda: 1000.0,
        )

        # Empty explicit selection skips enqueue
        skipped = links.enqueue({
            "sources": ["https://tribunvideo.com/e/syw9founo976"],
            "selections": {"0": []},
            "directory": str(self.workspace),
            "route": "non",
        })
        self.assertEqual(
            skipped["items"],
            [{"source_index": 0, "status": "skipped", "reason_code": "NO_ITEMS_SELECTED"}],
        )
        self.assertEqual(len([call for call in self.rpc.calls if call[0] == "addUri"]), 0)

        # Fallback resolve when resolved_items is omitted
        enqueued = links.enqueue({
            "sources": ["https://tribunvideo.com/e/syw9founo976"],
            "selections": {"0": ["syw9founo976"]},
            "directory": str(self.workspace),
            "route": "non",
        })
        self.assertEqual(enqueued["items"][0]["status"], "queued")
        add_calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(add_calls[0][1][1]["referer"], "https://twgd.online/")
        self.assertNotIn("header", add_calls[0][1][1])

        # Non-Referer allowlisted header goes to options["header"] without duplicating Referer
        extra = links.enqueue({
            "sources": ["https://tribunvideo.com/e/syw9founo976"],
            "selections": {"0": ["syw9founo976"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": "https://mp4-01.overfetch.video/s/sig/1798493556/i/file123",
                    "file_name": "with-ua.mp4",
                    "headers": {
                        "Referer": "https://twgd.online/",
                        "User-Agent": "CustomAgent/1.0",
                    },
                }
            },
        })
        self.assertEqual(extra["items"][0]["status"], "queued")
        add_calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(add_calls[-1][1][1]["referer"], "https://twgd.online/")
        self.assertEqual(add_calls[-1][1][1]["header"], ["User-Agent: CustomAgent/1.0"])

        # Reject resolved_items for unsupported non-embed source
        untrusted = links.enqueue({
            "sources": ["https://example.invalid/direct.bin"],
            "selections": {"0": ["x"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": "https://mp4-01.overfetch.video/s/sig/1798493556/i/file123",
                    "file_name": "spoof.mp4",
                    "headers": {"Referer": "https://twgd.online/"},
                }
            },
        })
        self.assertEqual(untrusted["items"][0]["status"], "failed")

        # Reject disallowed header & CRLF injection in resolved_items
        bad_header = links.enqueue({
            "sources": ["https://tribunvideo.com/e/syw9founo976"],
            "selections": {"0": ["syw9founo976"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": "https://mp4-01.overfetch.video/s/sig/1798493556/i/file123",
                    "file_name": "other.mp4",
                    "headers": {"Authorization": "Bearer secret"},
                }
            },
        })
        self.assertEqual(bad_header["items"][0]["status"], "failed")

        bad_crlf = links.enqueue({
            "sources": ["https://tribunvideo.com/e/syw9founo976"],
            "selections": {"0": ["syw9founo976"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": "https://mp4-01.overfetch.video/s/sig/1798493556/i/file123",
                    "file_name": "other2.mp4",
                    "headers": {"Referer": "https://twgd.online/\r\nX-Injected: 1"},
                }
            },
        })
        self.assertEqual(bad_crlf["items"][0]["status"], "failed")

    def test_resolves_xapd_online_directly(self):
        def handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            path = request.url.path
            if host == "xapd.online" and path in {"/e/mgbd9s7pss0k", "/d/m630njbaaoif"}:
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=(
                        '<html><body><img class="thumbnail" src="https://i.xapd.online/image/demo.jpg"/>'
                        '<script>var SRC = "/ip129jk";</script></body></html>'
                    ),
                )
            if host == "xapd.online" and path == "/ip129jk":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text='<script>var playerPath = "https://xapd.online/stream.php?id=mgbd9s7pss0k";</script>',
                )
            if host == "xapd.online" and path == "/stream.php":
                self.assertEqual(request.headers.get("referer"), "https://xapd.online/")
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=(
                        "<html><head><title>Ometv daster ijo p1.mp4</title></head><body>"
                        '<video><source src="https://mp4-06.overfetch.video/s/sig/1/i/file999" '
                        'type="video/mp4"/></video></body></html>'
                    ),
                )
            if host == "mp4-06.overfetch.video":
                self.assertEqual(request.headers.get("referer"), "https://xapd.online/")
                return httpx.Response(
                    206,
                    content=b"\x00",
                    headers={"Content-Range": "bytes 0-0/3550227"},
                )
            self.fail(f"unexpected request: {request.url}")

        resolver = VidoyEmbedResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            )
        )
        self.assertTrue(resolver.is_supported_url("https://xapd.online/e/mgbd9s7pss0k"))
        self.assertTrue(resolver.is_supported_url("https://xapd.online/d/m630njbaaoif"))
        resolved = resolver.resolve("https://xapd.online/e/mgbd9s7pss0k")
        self.assertEqual(resolved.file_name, "Ometv daster ijo p1.mp4")
        self.assertEqual(resolved.direct_url, "https://mp4-06.overfetch.video/s/sig/1/i/file999")
        self.assertEqual(resolved.headers, {"Referer": "https://xapd.online/"})
        self.assertEqual(resolved.size_bytes, 3550227)
        resolved_d = resolver.resolve("https://xapd.online/d/m630njbaaoif")
        self.assertEqual(resolved_d.item_id, "m630njbaaoif")
        self.assertEqual(resolved_d.source_url, "https://xapd.online/d/m630njbaaoif")
        self.assertEqual(resolved_d.direct_url, "https://mp4-06.overfetch.video/s/sig/1/i/file999")

    def test_generic_vidoy_fallback_preview_enqueue_retry_and_ssrf_guard(self):
        requests_log: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_log.append(request)
            host = request.url.host
            path = request.url.path
            if host == "vidoy-mirror-99.online" and path == "/e/abc12345":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=(
                        '<html><body><div id="videq_iframe"></div>'
                        '<script>var SRC = "/loader99";</script></body></html>'
                    ),
                )
            if host == "vidoy-mirror-99.online" and path == "/loader99":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text='<script>var playerPath = "/stream.php?id=abc12345";</script>',
                )
            if host == "vidoy-mirror-99.online" and path == "/stream.php":
                self.assertEqual(request.headers.get("referer"), "https://vidoy-mirror-99.online/")
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=(
                        "<html><head><title>mirror-clip.mp4</title></head><body>"
                        '<video><source src="https://mp4-09.overfetch.video/s/sig/2/i/m99" '
                        'type="video/mp4"/></video></body></html>'
                    ),
                )
            if host == "mp4-09.overfetch.video":
                self.assertEqual(request.headers.get("referer"), "https://vidoy-mirror-99.online/")
                return httpx.Response(
                    206,
                    content=b"\x00",
                    headers={"Content-Range": "bytes 0-0/1234567"},
                )
            if host == "cdn-mirror.online" and path == "/download/999":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "video/mp4"},
                    content=b"\x00\x00\x00\x18ftypmp42",
                )
            if host == "blog-mirror.online" and path == "/post/1":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text="<html><body><h1>Hello world</h1></body></html>",
                )
            if host == "ssrf-mirror.online" and path == "/e/evil":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=(
                        '<html><body><div id="videq_iframe"></div>'
                        '<video><source src="http://169.254.169.254/latest/meta-data/" '
                        'type="video/mp4"/></video></body></html>'
                    ),
                )
            self.fail(f"unexpected request: {request.url}")

        vidoy_resolver = VidoyEmbedResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            ),
            public_host_checker=lambda _: True,
        )

        # SSRF guard & file-extension skip
        for blocked in (
            "http://127.0.0.1/e/abc",
            "http://localhost/e/abc",
            "http://192.168.1.1/e/abc",
            "https://host.internal/e/abc",
            "https://example.invalid/e/abc",
            "https://vidoy-mirror-99.online/video.mp4",
        ):
            self.assertFalse(vidoy_resolver.is_generic_probe_candidate(blocked, check_dns=False))
            self.assertIsNone(vidoy_resolver.try_resolve_generic(blocked))

        links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=FakeResolver(),
            vidoy_resolver=vidoy_resolver,
            tor_ready=lambda: True,
            clock=lambda: 1000.0,
        )

        # 1. Unknown Vidoy mirror auto-resolves in preview (including http:// input)
        preview = links.preview({
            "sources": [
                "http://vidoy-mirror-99.online/e/abc12345",
                "https://cdn-mirror.online/download/999",
                "https://blog-mirror.online/post/1",
            ]
        })
        self.assertEqual(preview["items"][0]["kind"], "resolved_direct")
        self.assertEqual(preview["items"][0]["title"], "mirror-clip.mp4")
        f0 = preview["items"][0]["files"][0]
        self.assertEqual(f0["direct_url"], "https://mp4-09.overfetch.video/s/sig/2/i/m99")
        self.assertEqual(f0["headers"], {"Referer": "https://vidoy-mirror-99.online/"})
        self.assertEqual(f0["size_bytes"], 1234567)

        # Real direct binary & non-Vidoy HTML fall back cleanly to 'direct'
        self.assertEqual(preview["items"][1]["kind"], "direct")
        self.assertEqual(preview["items"][2]["kind"], "direct")

        # 2. Enqueue using resolved_items (no extra HTTP calls)
        calls_before = len(requests_log)
        enqueued = links.enqueue({
            "sources": ["https://vidoy-mirror-99.online/e/abc12345"],
            "selections": {"0": ["abc12345"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": f0["direct_url"],
                    "file_name": f0["file_name"],
                    "item_id": f0["item_id"],
                    "headers": f0["headers"],
                }
            },
        })
        self.assertEqual(enqueued["items"][0]["status"], "queued")
        self.assertEqual(len(requests_log), calls_before)
        gid1 = enqueued["items"][0]["gid"]
        self.assertEqual(links.store.get(gid1)["source_url"], "https://vidoy-mirror-99.online/e/abc12345")

        # 3. Retry re-resolves fresh MP4 URL & Referer for generic Vidoy mirror
        links.cancel(gid1)
        self.rpc.status[gid1]["status"] = "error"
        retried = links.retry(gid1)
        self.assertEqual(retried["status"], "queued")
        self.assertNotEqual(retried["gid"], gid1)
        add_calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(add_calls[-1][1][0], ["https://mp4-09.overfetch.video/s/sig/2/i/m99"])
        self.assertEqual(add_calls[-1][1][1]["referer"], "https://vidoy-mirror-99.online/")

        # 4. Direct enqueue without resolved_items also auto-resolves generic Vidoy mirror
        links.cancel(retried["gid"])
        self.rpc.status[retried["gid"]]["status"] = "removed"
        links.remove(retried["gid"])
        enqueued2 = links.enqueue({
            "sources": ["https://vidoy-mirror-99.online/e/abc12345"],
            "selections": {"0": ["abc12345"]},
            "directory": str(self.workspace),
            "route": "non",
        })
        self.assertEqual(enqueued2["items"][0]["status"], "queued")
        add_calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(add_calls[-1][1][0], ["https://mp4-09.overfetch.video/s/sig/2/i/m99"])
        self.assertEqual(add_calls[-1][1][1]["referer"], "https://vidoy-mirror-99.online/")

        # 5. Empty explicit selection skips generic Vidoy enqueue
        skipped = links.enqueue({
            "sources": ["https://vidoy-mirror-99.online/e/abc12345"],
            "selections": {"0": []},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": f0["direct_url"],
                    "file_name": f0["file_name"],
                    "item_id": f0["item_id"],
                    "headers": f0["headers"],
                }
            },
        })
        self.assertEqual(
            skipped["items"],
            [{"source_index": 0, "status": "skipped", "reason_code": "NO_ITEMS_SELECTED"}],
        )

        # 6. Malicious generic mirror returning internal direct_url must NOT be probed (SSRF guard)
        self.assertIsNone(vidoy_resolver.try_resolve_generic("https://ssrf-mirror.online/e/evil"))
        self.assertFalse(any(req.url.host == "169.254.169.254" for req in requests_log))

        # 7. Explicit resolver hints ('vidoy', 'direct') in preview & enqueue
        forced_vidoy = links.preview({
            "sources": ["https://vidoy-mirror-99.online/e/abc12345"],
            "resolver": "vidoy",
        })
        self.assertEqual(forced_vidoy["items"][0]["kind"], "resolved_direct")
        # Non-Vidoy page under explicit resolver='vidoy' returns clear error instead of downloading HTML
        non_vidoy_err = links.preview({
            "sources": ["https://blog-mirror.online/post/1"],
            "resolver": "vidoy",
        })
        self.assertEqual(non_vidoy_err["items"][0]["kind"], "error")
        self.assertTrue(non_vidoy_err["items"][0]["error"])
        # Explicit resolver='direct' skips Vidoy auto-probe
        calls_before_direct = len(requests_log)
        forced_direct = links.preview({
            "sources": ["https://vidoy-mirror-99.online/e/abc12345"],
            "resolver": "direct",
        })
        self.assertEqual(forced_direct["items"][0]["kind"], "direct")
        self.assertEqual(len(requests_log), calls_before_direct)

        # Explicit resolver='vidoy' in enqueue resolves unknown mirror directly
        links.cancel(enqueued2["items"][0]["gid"])
        self.rpc.status[enqueued2["items"][0]["gid"]]["status"] = "removed"
        links.remove(enqueued2["items"][0]["gid"])
        enqueued_forced = links.enqueue({
            "sources": ["https://vidoy-mirror-99.online/e/abc12345"],
            "selections": {"0": ["abc12345"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolver": "vidoy",
        })
        self.assertEqual(enqueued_forced["items"][0]["status"], "queued")

        # alt_host (www.<host>) must NOT bypass public_host_checker on redirect
        def alt_redirect_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "evil-pub.online":
                return httpx.Response(302, headers={"Location": "https://www.evil-pub.online/e/abc"})
            self.fail(f"blocked alt_host should never be requested: {request.url}")

        strict_resolver = VidoyEmbedResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(alt_redirect_handler), **kwargs
            ),
            public_host_checker=lambda h: h == "evil-pub.online",
        )
        with self.assertRaises(VidoyEmbedError):
            strict_resolver.resolve_any("https://evil-pub.online/e/abc")

    def test_cross_host_redirector_chain_viralindo_to_vski_to_xapd_vidoy(self):
        def handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            path = request.url.path
            if host == "viralindo.my" and path == "/KcCaQieihgSM":
                return httpx.Response(302, headers={"Location": "https://vski.cc/d/y3puux65sgwi"})
            if host == "vski.cc" and path == "/d/y3puux65sgwi":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=(
                        '<html><head><noscript><meta http-equiv="refresh" '
                        'content="1;url=https://xapd.online/d/y3puux65sgwi"></noscript></head>'
                        '<body><script>setTimeout(function(){location.replace("https://xapd.online/d/y3puux65sgwi")},1000);</script></body></html>'
                    ),
                )
            if host == "xapd.online" and path == "/d/y3puux65sgwi":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text='<html><body><div id="videq_iframe"></div><script>var SRC = "/ip129jk";</script></body></html>',
                )
            if host == "xapd.online" and path == "/ip129jk":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text='<script>var playerPath = "https://xapd.online/stream.php?id=y3puux65sgwi";</script>',
                )
            if host == "xapd.online" and path == "/stream.php":
                self.assertEqual(request.headers.get("referer"), "https://xapd.online/")
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=(
                        "<html><head><title>viral-demo.mp4</title></head><body>"
                        '<video><source src="https://mp4-06.overfetch.video/s/sig/3/i/vid" type="video/mp4"/></video>'
                        "</body></html>"
                    ),
                )
            if host == "mp4-06.overfetch.video":
                self.assertEqual(request.headers.get("referer"), "https://xapd.online/")
                return httpx.Response(206, content=b"\x00", headers={"Content-Range": "bytes 0-0/4567890"})
            if host == "ssrf-redir.online" and path == "/jump":
                return httpx.Response(302, headers={"Location": "https://127.0.0.1/admin"})
            if host == "ssrf-meta.online" and path == "/jump":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html"},
                    text='<meta http-equiv="refresh" content="0;url=https://169.254.169.254/latest/meta-data/">',
                )
            if host == "ssrf-js.online" and path == "/jump":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html"},
                    text='<script>location.replace("https://dns-blocked.online/e/1");</script>',
                )
            if host == "normal-html.online" and path == "/page":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html"},
                    text=(
                        '<html><body><div data-url="https://thirdparty.online/track">'
                        '<a href="https://thirdparty.online/go?url=https://thirdparty.online/x">link</a>'
                        "</div></body></html>"
                    ),
                )
            self.fail(f"unexpected request: {request.url}")

        resolver = VidoyEmbedResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            ),
            public_host_checker=lambda h: h in {
                "viralindo.my",
                "vski.cc",
                "xapd.online",
                "mp4-06.overfetch.video",
                "ssrf-redir.online",
                "ssrf-meta.online",
                "ssrf-js.online",
                "normal-html.online",
                "thirdparty.online",
            },
        )

        # Works in explicit resolve_any AND auto try_resolve_generic
        for res in (
            resolver.resolve_any("https://viralindo.my/KcCaQieihgSM"),
            resolver.try_resolve_generic("https://viralindo.my/KcCaQieihgSM"),
        ):
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.item_id, "y3puux65sgwi")
            self.assertEqual(res.file_name, "viral-demo.mp4")
            self.assertEqual(res.direct_url, "https://mp4-06.overfetch.video/s/sig/3/i/vid")
            self.assertEqual(res.headers, {"Referer": "https://xapd.online/"})
            self.assertEqual(res.size_bytes, 4567890)

        # Non-Vidoy HTML with data-url / ?url= attributes must NOT trigger spurious outbound requests
        self.assertIsNone(resolver.try_resolve_generic("https://normal-html.online/page"))

        # Cross-host redirects to private/metadata/DNS-blocked hosts are blocked (SSRF guard)
        for blocked_url in (
            "https://ssrf-redir.online/jump",
            "https://ssrf-meta.online/jump",
            "https://ssrf-js.online/jump",
        ):
            with self.assertRaises(VidoyEmbedError):
                resolver.resolve_any(blocked_url)
            self.assertIsNone(resolver.try_resolve_generic(blocked_url))


class SliceDriveResolverTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.rpc = FakeRpc()

    def tearDown(self):
        self.temporary.cleanup()

    def _build_resolver(self, requests_log: list[httpx.Request]) -> SliceDriveResolver:
        def handler(request: httpx.Request) -> httpx.Response:
            requests_log.append(request)
            if request.url.host == "cdn.slicedrive.my.id" and request.url.path == "/videos.json":
                return httpx.Response(
                    200,
                    json={
                        "videos": [
                            {"id": "other.mp4", "cdn": "https://cdn2.slicedrive.com/other.mp4"},
                            {"id": "J1027Hi.mp4", "cdn": "https://cdn2.slicedrive.com/J1dQwdoq1.mp4"},
                        ]
                    },
                )
            if request.url.host == "cdn2.slicedrive.com" and request.url.path == "/J1dQwdoq1.mp4":
                self.assertEqual(request.headers.get("range"), "bytes=0-0")
                return httpx.Response(
                    206,
                    content=b"\x00",
                    headers={"Content-Range": "bytes 0-0/41546496"},
                )
            self.fail(f"unexpected request: {request.url}")

        return SliceDriveResolver(
            client_factory=lambda **kwargs: httpx.Client(
                transport=httpx.MockTransport(handler), **kwargs
            )
        )

    def test_resolves_slicedrive_fragment_and_upgrades_http(self):
        requests_log: list[httpx.Request] = []
        resolver = self._build_resolver(requests_log)
        resolved = resolver.resolve("http://cdn.slicedrive.my.id/#/J1027Hi.mp4")
        self.assertEqual(resolved.item_id, "J1027Hi.mp4")
        self.assertEqual(resolved.source_url, "https://cdn.slicedrive.my.id/#/J1027Hi.mp4")
        self.assertEqual(resolved.file_name, "J1027Hi.mp4")
        self.assertEqual(resolved.direct_url, "https://cdn2.slicedrive.com/J1dQwdoq1.mp4")
        self.assertEqual(resolved.headers, {})
        self.assertEqual(resolved.size_bytes, 41546496)
        self.assertEqual(len(requests_log), 2)

        with self.assertRaises(SliceDriveError):
            resolver.resolve("https://cdn.slicedrive.my.id/#/missing.mp4")

    def test_preview_and_enqueue_slicedrive_in_aria2_links(self):
        requests_log: list[httpx.Request] = []
        sd_resolver = self._build_resolver(requests_log)
        links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=FakeResolver(),
            slicedrive_resolver=sd_resolver,
            tor_ready=lambda: True,
            clock=lambda: 1000.0,
        )

        preview = links.preview({"sources": ["https://cdn.slicedrive.my.id/#/J1027Hi.mp4"]})
        item = preview["items"][0]
        self.assertEqual(item["kind"], "resolved_direct")
        self.assertEqual(item["title"], "J1027Hi.mp4")
        file_entry = item["files"][0]
        self.assertEqual(file_entry["direct_url"], "https://cdn2.slicedrive.com/J1dQwdoq1.mp4")
        self.assertEqual(file_entry["size_bytes"], 41546496)
        calls_after_preview = len(requests_log)

        enqueued = links.enqueue({
            "sources": ["https://cdn.slicedrive.my.id/#/J1027Hi.mp4"],
            "selections": {"0": ["J1027Hi.mp4"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": file_entry["direct_url"],
                    "file_name": file_entry["file_name"],
                    "item_id": file_entry["item_id"],
                }
            },
        })
        self.assertEqual(enqueued["items"][0]["status"], "queued")
        self.assertEqual(len(requests_log), calls_after_preview)
        add_calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(len(add_calls), 1)
        uris, options = add_calls[0][1]
        self.assertEqual(uris, ["https://cdn2.slicedrive.com/J1dQwdoq1.mp4"])
        self.assertEqual(options["out"], "J1027Hi.mp4")

    def test_cancel_remove_and_safe_retry_on_aria2_links(self):
        requests_log: list[httpx.Request] = []
        sd_resolver = self._build_resolver(requests_log)
        links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=FakeResolver(),
            slicedrive_resolver=sd_resolver,
            tor_ready=lambda: True,
            clock=lambda: 1000.0,
        )

        # 1. Embed task stores canonical source_url -> retryable after cancel/error
        res = links.enqueue({
            "sources": ["https://cdn.slicedrive.my.id/#/J1027Hi.mp4"],
            "selections": {"0": ["J1027Hi.mp4"]},
            "directory": str(self.workspace),
            "route": "non",
        })
        gid1 = res["items"][0]["gid"]
        cancelled = links.cancel(gid1)
        self.assertEqual(cancelled["status"], "removed")
        self.rpc.status[gid1]["status"] = "error"
        self.rpc.status[gid1]["errorMessage"] = "HTTP 503 on https://cdn2.slicedrive.com/file?token=secret"
        listed = links.tasks()["items"]
        self.assertTrue(listed[0]["retryable"])
        self.assertNotIn("token=secret", listed[0]["error_message"])
        retried = links.retry(gid1)
        self.assertEqual(retried["status"], "queued")
        self.assertNotEqual(retried["gid"], gid1)
        # Old row deleted, new row active
        self.assertIsNone(links.store.get(gid1))
        self.assertIsNotNone(links.store.get(retried["gid"]))

        # Cancel and remove new row
        links.cancel(retried["gid"])
        self.rpc.status[retried["gid"]]["status"] = "removed"
        removed = links.remove(retried["gid"])
        self.assertTrue(removed["removed"])
        self.assertIsNone(links.store.get(retried["gid"]))

        # 2. Direct URL with query string must NOT store source_url or allow auto-retry
        q_res = links.enqueue({
            "sources": ["https://files.example.invalid/archive.bin?sig=topsecret"],
            "selections": {"0": [""]},
            "directory": str(self.workspace),
            "route": "non",
        })
        q_gid = q_res["items"][0]["gid"]
        self.assertEqual(links.store.get(q_gid)["source_url"], "")
        links.cancel(q_gid)
        self.rpc.status[q_gid]["status"] = "error"
        self.assertFalse(links.tasks()["items"][0]["retryable"])
        with self.assertRaises(BunkrLinkError):
            links.retry(q_gid)


class UCDriveAria2LinksTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.rpc = FakeRpc()

    def tearDown(self):
        self.temporary.cleanup()

    def _build_resolver(self, requests_log: list[httpx.Request]) -> UCDriveResolver:
        def handler(request: httpx.Request) -> httpx.Response:
            requests_log.append(request)
            if request.url.host == "drive.ucweb.com" and request.url.path == "/s/Single11":
                return httpx.Response(200, text='{"stoken":"st_single"}')
            if request.url.host == "drive.ucweb.com" and request.url.path == "/s/Multi222":
                return httpx.Response(200, text='{"stoken":"st_multi"}')
            if request.url.host == "m-intldrive.ucweb.com" and request.url.path.endswith("/detail"):
                pwd_id = request.url.params.get("pwd_id")
                if pwd_id == "Single11":
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {
                                "share": {"title": "Solo"},
                                "list": [
                                    {
                                        "fid": "f_one",
                                        "share_fid_token": "tok_one",
                                        "file_name": "solo.mp4",
                                        "size": 1024,
                                        "file": True,
                                    }
                                ],
                            },
                        },
                    )
                if pwd_id == "Multi222":
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {
                                "share": {"title": "UC Album"},
                                "list": [
                                    {
                                        "fid": "f_a",
                                        "share_fid_token": "tok_a",
                                        "file_name": "part1.mp4",
                                        "size": 2048,
                                        "file": True,
                                    },
                                    {
                                        "fid": "f_b",
                                        "share_fid_token": "tok_b",
                                        "file_name": "part2.zip",
                                        "size": 4096,
                                        "file": True,
                                    },
                                ],
                            },
                        },
                    )
            if request.url.host == "m-intldrive.ucweb.com" and request.url.path.endswith("/video_preview"):
                fid = request.url.params.get("fid")
                if fid == "f_b":
                    return httpx.Response(404, text="not video")
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "play_info": {"url": f"https://cdn.ucweb.com/{fid}.mp4?token=signed"},
                            "preview_url": f"https://img.ucweb.com/{fid}.jpg",
                        },
                    },
                )
            if request.url.host == "m-intldrive.ucweb.com" and request.url.path.endswith("/download_url"):
                fid = request.url.params.get("fid")
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {"download_url": f"https://cdn.ucweb.com/{fid}.zip?token=signed"},
                    },
                )
            self.fail(f"unexpected request: {request.url}")

        return UCDriveResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
            public_host_checker=lambda host: host in {"cdn.ucweb.com", "img.ucweb.com"},
        )

    def test_preview_enqueue_and_retry_single_and_multi_ucdrive_shares(self):
        requests_log: list[httpx.Request] = []
        uc_resolver = self._build_resolver(requests_log)
        links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=FakeResolver(),
            ucdrive_resolver=uc_resolver,
            tor_ready=lambda: True,
            clock=lambda: 1000.0,
        )

        # 1. Single-file preview -> resolved_direct, pre-resolved enqueue avoids extra HTTP calls
        preview_single = links.preview({"sources": ["https://uc-share.com/s/Single11?la=en#frag"]})
        item = preview_single["items"][0]
        self.assertEqual(item["kind"], "resolved_direct")
        self.assertEqual(item["title"], "solo.mp4")
        f0 = item["files"][0]
        self.assertEqual(f0["source_url"], "https://drive.ucweb.com/s/Single11")
        calls_after_preview = len(requests_log)

        enq_single = links.enqueue({
            "sources": ["https://uc-share.com/s/Single11?la=en#frag"],
            "selections": {"0": ["f_one"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": f0["direct_url"],
                    "file_name": f0["file_name"],
                    "item_id": f0["item_id"],
                    "headers": f0["headers"],
                }
            },
        })
        self.assertEqual(enq_single["items"][0]["status"], "queued")
        self.assertEqual(len(requests_log), calls_after_preview)
        gid_single = enq_single["items"][0]["gid"]
        row = links.store.get(gid_single)
        self.assertEqual(row["kind"], "ucdrive")
        self.assertEqual(row["source_url"], "https://drive.ucweb.com/s/Single11")
        self.assertEqual(row["item_id"], "f_one")

        # Retry re-resolves via ucdrive_resolver.resolve_file
        links.cancel(gid_single)
        self.rpc.status[gid_single]["status"] = "error"
        retried = links.retry(gid_single)
        self.assertEqual(retried["status"], "queued")
        self.assertNotEqual(retried["gid"], gid_single)
        self.assertIsNone(links.store.get(gid_single))
        self.assertEqual(links.store.get(retried["gid"])["kind"], "ucdrive")

        # 2. Multi-file share preview -> album, enqueue selected file in album subdir
        preview_multi = links.preview({
            "sources": ["https://drive.ucweb.com/s/Multi222"],
            "resolver": "ucdrive",
        })
        multi_item = preview_multi["items"][0]
        self.assertEqual(multi_item["kind"], "album")
        self.assertEqual(multi_item["title"], "UC Album")
        self.assertEqual([f["item_id"] for f in multi_item["files"]], ["f_a", "f_b"])

        enq_multi = links.enqueue({
            "sources": ["https://drive.ucweb.com/s/Multi222"],
            "selections": {"0": ["f_b"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolver": "ucdrive",
        })
        self.assertEqual(len(enq_multi["items"]), 1)
        self.assertEqual(enq_multi["items"][0]["status"], "queued")
        gid_b = enq_multi["items"][0]["gid"]
        row_b = links.store.get(gid_b)
        self.assertEqual(row_b["kind"], "ucdrive")
        self.assertEqual(row_b["item_id"], "f_b")
        self.assertEqual(Path(row_b["destination"]).parent.name, "UC Album")


class VidoyFolderAria2LinksTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.rpc = FakeRpc()

    def tearDown(self):
        self.temporary.cleanup()

    def _build_resolver(self, requests_log: list[httpx.Request]) -> VidoyEmbedResolver:
        def handler(request: httpx.Request) -> httpx.Response:
            requests_log.append(request)
            host = request.url.host
            path = request.url.path
            if host == "xapd.online" and path == "/f/multiFolder":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=(
                        "<html><head><title>📂 Petualangan Roni</title></head><body>"
                        "<h1>Petualangan Roni</h1>"
                        '<div class="file-grid">'
                        '<article class="drive-file-card">'
                        '<a href="/d/vidA" class="thumb-link" aria-label="Ep1.mp4">'
                        '<img src="https://i.xapd.online/image/vidA.jpg"></a>'
                        '<a href="/d/vidA" class="file-name" title="Ep1.mp4">Ep1.mp4</a>'
                        "</article>"
                        '<article class="drive-file-card">'
                        '<a href="/d/vidB" class="thumb-link" aria-label="Ep2.mp4">'
                        '<img src="https://i.xapd.online/image/vidB.jpg"></a>'
                        '<a href="/d/vidB" class="file-name" title="Ep2.mp4">Ep2.mp4</a>'
                        "</article>"
                        "</div></body></html>"
                    ),
                )
            if host == "xapd.online" and path == "/f/soloFolder":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=(
                        "<html><body><h1>Solo</h1>"
                        '<div class="file-grid">'
                        '<article class="drive-file-card">'
                        '<a href="/d/vidSolo" class="thumb-link" aria-label="Solo.mp4">'
                        '<img src="https://i.xapd.online/image/vidSolo.jpg"></a>'
                        '<a href="/d/vidSolo" class="file-name" title="Solo.mp4">Solo.mp4</a>'
                        "</article>"
                        "</div></body></html>"
                    ),
                )
            if host == "xapd.online" and path in {"/d/vidA", "/d/vidB", "/d/vidSolo"}:
                vid = path.split("/")[-1]
                return httpx.Response(
                    200,
                    text=(
                        f"<html><head><title>{vid}.mp4</title></head><body>"
                        f'<video><source src="https://mp4-01.overfetch.video/s/sig/999/i/{vid}?token=secret" '
                        'type="video/mp4"/></video></body></html>'
                    ),
                )
            if host == "mp4-01.overfetch.video":
                return httpx.Response(206, content=b"\x00", headers={"Content-Range": "bytes 0-0/12345"})
            self.fail(f"unexpected request: {request.url}")

        return VidoyEmbedResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
        )

    def test_preview_selective_enqueue_single_fast_path_and_retry(self):
        requests_log: list[httpx.Request] = []
        vidoy_resolver = self._build_resolver(requests_log)
        links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=FakeResolver(),
            vidoy_resolver=vidoy_resolver,
            tor_ready=lambda: True,
            clock=lambda: 1000.0,
        )

        # 1. Multi-file folder preview -> kind="album"
        preview_multi = links.preview({"sources": ["https://xapd.online/f/multiFolder?p=1"]})
        item = preview_multi["items"][0]
        self.assertEqual(item["kind"], "album")
        self.assertEqual(item["title"], "Petualangan Roni")
        self.assertEqual([f["item_id"] for f in item["files"]], ["vidA", "vidB"])

        # 2. Selective enqueue of chosen item_id ("vidB" only)
        enq_multi = links.enqueue({
            "sources": ["https://xapd.online/f/multiFolder?p=1"],
            "selections": {"0": ["vidB"]},
            "directory": str(self.workspace),
            "route": "non",
        })
        self.assertEqual(len(enq_multi["items"]), 1)
        self.assertEqual(enq_multi["items"][0]["status"], "queued")
        gid_b = enq_multi["items"][0]["gid"]
        row_b = links.store.get(gid_b)
        self.assertEqual(row_b["source_url"], "https://xapd.online/d/vidB")
        self.assertEqual(row_b["item_id"], "vidB")
        self.assertEqual(Path(row_b["destination"]).parent.name, "Petualangan Roni")

        # 3. Retry of enqueued video task re-resolves cleanly via /d/vidB
        links.cancel(gid_b)
        self.rpc.status[gid_b]["status"] = "error"
        retried = links.retry(gid_b)
        self.assertEqual(retried["status"], "queued")
        self.assertNotEqual(retried["gid"], gid_b)
        self.assertIsNone(links.store.get(gid_b))
        retried_row = links.store.get(retried["gid"])
        self.assertEqual(retried_row["source_url"], "https://xapd.online/d/vidB")
        self.assertEqual(Path(retried_row["destination"]).parent.name, "Petualangan Roni")

        # 4. 1-file folder preview -> resolved_direct + pre-resolved enqueue avoids extra HTTP calls
        preview_solo = links.preview({"sources": ["https://xapd.online/f/soloFolder"]})
        solo_item = preview_solo["items"][0]
        self.assertEqual(solo_item["kind"], "resolved_direct")
        f0 = solo_item["files"][0]
        calls_after_solo_preview = len(requests_log)

        enq_solo = links.enqueue({
            "sources": ["https://xapd.online/f/soloFolder?p=1"],
            "selections": {"0": ["vidSolo"]},
            "directory": str(self.workspace),
            "route": "non",
            "resolved_items": {
                "0": {
                    "direct_url": f0["direct_url"],
                    "file_name": f0["file_name"],
                    "item_id": f0["item_id"],
                    "source_url": f0["source_url"],
                    "headers": f0["headers"],
                }
            },
        })
        self.assertEqual(enq_solo["items"][0]["status"], "queued")
        self.assertEqual(len(requests_log), calls_after_solo_preview)
        row_solo = links.store.get(enq_solo["items"][0]["gid"])
        self.assertEqual(row_solo["source_url"], "https://xapd.online/d/vidSolo")
        self.assertEqual(row_solo["item_id"], "vidSolo")


class VirtuaVixenAria2LinksTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.rpc = FakeRpc()

    def tearDown(self):
        self.temporary.cleanup()

    def _build_resolver(self):
        from tme3bot.worker.virtuavixen_hls import VirtuaVixenResolver

        master = (
            "https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php"
            "?stream_loader=11077&expire=999999&signature=topsecret"
        )
        data_item = (
            '{"sources":[{"src":"'
            + master
            + '","type":"application/x-mpegurl"}],"id":"11077","splash":"https://virtuavixen.b-cdn.net/s.jpg"}'
        ).replace('"', "&quot;")

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/model/petualangan-roni/":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=UTF-8"},
                    text=(
                        "<html><body><h1>Petualangan Roni</h1>"
                        '<article class="vve-card">'
                        '<a class="vve-card__link" href="https://virtuavixen.com/roni-1/" aria-label="Roni 1">'
                        '<img class="vve-card__img" data-src="https://virtuavixen.b-cdn.net/1.jpg"></a>'
                        "</article>"
                        '<article class="vve-card">'
                        '<a class="vve-card__link" href="https://virtuavixen.com/roni-2/" aria-label="Roni 2">'
                        '<img class="vve-card__img" data-src="https://virtuavixen.b-cdn.net/2.jpg"></a>'
                        "</article></body></html>"
                    ),
                )
            if path in {"/roni-1/", "/roni-2/", "/roni-solo/"}:
                title = path.strip("/").replace("-", " ").title()
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=UTF-8"},
                    text=(
                        f"<html><body><h1>{title}</h1>"
                        f'<div data-item="{data_item}"></div>'
                        "<div><h1>Are you 18 or older?</h1></div></body></html>"
                    ),
                )
            raise AssertionError(f"Unexpected request: {request.url}")

        return VirtuaVixenResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw)
        )

    def test_model_preview_selective_enqueue_single_lifecycle_and_no_sqlite_secrets(self):
        class FakeVvRunner:
            def __init__(self):
                self.enqueued: list[dict] = []
                self.cancelled: list[tuple[str, bool]] = []
                self.managed: set[str] = set()

            def is_managed(self, gid: str) -> bool:
                return gid in self.managed

            def enqueue(self, *, gid, source_url, destination, proxy_url=None, optional_cookie=""):
                self.enqueued.append({
                    "gid": gid,
                    "source_url": source_url,
                    "destination": Path(destination),
                    "proxy_url": proxy_url,
                    "optional_cookie": optional_cookie,
                })
                self.managed.add(gid)
                return True

            def cancel(self, gid: str, *, paused: bool = False) -> bool:
                self.cancelled.append((gid, paused))
                self.managed.discard(gid)
                return True

            def close(self) -> None:
                pass

        runner = FakeVvRunner()
        tor_state = {"ready": True}
        links = Aria2BunkrLinks(
            workspace_root=self.workspace,
            state_root=self.root / "database",
            rpc=self.rpc,
            resolver=FakeResolver(),
            virtuavixen_resolver=self._build_resolver(),
            virtuavixen_hls_runner=runner,
            tor_ready=lambda: tor_state["ready"],
            tor_proxy_url=lambda: "http://aria2:test-proxy-token@tts-1:8118",
            clock=lambda: 1000.0,
        )
        try:
            # 1. Model preview
            prev = links.preview({
                "sources": ["https://virtuavixen.com/model/petualangan-roni/"],
                "optional_cookie": "vv_cookie=super_secret_cookie",
            })
            item = prev["items"][0]
            self.assertEqual(item["kind"], "album")
            self.assertEqual(item["title"], "Petualangan Roni")
            self.assertEqual([f["item_id"] for f in item["files"]], ["roni-1", "roni-2"])

            # 2. Empty selection -> NO_ITEMS_SELECTED
            skipped = links.enqueue({
                "sources": ["https://virtuavixen.com/model/petualangan-roni/"],
                "selections": {"0": []},
                "directory": str(self.workspace),
                "route": "non",
            })
            self.assertEqual(
                skipped["items"],
                [{"source_index": 0, "status": "skipped", "reason_code": "NO_ITEMS_SELECTED"}],
            )

            # 3. Selective multi-file enqueue into album subdir
            enq_album = links.enqueue({
                "sources": ["https://virtuavixen.com/model/petualangan-roni/"],
                "selections": {"0": ["roni-2"]},
                "directory": str(self.workspace),
                "route": "non",
                "optional_cookie": "vv_cookie=super_secret_cookie",
            })
            self.assertEqual(len(enq_album["items"]), 1)
            gid_album = enq_album["items"][0]["gid"]
            self.assertTrue(gid_album.startswith("vv-"))
            self.assertEqual(enq_album["items"][0]["status"], "waiting")
            row_album = links.store.get(gid_album)
            self.assertEqual(row_album["kind"], "virtuavixen")
            self.assertEqual(row_album["source_url"], "https://virtuavixen.com/roni-2/")
            self.assertEqual(Path(row_album["destination"]).parent.name, "Petualangan Roni")
            self.assertEqual(runner.enqueued[-1]["optional_cookie"], "vv_cookie=super_secret_cookie")

            # 4. Single video enqueue + Tor unavailable check
            tor_state["ready"] = False
            enq_tor_fail = links.enqueue({
                "sources": ["https://virtuavixen.com/roni-solo/"],
                "selections": {"0": ["roni-solo"]},
                "directory": str(self.workspace),
                "route": "tor",
            })
            self.assertEqual(enq_tor_fail["items"][0]["reason_code"], "ARIA2_TOR_UNAVAILABLE")

            tor_state["ready"] = True
            enq_solo = links.enqueue({
                "sources": ["https://virtuavixen.com/roni-solo/"],
                "selections": {"0": ["roni-solo"]},
                "directory": str(self.workspace),
                "route": "non",
            })
            gid_solo = enq_solo["items"][0]["gid"]
            self.assertTrue(gid_solo.startswith("vv-"))

            # 5. Live progress + list_tasks without Aria2 RPC
            links._on_virtuavixen_update(gid_solo, {"status": "active", "completed_length": 4096, "total_length": 8192})
            listed = links.list_tasks()["items"]
            solo_task = next(t for t in listed if t["gid"] == gid_solo)
            self.assertEqual(solo_task["status"], "active")
            self.assertEqual(solo_task["completed_bytes"], 4096)
            self.assertEqual(solo_task["total_bytes"], 8192)
            self.assertFalse(solo_task["route_change_allowed"])
            self.assertFalse(solo_task["retryable"])

            # 6. Pause -> set_route -> resume
            paused = links.pause(gid_solo)
            self.assertEqual(paused["status"], "paused")
            solo_paused = next(t for t in links.list_tasks()["items"] if t["gid"] == gid_solo)
            self.assertTrue(solo_paused["route_change_allowed"])

            routed = links.set_route(gid_solo, "tor")
            self.assertEqual(routed["route"], "tor")

            resumed = links.resume(gid_solo, optional_cookie="vv_resume=resume_secret_cookie")
            self.assertEqual(resumed["status"], "waiting")
            self.assertEqual(runner.enqueued[-1]["proxy_url"], "http://aria2:test-proxy-token@tts-1:8118")
            self.assertEqual(runner.enqueued[-1]["optional_cookie"], "vv_resume=resume_secret_cookie")

            # 7. Cancel -> retry -> remove
            cancelled = links.cancel(gid_solo)
            self.assertEqual(cancelled["status"], "removed")
            solo_cancelled = next(t for t in links.list_tasks()["items"] if t["gid"] == gid_solo)
            self.assertTrue(solo_cancelled["retryable"])

            retried = links.retry(gid_solo, optional_cookie="vv_retry=retry_secret_cookie")
            new_gid = retried["gid"]
            self.assertNotEqual(new_gid, gid_solo)
            self.assertTrue(new_gid.startswith("vv-"))
            self.assertEqual(runner.enqueued[-1]["optional_cookie"], "vv_retry=retry_secret_cookie")
            self.assertIsNone(links.store.get(gid_solo))

            links.cancel(new_gid)
            removed = links.remove(new_gid)
            self.assertTrue(removed["removed"])
            self.assertIsNone(links.store.get(new_gid))

            # 8. tick() must not call Aria2 RPC for virtuavixen tasks
            links.tick()
            self.assertEqual(self.rpc.calls, [])

            # 9. SQLite must NEVER persist cookies or signed stream-loader.php URLs
            db_bytes = (self.root / "database" / "aria2-link-tasks.sqlite3").read_bytes()
            self.assertNotIn(b"super_secret_cookie", db_bytes)
            self.assertNotIn(b"resume_secret_cookie", db_bytes)
            self.assertNotIn(b"retry_secret_cookie", db_bytes)
            self.assertNotIn(b"stream-loader.php", db_bytes)
            self.assertNotIn(b"topsecret", db_bytes)
        finally:
            links.close()


if __name__ == "__main__":
    unittest.main()
