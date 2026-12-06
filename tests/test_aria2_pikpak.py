from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tme3bot.worker.aria2_pikpak import (
    Aria2PikpakDownloads,
    PikpakLinkBlockedError,
    PikpakLinkRejectedError,
    PikpakLinkTransientError,
    sanitize_pikpak_component,
)
from tme3bot.worker.aria2_runtime import Aria2Runtime


class FakeRpc:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.gids = iter([f"{value:016x}" for value in range(1, 50)])
        self.status: dict[str, dict] = {}
        self.uris: dict[str, list[dict]] = {}

    def __call__(self, method: str, *params):
        self.calls.append((method, params))
        if method == "addUri":
            gid = next(self.gids)
            urls = params[0]
            options = params[1] if len(params) > 1 else {}
            self.status[gid] = {
                "gid": gid,
                "status": "active",
                "completedLength": "128",
                "totalLength": "1024",
                "downloadSpeed": "512",
                "dir": options.get("dir", ""),
            }
            self.uris[gid] = [{"uri": urls[0], "status": "used"}]
            return gid
        if method == "tellStatus":
            gid = params[0]
            if gid not in self.status:
                raise RuntimeError("GID not found")
            return dict(self.status[gid])
        if method == "getUris":
            return list(self.uris.get(params[0], []))
        if method in {"pause", "forcePause"}:
            self.status[params[0]]["status"] = "paused"
            return params[0]
        if method == "unpause":
            self.status[params[0]]["status"] = "active"
            return params[0]
        if method in {"remove", "forceRemove"}:
            self.status[params[0]]["status"] = "removed"
            return params[0]
        if method == "removeDownloadResult":
            return "OK"
        return "OK"


class FakeLinkProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.counter = 0
        self.error: Exception | None = None

    def __call__(self, account_id: str, file_id: str) -> dict:
        self.calls.append((account_id, file_id))
        if self.error is not None:
            raise self.error
        self.counter += 1
        return {
            "url": f"https://dl-z01a-0016.mypikpak.com/download/?fid={file_id}&seq={self.counter}&sign=secret-sig",
            "file_name": f"{file_id}.bin",
            "size": 1024,
            "user_agent": "Mozilla/5.0 TestAgent",
            "headers": {"Referer": "https://mypikpak.com/"},
        }


class Aria2PikpakSingleFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.workspace = root / "workspace"
        self.state_root = root / "db" / "aria2"
        self.target = self.workspace / "aria2"
        self.target.mkdir(parents=True)
        self.state_root.mkdir(parents=True)
        self.rpc = FakeRpc()
        self.links = FakeLinkProvider()
        self.manager = Aria2PikpakDownloads(
            workspace_root=self.workspace,
            state_root=self.state_root,
            rpc=self.rpc,
            link_provider=self.links,
        )

    def test_single_file_enqueue_dispatches_to_aria2_with_safe_split_and_no_auth_headers(self):
        result = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [{"file_id": "f1", "file_name": "Episode 01.mkv", "relative_dir": "", "size": 1024}],
            }
        )
        self.assertEqual(len(result["items"]), 1)
        item = result["items"][0]
        self.assertEqual(item["status"], "active")
        self.assertTrue(item["gid"])
        self.assertNotIn("secret-sig", repr(result))

        add_calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(len(add_calls), 1)
        urls, options = add_calls[0][1]
        self.assertEqual(len(urls), 1)
        self.assertEqual(options["dir"], str(self.target.resolve()))
        self.assertEqual(options["out"], "Episode 01.mkv")
        self.assertEqual(options["split"], "8")
        self.assertEqual(options["max-connection-per-server"], "8")
        self.assertEqual(options["min-split-size"], "4M")
        self.assertEqual(options["continue"], "true")
        self.assertEqual(options["allow-overwrite"], "false")
        self.assertEqual(options["auto-file-renaming"], "false")
        headers = options.get("header") or []
        self.assertIn("Referer: https://mypikpak.com/", headers)
        self.assertFalse(any("authorization" in h.lower() or "captcha" in h.lower() for h in headers))

        listed = self.manager.tasks()
        self.assertEqual(len(listed["items"]), 1)
        task = listed["items"][0]
        self.assertEqual(task["status"], "active")
        self.assertEqual(task["completed_length"], 128)
        self.assertEqual(task["total_length"], 1024)
        self.assertEqual(task["download_speed"], 512)
        self.assertNotIn("secret-sig", repr(listed))

    def test_task_list_keeps_running_tasks_behind_large_pending_backlog(self):
        store = self.manager.store
        running = store.insert(
            {
                "account_id": "acc-1",
                "file_id": "running",
                "file_name": "running.bin",
                "relative_dir": "",
                "destination": str(self.target / "running.bin"),
                "expected_size": 1,
                "status": "pending",
                "total_length": 1,
                "created_at": 1.0,
            }
        )
        store.update(running["task_key"], status="active", gid="a" * 16)
        for index in range(210):
            store.insert(
                {
                    "account_id": "acc-1",
                    "file_id": f"pending-{index}",
                    "file_name": f"pending-{index}.bin",
                    "relative_dir": "",
                    "destination": str(self.target / f"pending-{index}.bin"),
                    "expected_size": 1,
                    "status": "pending",
                    "total_length": 1,
                    "created_at": 100.0 + index,
                }
            )
        keys = {row["task_key"] for row in store.list_tasks()}
        self.assertIn(running["task_key"], keys)
        self.assertEqual(len(keys), 211)

    def test_batches_summary_scoped_detail_and_batch_control(self):
        first = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [
                    {"file_id": "b1-f1", "file_name": "Root.mkv", "relative_dir": "", "size": 1000},
                    {"file_id": "b1-f2", "file_name": "Ep1.mkv", "relative_dir": "Season 1", "size": 2000},
                    {"file_id": "b1-f3", "file_name": "Ep2.mkv", "relative_dir": "Season 1/Sub", "size": 3000},
                ],
            }
        )
        second = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [
                    {"file_id": "b2-f1", "file_name": "Other.mkv", "relative_dir": "", "size": 500},
                ],
            }
        )
        # Legacy task created before batch_id existed
        self.manager.store.insert(
            {
                "account_id": "acc-1",
                "file_id": "leg-1",
                "file_name": "Legacy.mkv",
                "relative_dir": "Old",
                "destination": str(self.target / "Old" / "Legacy.mkv"),
                "expected_size": 400,
                "status": "paused",
                "total_length": 400,
            }
        )

        b1_id = first["batch_id"]
        b2_id = second["batch_id"]
        self.assertTrue(b1_id)
        self.assertTrue(b2_id)
        self.assertNotEqual(b1_id, b2_id)

        batches = self.manager.batches()["items"]
        by_id = {b["batch_id"]: b for b in batches}
        self.assertEqual(len(by_id), 3)
        self.assertEqual(by_id[b1_id]["account_id"], "acc-1")
        self.assertEqual(by_id[b1_id]["total_files"], 3)
        self.assertEqual(by_id[b1_id]["total_folders"], 2)  # Season 1 and Season 1/Sub
        self.assertEqual(by_id[b1_id]["total_bytes"], 5048)  # 2 active (1024 each via FakeRpc) + 1 pending (3000)
        self.assertEqual(by_id[b2_id]["total_files"], 1)
        self.assertEqual(by_id[b2_id]["total_folders"], 0)
        legacy_key = f"legacy:{self.target.resolve()}"
        self.assertIn(legacy_key, by_id)
        self.assertEqual(by_id[legacy_key]["total_files"], 1)
        self.assertEqual(by_id[legacy_key]["total_folders"], 1)

        scoped = self.manager.tasks(batch_id=b1_id)["items"]
        self.assertEqual({t["file_id"] for t in scoped}, {"b1-f1", "b1-f2", "b1-f3"})

        paused = self.manager.control_batch(b1_id, "pause")
        self.assertEqual(paused["updated"], 3)
        self.assertTrue(all(t["status"] == "paused" for t in self.manager.tasks(batch_id=b1_id)["items"]))
        self.assertEqual(self.manager.tasks(batch_id=b2_id)["items"][0]["status"], "pending")

    def test_existing_file_is_skipped_without_overwriting(self):
        existing = self.target / "Already.mkv"
        existing.write_bytes(b"keep-me")
        result = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [{"file_id": "f1", "file_name": "Already.mkv", "relative_dir": "", "size": 1024}],
            }
        )
        self.assertEqual(result["items"][0]["status"], "skipped")
        self.assertEqual(result["items"][0]["reason_code"], "FILE_EXISTS")
        self.assertEqual(existing.read_bytes(), b"keep-me")
        self.assertEqual(self.rpc.calls, [])
        self.assertEqual(self.links.calls, [])

    def test_zero_byte_file_is_created_directly_without_aria2(self):
        result = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [{"file_id": "f0", "file_name": "empty.txt", "relative_dir": "", "size": 0}],
            }
        )
        self.assertEqual(result["items"][0]["status"], "complete")
        self.assertEqual(result["items"][0]["reason_code"], "ZERO_BYTE_CREATED")
        created = self.target / "empty.txt"
        self.assertTrue(created.is_file())
        self.assertEqual(created.stat().st_size, 0)
        self.assertEqual(self.rpc.calls, [])
        self.assertEqual(self.links.calls, [])

    def test_sanitizes_malicious_names_and_rejects_directory_outside_workspace(self):
        self.assertNotIn("..", sanitize_pikpak_component(".."))
        self.assertNotIn("/", sanitize_pikpak_component("../etc/passwd"))
        outside = self.workspace.parent / "outside"
        outside.mkdir()
        with self.assertRaises(ValueError):
            self.manager.enqueue(
                {
                    "account_id": "acc-1",
                    "directory": str(outside),
                    "items": [{"file_id": "f1", "file_name": "ok.bin", "relative_dir": "", "size": 10}],
                }
            )
        # Traversal characters in filename are neutralized inside workspace
        result = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [{"file_id": "f2", "file_name": "../../evil.bin", "relative_dir": "", "size": 0}],
            }
        )
        dest = Path(result["items"][0]["destination"]).resolve()
        dest.relative_to(self.target.resolve())
        self.assertTrue(dest.is_file())

    def test_aria2_runtime_redacts_pikpak_managed_uris_and_tracks_gid(self):
        runtime = Aria2Runtime(state_root=self.state_root, workspace_root=self.workspace)
        res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [{"file_id": "f1", "file_name": "clip.mp4", "relative_dir": "", "size": 1024}],
            }
        )
        gid = res["items"][0]["gid"]
        self.assertTrue(runtime.pikpak_downloads.is_pikpak_task(gid))
        redacted = runtime._redact_managed_result(
            "aria2.tellStatus",
            [gid],
            {
                "result": {
                    "gid": gid,
                    "files": [{"uris": [{"uri": "https://dl-z01a-0016.mypikpak.com/download/?sign=secret-sig"}]}],
                }
            },
        )
        self.assertNotIn("secret-sig", repr(redacted))

    def test_recursive_subfolders_created_safely_and_symlink_escape_rejected(self):
        result = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "empty_dirs": ["Show/EmptySub"],
                "items": [
                    {
                        "file_id": "f1",
                        "file_name": "Ep01.mkv",
                        "relative_dir": "Show/Season 01/Extras",
                        "size": 1024,
                    }
                ],
            }
        )
        expected_dir = (self.target / "Show" / "Season 01" / "Extras").resolve()
        self.assertTrue(expected_dir.is_dir())
        self.assertTrue((self.target / "Show" / "EmptySub").is_dir())
        self.assertEqual(result["items"][0]["destination"], str(expected_dir / "Ep01.mkv"))
        self.assertEqual(result["items"][0]["relative_dir"], "Show/Season 01/Extras")

        # Symlink subfolder pointing outside Workspace must be rejected
        outside = self.workspace.parent / "outside-target"
        outside.mkdir()
        (self.target / "linkdir").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.manager.enqueue(
                {
                    "account_id": "acc-1",
                    "directory": str(self.target),
                    "items": [{"file_id": "f2", "file_name": "x.bin", "relative_dir": "linkdir/sub", "size": 10}],
                }
            )

    def test_per_account_concurrency_cap_enforces_max_two_active_files_and_drains_queue(self):
        res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [
                    {"file_id": f"f{i}", "file_name": f"file{i}.bin", "relative_dir": "Batch", "size": 1024}
                    for i in range(1, 5)
                ],
            }
        )
        statuses = [item["status"] for item in res["items"]]
        self.assertEqual(statuses, ["active", "active", "pending", "pending"])
        # Only 2 links minted JIT so far!
        self.assertEqual(len(self.links.calls), 2)
        self.assertEqual(len([c for c in self.rpc.calls if c[0] == "addUri"]), 2)

        # A second PikPak account gets its own independent concurrency budget
        res2 = self.manager.enqueue(
            {
                "account_id": "acc-2",
                "directory": str(self.target),
                "items": [{"file_id": "other1", "file_name": "other1.bin", "relative_dir": "", "size": 512}],
            }
        )
        self.assertEqual(res2["items"][0]["status"], "active")
        self.assertEqual(len(self.links.calls), 3)

        # Completing file1 for acc-1 promotes file3 JIT on next tick
        gid1 = res["items"][0]["gid"]
        self.rpc.status[gid1]["status"] = "complete"
        self.rpc.status[gid1]["completedLength"] = "1024"
        self.manager.tick()

        tasks_by_file = {t["file_id"]: t for t in self.manager.tasks()["items"]}
        self.assertEqual(tasks_by_file["f1"]["status"], "complete")
        self.assertEqual(tasks_by_file["f2"]["status"], "active")
        self.assertEqual(tasks_by_file["f3"]["status"], "active")
        self.assertEqual(tasks_by_file["f4"]["status"], "pending")
        self.assertEqual(len(self.links.calls), 4)

    def test_expired_link_403_triggers_refresh_and_resumes_with_continue_true(self):
        res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [{"file_id": "f1", "file_name": "BigMovie.mkv", "relative_dir": "", "size": 2048}],
            }
        )
        task_key = res["items"][0]["task_key"]
        old_gid = res["items"][0]["gid"]
        self.assertEqual(len(self.links.calls), 1)

        # Simulate mid-download HTTP 403 link expiry with partial data already downloaded
        self.rpc.status[old_gid] = {
            "gid": old_gid,
            "status": "error",
            "errorCode": "24",
            "errorMessage": "The response status is not successful. status=403",
            "completedLength": "1024",
            "totalLength": "2048",
            "downloadSpeed": "0",
        }
        self.manager.tick()

        # Should have requested a fresh link, cleaned old result, and re-added with continue=true
        self.assertEqual(len(self.links.calls), 2)
        add_calls = [c for c in self.rpc.calls if c[0] == "addUri"]
        self.assertEqual(len(add_calls), 2)
        fresh_urls, fresh_opts = add_calls[1][1]
        self.assertIn("seq=2", fresh_urls[0])
        self.assertEqual(fresh_opts["continue"], "true")
        self.assertIn(("removeDownloadResult", (old_gid,)), self.rpc.calls)

        updated = self.manager.store.get(task_key)
        assert updated is not None
        self.assertEqual(updated["status"], "active")
        self.assertNotEqual(updated["gid"], old_gid)

    def test_captcha_with_url_and_empty_token_holds_task_clearly_without_bypass(self):
        self.links.error = PikpakLinkBlockedError(
            "PikPak meminta verifikasi captcha.",
            captcha_url="https://mypikpak.com/shield/verify?id=abc",
        )
        res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [{"file_id": "f-cap", "file_name": "Guarded.mkv", "relative_dir": "", "size": 1024}],
            }
        )
        item = res["items"][0]
        self.assertEqual(item["status"], "captcha_blocked")
        self.assertEqual(item["reason_code"], "PIKPAK_CAPTCHA_REQUIRED")
        self.assertEqual(item["captcha_url"], "https://mypikpak.com/shield/verify?id=abc")
        self.assertEqual(self.rpc.calls, [])

        # Subsequent ticks must NOT retry or attempt to bypass the captcha hold
        self.manager.tick()
        self.manager.tick()
        self.assertEqual(len(self.links.calls), 1)

        # Once the operator resolves captcha manually and resumes, download starts cleanly
        self.links.error = None
        resumed = self.manager.control(item["task_key"], "resume")
        self.assertEqual(resumed["item"]["status"], "active")
        self.assertEqual(resumed["item"]["captcha_url"], "")
        self.assertEqual(len(self.links.calls), 2)

    def test_operator_pause_resume_and_cancel_controls_and_slot_release(self):
        res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [
                    {"file_id": "f1", "file_name": "one.bin", "relative_dir": "", "size": 1024},
                    {"file_id": "f2", "file_name": "two.bin", "relative_dir": "", "size": 1024},
                    {"file_id": "f3", "file_name": "three.bin", "relative_dir": "", "size": 1024},
                ],
            }
        )
        t1, t2, t3 = res["items"]
        self.assertEqual([t1["status"], t2["status"], t3["status"]], ["active", "active", "pending"])

        paused = self.manager.control(t1["task_key"], "pause")
        self.assertEqual(paused["item"]["status"], "paused")
        self.assertIn(("forcePause", (t1["gid"],)), self.rpc.calls)

        resumed = self.manager.control(t1["task_key"], "resume")
        self.assertEqual(resumed["item"]["status"], "active")
        self.assertIn(("unpause", (t1["gid"],)), self.rpc.calls)

        cancelled = self.manager.control(t2["task_key"], "cancel")
        self.assertEqual(cancelled["item"]["status"], "cancelled")
        self.assertIn(("forceRemove", (t2["gid"],)), self.rpc.calls)
        self.assertIn(("removeDownloadResult", (t2["gid"],)), self.rpc.calls)

        # Cancelling t2 freed a slot, immediately promoting t3 to active
        t3_now = self.manager.store.get(t3["task_key"])
        assert t3_now is not None
        self.assertEqual(t3_now["status"], "active")

    def test_resume_respects_max_two_active_cap_when_other_files_filled_slots(self):
        res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [
                    {"file_id": "f1", "file_name": "a.bin", "relative_dir": "", "size": 1024},
                    {"file_id": "f2", "file_name": "b.bin", "relative_dir": "", "size": 1024},
                    {"file_id": "f3", "file_name": "c.bin", "relative_dir": "", "size": 1024},
                ],
            }
        )
        t1, t2, t3 = res["items"]
        self.manager.control(t1["task_key"], "pause")
        # Tick promotes t3 into the freed slot -> now t2 and t3 are active (2/2)
        self.manager.tick()
        self.assertEqual(self.manager.store.get(t3["task_key"])["status"], "active")

        # Resuming t1 while 2 files are already active must queue it as pending, NOT unpause it
        resumed = self.manager.control(t1["task_key"], "resume")
        self.assertEqual(resumed["item"]["status"], "pending")
        self.assertEqual(self.manager.store.count_in_flight("acc-1"), 2)

        # Once t2 completes, tick promotes t1 into the newly opened slot
        self.rpc.status[t2["gid"]]["status"] = "complete"
        self.manager.tick()
        self.assertEqual(self.manager.store.get(t1["task_key"])["status"], "active")
        self.assertEqual(self.manager.store.count_in_flight("acc-1"), 2)

    def test_empty_folder_only_enqueue_creates_directory_without_failing(self):
        res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [],
                "empty_dirs": ["EmptyOnly/Nested"],
            }
        )
        self.assertEqual(res["items"], [])
        self.assertEqual(len(res["created_dirs"]), 1)
        self.assertTrue((self.target / "EmptyOnly" / "Nested").is_dir())

    def test_executor_fetch_pikpak_link_calls_live_backend_origin_method(self):
        from unittest.mock import patch
        from tme3bot.worker.executor import WorkerJobExecutor

        class _ConfigWithMethod:
            backend_api_url = "https://ui.utama.naufix.space"
            backend_internal_token = "tok-secret"

            def live_backend_origin(self) -> str:
                return "https://ui.utama.naufix.space"

        executor = object.__new__(WorkerJobExecutor)
        executor.config = _ConfigWithMethod()
        captured: list[tuple[str, str, str, str]] = []

        def fake_request_json(base_url, token, method, path, payload=None, *, timeout=30):
            captured.append((base_url, token, method, path))
            return {"url": "https://cdn.example/file.jpg", "filename": "file.jpg"}

        with patch("tme3bot.worker.executor.request_json", side_effect=fake_request_json):
            result = executor._fetch_pikpak_download_link("acc-1", "file-1")

        self.assertEqual(result["url"], "https://cdn.example/file.jpg")
        self.assertEqual(
            captured,
            [
                (
                    "https://ui.utama.naufix.space",
                    "tok-secret",
                    "POST",
                    "/internal/v1/pikpak/accounts/acc-1/files/file-1/link",
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
