"""Isolated tests for Shared Link Map (> 6 GiB store, scan, sync, and API routes)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tme3bot.api.routes.pikpak import register_pikpak
from tme3bot.api.routes.shared_links import register_shared_links
from tme3bot.application.shared_links import (
    detect_aria2_folder_provider,
    evaluate_and_maybe_save_share,
    evaluate_aria2_album_preview,
    map_worker_task_status,
    scan_share_manifest,
    seed_shared_link_statuses_from_history,
    sync_shared_link_statuses,
    track_aria2_enqueue,
)
from tme3bot.domain.models import Actor, DomainError, Job, JobStatus
from tme3bot.infrastructure.job_store import SqliteJobRepository
from tme3bot.infrastructure.shared_links_store import (
    SHARED_LINK_THRESHOLD_BYTES,
    SqliteSharedLinkStore,
    redact_share_url,
    sanitize_error_message,
)

GIB = 1024 * 1024 * 1024


class FakeWorkerRegistry:
    def __init__(self, workers: dict[str, dict]) -> None:
        self._workers = workers

    def get(self, name: str):
        return self._workers.get(name)


class FakeDispatcher:
    def __init__(self) -> None:
        self.pikpak_tasks_calls: list[tuple[str, tuple]] = []
        self.aria2_tasks_calls: list[str] = []
        self.aria2_enqueue_calls: list[tuple[str, dict]] = []
        self.pikpak_tasks_response: dict = {"items": []}
        self.aria2_tasks_response: dict = {"items": []}
        self.aria2_enqueue_response: dict = {"items": []}

    def aria2_pikpak_tasks(self, worker: str, *args):
        self.pikpak_tasks_calls.append((worker, args))
        return self.pikpak_tasks_response

    def aria2_links_tasks(self, worker: str):
        self.aria2_tasks_calls.append(worker)
        return self.aria2_tasks_response

    def aria2_links_enqueue(self, worker: str, payload: dict):
        self.aria2_enqueue_calls.append((worker, payload))
        return self.aria2_enqueue_response


class SharedLinkStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "storage.db"
        self.key_path = Path(self.tmp.name) / "runtime-settings" / "settings.key"
        self.store = SqliteSharedLinkStore(self.db_path, self.key_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_redact_share_url_strips_query_fragment_and_userinfo(self) -> None:
        self.assertEqual(
            redact_share_url("https://user:pass@terabox.com/s/1abc?pwd=9999&token=secret#frag"),
            "https://terabox.com/s/1abc",
        )

    def test_encrypts_url_and_passcode_at_rest_and_never_returns_them_in_list(self) -> None:
        raw_url = "https://terabox.com/s/1xyz?secret=token123"
        saved = self.store.upsert_link(
            provider="terabox",
            url=raw_url,
            share_id="1xyz",
            title="Koleksi Besar",
            pass_code="pw77",
            pass_code_token="tok99",
            total_bytes=7 * GIB,
            files=[{"file_key": "f1", "file_name": "a.mkv", "size_bytes": 7 * GIB}],
        )
        self.assertEqual(saved["url_display"], "https://terabox.com/s/1xyz")
        self.assertTrue(saved["has_pass_code"])
        self.assertTrue(saved["has_token"])
        self.assertNotIn("secret=token123", str(saved))
        self.assertNotIn("pw77", str(saved))
        self.assertNotIn("tok99", str(saved))

        conn = sqlite3.connect(str(self.db_path))
        row = conn.execute("SELECT url_display, url_ciphertext, pass_code_ciphertext FROM shared_links").fetchone()
        conn.close()
        self.assertEqual(row[0], "https://terabox.com/s/1xyz")
        self.assertNotIn(b"token123", row[1])
        self.assertNotIn(b"pw77", row[2])
        self.assertNotIn(b"tok99", row[2])

        secrets = self.store.get_link_secrets(saved["link_id"])
        self.assertEqual(
            secrets,
            {"url": raw_url, "pass_code": "pw77", "pass_code_token": "tok99"},
        )

    def test_upsert_preserves_complete_status_and_delete_removes_only_db_rows(self) -> None:
        saved = self.store.upsert_link(
            provider="pikpak",
            url="https://mypikpak.com/s/abc",
            share_id="abc",
            total_bytes=8 * GIB,
            files=[
                {"file_key": "f1", "file_name": "one.mp4", "size_bytes": 4 * GIB, "status": "complete"},
                {"file_key": "f2", "file_name": "two.mp4", "size_bytes": 4 * GIB, "status": "failed"},
            ],
        )
        self.store.upsert_link(
            provider="pikpak",
            url="https://mypikpak.com/s/abc",
            share_id="abc",
            files=[
                {"file_key": "f1", "file_name": "one.mp4", "size_bytes": 4 * GIB, "status": "pending"},
                {"file_key": "f3", "file_name": "three.mp4", "size_bytes": 100, "status": "pending"},
            ],
        )
        detail = self.store.get_link(saved["link_id"])
        assert detail is not None
        by_key = {f["file_key"]: f["status"] for f in detail["files"]}
        self.assertEqual(by_key["f1"], "complete")
        self.assertEqual(by_key["f2"], "failed")
        self.assertEqual(by_key["f3"], "pending")

        self.assertTrue(self.store.delete_link(saved["link_id"]))
        self.assertIsNone(self.store.get_link(saved["link_id"]))
        self.assertFalse(self.store.delete_link(saved["link_id"]))


class SharedLinkApplicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SqliteSharedLinkStore(
            Path(self.tmp.name) / "storage.db",
            Path(self.tmp.name) / "settings.key",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_scan_share_manifest_recurses_and_respects_caps(self) -> None:
        tree = {
            "dir1": {"items": [{"id": "f2", "kind": "drive#file", "name": "b.mp4", "size": 3 * GIB}, {"id": "dir2", "kind": "drive#folder", "name": "nested"}]},
            "dir2": {"items": [{"id": "f3", "kind": "drive#file", "name": "c.mp4", "size": 4 * GIB}]},
        }
        files, total, complete = scan_share_manifest(
            initial_items=[
                {"id": "f1", "kind": "drive#file", "name": "a.mp4", "size": GIB},
                {"id": "dir1", "kind": "drive#folder", "name": "sub"},
            ],
            fetch_folder=lambda fid: tree[fid],
        )
        real_files = [f for f in files if f["kind"] == "file"]
        folders = [f for f in files if f["kind"] == "folder"]
        self.assertEqual(len(real_files), 3)
        self.assertEqual(len(folders), 2)
        self.assertTrue(all(f["task_ref"] == "scanned" for f in folders))
        self.assertEqual(total, 8 * GIB)
        self.assertTrue(complete)

        # When max_folders cap is hit, remaining folders are preserved as unscanned placeholders
        # AND their upstream size/total_count contribute to total_bytes without scanning them
        capped_items, capped_total, complete_capped = scan_share_manifest(
            initial_items=[
                {"id": f"d{i}", "kind": "drive#folder", "name": f"Folder {i}", "size": GIB, "total_count": 12}
                for i in range(10)
            ],
            fetch_folder=lambda fid: {"items": [{"id": f"f-{fid}", "kind": "drive#file", "name": f"{fid}.mp4", "size": GIB}]},
            max_folders=2,
            max_depth=5,
        )
        self.assertFalse(complete_capped)
        self.assertEqual(capped_total, 10 * GIB)
        capped_folders = [f for f in capped_items if f["kind"] == "folder"]
        self.assertEqual(len(capped_folders), 10)
        self.assertEqual(sum(1 for f in capped_folders if f["task_ref"] == "scanned"), 2)
        self.assertEqual(sum(1 for f in capped_folders if f["task_ref"] == ""), 8)
        self.assertTrue(all(f["size_bytes"] == GIB and f["item_count"] == 12 for f in capped_folders))

    def test_threshold_strictly_greater_than_6_gib(self) -> None:
        under = evaluate_and_maybe_save_share(
            self.store,
            provider="yandex",
            url="https://disk.yandex.ru/d/exact6",
            inspect_result={
                "share_id": "exact6",
                "items": [{"id": "f1", "kind": "drive#file", "name": "exact.bin", "size": SHARED_LINK_THRESHOLD_BYTES}],
            },
        )
        self.assertFalse(under["exceeds_6gb"])
        self.assertFalse(under["saved"])
        self.assertEqual(self.store.list_links(), [])

        over = evaluate_and_maybe_save_share(
            self.store,
            provider="yandex",
            url="https://disk.yandex.ru/d/over6",
            inspect_result={
                "share_id": "over6",
                "items": [{"id": "f1", "kind": "drive#file", "name": "over.bin", "size": SHARED_LINK_THRESHOLD_BYTES + 1}],
            },
        )
        self.assertTrue(over["exceeds_6gb"])
        self.assertTrue(over["saved"])
        self.assertEqual(len(self.store.list_links()), 1)

    def test_sync_statuses_handles_pikpak_and_aria2_shapes(self) -> None:
        self.assertEqual(map_worker_task_status("error"), "failed")
        self.assertEqual(map_worker_task_status("completed"), "complete")
        self.assertEqual(map_worker_task_status("downloading"), "running")
        self.assertEqual(map_worker_task_status("held"), "queued")

        pp = self.store.upsert_link(
            provider="terabox",
            url="https://terabox.com/s/1tb",
            share_id="1tb",
            last_worker="local",
            last_batch_id="batch-1",
            total_bytes=7 * GIB,
            files=[
                {"file_key": "10", "file_name": "a.mp4", "status": "queued", "worker": "local", "batch_id": "batch-1"},
                {"file_key": "20", "file_name": "b.mp4", "status": "queued", "worker": "local", "batch_id": "batch-1"},
            ],
        )
        synced = sync_shared_link_statuses(
            self.store,
            pp["link_id"],
            fetch_pikpak_tasks=lambda worker, bid: {
                "items": [
                    {"file_id": "10", "file_name": "a.mp4", "batch_id": "batch-1", "status": "complete", "total_length": 4 * GIB},
                    {"file_id": "20", "file_name": "b.mp4", "batch_id": "batch-1", "status": "error", "reason_message": "HTTP 403"},
                ]
            },
        )
        assert synced is not None
        self.assertEqual(synced["completed_files"], 1)
        self.assertEqual(synced["failed_files"], 1)

        bk = self.store.upsert_link(
            provider="bunkr",
            url="https://bunkr.si/a/abc123",
            last_worker="utama",
            files=[{"file_key": "item-1", "file_name": "clip.mp4", "status": "queued", "worker": "utama", "task_ref": "gid-1"}],
        )
        synced_bk = sync_shared_link_statuses(
            self.store,
            bk["link_id"],
            fetch_aria2_tasks=lambda worker: {
                "items": [{"gid": "gid-1", "item_id": "item-1", "file_name": "clip.mp4", "status": "active", "total_length": 5000}]
            },
        )
        assert synced_bk is not None
        self.assertEqual(synced_bk["active_files"], 1)
        self.assertEqual(detect_aria2_folder_provider("https://bunkr.si/a/xyz"), "bunkr")
        self.assertEqual(detect_aria2_folder_provider("https://drive.uc.cn/s/xyz"), "ucdrive")


class SharedLinkRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SqliteSharedLinkStore(
            Path(self.tmp.name) / "storage.db",
            Path(self.tmp.name) / "settings.key",
        )
        self.dispatcher = FakeDispatcher()
        self.registry = FakeWorkerRegistry({
            "utama": {"name": "utama", "enabled": True},
            "worker2": {"name": "worker2", "enabled": True},
            "disabled": {"name": "disabled", "enabled": False},
        })
        self.context = SimpleNamespace(
            shared_link_store=self.store,
            worker_registry=self.registry,
            worker_dispatcher=self.dispatcher,
            terabox_share_service=object(),
            yandex_share_service=object(),
            pikpak_service=None,
            control_plane=None,
        )
        self.app = FastAPI()

        @self.app.exception_handler(DomainError)
        async def _handle_domain(_, exc: DomainError):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

        def _actor():
            return Actor(telegram_user_id=12345, profile="default", authorized=True)

        register_shared_links(self.app, self.context, current_actor=_actor)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_manual_save_list_sync_delete_without_leaking_secrets(self) -> None:
        create = self.client.post(
            "/api/v1/shared-links",
            json={
                "provider": "bunkr",
                "url": "https://bunkr.si/a/album1?token=supersecret",
                "title": "Album Satu",
                "pass_code": "pw123",
                "last_worker": "utama",
                "last_directory": "/workspace/bunkr",
                "files": [
                    {"file_key": "k1", "file_name": "v1.mp4", "status": "failed"},
                    {"file_key": "k2", "file_name": "v2.mp4", "status": "complete"},
                ],
            },
        )
        self.assertEqual(create.status_code, 201)
        item = create.json()["item"]
        self.assertEqual(item["saved_reason"], "manual")
        self.assertEqual(item["url_display"], "https://bunkr.si/a/album1")
        self.assertNotIn("supersecret", create.text)
        self.assertNotIn("pw123", create.text)

        self.dispatcher.aria2_tasks_response = {
            "items": [{"gid": "g1", "item_id": "k1", "file_name": "v1.mp4", "status": "complete"}]
        }
        detail = self.client.get(f"/api/v1/shared-links/{item['link_id']}?sync=true")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["item"]["completed_files"], 2)
        self.assertNotIn("supersecret", detail.text)

        deleted = self.client.delete(f"/api/v1/shared-links/{item['link_id']}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.client.get(f"/api/v1/shared-links/{item['link_id']}").status_code, 404)

    def test_retry_defaults_to_last_worker_and_allows_override(self) -> None:
        saved = self.store.upsert_link(
            provider="bunkr",
            url="https://bunkr.si/a/retry1?tok=hidden",
            title="Retry Album",
            last_worker="utama",
            last_directory="/workspace/dl",
            last_route="tor",
            files=[
                {"file_key": "k1", "file_name": "bad.mp4", "status": "failed"},
                {"file_key": "k2", "file_name": "ok.mp4", "status": "complete"},
            ],
        )
        self.dispatcher.aria2_enqueue_response = {
            "items": [{"file_name": "bad.mp4", "gid": "new-gid-1", "status": "queued"}]
        }

        res_default = self.client.post(f"/api/v1/shared-links/{saved['link_id']}/retry", json={})
        self.assertEqual(res_default.status_code, 202)
        self.assertEqual(res_default.json()["worker"], "utama")
        self.assertEqual(res_default.json()["retried_file_keys"], ["k1"])
        self.assertNotIn("hidden", res_default.text)
        self.assertEqual(self.dispatcher.aria2_enqueue_calls[0][0], "utama")
        self.assertEqual(
            self.dispatcher.aria2_enqueue_calls[0][1]["sources"],
            ["https://bunkr.si/a/retry1?tok=hidden"],
        )

        # Mark failed again and retry on overridden worker
        self.store.update_file_statuses(saved["link_id"], [{"file_key": "k1", "status": "failed"}])
        res_override = self.client.post(
            f"/api/v1/shared-links/{saved['link_id']}/retry",
            json={"worker": "worker2", "directory": "/workspace/other"},
        )
        self.assertEqual(res_override.status_code, 202)
        self.assertEqual(res_override.json()["worker"], "worker2")
        self.assertEqual(self.dispatcher.aria2_enqueue_calls[1][0], "worker2")

        # No failed files left -> 409
        res_empty = self.client.post(f"/api/v1/shared-links/{saved['link_id']}/retry", json={})
        self.assertEqual(res_empty.status_code, 409)

        # Disabled worker -> 409
        res_disabled = self.client.post(
            f"/api/v1/shared-links/{saved['link_id']}/retry",
            json={"worker": "disabled", "file_keys": ["k1"]},
        )
        self.assertEqual(res_disabled.status_code, 409)

    def test_retry_terabox_uses_decrypted_secrets_server_side(self) -> None:
        saved = self.store.upsert_link(
            provider="terabox",
            url="https://terabox.com/s/1sec?surl=abc",
            share_id="1sec",
            pass_code="9876",
            last_worker="utama",
            last_directory="/workspace/tb",
            total_bytes=8 * GIB,
            files=[{"file_key": "f9", "file_name": "big.mkv", "size_bytes": 8 * GIB, "status": "failed"}],
        )
        with patch("tme3bot.api.routes.shared_links.submit_terabox_share_download_job") as submit_mock:
            submit_mock.return_value = {"batch_id": "tb-batch-2", "job_id": "tb-job-2"}
            res = self.client.post(f"/api/v1/shared-links/{saved['link_id']}/retry", json={})
        self.assertEqual(res.status_code, 202)
        self.assertEqual(submit_mock.call_args.kwargs["share_url"], "https://terabox.com/s/1sec?surl=abc")
        self.assertEqual(submit_mock.call_args.kwargs["pass_code"], "9876")
        self.assertNotIn("9876", res.text)

    def test_retry_allows_explicit_complete_file_and_rejects_unknown_keys_or_path_traversal(self) -> None:
        saved = self.store.upsert_link(
            provider="bunkr",
            url="https://bunkr.si/a/guards",
            last_worker="utama",
            last_directory="/workspace/ok",
            files=[
                {"file_key": "k-run", "file_name": "run.mp4", "status": "running"},
                {"file_key": "k-done", "file_name": "done.mp4", "status": "complete"},
                {"file_key": "k-fail", "file_name": "fail.mp4", "status": "failed"},
            ],
        )
        # Active running file and unknown keys are rejected -> 409
        res_unknown = self.client.post(
            f"/api/v1/shared-links/{saved['link_id']}/retry",
            json={"file_keys": ["k-run", "does-not-exist"]},
        )
        self.assertEqual(res_unknown.status_code, 409)

        # Explicit complete file is allowed (status is informational)
        self.dispatcher.aria2_enqueue_response = {
            "items": [{"file_name": "done.mp4", "gid": "g-redl", "status": "queued"}]
        }
        res_complete = self.client.post(
            f"/api/v1/shared-links/{saved['link_id']}/retry",
            json={"file_keys": ["k-done"]},
        )
        self.assertEqual(res_complete.status_code, 202)
        self.assertEqual(res_complete.json()["retried_file_keys"], ["k-done"])

        # Path traversal still rejected
        res_traversal = self.client.post(
            f"/api/v1/shared-links/{saved['link_id']}/retry",
            json={"file_keys": ["k-fail"], "directory": "/etc/passwd"},
        )
        self.assertIn(res_traversal.status_code, {400, 422})

    def test_seeds_initial_statuses_from_gateway_job_history_and_persists_to_db(self) -> None:
        job_repo = SqliteJobRepository(Path(self.tmp.name) / "jobs.db")
        job_repo.create(
            Job(
                id="job-hist-1",
                kind="pikpak_download",
                profile="default",
                actor_user_id=12345,
                worker="utama",
                status=JobStatus.SUCCEEDED,
                payload={
                    "source": "share_import",
                    "provider": "terabox",
                    "share_id": "1hist",
                    "batch_id": "tb-old-1",
                    "directory": "/workspace/history-dir",
                    "selections": [
                        {"id": "f-done", "name": "done.mkv", "path": "/FolderA/done.mkv"},
                    ],
                },
            )
        )
        job_repo.create(
            Job(
                id="job-hist-2",
                kind="pikpak_download",
                profile="default",
                actor_user_id=12345,
                worker="utama",
                status=JobStatus.FAILED,
                payload={
                    "source": "share_import",
                    "provider": "terabox",
                    "share_id": "1hist",
                    "batch_id": "tb-old-2",
                    "directory": "/workspace/history-dir",
                    "selections": [
                        {"id": "f-fail", "name": "bad.mkv", "path": "/FolderA/bad.mkv"},
                    ],
                },
                error={"code": "UPSTREAM_403", "message": "HTTP 403 https://cdn.tb/x?sig=secret"},
            )
        )
        saved = self.store.upsert_link(
            provider="terabox",
            url="https://terabox.com/s/1hist",
            share_id="1hist",
            total_bytes=8 * GIB,
            files=[
                {"file_key": "f-done", "file_name": "done.mkv", "relative_path": "/FolderA/done.mkv", "size_bytes": 4 * GIB},
                {"file_key": "f-fail", "file_name": "bad.mkv", "relative_path": "/FolderA/bad.mkv", "size_bytes": 2 * GIB},
                {"file_key": "f-new", "file_name": "new.mkv", "relative_path": "/FolderA/new.mkv", "size_bytes": 2 * GIB},
            ],
        )
        seeded = seed_shared_link_statuses_from_history(self.store, job_repo, saved["link_id"])
        assert seeded is not None
        self.assertEqual(seeded["last_worker"], "utama")
        self.assertEqual(seeded["last_directory"], "/workspace/history-dir")
        by_key = {f["file_key"]: f for f in seeded["files"]}
        self.assertEqual(by_key["f-done"]["status"], "complete")
        self.assertEqual(by_key["f-fail"]["status"], "failed")
        self.assertNotIn("sig=secret", by_key["f-fail"]["error_message"])
        self.assertEqual(by_key["f-new"]["status"], "pending")

        # Persisted in DB even without re-running history seed
        reloaded = self.store.get_link(saved["link_id"])
        assert reloaded is not None
        self.assertEqual(reloaded["completed_files"], 1)
        self.assertEqual(reloaded["failed_files"], 1)
        self.assertEqual(reloaded["pending_files"], 1)

    def test_browse_endpoint_lazily_loads_unscanned_folder_and_caches_children(self) -> None:
        class FakePikpakBrowseSvc:
            def inspect_share(self, url, pass_code="", parent_id="", pass_code_token=""):
                if parent_id == "dir-99":
                    return {
                        "share_id": "pk-many",
                        "pass_code_token": "tok-1",
                        "items": [
                            {"id": "f-99a", "kind": "drive#file", "name": "clip.mp4", "size": 500},
                            {"id": "dir-99sub", "kind": "drive#folder", "name": "Nested", "size": 2 * GIB, "total_count": 7},
                        ],
                    }
                return {"share_id": "pk-many", "pass_code_token": "tok-1", "items": []}

        self.context.pikpak_service = FakePikpakBrowseSvc()
        saved = self.store.upsert_link(
            provider="pikpak",
            url="https://mypikpak.com/s/pk-many",
            share_id="pk-many",
            pass_code_token="tok-1",
            total_bytes=500,
            size_complete=False,
            estimated_exceeds_6gb=False,
            saved_reason="manual",
            files=[
                {"file_key": "dir-99", "file_name": "Subfolder 99", "relative_path": "Subfolder 99", "kind": "folder", "task_ref": ""},
            ],
        )
        # Folder placeholder is NOT counted in total_files
        self.assertEqual(saved["total_files"], 0)

        res = self.client.post(
            f"/api/v1/shared-links/{saved['link_id']}/browse",
            json={"folder_key": "dir-99", "folder_path": "Subfolder 99"},
        )
        self.assertEqual(res.status_code, 200)
        item = res.json()["item"]
        self.assertEqual(item["total_files"], 1)
        self.assertFalse(item["size_complete"])
        self.assertEqual(item["saved_reason"], "manual")
        by_key = {f["file_key"]: f for f in item["files"]}
        self.assertEqual(by_key["dir-99"]["task_ref"], "scanned")
        self.assertEqual(by_key["f-99a"]["relative_path"], "Subfolder 99/clip.mp4")
        self.assertEqual(by_key["dir-99sub"]["kind"], "folder")
        self.assertEqual(by_key["dir-99sub"]["task_ref"], "")
        self.assertEqual(by_key["dir-99sub"]["size_bytes"], 2 * GIB)
        self.assertEqual(by_key["dir-99sub"]["item_count"], 7)

    def test_browse_endpoint_resolves_folder_key_from_path_and_backfills_legacy_child_metadata(self) -> None:
        class FakePikpakLegacySvc:
            def inspect_share(self, url, pass_code="", parent_id="", pass_code_token=""):
                if parent_id == "dir-root":
                    return {
                        "share_id": "pk-legacy",
                        "pass_code_token": "tok-1",
                        "items": [
                            {"id": "dir-1", "kind": "drive#folder", "name": "1", "size": GIB, "total_count": 65},
                            {"id": "dir-2", "kind": "drive#folder", "name": "2", "size": 500 * 1024 * 1024, "total_count": 25},
                        ],
                    }
                return {"share_id": "pk-legacy", "pass_code_token": "tok-1", "items": []}

        self.context.pikpak_service = FakePikpakLegacySvc()
        saved = self.store.upsert_link(
            provider="pikpak",
            url="https://mypikpak.com/s/pk-legacy",
            share_id="pk-legacy",
            pass_code_token="tok-1",
            total_bytes=10 * GIB,
            size_complete=False,
            estimated_exceeds_6gb=True,
            saved_reason="auto_over_6gb",
            files=[
                {"file_key": "dir-root", "file_name": "Root Album", "relative_path": "Root Album", "kind": "folder", "task_ref": "scanned"},
                {"file_key": "dir-1", "file_name": "1", "relative_path": "Root Album/1", "kind": "folder", "size_bytes": None, "item_count": 0, "status": "complete", "task_ref": "scanned"},
                {"file_key": "dir-2", "file_name": "2", "relative_path": "Root Album/2", "kind": "folder", "size_bytes": None, "item_count": 0, "status": "pending", "task_ref": ""},
            ],
        )

        # Even if folder_key is omitted, folder_path resolves dir-root and backfills size_bytes + item_count
        res = self.client.post(
            f"/api/v1/shared-links/{saved['link_id']}/browse",
            json={"folder_key": "", "folder_path": "Root Album"},
        )
        self.assertEqual(res.status_code, 200)
        by_key = {f["file_key"]: f for f in res.json()["item"]["files"]}
        self.assertEqual(by_key["dir-1"]["size_bytes"], GIB)
        self.assertEqual(by_key["dir-1"]["item_count"], 65)
        self.assertEqual(by_key["dir-1"]["status"], "complete")
        self.assertEqual(by_key["dir-1"]["task_ref"], "scanned")
        self.assertEqual(by_key["dir-2"]["size_bytes"], 500 * 1024 * 1024)
        self.assertEqual(by_key["dir-2"]["item_count"], 25)

    def test_retry_pikpak_refreshes_expired_token_and_yandex_retries(self) -> None:
        class FakePikpakSvc:
            def inspect_share(self, url, pass_code="", parent_id=""):
                return {"share_id": "pk1", "pass_code_token": "fresh-tok", "items": []}

            def active_account_id(self):
                return "acc-1"

        self.context.pikpak_service = FakePikpakSvc()
        pk = self.store.upsert_link(
            provider="pikpak",
            url="https://mypikpak.com/s/pk1",
            share_id="pk1",
            pass_code="pw1",
            pass_code_token="old-tok",
            last_worker="utama",
            last_directory="/workspace/pk",
            files=[{"file_key": "f1", "file_name": "one.mp4", "status": "failed"}],
        )
        with patch("tme3bot.api.routes.shared_links.submit_pikpak_share_import_download_job") as submit_pk:
            submit_pk.side_effect = [
                DomainError("TOKEN_EXPIRED", "Token kedaluwarsa", status_code=403),
                {"batch_id": "pk-b2", "job_id": "pk-j2"},
            ]
            res_pk = self.client.post(f"/api/v1/shared-links/{pk['link_id']}/retry", json={})
        self.assertEqual(res_pk.status_code, 202)
        self.assertEqual(submit_pk.call_count, 2)
        self.assertEqual(submit_pk.call_args_list[1].kwargs["pass_code_token"], "fresh-tok")
        self.assertEqual(
            self.store.get_link_secrets(pk["link_id"]),
            {"url": "https://mypikpak.com/s/pk1", "pass_code": "pw1", "pass_code_token": "fresh-tok"},
        )

        yx = self.store.upsert_link(
            provider="yandex",
            url="https://disk.yandex.ru/d/yx1",
            share_id="yx1",
            last_worker="utama",
            last_directory="/workspace/yx",
            files=[{"file_key": "y1", "file_name": "vid.mp4", "relative_path": "/sub/vid.mp4", "status": "failed"}],
        )
        with patch("tme3bot.api.routes.shared_links.submit_yandex_share_download_job") as submit_yx:
            submit_yx.return_value = {"batch_id": "yx-b1", "job_id": "yx-j1"}
            res_yx = self.client.post(f"/api/v1/shared-links/{yx['link_id']}/retry", json={})
        self.assertEqual(res_yx.status_code, 202)
        self.assertEqual(submit_yx.call_args.kwargs["selections"][0]["path"], "/sub/vid.mp4")

    def test_error_sanitization_secret_merge_upstream_path_and_multi_source_tracking(self) -> None:
        self.assertEqual(
            sanitize_error_message("failed GET https://cdn.example.com/v.mp4?sig=SECRET123&exp=9"),
            "failed GET https://cdn.example.com/v.mp4",
        )

        saved = self.store.upsert_link(
            provider="pikpak",
            url="https://mypikpak.com/s/merge1",
            share_id="merge1",
            pass_code="pw-orig",
            pass_code_token="tok-orig",
        )
        # Updating only pass_code preserves pass_code_token
        self.store.upsert_link(
            provider="pikpak",
            url="https://mypikpak.com/s/merge1",
            share_id="merge1",
            pass_code="pw-new",
            pass_code_token="",
        )
        self.assertEqual(
            self.store.get_link_secrets(saved["link_id"]),
            {"url": "https://mypikpak.com/s/merge1", "pass_code": "pw-new", "pass_code_token": "tok-orig"},
        )

        # Upstream path preserved during scan
        files, total, complete = scan_share_manifest(
            initial_items=[{"id": "d1", "kind": "drive#folder", "name": "Wrap", "path": "/Wrap"}],
            fetch_folder=lambda _: {
                "items": [{"id": "f1", "kind": "drive#file", "name": "a.mp4", "path": "/ActualRoot/Wrap/a.mp4", "size": 7 * GIB}]
            },
        )
        self.assertTrue(complete)
        self.assertEqual(total, 7 * GIB)
        self.assertEqual(files[0]["relative_path"], "/ActualRoot/Wrap/a.mp4")

        # Duplicate file names do not collide on Aria2 sync or multi-source enqueue
        items = [
            {
                "source_index": 0,
                "kind": "album",
                "title": "UC Folder",
                "files": [
                    {"item_id": "u1", "file_name": "dup.mp4", "size_bytes": 4 * GIB},
                    {"item_id": "u2", "file_name": "dup.mp4", "size_bytes": 4 * GIB},
                ],
            }
        ]
        evaluate_aria2_album_preview(
            self.store,
            worker="utama",
            sources=["https://drive.uc.cn/s/uc1", "https://bunkr.si/a/other"],
            items=items,
            resolver_hint="auto",
        )
        self.assertTrue(items[0]["shared_link"]["saved"])
        track_aria2_enqueue(
            self.store,
            worker="utama",
            body={
                "sources": ["https://drive.uc.cn/s/uc1", "https://bunkr.si/a/other"],
                "directory": "/workspace/uc",
                "route": "non",
            },
            result_items=[{"source_index": 0, "item_id": "u1", "file_name": "dup.mp4", "gid": "g-u1", "status": "queued"}],
        )
        uc_detail = self.store.get_link(items[0]["shared_link"]["link_id"])
        assert uc_detail is not None
        by_key = {f["file_key"]: f["status"] for f in uc_detail["files"]}
        self.assertEqual(by_key["u1"], "queued")
        self.assertEqual(by_key["u2"], "pending")

        # Sync via unique gid keeps u2 untouched despite identical file_name
        synced = sync_shared_link_statuses(
            self.store,
            items[0]["shared_link"]["link_id"],
            fetch_aria2_tasks=lambda _: {
                "items": [{"gid": "g-u1", "file_name": "dup.mp4", "status": "complete"}]
            },
        )
        assert synced is not None
        by_key_after = {f["file_key"]: f["status"] for f in synced["files"]}
        self.assertEqual(by_key_after["u1"], "complete")
        self.assertEqual(by_key_after["u2"], "pending")

    def test_pikpak_inspect_route_auto_saves_over_6gb_and_attaches_metadata(self) -> None:
        class FakeTeraBoxSvc:
            def inspect_share(self, url, pass_code="", parent_id=""):
                if not parent_id:
                    return {
                        "provider": "terabox",
                        "share_id": "1auto",
                        "title": "TB Auto",
                        "needs_pass_code": False,
                        "items": [{"id": "d1", "kind": "drive#folder", "name": "Sub", "path": "/Sub"}],
                    }
                return {
                    "items": [{"id": "f1", "kind": "drive#file", "name": "huge.mkv", "path": "/Sub/huge.mkv", "size": 7 * GIB}]
                }

        app = FastAPI()

        @app.exception_handler(DomainError)
        async def _handle_domain(_, exc: DomainError):
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

        ctx = SimpleNamespace(
            shared_link_store=self.store,
            terabox_share_service=FakeTeraBoxSvc(),
            yandex_share_service=None,
            pikpak_service=None,
            worker_registry=self.registry,
            worker_dispatcher=self.dispatcher,
            config=SimpleNamespace(rclone_config_path="/tmp/none.conf"),
        )
        register_pikpak(app, ctx, current_actor=lambda: Actor(telegram_user_id=1, profile="default", authorized=True))
        client = TestClient(app)
        res = client.post(
            "/api/v1/pikpak/shares/inspect",
            json={"url": "https://terabox.com/s/1auto", "pass_code": "1234", "parent_id": ""},
        )
        self.assertEqual(res.status_code, 200)
        meta = res.json()["shared_link"]
        self.assertTrue(meta["saved"])
        self.assertTrue(meta["exceeds_6gb"])
        detail = self.store.get_link(meta["link_id"])
        assert detail is not None
        real_files = [f for f in detail["files"] if f["kind"] == "file"]
        self.assertEqual(real_files[0]["relative_path"], "/Sub/huge.mkv")
        self.assertNotIn("1234", res.text)

    def test_terabox_scan_and_browse_use_folder_path_not_fs_id(self) -> None:
        seen_parents: list[str] = []

        class FakeTeraBoxPathSvc:
            def inspect_share(self, url, pass_code="", parent_id=""):
                seen_parents.append(parent_id)
                if parent_id == "/RootSub":
                    return {
                        "items": [
                            {"id": "fs-99", "kind": "drive#file", "name": "vid.mp4", "path": "/RootSub/vid.mp4", "size": 7 * GIB}
                        ]
                    }
                return {"items": []}

        self.context.terabox_share_service = FakeTeraBoxPathSvc()
        files, total, complete = scan_share_manifest(
            initial_items=[{"id": "fs-dir-1", "kind": "drive#folder", "name": "RootSub", "path": "/RootSub"}],
            fetch_folder=lambda pid: FakeTeraBoxPathSvc().inspect_share("", parent_id=pid),
            use_path_as_parent_id=True,
        )
        self.assertTrue(complete)
        self.assertEqual(total, 7 * GIB)
        self.assertEqual(seen_parents, ["/RootSub"])

        seen_parents.clear()
        saved = self.store.upsert_link(
            provider="terabox",
            url="https://www.1024tera.com/sharing/link?surl=8MpNcPiypBtzWnXbHFwjHA",
            share_id="8MpNcPiypBtzWnXbHFwjHA",
            files=[{"file_key": "fs-dir-1", "file_name": "RootSub", "relative_path": "/RootSub", "kind": "folder", "task_ref": ""}],
        )
        res = self.client.post(
            f"/api/v1/shared-links/{saved['link_id']}/browse",
            json={"folder_key": "fs-dir-1", "folder_path": "RootSub"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(seen_parents, ["/RootSub"])

    def test_reference_links_fixture_provider_detection_and_bunkr_size_parsing(self) -> None:
        import json
        from tme3bot.terabox import detect_share_provider
        from tme3bot.worker.aria2_bunkr import parse_human_size_bytes

        fixture = Path(__file__).resolve().parent / "fixtures" / "shared_link_references.json"
        data = json.loads(fixture.read_text(encoding="utf-8"))
        links = data["links"]
        self.assertEqual(len(links), 6)
        for entry in links:
            prov = entry["provider"]
            url = entry["url"]
            if prov in {"yandex", "terabox", "pikpak"}:
                self.assertEqual(detect_share_provider(url), prov)
            elif prov in {"bunkr", "ucdrive"}:
                self.assertEqual(detect_aria2_folder_provider(url), prov)
            elif prov == "vidoy":
                # Dynamic Vidoy mirrors (e.g. xapd.online) rely on worker-returned provider or resolver hint
                self.assertEqual(detect_aria2_folder_provider(url, "vidoy"), "vidoy")

        self.assertEqual(parse_human_size_bytes("57.31 MB"), int(round(57.31 * 1024 * 1024)))
        self.assertEqual(parse_human_size_bytes("1.5 GB"), int(round(1.5 * 1024 ** 3)))
        self.assertIsNone(parse_human_size_bytes("no size here"))

        # Worker-returned provider="vidoy" is trusted for dynamic mirrors like xapd.online
        xapd_items = [
            {
                "source_index": 0,
                "provider": "vidoy",
                "kind": "album",
                "title": "Xapd Folder",
                "files": [{"item_id": "v1", "file_name": "clip.mp4", "size_bytes": None}],
            }
        ]
        evaluate_aria2_album_preview(
            self.store,
            worker="utama",
            sources=["https://xapd.online/f/ayxhuqtpjj0"],
            items=xapd_items,
            resolver_hint="auto",
        )
        self.assertEqual(xapd_items[0]["shared_link"]["provider"], "vidoy")

        # Root refresh via POST /browse with empty folder_key pulls root items from source
        res_root = self.client.post(
            "/api/v1/shared-links",
            json={
                "provider": "yandex",
                "url": "https://disk.yandex.com.tr/d/A1KBRxECe-cGuw",
                "share_id": "A1KBRxECe-cGuw",
                "title": "Yandex Ref",
            },
        )
        self.assertEqual(res_root.status_code, 201)
        yx_id = res_root.json()["item"]["link_id"]

        class FakeYandexRootSvc:
            def inspect_share(self, url, parent_id=""):
                return {
                    "items": [
                        {"id": "/vid.mp4", "kind": "drive#file", "name": "vid.mp4", "path": "/vid.mp4", "size": 59499220}
                    ]
                }

        self.context.yandex_share_service = FakeYandexRootSvc()
        refreshed = self.client.post(
            f"/api/v1/shared-links/{yx_id}/browse",
            json={"folder_key": "", "folder_path": ""},
        )
        self.assertEqual(refreshed.status_code, 200)
        self.assertEqual(refreshed.json()["item"]["total_files"], 1)

