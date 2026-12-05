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


if __name__ == "__main__":
    unittest.main()
