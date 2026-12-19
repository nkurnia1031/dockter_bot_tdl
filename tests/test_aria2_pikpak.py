from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tme3bot.worker.aria2_pikpak import (
    Aria2PikpakDownloads,
    PikpakLinkBlockedError,
    PikpakLinkRejectedError,
    PikpakLinkTransientError,
    PikpakTrashBlockedError,
    PikpakTrashRejectedError,
    PikpakTrashTransientError,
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

    def test_terabox_enqueue_uses_task_cookie_callback_without_exposing_secret_or_signed_url(self):
        calls: list[tuple[str, dict, str]] = []

        def add_with_cookie(url: str, options: dict, cookie: str):
            calls.append((url, dict(options), cookie))
            return self.rpc("addUri", [url], options)

        manager = Aria2PikpakDownloads(
            workspace_root=self.workspace,
            state_root=self.state_root,
            rpc=self.rpc,
            terabox_link_provider=lambda _batch, file_id: {
                "url": f"https://d.terabox.com/file?sign=signed-{file_id}",
                "cookie": "private-terabox-cookie-value",
            },
            terabox_cookie_add=add_with_cookie,
        )
        batch_id = "b" * 32
        result = manager.enqueue({
            "provider": "terabox",
            "batch_id": batch_id,
            "directory": str(self.target),
            "items": [{"file_id": "tb-file", "file_name": "Video.mkv", "size": 1024, "relative_dir": "Folder"}],
        })
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][2], "private-terabox-cookie-value")
        self.assertEqual(calls[0][1]["continue"], "true")
        self.assertEqual(calls[0][1]["dir"], str((self.target / "Folder").resolve()))
        self.assertNotIn("private-terabox-cookie-value", repr(result))
        self.assertNotIn("signed-tb-file", repr(result))
        task = manager.store.get(result["items"][0]["task_key"])
        self.assertEqual(task["provider"], "terabox")
        self.assertEqual(task["cleanup_status"], "")

    def test_terabox_expired_link_resolves_again_and_keeps_partial_file(self):
        links: list[tuple[str, str]] = []
        cookie_calls: list[str] = []

        def link_provider(batch_id: str, file_id: str):
            links.append((batch_id, file_id))
            seq = len(links)
            return {
                "url": f"https://d.terabox.com/file?sign=private-{seq}",
                "cookie": f"private-cookie-value-{seq}",
            }

        def cookie_add(url: str, options: dict, cookie: str):
            cookie_calls.append(cookie)
            return self.rpc("addUri", [url], options)

        manager = Aria2PikpakDownloads(
            workspace_root=self.workspace,
            state_root=self.state_root,
            rpc=self.rpc,
            terabox_link_provider=link_provider,
            terabox_cookie_add=cookie_add,
        )
        batch_id = "c" * 32
        created = manager.enqueue({
            "provider": "terabox",
            "batch_id": batch_id,
            "directory": str(self.target),
            "items": [{"file_id": "tb-expire", "file_name": "Partial.bin", "size": 1000}],
        })["items"][0]
        partial = Path(created["destination"])
        partial.write_bytes(b"keep-partial-data")
        old_gid = created["gid"]
        self.rpc.status[old_gid].update(status="error", errorCode="24", errorMessage="403 Forbidden")
        manager.tick()
        refreshed = manager.store.get(created["task_key"])
        self.assertEqual(len(links), 2)
        self.assertEqual(links, [(batch_id, "tb-expire"), (batch_id, "tb-expire")])
        self.assertNotEqual(refreshed["gid"], old_gid)
        self.assertEqual(partial.read_bytes(), b"keep-partial-data")
        self.assertEqual(cookie_calls, ["private-cookie-value-1", "private-cookie-value-2"])
        self.assertNotIn("private-cookie-value", repr(manager.tasks()))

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
                "items": [{"file_id": "f1", "file_name": "Already.mkv", "relative_dir": "", "size": len(b"keep-me")}],
            }
        )
        self.assertEqual(result["items"][0]["status"], "skipped")
        self.assertEqual(result["items"][0]["reason_code"], "FILE_EXISTS")
        self.assertEqual(existing.read_bytes(), b"keep-me")
        self.assertEqual(self.rpc.calls, [])
        self.assertEqual(self.links.calls, [])

    def test_existing_file_with_different_size_downloads_with_suffix(self):
        existing = self.target / "Already.mkv"
        existing.write_bytes(b"keep-me")
        existing_one = self.target / "Already (1).mkv"
        existing_one.write_bytes(b"also-keep")

        result = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [{"file_id": "f1", "file_name": "Already.mkv", "relative_dir": "", "size": 2048}],
            }
        )
        task = result["items"][0]
        self.assertEqual(task["status"], "active")
        self.assertEqual(task["file_name"], "Already (2).mkv")
        self.assertEqual(Path(task["destination"]).name, "Already (2).mkv")
        self.assertEqual(existing.read_bytes(), b"keep-me")
        self.assertEqual(existing_one.read_bytes(), b"also-keep")
        add_calls = [c for c in self.rpc.calls if c[0] == "addUri"]
        self.assertEqual(len(add_calls), 1)
        self.assertIn("Already (2).mkv", repr(add_calls[0]))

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

    def test_workspace_base_dir_creates_missing_nested_folders_and_rejects_traversal_and_symlinks(self):
        nested_target = self.workspace / "custom" / "sub" / "dir"
        self.assertFalse(nested_target.exists())

        res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(nested_target),
                "items": [{"file_id": "f-sub", "file_name": "Clip.mkv", "relative_dir": "Season 1", "size": 1024}],
            }
        )
        self.assertTrue(nested_target.is_dir())
        expected_dir = str((nested_target / "Season 1").resolve())
        self.assertEqual(res["items"][0]["destination"], str(Path(expected_dir) / "Clip.mkv"))
        add_calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(add_calls[0][1][1]["dir"], expected_dir)
        self.assertEqual(add_calls[0][1][1]["out"], "Clip.mkv")

        # Logical /workspace/<subpath> maps into workspace_root and creates subfolders safely
        logical_res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": "/workspace/logical/Batch-02",
                "items": [{"file_id": "f-log", "file_name": "Two.mkv", "relative_dir": "", "size": 1024}],
            }
        )
        logical_dir = (self.workspace / "logical" / "Batch-02").resolve()
        self.assertTrue(logical_dir.is_dir())
        self.assertEqual(logical_res["items"][0]["destination"], str(logical_dir / "Two.mkv"))
        add_calls = [call for call in self.rpc.calls if call[0] == "addUri"]
        self.assertEqual(add_calls[1][1][1]["dir"], str(logical_dir))

        # Traversal, backslash, empty string, and symlink in base directory must fail
        for bad_dir in ("", "   ", str(self.workspace / "custom" / ".." / ".." / "outside"), "/workspace/../etc", "sub\\bad"):
            with self.assertRaises(ValueError):
                self.manager.enqueue(
                    {
                        "account_id": "acc-1",
                        "directory": bad_dir,
                        "items": [{"file_id": "f-bad", "file_name": "x.bin", "relative_dir": "", "size": 10}],
                    }
                )

        outside = self.workspace.parent / "outside-base"
        outside.mkdir()
        (self.workspace / "symbase").symlink_to(outside)
        with self.assertRaises(ValueError):
            self.manager.enqueue(
                {
                    "account_id": "acc-1",
                    "directory": str(self.workspace / "symbase" / "nested"),
                    "items": [{"file_id": "f-sym", "file_name": "x.bin", "relative_dir": "", "size": 10}],
                }
            )


class FakeTrashProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], bool]] = []
        self.failures_by_id: dict[str, Exception] = {}

    def __call__(self, account_id: str, ids: list[str], only_if_empty: bool = False) -> dict:
        self.calls.append((account_id, list(ids), bool(only_if_empty)))
        for item_id in ids:
            err = self.failures_by_id.get(item_id)
            if err is not None:
                raise err
        return {"trashed_ids": list(ids), "skipped_non_empty_ids": []}


class Aria2PikpakAutoTrashTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.workspace = root / "workspace"
        self.state_root = root / "db" / "aria2"
        self.target = self.workspace / "custom"
        self.target.mkdir(parents=True)
        self.state_root.mkdir(parents=True)
        self.rpc = FakeRpc()
        self.links = FakeLinkProvider()
        self.trash = FakeTrashProvider()
        self.now = 1000.0
        self.manager = Aria2PikpakDownloads(
            workspace_root=self.workspace,
            state_root=self.state_root,
            rpc=self.rpc,
            link_provider=self.links,
            trash_provider=self.trash,
            clock=lambda: self.now,
        )

    def test_per_file_auto_trash_on_complete_zero_byte_and_skipped_retains_errors_and_retries_transient(self):
        (self.target / "Already.mkv").write_bytes(b"keep-me")
        # f-retry fails transiently on first trash attempt
        self.trash.failures_by_id["f-retry"] = PikpakTrashTransientError("Gateway timeout")

        res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "items": [
                    {"file_id": "f-skip", "file_name": "Already.mkv", "relative_dir": "", "size": len(b"keep-me")},
                    {"file_id": "f-zero", "file_name": "zero.txt", "relative_dir": "", "size": 0},
                    {"file_id": "f-retry", "file_name": "retry.mkv", "relative_dir": "", "size": 1024},
                    {"file_id": "f-err", "file_name": "fail.mkv", "relative_dir": "", "size": 1024},
                    {"file_id": "f-can", "file_name": "cancel.mkv", "relative_dir": "", "size": 1024},
                ],
            }
        )
        by_fid = {item["file_id"]: item for item in res["items"]}
        self.assertEqual(by_fid["f-skip"]["status"], "skipped")
        self.assertEqual(by_fid["f-zero"]["status"], "complete")
        # Both skipped and 0-byte must have been trashed immediately on enqueue
        self.assertEqual(
            self.trash.calls,
            [("acc-1", ["f-skip"], False), ("acc-1", ["f-zero"], False)],
        )
        tasks_map = {t["file_id"]: t for t in self.manager.tasks()["items"]}
        self.assertEqual(tasks_map["f-skip"]["cleanup_status"], "done")
        self.assertEqual(tasks_map["f-zero"]["cleanup_status"], "done")

        # Complete f-retry -> first trash fails transiently -> cleanup_status=pending with backoff
        self.rpc.status[by_fid["f-retry"]["gid"]]["status"] = "complete"
        # Error f-err with non-link-expiry error code
        self.rpc.status[by_fid["f-err"]["gid"]] = {
            "gid": by_fid["f-err"]["gid"],
            "status": "error",
            "errorCode": "1",
            "errorMessage": "network error",
            "completedLength": "10",
            "totalLength": "1024",
            "downloadSpeed": "0",
        }
        self.manager.tick()
        self.assertIn(("acc-1", ["f-retry"], False), self.trash.calls)
        tasks_map = {t["file_id"]: t for t in self.manager.tasks()["items"]}
        self.assertEqual(tasks_map["f-retry"]["cleanup_status"], "pending")
        self.assertEqual(tasks_map["f-err"]["status"], "error")
        self.assertEqual(tasks_map["f-err"]["cleanup_status"], "")

        # Cancel f-can while active -> must NOT trash
        self.manager.control(by_fid["f-can"]["task_key"], "cancel")
        self.assertNotIn(("acc-1", ["f-can"], False), self.trash.calls)

        # Backoff not yet elapsed (1002 < 1005) -> does not retry yet
        calls_before_backoff = len(self.trash.calls)
        self.now = 1002.0
        self.manager.tick()
        self.assertEqual(len(self.trash.calls), calls_before_backoff)

        # Clear transient error and advance clock past 5s backoff -> f-retry trash succeeds
        self.trash.failures_by_id.pop("f-retry", None)
        self.now = 1006.0
        self.manager.tick()
        tasks_map = {t["file_id"]: t for t in self.manager.tasks()["items"]}
        self.assertEqual(tasks_map["f-retry"]["cleanup_status"], "done")

        # Resume errored f-err and let it complete -> now f-err IS trashed!
        self.manager.control(by_fid["f-err"]["task_key"], "resume")
        err_gid = self.manager.store.get(by_fid["f-err"]["task_key"])["gid"]
        self.rpc.status[err_gid]["status"] = "complete"
        self.manager.tick()
        self.assertIn(("acc-1", ["f-err"], False), self.trash.calls)
        tasks_map = {t["file_id"]: t for t in self.manager.tasks()["items"]}
        self.assertEqual(tasks_map["f-err"]["cleanup_status"], "done")
        # f-can stayed cancelled and was never trashed
        self.assertEqual(tasks_map["f-can"]["cleanup_status"], "")

    def test_batch_folder_cleanup_staging_and_explorer_modes_wait_for_all_files_and_expose_summary(self):
        # 1) staging_folder mode (Import Share): trashes staging folder once all files complete
        staging_res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "cleanup_mode": "staging_folder",
                "cleanup_folder_ids": ["imp-stage-1"],
                "items": [
                    {"file_id": "sf-1", "file_name": "one.mp4", "relative_dir": "", "size": 512},
                    {"file_id": "sf-2", "file_name": "two.mp4", "relative_dir": "", "size": 512},
                ],
            }
        )
        sf_batch_id = staging_res["batch_id"]
        t1, t2 = staging_res["items"]
        self.rpc.status[t1["gid"]]["status"] = "complete"
        self.manager.tick()
        # t1 trashed immediately, staging folder NOT trashed while t2 is still active
        self.assertIn(("acc-1", ["sf-1"], False), self.trash.calls)
        self.assertNotIn(("acc-1", ["imp-stage-1"], False), self.trash.calls)
        batches_by_id = {b["batch_id"]: b for b in self.manager.batches()["items"]}
        self.assertEqual(batches_by_id[sf_batch_id]["cleaned_tasks"], 1)
        self.assertEqual(batches_by_id[sf_batch_id]["folder_cleanup_status"], "pending")
        self.assertFalse(batches_by_id[sf_batch_id]["all_terminal"])

        self.rpc.status[t2["gid"]]["status"] = "complete"
        self.manager.tick()
        self.assertIn(("acc-1", ["sf-2"], False), self.trash.calls)
        self.assertIn(("acc-1", ["imp-stage-1"], False), self.trash.calls)
        batches_by_id = {b["batch_id"]: b for b in self.manager.batches()["items"]}
        self.assertEqual(batches_by_id[sf_batch_id]["cleaned_tasks"], 2)
        self.assertEqual(batches_by_id[sf_batch_id]["folder_cleanup_status"], "done")
        self.assertTrue(batches_by_id[sf_batch_id]["all_terminal"])

        # 2) empty_folders_bottom_up mode (Explorer): waits on error and retries on resume
        self.trash.calls.clear()
        exp_res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "cleanup_mode": "empty_folders_bottom_up",
                "cleanup_folder_ids": ["sub-dir", "parent-dir"],
                "items": [
                    {"file_id": "ef-1", "file_name": "a.mp4", "relative_dir": "Parent/Sub", "size": 512},
                    {"file_id": "ef-2", "file_name": "b.mp4", "relative_dir": "Parent", "size": 512},
                ],
            }
        )
        exp_batch_id = exp_res["batch_id"]
        et1, et2 = exp_res["items"]
        self.rpc.status[et1["gid"]]["status"] = "complete"
        self.rpc.status[et2["gid"]] = {
            "gid": et2["gid"],
            "status": "error",
            "errorCode": "1",
            "errorMessage": "disk",
            "completedLength": "0",
            "totalLength": "512",
            "downloadSpeed": "0",
        }
        self.manager.tick()
        # ef-1 trashed, folders NOT trashed because ef-2 failed
        self.assertEqual(self.trash.calls, [("acc-1", ["ef-1"], False)])

        # Resume ef-2 and fail cleanup once with captcha, then resume batch to finish cleanup
        self.trash.failures_by_id["ef-2"] = PikpakTrashBlockedError(
            "Captcha trash", captcha_url="https://mypikpak.com/cap"
        )
        self.manager.control(et2["task_key"], "resume")
        new_gid = self.manager.store.get(et2["task_key"])["gid"]
        self.rpc.status[new_gid]["status"] = "complete"
        self.manager.tick()

        batches_by_id = {b["batch_id"]: b for b in self.manager.batches()["items"]}
        self.assertEqual(batches_by_id[exp_batch_id]["cleanup_error_count"], 1)
        self.assertEqual(batches_by_id[exp_batch_id]["resumable_count"], 1)
        self.assertFalse(batches_by_id[exp_batch_id]["all_terminal"])
        tasks_map = {t["file_id"]: t for t in self.manager.tasks(batch_id=exp_batch_id)["items"]}
        self.assertEqual(tasks_map["ef-2"]["cleanup_status"], "captcha_blocked")
        self.assertEqual(tasks_map["ef-2"]["captcha_url"], "https://mypikpak.com/cap")

        # Operator resolves captcha and clicks Resume batch -> retries cleanup and then trashes folders with only_if_empty=True
        self.trash.failures_by_id.pop("ef-2", None)
        self.manager.control_batch(exp_batch_id, "resume")
        self.assertIn(("acc-1", ["ef-2"], False), self.trash.calls)
        self.assertIn(("acc-1", ["sub-dir", "parent-dir"], True), self.trash.calls)
        batches_by_id = {b["batch_id"]: b for b in self.manager.batches()["items"]}
        self.assertEqual(batches_by_id[exp_batch_id]["folder_cleanup_status"], "done")
        self.assertEqual(batches_by_id[exp_batch_id]["cleanup_error_count"], 0)
        self.assertTrue(batches_by_id[exp_batch_id]["all_terminal"])

        # 3) Empty-folder-only batch still trashes empty folder cleanly
        self.trash.calls.clear()
        empty_res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "cleanup_mode": "empty_folders_bottom_up",
                "cleanup_folder_ids": ["only-empty-dir"],
                "items": [],
                "empty_dirs": ["OnlyEmpty"],
            }
        )
        self.assertEqual(self.trash.calls, [("acc-1", ["only-empty-dir"], True)])
        batches_by_id = {b["batch_id"]: b for b in self.manager.batches()["items"]}
        self.assertEqual(batches_by_id[empty_res["batch_id"]]["folder_cleanup_status"], "done")
        self.assertTrue(batches_by_id[empty_res["batch_id"]]["all_terminal"])

        # 4) Batch with a cancelled task settles folder cleanup as skipped (not pending forever) and does not trash staging folder
        self.trash.calls.clear()
        cancel_res = self.manager.enqueue(
            {
                "account_id": "acc-1",
                "directory": str(self.target),
                "cleanup_mode": "staging_folder",
                "cleanup_folder_ids": ["imp-stage-cancel"],
                "items": [
                    {"file_id": "cf-1", "file_name": "kept-done.mp4", "relative_dir": "", "size": 256},
                    {"file_id": "cf-2", "file_name": "cancelled.mp4", "relative_dir": "", "size": 256},
                ],
            }
        )
        c1, c2 = cancel_res["items"]
        cancel_batch_id = cancel_res["batch_id"]
        self.rpc.status[c1["gid"]]["status"] = "complete"
        self.manager.tick()
        self.manager.control(c2["task_key"], "cancel")
        self.assertNotIn(("acc-1", ["cf-2"], False), self.trash.calls)
        self.assertNotIn(("acc-1", ["imp-stage-cancel"], False), self.trash.calls)
        batches_by_id = {b["batch_id"]: b for b in self.manager.batches()["items"]}
        self.assertEqual(batches_by_id[cancel_batch_id]["folder_cleanup_status"], "skipped")
        self.assertFalse(batches_by_id[cancel_batch_id]["has_active"])
        self.assertTrue(batches_by_id[cancel_batch_id]["all_terminal"])

    def test_executor_trash_pikpak_entries_calls_internal_mtls_and_maps_errors(self):
        from unittest.mock import patch
        from tme3bot.infrastructure.http_client import JsonHttpError
        from tme3bot.worker.executor import WorkerJobExecutor

        class _Config:
            backend_api_url = "https://ui.utama.naufix.space"
            backend_internal_token = "tok-secret"

            def live_backend_origin(self) -> str:
                return "https://ui.utama.naufix.space"

        executor = object.__new__(WorkerJobExecutor)
        executor.config = _Config()

        calls: list[tuple] = []

        def fake_request_json(base_url, token, method, path, payload=None, *, timeout=30):
            calls.append((base_url, token, method, path, payload))
            return {"trashed_ids": ["f1"], "skipped_non_empty_ids": []}

        with patch("tme3bot.worker.executor.request_json", side_effect=fake_request_json):
            res = executor._trash_pikpak_entries("acc-1", ["f1"], only_if_empty=True)
        self.assertEqual(res["trashed_ids"], ["f1"])
        self.assertEqual(
            calls,
            [
                (
                    "https://ui.utama.naufix.space",
                    "tok-secret",
                    "POST",
                    "/internal/v1/pikpak/accounts/acc-1/files/trash",
                    {"ids": ["f1"], "only_if_empty": True},
                )
            ],
        )

        # Error mappings
        for err_code, expected_exc in (
            ("PIKPAK_CAPTCHA_REQUIRED", PikpakTrashBlockedError),
            ("PIKPAK_SCOPE_INSUFFICIENT", PikpakTrashRejectedError),
            ("PIKPAK_TOKEN_REJECTED", PikpakTrashRejectedError),
            ("PIKPAK_UNAVAILABLE", PikpakTrashTransientError),
        ):
            exc = JsonHttpError(
                409,
                f"msg-{err_code}",
                payload={"error": {"code": err_code, "message": f"msg-{err_code}", "details": {"captcha_url": "https://cap"}}},
            )
            with patch("tme3bot.worker.executor.request_json", side_effect=exc):
                with self.assertRaises(expected_exc):
                    executor._trash_pikpak_entries("acc-1", ["f1"])


class PikpakJobRecoveryTests(unittest.TestCase):
    def test_recover_stale_jobs_skips_pikpak_download_jobs(self) -> None:
        from datetime import datetime, timedelta, timezone
        from tme3bot.application.control_plane import ControlPlane
        from tme3bot.domain.models import Job, JobStatus
        from tme3bot.infrastructure.job_store import SqliteJobRepository

        with tempfile.TemporaryDirectory() as tmp:
            jobs = SqliteJobRepository(Path(tmp) / "storage.db")
            old_ts = datetime.now(timezone.utc) - timedelta(minutes=10)
            job = Job(
                id="pp-active-1",
                kind="pikpak_download",
                profile="default",
                actor_user_id=1,
                worker="bot.worker1.naufix.space",
                status=JobStatus.RUNNING,
                payload={"source": "share_import", "share_id": "SH1", "batch_id": "b1", "file_ids": ["f1"]},
                progress={"phase": "downloading"},
                created_at=old_ts,
                updated_at=old_ts,
            )
            jobs.create(job)

            cp = ControlPlane.__new__(ControlPlane)
            cp.jobs = jobs
            cp._stale_job_lock = __import__("threading").RLock()
            cp._absent_job_checks = {}
            cp._stale_cancel_requested = {}
            cp._high_latency_cancel_attempts = {}
            cp._worker_active_snapshot_cache = {}
            cp.job_absence_check_after_seconds = 30.0
            cp.job_absence_confirm_seconds = 10.0
            cp._worker_active_jobs_reader = lambda _w: {
                "authoritative": True,
                "boot_id": "boot-1",
                "started_at": old_ts.isoformat(),
                "active_job_ids": [],
                "pending_outbox_job_ids": [],
            }
            cp._worker_probe = lambda _w: True
            cp._refresh_worker_unresponsive_state = lambda _w: None

            cp._recover_stale_jobs()
            cancelled = cp._cancel_absent_worker_job(
                job,
                now=datetime.now(timezone.utc),
                age_seconds=600.0,
                boot_id="boot-1",
                started_at=old_ts.isoformat(),
            )
            self.assertFalse(cancelled)
            current = jobs.get("pp-active-1")
            self.assertIsNotNone(current)
            self.assertEqual(current.status, JobStatus.RUNNING)

    def test_sync_pikpak_worker_batches_recovers_false_absent_job_and_restores_import_status(self) -> None:
        from types import SimpleNamespace
        from tme3bot.application.pikpak_jobs import share_import_status, sync_pikpak_worker_batches
        from tme3bot.domain.models import Job, JobEvent, JobStatus
        from tme3bot.infrastructure.job_store import SqliteJobRepository

        with tempfile.TemporaryDirectory() as tmp:
            jobs = SqliteJobRepository(Path(tmp) / "storage.db")
            # 1) Job falsely cancelled by WORKER_JOB_NOT_ACTIVE
            jobs.create(
                Job(
                    id="pp-false-cancel",
                    kind="pikpak_download",
                    profile="default",
                    actor_user_id=1,
                    worker="bot.worker1.naufix.space",
                    status=JobStatus.RUNNING,
                    payload={
                        "source": "share_import",
                        "share_id": "SH_RECOVER",
                        "batch_id": "batch-recover",
                        "account_id": "acc-1",
                        "account_label": "Acc 1",
                        "file_ids": ["fid-1", "fid-2"],
                        "selected_names": ["187", "186"],
                    },
                    progress={"phase": "downloading"},
                )
            )
            jobs.append_event(
                JobEvent(
                    job_id="pp-false-cancel",
                    sequence=2,
                    status=JobStatus.CANCELLED,
                    event_type="worker_job_absent",
                    progress={"phase": "cancelled", "worker_confirmed_absent": True},
                    error={"code": "WORKER_JOB_NOT_ACTIVE", "message": "absent"},
                )
            )
            # 2) Manually cancelled job must NOT be recovered
            jobs.create(
                Job(
                    id="pp-manual-cancel",
                    kind="pikpak_download",
                    profile="default",
                    actor_user_id=1,
                    worker="bot.worker1.naufix.space",
                    status=JobStatus.RUNNING,
                    payload={
                        "source": "share_import",
                        "share_id": "SH_RECOVER",
                        "batch_id": "batch-manual",
                        "account_id": "acc-1",
                        "account_label": "Acc 1",
                        "file_ids": ["fid-manual"],
                        "selected_names": ["199"],
                    },
                    progress={"phase": "downloading"},
                )
            )
            jobs.append_event(
                JobEvent(
                    job_id="pp-manual-cancel",
                    sequence=2,
                    status=JobStatus.CANCELLED,
                    event_type="pikpak.cancelled",
                    progress={"phase": "cancelled"},
                )
            )

            ctx = SimpleNamespace(control_plane=SimpleNamespace(jobs=jobs))
            self.assertEqual(share_import_status(ctx, "SH_RECOVER")["imported_file_ids"], [])

            live_batches = [
                {
                    "batch_id": "batch-recover",
                    "account_id": "acc-1",
                    "target_dir": "/workspace/aria2",
                    "total_files": 26,
                    "total_folders": 26,
                    "done_tasks": 26,
                    "error_count": 0,
                    "total_bytes": 1000,
                    "completed_bytes": 1000,
                    "download_speed": 0,
                    "percent": 100,
                    "has_active": False,
                    "pausable_count": 0,
                    "resumable_count": 0,
                    "cancellable_count": 0,
                    "all_terminal": True,
                },
                {
                    "batch_id": "batch-manual",
                    "account_id": "acc-1",
                    "target_dir": "/workspace/aria2",
                    "total_files": 1,
                    "total_folders": 1,
                    "done_tasks": 1,
                    "error_count": 0,
                    "total_bytes": 100,
                    "completed_bytes": 100,
                    "download_speed": 0,
                    "percent": 100,
                    "has_active": False,
                    "pausable_count": 0,
                    "resumable_count": 0,
                    "cancellable_count": 0,
                    "all_terminal": True,
                },
            ]
            sync_pikpak_worker_batches(ctx, "bot.worker1.naufix.space", live_batches, service=None)

            recovered = jobs.get("pp-false-cancel")
            self.assertEqual(recovered.status, JobStatus.SUCCEEDED)
            self.assertIsNone(recovered.error)
            self.assertEqual(recovered.result["total_files"], 26)
            self.assertEqual(recovered.progress.get("terminal_phase"), "succeeded")

            manual = jobs.get("pp-manual-cancel")
            self.assertEqual(manual.status, JobStatus.CANCELLED)

            status_after = share_import_status(ctx, "SH_RECOVER")
            self.assertEqual(status_after["imported_file_ids"], ["fid-1", "fid-2"])

            # 3) Worker-cancelled batch must NOT recover to SUCCEEDED; active batch recovers to RUNNING
            jobs.create(
                Job(
                    id="pp-worker-cancelled",
                    kind="pikpak_download",
                    profile="default",
                    actor_user_id=1,
                    worker="bot.worker1.naufix.space",
                    status=JobStatus.RUNNING,
                    payload={"source": "share_import", "share_id": "SH_RECOVER", "batch_id": "batch-wc", "file_ids": ["fid-wc"]},
                    progress={"phase": "downloading"},
                )
            )
            jobs.append_event(
                JobEvent(
                    job_id="pp-worker-cancelled",
                    sequence=2,
                    status=JobStatus.CANCELLED,
                    event_type="worker_job_absent",
                    progress={"phase": "cancelled", "terminal_phase": "cancelled"},
                    error={"code": "WORKER_JOB_NOT_ACTIVE", "message": "absent"},
                )
            )
            jobs.create(
                Job(
                    id="pp-still-running",
                    kind="pikpak_download",
                    profile="default",
                    actor_user_id=1,
                    worker="bot.worker1.naufix.space",
                    status=JobStatus.RUNNING,
                    payload={"source": "share_import", "share_id": "SH_RECOVER", "batch_id": "batch-run", "file_ids": ["fid-run"]},
                    progress={"phase": "downloading"},
                )
            )
            jobs.append_event(
                JobEvent(
                    job_id="pp-still-running",
                    sequence=2,
                    status=JobStatus.CANCELLED,
                    event_type="worker_job_absent",
                    progress={"phase": "cancelled", "terminal_phase": "cancelled", "finished_at": "2026-12-15T10:00:00+00:00"},
                    error={"code": "WORKER_JOB_NOT_ACTIVE", "message": "absent"},
                )
            )
            sync_pikpak_worker_batches(
                ctx,
                "bot.worker1.naufix.space",
                [
                    {
                        "batch_id": "batch-wc",
                        "account_id": "acc-1",
                        "target_dir": "/workspace/aria2",
                        "total_files": 2,
                        "total_folders": 1,
                        "done_tasks": 2,
                        "error_count": 0,
                        "cancelled_count": 1,
                        "total_bytes": 100,
                        "completed_bytes": 50,
                        "download_speed": 0,
                        "percent": 50,
                        "has_active": False,
                        "pausable_count": 0,
                        "resumable_count": 0,
                        "cancellable_count": 0,
                        "all_terminal": True,
                    },
                    {
                        "batch_id": "batch-run",
                        "account_id": "acc-1",
                        "target_dir": "/workspace/aria2",
                        "total_files": 10,
                        "total_folders": 1,
                        "done_tasks": 3,
                        "error_count": 0,
                        "cancelled_count": 0,
                        "total_bytes": 1000,
                        "completed_bytes": 300,
                        "download_speed": 100,
                        "percent": 30,
                        "has_active": True,
                        "pausable_count": 1,
                        "resumable_count": 0,
                        "cancellable_count": 7,
                        "all_terminal": False,
                    },
                ],
                service=None,
            )
            self.assertEqual(jobs.get("pp-worker-cancelled").status, JobStatus.CANCELLED)
            running_recovered = jobs.get("pp-still-running")
            self.assertEqual(running_recovered.status, JobStatus.RUNNING)
            self.assertIsNone(running_recovered.error)
            self.assertNotIn("terminal_phase", running_recovered.progress)
            self.assertNotIn("finished_at", running_recovered.progress)

    def test_share_import_status_finds_active_job_after_one_thousand_other_jobs(self):
        from types import SimpleNamespace
        from tme3bot.application.pikpak_jobs import share_import_status
        from tme3bot.infrastructure.job_store import SqliteJobRepository

        with tempfile.TemporaryDirectory() as tmp:
            jobs = SqliteJobRepository(Path(tmp) / "storage.db")
            with jobs._db() as db:
                db.executemany(
                    """
                    INSERT INTO jobs (id, kind, profile, actor_user_id, worker, status,
                                      payload, created_at, updated_at)
                    VALUES (?, 'pikpak_download', 'default', 1, 'local', 'paused',
                            json_object('source', 'share_import', 'share_id', ?,
                                        'file_ids', json_array('old')), '2026-01-01', '2026-01-01')
                    """,
                    [(f"job-{i:04d}", "other" if i else "target") for i in range(1001)],
                )
            ctx = SimpleNamespace(control_plane=SimpleNamespace(jobs=jobs))
            self.assertEqual(share_import_status(ctx, "target")["active_file_ids"], ["old"])

    def test_share_import_status_tracks_active_jobs_and_excludes_terabox_or_terminal(self) -> None:
        from types import SimpleNamespace
        from tme3bot.application.pikpak_jobs import share_import_status
        from tme3bot.domain.models import Job, JobStatus
        from tme3bot.infrastructure.job_store import SqliteJobRepository

        with tempfile.TemporaryDirectory() as tmp:
            jobs = SqliteJobRepository(Path(tmp) / "storage.db")
            for idx, (status, payload) in enumerate(
                [
                    (
                        JobStatus.QUEUED,
                        {
                            "source": "share_import",
                            "share_id": "SH_ACTIVE",
                            "file_ids": ["fid-q"],
                            "selected_names": ["q.mkv"],
                        },
                    ),
                    (
                        JobStatus.DISPATCHED,
                        {
                            "source": "share_import",
                            "share_id": "SH_ACTIVE",
                            "file_ids": ["fid-d"],
                            "selected_names": ["d.mkv"],
                        },
                    ),
                    (
                        JobStatus.RUNNING,
                        {
                            "source": "share_import",
                            "share_id": "SH_ACTIVE",
                            "file_ids": ["fid-r"],
                            "selected_names": ["r.mkv"],
                        },
                    ),
                    (
                        JobStatus.PAUSED,
                        {
                            "source": "share_import",
                            "share_id": "SH_ACTIVE",
                            "file_ids": [],
                            "selected_names": ["legacy-paused.mkv"],
                        },
                    ),
                    (
                        JobStatus.FAILED,
                        {
                            "source": "share_import",
                            "share_id": "SH_ACTIVE",
                            "file_ids": ["fid-fail"],
                            "selected_names": ["fail.mkv"],
                        },
                    ),
                    (
                        JobStatus.CANCELLED,
                        {
                            "source": "share_import",
                            "share_id": "SH_ACTIVE",
                            "file_ids": ["fid-cancel"],
                            "selected_names": ["cancel.mkv"],
                        },
                    ),
                    (
                        JobStatus.SUCCEEDED,
                        {
                            "source": "share_import",
                            "share_id": "SH_ACTIVE",
                            "file_ids": ["fid-done"],
                            "selected_names": ["done.mkv"],
                        },
                    ),
                    (
                        JobStatus.RUNNING,
                        {
                            "source": "share_import",
                            "provider": "terabox",
                            "share_id": "SH_ACTIVE",
                            "file_ids": ["fid-tb"],
                            "selected_names": ["tb.mkv"],
                        },
                    ),
                ]
            ):
                jobs.create(
                    Job(
                        id=f"pp-status-{idx}",
                        kind="pikpak_download",
                        profile="default",
                        actor_user_id=1,
                        worker="bot.worker1.naufix.space",
                        status=status,
                        payload=payload,
                    )
                )

            ctx = SimpleNamespace(control_plane=SimpleNamespace(jobs=jobs))
            result = share_import_status(ctx, "SH_ACTIVE")
            self.assertEqual(result["share_id"], "SH_ACTIVE")
            self.assertEqual(set(result["active_file_ids"]), {"fid-q", "fid-d", "fid-r"})
            self.assertEqual(result["active_names"], ["legacy-paused.mkv"])
            self.assertEqual(result["imported_file_ids"], ["fid-done"])
            self.assertEqual(result["imported_names"], [])


if __name__ == "__main__":
    unittest.main()
