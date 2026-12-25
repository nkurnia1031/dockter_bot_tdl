from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from tme3bot.api.routes.storage import register_storage
from tme3bot.application.storage_transfer import (
    TRANSFER_STAGING_DIRNAME,
    build_storage_transfer_retry_payload,
    plan_storage_transfer,
)
from tme3bot.domain.models import DomainError, Job, JobStatus
from tme3bot.utility import PROTECTED_WORKSPACE_DIRS, is_protected_workspace_path
from tme3bot.worker.storage_transfer_executor import StorageTransferExecutor


class _FakeRcloneAdapter:
    def __init__(self) -> None:
        # remote -> {rel_path: bytes}
        self.files: dict[str, dict[str, bytes]] = {}
        self.server_side_calls: list[tuple[str, str, str, str, bool]] = []
        self.relay_calls: list[tuple[str, str, str, str]] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.fail_server_side_for: dict[tuple[str, str], str] = {}
        self.fail_stat_after_direct_fail: set[tuple[str, str]] = set()
        self._direct_failed: set[tuple[str, str]] = set()
        self.leave_partial_on_server_side_fail: set[tuple[str, str]] = set()
        self.fail_relay_for: set[tuple[str, str]] = set()
        self.fail_delete_for: set[tuple[str, str]] = set()

    def put_bytes(self, remote: str, rel_path: str, content: bytes) -> None:
        self.files.setdefault(remote, {})[rel_path] = content

    def list_files(self, remote: str, path: str, *, recursive: bool = True) -> list[dict]:
        bucket = self.files.get(remote, {})
        prefix = f"{path}/" if path else ""
        out = []
        for rel, data in sorted(bucket.items()):
            if path and rel != path and not rel.startswith(prefix):
                continue
            if not recursive:
                sub = rel[len(prefix):] if prefix else rel
                if "/" in sub:
                    continue
            out.append(
                {
                    "path": rel,
                    "name": rel.rsplit("/", 1)[-1],
                    "size": len(data),
                    "is_dir": False,
                }
            )
        return out

    def stat_file(self, remote: str, path: str) -> dict | None:
        if (remote, path) in self.fail_stat_after_direct_fail and (remote, path) in self._direct_failed:
            raise RuntimeError("transient stat timeout")
        data = self.files.get(remote, {}).get(path)
        if data is None:
            return None
        return {"path": path, "name": path.rsplit("/", 1)[-1], "size": len(data)}

    def copy_server_side(
        self,
        src_remote: str,
        src_path: str,
        dst_remote: str,
        dst_path: str,
        *,
        across_configs: bool = False,
    ) -> None:
        self.server_side_calls.append((src_remote, src_path, dst_remote, dst_path, across_configs))
        if (dst_remote, dst_path) in self.fail_server_side_for:
            self._direct_failed.add((dst_remote, dst_path))
            if (dst_remote, dst_path) in self.leave_partial_on_server_side_fail:
                self.files.setdefault(dst_remote, {})[dst_path] = b"partial"
            raise RuntimeError(self.fail_server_side_for[(dst_remote, dst_path)])
        data = self.files[src_remote][src_path]
        self.files.setdefault(dst_remote, {})[dst_path] = data

    def copy_relay(self, src_remote: str, src_path: str, dst_remote: str, dst_path: str) -> None:
        self.relay_calls.append((src_remote, src_path, dst_remote, dst_path))
        if (dst_remote, dst_path) in self.fail_relay_for:
            raise RuntimeError("relay network failure")
        data = self.files[src_remote][src_path]
        self.files.setdefault(dst_remote, {})[dst_path] = data

    def download_to_local(self, remote: str, remote_path: str, local_path: Path) -> None:
        data = self.files[remote][remote_path]
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(data)

    def upload_from_local(self, local_path: Path, remote: str, remote_path: str) -> None:
        if (remote, remote_path) in self.fail_relay_for:
            raise RuntimeError("upload failure")
        self.files.setdefault(remote, {})[remote_path] = local_path.read_bytes()

    def delete_file(self, remote: str, remote_path: str) -> None:
        self.delete_calls.append((remote, remote_path))
        if (remote, remote_path) in self.fail_delete_for:
            raise RuntimeError("remote delete permission denied")
        self.files.get(remote, {}).pop(remote_path, None)


class _FakeTelegramAdapter:
    def __init__(self) -> None:
        self.items: dict[int, dict] = {}
        self.blobs: dict[int, bytes] = {}
        self.next_id = 100
        self.uploaded_records: list[dict] = []
        self.deleted_ids: list[int] = []

    def add_item(
        self,
        *,
        item_id: int,
        display_name: str,
        folder_path: str,
        content: bytes,
        keywords: str = "",
        folder_id: int | None = None,
    ) -> dict:
        entry = {
            "item_id": item_id,
            "display_name": display_name,
            "folder_path": folder_path,
            "folder_id": folder_id,
            "size": len(content),
            "keywords": keywords,
            "message_id": item_id + 1000,
            "chat_id": "-100999",
        }
        self.items[item_id] = entry
        self.blobs[item_id] = content
        return entry

    def list_folder_items(
        self, *, folder_id: int | None = None, folder_path: str = "", recursive: bool = True
    ) -> list[dict]:
        out = []
        for entry in self.items.values():
            fp = entry.get("folder_path") or ""
            if folder_path:
                if recursive:
                    if fp != folder_path and not fp.startswith(folder_path + "/"):
                        continue
                else:
                    if fp != folder_path:
                        continue
            elif not recursive and fp != "":
                continue
            out.append(dict(entry))
        return out

    def find_existing_item(self, *, folder_path: str, display_name: str) -> dict | None:
        for entry in self.items.values():
            if (entry.get("folder_path") or "") == folder_path and entry.get("display_name") == display_name:
                return dict(entry)
        return None

    def download_item(self, item: dict, local_path: Path) -> None:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_bytes(self.blobs[int(item["item_id"])])

    def upload_item(
        self,
        local_path: Path,
        *,
        folder_id: int | None,
        folder_path: str,
        display_name: str,
        keywords: str = "",
    ) -> dict:
        item_id = self.next_id
        self.next_id += 1
        data = local_path.read_bytes()
        entry = self.add_item(
            item_id=item_id,
            display_name=display_name,
            folder_path=folder_path,
            content=data,
            keywords=keywords,
            folder_id=folder_id,
        )
        self.uploaded_records.append(dict(entry))
        return entry

    def delete_item(self, item: dict) -> None:
        item_id = int(item["item_id"])
        self.deleted_ids.append(item_id)
        self.items.pop(item_id, None)
        self.blobs.pop(item_id, None)


class StorageTransferTests(unittest.TestCase):
    REMOTES = {
        "gdrive1": "drive",
        "gdrive2": "drive",
        "terabox": "terabox",
        "terabox2": "terabox",
        "pikpak": "pikpak",
    }
    WORKERS = ["bot.utama.naufix.space", "bot.worker1.naufix.space"]

    # --- Issue #197: Cloud-to-cloud Copy ---
    def test_197_cloud_route_preview_fallback_ambiguous_and_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir()

            # Same-backend Drive across configs -> provider_side (across_configs=True)
            # TeraBox across different remotes -> worker_relay (bclone same-remote only)
            plan = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "src"},
                    "items": [{"path": "src/movie.mp4", "name": "movie.mp4", "is_dir": False, "size": 5}],
                    "destinations": [
                        {"kind": "rclone", "remote": "gdrive2", "path": "dst"},
                        {"kind": "rclone", "remote": "terabox", "path": "backup"},
                    ],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            self.assertEqual(plan["worker"], "bot.utama.naufix.space")
            self.assertFalse(plan["worker_pinned"])
            self.assertEqual(plan["routes"][0]["method"], "provider_side")
            self.assertTrue(plan["routes"][0]["server_side_across_configs"])
            self.assertEqual(plan["routes"][1]["method"], "worker_relay")

            # TeraBox to different TeraBox remote must be worker_relay
            tb_plan = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "terabox", "path": "a"},
                    "items": [{"path": "a/clip.mp4", "name": "clip.mp4", "is_dir": False, "size": 4}],
                    "destinations": [{"kind": "rclone", "remote": "terabox2", "path": "b"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            self.assertEqual(tb_plan["routes"][0]["method"], "worker_relay")

            # Provider-side failure with proven absence -> safe fallback to relay
            rc = _FakeRcloneAdapter()
            rc.put_bytes("gdrive1", "src/movie.mp4", b"12345")
            rc.fail_server_side_for[("gdrive2", "dst/movie.mp4")] = "cross-account forbidden"
            # Pre-seed terabox with different-size file -> unique suffix preserving extension
            rc.put_bytes("terabox", "backup/movie.mp4", b"old-different-size")

            executor = StorageTransferExecutor(workspace_root=ws, rclone=rc)
            result = executor.execute("job-197", plan)
            self.assertEqual(result["outcome"], "succeeded")
            self.assertEqual(result["legs"][0]["fallback_used"], True)
            self.assertEqual(result["legs"][0]["method"], "worker_relay")
            self.assertEqual(rc.files["gdrive2"]["dst/movie.mp4"], b"12345")
            self.assertEqual(result["legs"][1]["collision"], "suffixed")
            self.assertEqual(rc.files["terabox"]["backup/movie (1).mp4"], b"12345")
            # Original intact (Copy)
            self.assertIn("src/movie.mp4", rc.files["gdrive1"])

            # Ambiguous outcome (provider-side failed & stat raises) -> NOT auto-resent
            rc2 = _FakeRcloneAdapter()
            rc2.put_bytes("gdrive1", "src/movie.mp4", b"12345")
            rc2.fail_server_side_for[("gdrive2", "dst/movie.mp4")] = "500 timeout"
            rc2.fail_stat_after_direct_fail.add(("gdrive2", "dst/movie.mp4"))
            plan_ambig = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "src"},
                    "items": [{"path": "src/movie.mp4", "name": "movie.mp4", "is_dir": False, "size": 5}],
                    "destinations": [{"kind": "rclone", "remote": "gdrive2", "path": "dst"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_ambig = StorageTransferExecutor(workspace_root=ws, rclone=rc2).execute("job-ambig", plan_ambig)
            self.assertEqual(res_ambig["outcome"], "needs_reconciliation")
            self.assertEqual(res_ambig["legs"][0]["status"], "ambiguous")
            self.assertEqual(rc2.relay_calls, [])
            self.assertFalse(res_ambig["retryable"])

            # Same-path, same-size duplicate -> skipped without overwrite
            rc3 = _FakeRcloneAdapter()
            rc3.put_bytes("gdrive1", "src/movie.mp4", b"12345")
            rc3.put_bytes("gdrive2", "dst/movie.mp4", b"abcde")  # same size 5
            res_dup = StorageTransferExecutor(workspace_root=ws, rclone=rc3).execute("job-dup", plan_ambig)
            self.assertEqual(res_dup["outcome"], "succeeded")
            self.assertEqual(res_dup["legs"][0]["status"], "skipped_duplicate")
            self.assertEqual(rc3.files["gdrive2"]["dst/movie.mp4"], b"abcde")

    # --- Issue #198: Workspace <-> Cloud Copy ---
    def test_198_workspace_cloud_copy_worker_pinning_and_overlap_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            (ws / "album").mkdir(parents=True)
            (ws / "album" / "a.jpg").write_bytes(b"img-a")
            (ws / "album" / "sub").mkdir()
            (ws / "album" / "sub" / "b.jpg").write_bytes(b"img-b")

            # Reject overriding pinned Workspace worker
            with self.assertRaises(DomainError) as ctx:
                plan_storage_transfer(
                    {
                        "mode": "copy",
                        "worker": "bot.utama.naufix.space",
                        "source": {"kind": "workspace", "worker": "bot.worker1.naufix.space", "path": "/workspace"},
                        "items": [{"path": "/workspace/album", "name": "album", "is_dir": True}],
                        "destinations": [{"kind": "rclone", "remote": "gdrive1", "path": "photos"}],
                    },
                    remote_types=self.REMOTES,
                    available_workers=self.WORKERS,
                    default_worker="bot.utama.naufix.space",
                )
            self.assertEqual(ctx.exception.code, "STORAGE_TRANSFER_WORKER_PINNED")

            # Reject overlapping source & dest on same Workspace
            with self.assertRaises(DomainError) as ctx2:
                plan_storage_transfer(
                    {
                        "mode": "copy",
                        "source": {"kind": "workspace", "worker": "bot.worker1.naufix.space", "path": "/workspace"},
                        "items": [{"path": "/workspace/album", "name": "album", "is_dir": True}],
                        "destinations": [{"kind": "workspace", "worker": "bot.worker1.naufix.space", "path": "/workspace/album/sub"}],
                    },
                    remote_types=self.REMOTES,
                    available_workers=self.WORKERS,
                    default_worker="bot.utama.naufix.space",
                )
            self.assertEqual(ctx2.exception.code, "STORAGE_TRANSFER_OVERLAP")

            # Workspace -> Cloud preserves relative folder hierarchy
            plan = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "workspace", "worker": "bot.worker1.naufix.space", "path": "/workspace"},
                    "items": [{"path": "/workspace/album", "name": "album", "is_dir": True}],
                    "destinations": [{"kind": "rclone", "remote": "gdrive1", "path": "photos"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            self.assertTrue(plan["worker_pinned"])
            self.assertEqual(plan["worker"], "bot.worker1.naufix.space")
            rc = _FakeRcloneAdapter()
            res = StorageTransferExecutor(workspace_root=ws, rclone=rc).execute("job-198-up", plan)
            self.assertEqual(res["outcome"], "succeeded")
            self.assertEqual(rc.files["gdrive1"]["photos/album/a.jpg"], b"img-a")
            self.assertEqual(rc.files["gdrive1"]["photos/album/sub/b.jpg"], b"img-b")

            # Cloud -> Workspace with collision suffix
            (ws / "incoming").mkdir()
            (ws / "incoming" / "a.jpg").write_bytes(b"different-size-existing")
            plan_down = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "photos/album"},
                    "items": [{"path": "photos/album/a.jpg", "name": "a.jpg", "is_dir": False, "size": 5}],
                    "destinations": [{"kind": "workspace", "worker": "bot.worker1.naufix.space", "path": "/workspace/incoming"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_down = StorageTransferExecutor(workspace_root=ws, rclone=rc).execute("job-198-down", plan_down)
            self.assertEqual(res_down["outcome"], "succeeded")
            self.assertEqual((ws / "incoming" / "a (1).jpg").read_bytes(), b"img-a")

    # --- Issue #199 & #200: Telegram Storage <-> Cloud and Workspace <-> Telegram ---
    def test_199_200_telegram_cloud_and_workspace_staging_disk_check_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir()
            # Staging dir is protected from normal Workspace browsing
            self.assertIn(TRANSFER_STAGING_DIRNAME, PROTECTED_WORKSPACE_DIRS)
            self.assertTrue(is_protected_workspace_path(ws / TRANSFER_STAGING_DIRNAME / "job-1", ws))

            rc = _FakeRcloneAdapter()
            tg = _FakeTelegramAdapter()
            tg.add_item(
                item_id=10,
                display_name="Episode 01.mp4",
                folder_path="Anime/S1",
                content=b"video-bytes-01",
                keywords="sub-indo",
                folder_id=7,
            )

            # Insufficient disk space check fails early before staging
            plan_tg_to_cloud = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "telegram", "folder_id": 7, "folder_path": "Anime/S1"},
                    "items": [
                        {
                            "item_id": 10,
                            "display_name": "Episode 01.mp4",
                            "folder_path": "Anime/S1",
                            "folder_id": 7,
                            "is_dir": False,
                            "size": 14,
                            "keywords": "sub-indo",
                        }
                    ],
                    "destinations": [{"kind": "rclone", "remote": "gdrive1", "path": "archive"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            low_disk_exec = StorageTransferExecutor(
                workspace_root=ws,
                rclone=rc,
                telegram=tg,
                disk_usage_fn=lambda _: SimpleNamespace(free=10),
                min_free_bytes=100,
            )
            res_low = low_disk_exec.execute("job-199-low", plan_tg_to_cloud)
            self.assertEqual(res_low["outcome"], "failed")
            self.assertIn("INSUFFICIENT_WORKER_DISK", res_low["legs"][0]["error"])
            self.assertTrue(res_low["staging_cleaned"])

            # Normal Telegram -> Cloud succeeds and cleans staging
            ok_exec = StorageTransferExecutor(
                workspace_root=ws,
                rclone=rc,
                telegram=tg,
                min_free_bytes=0,
            )
            res_ok = ok_exec.execute("job-199-ok", plan_tg_to_cloud)
            self.assertEqual(res_ok["outcome"], "succeeded")
            self.assertEqual(rc.files["gdrive1"]["archive/Episode 01.mp4"], b"video-bytes-01")
            self.assertTrue(res_ok["staging_cleaned"])
            self.assertFalse((ws / TRANSFER_STAGING_DIRNAME / "job-199-ok").exists())

            # Cloud -> Telegram defaults folder_path and display_name cleanly
            rc.put_bytes("gdrive1", "docs/notes.pdf", b"pdf-content")
            plan_cloud_to_tg = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "docs"},
                    "items": [{"path": "docs/notes.pdf", "name": "notes.pdf", "is_dir": False, "size": 11}],
                    "destinations": [{"kind": "telegram", "folder_id": 22, "folder_path": "Docs"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_c2t = ok_exec.execute("job-199-c2t", plan_cloud_to_tg)
            self.assertEqual(res_c2t["outcome"], "succeeded")
            self.assertEqual(tg.uploaded_records[-1]["folder_path"], "Docs")
            self.assertEqual(tg.uploaded_records[-1]["display_name"], "notes.pdf")

            # #200: Workspace <-> Telegram Storage (both directions)
            (ws / "local_vid.mkv").write_bytes(b"local-mkv")
            plan_ws_to_tg = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "workspace", "worker": "bot.worker1.naufix.space", "path": "/workspace"},
                    "items": [{"path": "/workspace/local_vid.mkv", "name": "local_vid.mkv", "is_dir": False, "size": 9}],
                    "destinations": [{"kind": "telegram", "folder_id": 7, "folder_path": "Anime/S1"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            self.assertTrue(plan_ws_to_tg["worker_pinned"])
            res_w2t = ok_exec.execute("job-200-w2t", plan_ws_to_tg)
            self.assertEqual(res_w2t["outcome"], "succeeded")
            self.assertEqual(tg.uploaded_records[-1]["display_name"], "local_vid.mkv")

            plan_tg_to_ws = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "telegram", "folder_id": 7, "folder_path": "Anime/S1"},
                    "items": [
                        {
                            "item_id": 10,
                            "display_name": "Episode 01.mp4",
                            "folder_path": "Anime/S1",
                            "folder_id": 7,
                            "is_dir": False,
                            "size": 14,
                        }
                    ],
                    "destinations": [{"kind": "workspace", "worker": "bot.worker1.naufix.space", "path": "/workspace/out"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_t2w = ok_exec.execute("job-200-t2w", plan_tg_to_ws)
            self.assertEqual(res_t2w["outcome"], "succeeded")
            self.assertEqual((ws / "out" / "Episode 01.mp4").read_bytes(), b"video-bytes-01")

    # --- Issue #201 & #202: Fan-out, Retry Idempotency, and Safe Move Semantics ---
    def test_201_202_fanout_partial_failure_retry_and_move_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir()
            rc = _FakeRcloneAdapter()
            rc.put_bytes("gdrive1", "src/a.bin", b"aaaa")
            rc.put_bytes("gdrive1", "src/b.bin", b"bbbb")
            # Fail only terabox for a.bin on first run
            rc.fail_relay_for.add(("terabox", "bak/a.bin"))

            plan = plan_storage_transfer(
                {
                    "mode": "move",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "src"},
                    "items": [
                        {"path": "src/a.bin", "name": "a.bin", "is_dir": False, "size": 4},
                        {"path": "src/b.bin", "name": "b.bin", "is_dir": False, "size": 4},
                    ],
                    "destinations": [
                        {"kind": "rclone", "remote": "gdrive2", "path": "dst"},
                        {"kind": "rclone", "remote": "terabox", "path": "bak"},
                    ],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            exec1 = StorageTransferExecutor(workspace_root=ws, rclone=rc)
            res1 = exec1.execute("job-202-run1", plan)
            self.assertEqual(res1["outcome"], "partial_failure")
            self.assertTrue(res1["retryable"])
            # b.bin succeeded on BOTH destinations -> source b.bin deleted!
            self.assertNotIn("src/b.bin", rc.files["gdrive1"])
            # a.bin failed on terabox -> source a.bin RETAINED!
            self.assertIn("src/a.bin", rc.files["gdrive1"])
            # gdrive2 copy of a.bin still intact
            self.assertEqual(rc.files["gdrive2"]["dst/a.bin"], b"aaaa")

            # Retry skips completed legs and copies ONLY unfinished leg (a.bin -> terabox)
            rc.fail_relay_for.clear()
            rc.server_side_calls.clear()
            rc.relay_calls.clear()
            retry_payload = build_storage_transfer_retry_payload("job-202-run1", plan, res1)
            # Limit items to remaining or full plan with completed_leg_keys; b.bin already deleted so remove b.bin or keep a.bin
            retry_payload["items"] = [{"path": "src/a.bin", "name": "a.bin", "is_dir": False, "size": 4}]
            res2 = StorageTransferExecutor(workspace_root=ws, rclone=rc).execute("job-202-run2", retry_payload)
            self.assertEqual(res2["outcome"], "succeeded")
            # gdrive2 leg for a.bin was skipped (resumed_skipped), NOT re-copied
            self.assertEqual(rc.server_side_calls, [])
            self.assertEqual(rc.relay_calls, [("gdrive1", "src/a.bin", "terabox", "bak/a.bin")])
            # Now a.bin is deleted from source!
            self.assertNotIn("src/a.bin", rc.files["gdrive1"])

    def test_202_workspace_move_refuses_delete_if_source_changed_and_separate_cleanup_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir()
            src_file = ws / "report.txt"
            src_file.write_bytes(b"v1-original")

            class _MutatingRclone(_FakeRcloneAdapter):
                def upload_from_local(self, local_path: Path, remote: str, remote_path: str) -> None:
                    super().upload_from_local(local_path, remote, remote_path)
                    # Simulate external modification of source file mid-transfer
                    local_path.write_bytes(b"v2-modified-after-start!")

            rc = _MutatingRclone()
            plan = plan_storage_transfer(
                {
                    "mode": "move",
                    "source": {"kind": "workspace", "worker": "bot.worker1.naufix.space", "path": "/workspace"},
                    "items": [{"path": "/workspace/report.txt", "name": "report.txt", "is_dir": False, "size": 11}],
                    "destinations": [{"kind": "rclone", "remote": "gdrive1", "path": "out"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res = StorageTransferExecutor(workspace_root=ws, rclone=rc).execute("job-202-changed", plan)
            self.assertEqual(res["outcome"], "partial_failure")
            self.assertEqual(res["legs"][0]["status"], "succeeded")
            self.assertEqual(res["source_cleanup"][0]["status"], "failed")
            self.assertIn("SOURCE_CHANGED", res["source_cleanup"][0]["error"])
            # Source file must still exist!
            self.assertTrue(src_file.exists())

    def test_storage_transfer_api_routes(self) -> None:
        app = FastAPI()

        @app.exception_handler(DomainError)
        def _handle_domain(_req, exc: DomainError):
            return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

        submitted: dict[str, Job] = {}

        class _FakeJobs:
            def get(self, job_id: str):
                return submitted.get(job_id)

        class _FakeControlPlane:
            jobs = _FakeJobs()

            def submit_job(self, actor, kind, payload, *, profile, worker):
                job = Job(
                    id=f"job-{len(submitted) + 1}",
                    kind=kind,
                    status=JobStatus.QUEUED,
                    profile=profile,
                    worker=worker,
                    payload=payload,
                    actor_user_id=actor.telegram_user_id,
                )
                submitted[job.id] = job
                return job

        context = SimpleNamespace(
            config=SimpleNamespace(auth_jwt_secret="secret"),
            control_plane=_FakeControlPlane(),
            worker_registry=SimpleNamespace(
                list=lambda: {
                    "bot.utama.naufix.space": {"enabled": True},
                    "bot.worker1.naufix.space": {"enabled": True},
                    "bot.disabled.naufix.space": {"enabled": False},
                }
            ),
            rclone_config_manager=SimpleNamespace(
                list_remotes=lambda: [
                    {"name": "gdrive1", "type": "drive", "secret_token": "MUST_NOT_LEAK"},
                    {"name": "terabox", "type": "terabox", "cookie": "ndus=SECRET"},
                ]
            ),
            storage_settings=SimpleNamespace(chat_id="-100123"),
        )
        register_storage(
            app,
            context,
            _active_storage_item=lambda *_: None,
            _deliver_storage_telegram=lambda *_: {},
            _model_dict=lambda x: x,
            _require_storage_folders_idle=lambda *_: None,
            _storage_item=lambda *_: None,
            current_actor=lambda: SimpleNamespace(telegram_user_id=101, profile="default"),
            job_dict=lambda job: {
                "id": job.id,
                "kind": job.kind,
                "status": job.status.value,
                "profile": job.profile,
                "worker": job.worker,
                "actor_user_id": job.actor_user_id,
                "payload": job.payload,
                "created_at": job.created_at.isoformat(),
                "updated_at": job.updated_at.isoformat(),
            },
            require_service=lambda: None,
        )
        client = TestClient(app)

        # GET /endpoints never leaks secrets and excludes disabled workers
        ep = client.get("/api/v1/storage/transfer/endpoints")
        self.assertEqual(ep.status_code, 200)
        ep_data = ep.json()
        self.assertNotIn("MUST_NOT_LEAK", ep.text)
        self.assertNotIn("ndus=SECRET", ep.text)
        self.assertEqual(ep_data["remotes"], [{"name": "gdrive1", "type": "drive"}, {"name": "terabox", "type": "terabox"}])
        self.assertNotIn("bot.disabled.naufix.space", ep_data["workers"])
        self.assertEqual(ep_data["default_worker"], "bot.utama.naufix.space")

        # POST /preview
        req_body = {
            "mode": "copy",
            "source": {"kind": "rclone", "remote": "gdrive1", "path": "src"},
            "items": [{"path": "src/file.zip", "name": "file.zip", "is_dir": False, "size": 100}],
            "destinations": [{"kind": "rclone", "remote": "terabox", "path": "dst"}],
        }
        prev = client.post("/api/v1/storage/transfer/preview", json=req_body)
        self.assertEqual(prev.status_code, 200)
        self.assertEqual(prev.json()["routes"][0]["method"], "worker_relay")

        # POST /jobs
        sub = client.post("/api/v1/storage/transfer/jobs", json=req_body)
        self.assertEqual(sub.status_code, 200)
        job_id = sub.json()["id"]
        self.assertEqual(sub.json()["kind"], "storage_transfer")

        # Mark failed with one failed leg -> POST /retry succeeds
        from dataclasses import replace

        submitted[job_id] = replace(
            submitted[job_id],
            status=JobStatus.FAILED,
            result={
                "value": {
                    "legs": [{"leg_key": "rclone:gdrive1:src/file.zip::dest-1", "status": "failed"}],
                    "source_cleanup": [],
                }
            },
        )
        retried = client.post(f"/api/v1/storage/transfer/jobs/{job_id}/retry")
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.json()["payload"]["retry_of_job_id"], job_id)

        telegram_move_body = {
            "mode": "move",
            "source": {"kind": "telegram", "folder_path": "docs"},
            "items": [{
                "item_id": 7,
                "message_id": 71,
                "name": "report.pdf",
                "folder_path": "docs",
                "is_dir": False,
                "size": 12,
            }],
            "destinations": [{
                "kind": "workspace",
                "worker": self.WORKERS[0],
                "path": "/workspace/backup",
            }],
        }
        rejected_tg_preview = client.post(
            "/api/v1/storage/transfer/preview", json=telegram_move_body
        )
        self.assertEqual(rejected_tg_preview.status_code, 422)
        self.assertEqual(
            rejected_tg_preview.json()["error"]["code"],
            "TELEGRAM_SOURCE_MODE_UNSUPPORTED",
        )
        rejected_tg_move = client.post(
            "/api/v1/storage/transfer/jobs", json=telegram_move_body
        )
        self.assertEqual(rejected_tg_move.status_code, 422)
        self.assertEqual(
            rejected_tg_move.json()["error"]["code"],
            "TELEGRAM_SOURCE_MODE_UNSUPPORTED",
        )

        telegram_sync_body = {**telegram_move_body, "mode": "sync"}
        for endpoint in (
            "/api/v1/storage/transfer/preview",
            "/api/v1/storage/transfer/jobs",
        ):
            rejected_tg_sync = client.post(endpoint, json=telegram_sync_body)
            self.assertEqual(rejected_tg_sync.status_code, 422)
            self.assertEqual(
                rejected_tg_sync.json()["error"]["code"],
                "TELEGRAM_SOURCE_MODE_UNSUPPORTED",
            )

        telegram_folder_body = {
            **telegram_move_body,
            "mode": "copy",
            "items": [{"folder_id": 1, "name": "docs", "folder_path": "docs", "is_dir": True}],
        }
        for endpoint in (
            "/api/v1/storage/transfer/preview",
            "/api/v1/storage/transfer/jobs",
        ):
            rejected_tg_folder = client.post(endpoint, json=telegram_folder_body)
            self.assertEqual(rejected_tg_folder.status_code, 422)
            self.assertEqual(
                rejected_tg_folder.json()["error"]["code"],
                "TELEGRAM_SOURCE_FOLDER_UNSUPPORTED",
            )

        # POST /jobs with mode=sync requires sync_confirmed=True
        sync_body = dict(req_body, mode="sync")
        rejected_sync = client.post("/api/v1/storage/transfer/jobs", json=sync_body)
        self.assertEqual(rejected_sync.status_code, 422)
        self.assertEqual(rejected_sync.json()["error"]["code"], "STORAGE_SYNC_CONFIRMATION_REQUIRED")
        accepted_sync = client.post("/api/v1/storage/transfer/jobs", json={**sync_body, "sync_confirmed": True})
        self.assertEqual(accepted_sync.status_code, 200)
        self.assertEqual(accepted_sync.json()["payload"]["mode"], "sync")

    def test_202_cleanup_retry_duplicate_move_telegram_move_cancel_resume_and_protected_dest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir()

            # 1. Protected Workspace destination (e.g. cloud source folder named 'tme3bot') must fail safely
            rc = _FakeRcloneAdapter()
            rc.put_bytes("gdrive1", "tme3bot/secret.txt", b"nope")
            plan_prot = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": ""},
                    "items": [{"path": "tme3bot", "name": "tme3bot", "is_dir": True}],
                    "destinations": [{"kind": "workspace", "worker": "bot.worker1.naufix.space", "path": "/workspace"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_prot = StorageTransferExecutor(workspace_root=ws, rclone=rc).execute("job-prot", plan_prot)
            self.assertEqual(res_prot["outcome"], "failed")
            self.assertFalse((ws / "tme3bot" / "secret.txt").exists())

            # 2. Failed source cleanup can be retried WITHOUT re-copying completed destination legs
            rc2 = _FakeRcloneAdapter()
            rc2.put_bytes("gdrive1", "src/clean.bin", b"hello")
            rc2.fail_delete_for.add(("gdrive1", "src/clean.bin"))
            plan_clean = plan_storage_transfer(
                {
                    "mode": "move",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "src"},
                    "items": [{"path": "src/clean.bin", "name": "clean.bin", "is_dir": False, "size": 5}],
                    "destinations": [{"kind": "rclone", "remote": "terabox", "path": "dst"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_c1 = StorageTransferExecutor(workspace_root=ws, rclone=rc2).execute("job-c1", plan_clean)
            self.assertEqual(res_c1["outcome"], "partial_failure")
            self.assertEqual(res_c1["legs"][0]["status"], "succeeded")
            self.assertEqual(res_c1["source_cleanup"][0]["status"], "failed")
            self.assertTrue(res_c1["retryable"])

            rc2.fail_delete_for.clear()
            rc2.relay_calls.clear()
            retry_c = build_storage_transfer_retry_payload("job-c1", plan_clean, res_c1)
            res_c2 = StorageTransferExecutor(workspace_root=ws, rclone=rc2).execute("job-c2", retry_c)
            self.assertEqual(res_c2["outcome"], "succeeded")
            self.assertEqual(rc2.relay_calls, [])  # Destination NOT re-copied
            self.assertNotIn("src/clean.bin", rc2.files["gdrive1"])

            # 3. Telegram source Move deletes Telegram item only after duplicate/copied dests complete
            tg = _FakeTelegramAdapter()
            tg.add_item(item_id=55, display_name="dup.mp4", folder_path="Movies", content=b"123456")
            rc3 = _FakeRcloneAdapter()
            rc3.put_bytes("terabox", "bak/dup.mp4", b"abcdef")  # same size 6 -> accepted duplicate leg
            plan_tg_move = plan_storage_transfer(
                {
                    "mode": "move",
                    "source": {"kind": "telegram", "folder_id": 1, "folder_path": "Movies"},
                    "items": [{"item_id": 55, "display_name": "dup.mp4", "folder_path": "Movies", "is_dir": False, "size": 6}],
                    "destinations": [{"kind": "rclone", "remote": "terabox", "path": "bak"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_tg = StorageTransferExecutor(workspace_root=ws, rclone=rc3, telegram=tg, min_free_bytes=0).execute("job-tg-mv", plan_tg_move)
            self.assertEqual(res_tg["outcome"], "succeeded")
            self.assertEqual(res_tg["legs"][0]["status"], "skipped_duplicate")
            self.assertEqual(tg.deleted_ids, [55])

            # 4. Cancelled job marks remaining legs pending, cleans staging, and is retryable
            rc4 = _FakeRcloneAdapter()
            rc4.put_bytes("gdrive1", "src/f1.bin", b"111")
            rc4.put_bytes("gdrive1", "src/f2.bin", b"222")
            plan_cancel = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "src"},
                    "items": [
                        {"path": "src/f1.bin", "name": "f1.bin", "is_dir": False, "size": 3},
                        {"path": "src/f2.bin", "name": "f2.bin", "is_dir": False, "size": 3},
                    ],
                    "destinations": [{"kind": "rclone", "remote": "terabox", "path": "dst"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            calls = {"n": 0}
            def _cancel_after_first() -> bool:
                calls["n"] += 1
                return calls["n"] > 2
            res_cancel = StorageTransferExecutor(workspace_root=ws, rclone=rc4, is_cancelled=_cancel_after_first).execute("job-cancel", plan_cancel)
            self.assertEqual(res_cancel["outcome"], "cancelled")
            self.assertTrue(res_cancel["retryable"])
            self.assertTrue(res_cancel["staging_cleaned"])
            retry_cancel = build_storage_transfer_retry_payload("job-cancel", plan_cancel, res_cancel)
            res_resume = StorageTransferExecutor(workspace_root=ws, rclone=rc4).execute("job-resume", retry_cancel)
            self.assertEqual(res_resume["outcome"], "succeeded")
            self.assertEqual(rc4.files["terabox"]["dst/f2.bin"], b"222")

    def test_sync_mode_overwrites_diff_size_prunes_extras_and_skips_prune_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            rc = _FakeRcloneAdapter()
            rc.put_bytes("gdrive1", "backup/col/same.bin", b"1234")
            rc.put_bytes("gdrive1", "backup/col/changed.bin", b"new-content-12345")
            rc.put_bytes("gdrive1", "backup/col/added.bin", b"brand-new")
            # Destination already has same.bin (same size), changed.bin (old size), extra.bin (to be pruned), and outside.bin (outside synced folder)
            rc.put_bytes("terabox", "col/same.bin", b"1234")
            rc.put_bytes("terabox", "col/changed.bin", b"old")
            rc.put_bytes("terabox", "col/extra.bin", b"delete-me")
            rc.put_bytes("terabox", "other/keep.bin", b"do-not-touch")

            plan = plan_storage_transfer(
                {
                    "mode": "sync",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "backup"},
                    "items": [{"path": "backup/col", "name": "col", "is_dir": True, "size": 0}],
                    "destinations": [{"kind": "rclone", "remote": "terabox", "path": ""}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res = StorageTransferExecutor(workspace_root=ws, rclone=rc).execute("job-sync-1", plan)
            self.assertEqual(res["outcome"], "succeeded")
            self.assertEqual(res["summary"]["sync_deleted"], 1)
            self.assertIn("[SYNC]", res["message"])

            # Verify rich progress events and structured logs
            events: list[dict[str, Any]] = []
            logs: list[str] = []
            StorageTransferExecutor(
                workspace_root=ws,
                rclone=rc,
                emit_progress=events.append,
                log_fn=logs.append,
            ).execute("job-sync-telemetry", plan)
            self.assertTrue(any(e.get("overall", {}).get("percent") is not None for e in events))
            self.assertTrue(any((e.get("counters") or {}).get("skipped", 0) >= 1 for e in events))
            self.assertTrue(any(e.get("item", {}).get("name") for e in events))
            self.assertTrue(any("[TRANSFER] Mode: SYNC" in line for line in logs))
            self.assertTrue(any("LEWATI duplikat" in line for line in logs))
            self.assertEqual(rc.files["terabox"]["col/changed.bin"], b"new-content-12345")
            self.assertEqual(rc.files["terabox"]["col/added.bin"], b"brand-new")
            self.assertNotIn("col/extra.bin", rc.files["terabox"])
            self.assertIn("other/keep.bin", rc.files["terabox"])
            by_name = {leg["source_name"]: leg for leg in res["legs"]}
            self.assertEqual(by_name["same.bin"]["status"], "skipped_duplicate")
            self.assertEqual(by_name["changed.bin"]["collision"], "overwrite")

            # If any copy leg fails, sync MUST NOT prune extra files at that destination
            rc_fail = _FakeRcloneAdapter()
            rc_fail.put_bytes("gdrive1", "backup/col/ok.bin", b"ok")
            rc_fail.put_bytes("gdrive1", "backup/col/fail.bin", b"fail")
            rc_fail.put_bytes("terabox", "col/extra.bin", b"must-stay")
            rc_fail.fail_relay_for.add(("terabox", "col/fail.bin"))
            res_fail = StorageTransferExecutor(workspace_root=ws, rclone=rc_fail).execute("job-sync-fail", plan)
            self.assertEqual(res_fail["outcome"], "partial_failure")
            self.assertEqual(res_fail["summary"]["sync_deleted"], 0)
            self.assertIn("col/extra.bin", rc_fail.files["terabox"])

            # Workspace sync prunes extra files and removes empty subdirs
            (ws / "src" / "dir1").mkdir(parents=True)
            (ws / "src" / "dir1" / "keep.txt").write_bytes(b"hello-world")
            (ws / "dst" / "dir1" / "stale_sub").mkdir(parents=True)
            (ws / "dst" / "dir1" / "keep.txt").write_bytes(b"old")
            (ws / "dst" / "dir1" / "stale_sub" / "extra.txt").write_bytes(b"stale")
            plan_ws = plan_storage_transfer(
                {
                    "mode": "sync",
                    "source": {"kind": "workspace", "worker": "bot.utama.naufix.space", "path": "/workspace/src"},
                    "items": [{"path": "/workspace/src/dir1", "name": "dir1", "is_dir": True, "size": 0}],
                    "destinations": [{"kind": "workspace", "worker": "bot.utama.naufix.space", "path": "/workspace/dst"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_ws = StorageTransferExecutor(workspace_root=ws, min_free_bytes=0).execute("job-sync-ws", plan_ws)
            self.assertEqual(res_ws["outcome"], "succeeded")
            self.assertEqual((ws / "dst" / "dir1" / "keep.txt").read_bytes(), b"hello-world")
            self.assertFalse((ws / "dst" / "dir1" / "stale_sub" / "extra.txt").exists())
            self.assertFalse((ws / "dst" / "dir1" / "stale_sub").exists())

    def test_live_rclone_adapter_stat_file_treats_exit_code_3_directory_not_found_as_none(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from tme3bot.worker.executor_storage import StorageExecutorMixin

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            cfg = ws / "rclone.conf"
            cfg.write_text("[gdrive1]\ntype = drive\n[terabox]\ntype = terabox\n", encoding="utf-8")

            calls: list[list[str]] = []

            def fake_run(cmd, **_kwargs):
                calls.append(list(cmd))
                if cmd[1:3] == ["lsjson", "--stat"]:
                    return SimpleNamespace(
                        returncode=3,
                        stdout="",
                        stderr="2026/12/17 03:02:05 NOTICE: Failed to lsjson: directory not found",
                    )
                if cmd[1] == "copyto":
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")

            mixin = StorageExecutorMixin.__new__(StorageExecutorMixin)
            mixin._lock = __import__("threading").RLock()
            mixin._rclone_runners = {}
            mixin.config = SimpleNamespace(utility_workspace_root=ws, rclone_config_path=cfg, job_stall_timeout_seconds=60)
            mixin.publisher = MagicMock()
            mixin._append_job_log = lambda *_a, **_kw: None
            mixin._command_callback = lambda **_kw: None
            mixin._storage_download_cancelled = lambda _jid: False

            plan = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "backup"},
                    "items": [{"path": "backup/newfile.zip", "name": "newfile.zip", "is_dir": False, "size": 100}],
                    "destinations": [{"kind": "rclone", "remote": "terabox", "path": "sub"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            with patch("tme3bot.worker.executor_storage.RcloneRunner") as runner_cls:
                fake_runner = SimpleNamespace(
                    runner=SimpleNamespace(run=fake_run),
                    log_callback=None,
                    stall_timeout_seconds=60,
                    command_callback=None,
                    _run_storage_command=lambda cmd, **_kw: fake_run(cmd),
                    _upload_error_code=lambda _res, default="RCLONE_ACCESS_FAILED": default,
                )
                runner_cls.return_value = fake_runner
                result = mixin._storage_transfer({"job_id": "job-stat3", "payload": plan})

            self.assertEqual(result["outcome"], "succeeded")
            self.assertEqual(result["legs"][0]["status"], "succeeded")
            self.assertTrue(any(c[1] == "copyto" for c in calls))

    def test_sync_edge_cases_telegram_single_file_prune_retry_and_adapter_errors(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from tme3bot.tdl import TDLCommandError
        from tme3bot.worker.executor_storage import StorageExecutorMixin

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)

            # 1. Sync to Telegram copies missing files and NEVER deletes Telegram messages
            rc_src = _FakeRcloneAdapter()
            rc_src.put_bytes("gdrive1", "col/new.bin", b"hello")
            tg = _FakeTelegramAdapter()
            tg.add_item(item_id=99, display_name="extra.bin", folder_path="col", content=b"keep-me")
            plan_tg = plan_storage_transfer(
                {
                    "mode": "sync",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": ""},
                    "items": [{"path": "col", "name": "col", "is_dir": True, "size": 0}],
                    "destinations": [{"kind": "telegram", "folder_id": 1, "folder_path": ""}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_tg = StorageTransferExecutor(workspace_root=ws, rclone=rc_src, telegram=tg, min_free_bytes=0).execute("job-sync-tg", plan_tg)
            self.assertEqual(res_tg["outcome"], "succeeded")
            self.assertEqual(res_tg["summary"]["sync_deleted"], 0)
            self.assertEqual(tg.deleted_ids, [])

            # 2. Single-file sync does not prune sibling files in destination folder
            rc_single = _FakeRcloneAdapter()
            rc_single.put_bytes("gdrive1", "src/a.bin", b"new-a")
            rc_single.put_bytes("terabox", "dst/a.bin", b"old")
            rc_single.put_bytes("terabox", "dst/sibling.bin", b"stay")
            plan_single = plan_storage_transfer(
                {
                    "mode": "sync",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "src"},
                    "items": [{"path": "src/a.bin", "name": "a.bin", "is_dir": False, "size": 5}],
                    "destinations": [{"kind": "rclone", "remote": "terabox", "path": "dst"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            res_single = StorageTransferExecutor(workspace_root=ws, rclone=rc_single).execute("job-sync-single", plan_single)
            self.assertEqual(res_single["outcome"], "succeeded")
            self.assertEqual(rc_single.files["terabox"]["dst/a.bin"], b"new-a")
            self.assertIn("dst/sibling.bin", rc_single.files["terabox"])

            # 3. Retry of sync job with prune-only failure is accepted by build_storage_transfer_retry_payload
            retry_sync = build_storage_transfer_retry_payload(
                "job-sync-prune-fail",
                plan_tg,
                {
                    "legs": [{"leg_key": "rclone:gdrive1:col/new.bin::dest-1", "status": "succeeded"}],
                    "source_cleanup": [],
                    "sync_pruned": [
                        {"destination_id": "dest-1", "path": "terabox:/col/extra.bin", "status": "failed", "error": "timeout"}
                    ],
                },
            )
            self.assertEqual(retry_sync["retry_of_job_id"], "job-sync-prune-fail")

            # 4. _LiveRcloneAdapter._run_allow_not_found wraps TDLCommandError cleanly & rejects exit 1 "command not found"
            cfg = ws / "rclone.conf"
            cfg.write_text("[gdrive1]\ntype = drive\n[terabox]\ntype = terabox\n", encoding="utf-8")
            mixin = StorageExecutorMixin.__new__(StorageExecutorMixin)
            mixin._lock = __import__("threading").RLock()
            mixin._rclone_runners = {}
            mixin.config = SimpleNamespace(utility_workspace_root=ws, rclone_config_path=cfg, job_stall_timeout_seconds=60)
            mixin.publisher = MagicMock()
            mixin._append_job_log = lambda *_a, **_kw: None
            mixin._command_callback = lambda **_kw: None
            mixin._storage_download_cancelled = lambda _jid: False

            def fake_run_err(cmd, **_kwargs):
                if cmd[1:3] == ["lsjson", "--stat"]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="rclone: command not found")
                raise TDLCommandError("boom")

            plan_err = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "backup"},
                    "items": [{"path": "backup/f.zip", "name": "f.zip", "is_dir": False, "size": 10}],
                    "destinations": [{"kind": "rclone", "remote": "terabox", "path": "sub"}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            with patch("tme3bot.worker.executor_storage.RcloneRunner") as runner_cls:
                runner_cls.return_value = SimpleNamespace(
                    runner=SimpleNamespace(run=fake_run_err),
                    log_callback=None,
                    stall_timeout_seconds=60,
                    command_callback=None,
                    _run_storage_command=lambda cmd, **_kw: fake_run_err(cmd),
                    _upload_error_code=lambda _res, default="RCLONE_ACCESS_FAILED": default,
                )
                res_err = mixin._storage_transfer({"job_id": "job-err1", "payload": plan_err})
            self.assertEqual(res_err["outcome"], "failed")
            self.assertEqual(res_err["legs"][0]["status"], "failed")

    def test_full_terabox_cookie_header_and_transfer_tor_fallback(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from tme3bot.rclone_config_manager import RcloneConfigManager
        from tme3bot.terabox import TeraBoxShareService
        from tme3bot.worker.executor_storage import StorageExecutorMixin

        # 1. Full browser Cookie header with JSON g_state & trailing semicolon is accepted & preserved
        full_cookie = (
            'browserid=dummyBrowserId123=; lang=en; ndus=DUMMY_NDUS_TOKEN_123456; '
            'csrfToken=abc123; g_state={"i_l":0,"i_e":{"enable_itp_optimization":24}}; '
            'ndut_fmv=deadbeef;'
        )
        parsed = TeraBoxShareService._parse_cookie(f"Cookie: {full_cookie}")
        self.assertIn("browserid=dummyBrowserId123=", parsed)
        self.assertIn('g_state={"i_l":0,"i_e":{"enable_itp_optimization":24}}', parsed)
        self.assertEqual(TeraBoxShareService._extract_ndus(parsed), "DUMMY_NDUS_TOKEN_123456")

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            cfg = ws / "rclone.conf"
            mgr = RcloneConfigManager(cfg)
            mgr.sync_managed_terabox(parsed)
            # Re-read raw INI to verify full cookie is preserved verbatim
            raw_ini = cfg.read_text(encoding="utf-8")
            self.assertIn("browserid=dummyBrowserId123=", raw_ini)
            self.assertIn("ndus=DUMMY_NDUS_TOKEN_123456", raw_ini)
            self.assertIn('g_state={"i_l":0', raw_ini)

            # 2. _LiveRcloneAdapter retries via Tor on jsToken not found and succeeds
            cfg.write_text("[gdrive1]\ntype = drive\n[terabox]\ntype = terabox\n", encoding="utf-8")
            seen_envs: list[dict[str, str] | None] = []
            logged_lines: list[str] = []

            def fake_run_tor(cmd, **kwargs):
                if cmd[1:3] == ["lsjson", "--stat"]:
                    return SimpleNamespace(returncode=3, stdout="", stderr="directory not found")
                if cmd[1] == "copyto":
                    env = kwargs.get("env")
                    seen_envs.append(env)
                    if env is None:
                        return SimpleNamespace(
                            returncode=1,
                            stdout='{"level":"notice","stats":{"lastError":"jsToken not found"}}',
                            stderr="",
                        )
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")

            mixin = StorageExecutorMixin.__new__(StorageExecutorMixin)
            mixin._lock = __import__("threading").RLock()
            mixin._rclone_runners = {}
            mixin.config = SimpleNamespace(utility_workspace_root=ws, rclone_config_path=cfg, job_stall_timeout_seconds=60)
            mixin.publisher = MagicMock()
            # Strictly 1-arg signature matching WorkerExecutor._append_job_log(self, line: str)
            mixin._append_job_log = lambda line: logged_lines.append(line)
            mixin._command_callback = lambda **_kw: None
            mixin._storage_download_cancelled = lambda _jid: False

            plan = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "rclone", "remote": "gdrive1", "path": "backup"},
                    "items": [{"path": "backup/group 1.7z.001", "name": "group 1.7z.001", "is_dir": False, "size": 100}],
                    "destinations": [{"kind": "rclone", "remote": "terabox", "path": ""}],
                },
                remote_types=self.REMOTES,
                available_workers=self.WORKERS,
                default_worker="bot.utama.naufix.space",
            )
            fake_target = SimpleNamespace(host="tts-1", proxy_port=8118, readyz_port=8119, token="tok123")
            with patch("tme3bot.worker.executor_storage.RcloneRunner") as runner_cls:
                runner_cls._ready_tor_proxy_targets.return_value = ([fake_target], ["tts-1"])
                runner_cls._build_tor_proxy_env.return_value = {"HTTPS_PROXY": "http://aria2:tok123@tts-1:8118"}
                runner_cls._transfer_log_callback.return_value = None
                runner_cls.return_value = SimpleNamespace(
                    runner=SimpleNamespace(run=fake_run_tor),
                    log_callback=None,
                    stall_timeout_seconds=60,
                    command_callback=None,
                    _run_storage_command=lambda cmd, **_kw: fake_run_tor(cmd),
                    _upload_error_code=lambda _res, default="RCLONE_ACCESS_FAILED": default,
                )
                result = mixin._storage_transfer({"job_id": "job-tor-ok", "payload": plan})

            self.assertEqual(result["outcome"], "succeeded")
            self.assertEqual(len(seen_envs), 2)
            self.assertIsNone(seen_envs[0])
            self.assertIn("HTTPS_PROXY", seen_envs[1] or {})
            self.assertTrue(any("Fallback via Tor" in line for line in logged_lines))

            # 3. When Tor is unavailable, real jsToken error message is surfaced to the leg
            def fake_run_always_jstoken(cmd, **_kwargs):
                if cmd[1:3] == ["lsjson", "--stat"]:
                    return SimpleNamespace(returncode=3, stdout="", stderr="directory not found")
                if cmd[1] == "copyto":
                    return SimpleNamespace(
                        returncode=1,
                        stdout='{"level":"notice","stats":{"lastError":"jsToken not found"}}',
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")

            with patch("tme3bot.worker.executor_storage.RcloneRunner") as runner_cls:
                runner_cls._ready_tor_proxy_targets.return_value = ([], [])
                runner_cls._transfer_log_callback.return_value = None
                runner_cls.return_value = SimpleNamespace(
                    runner=SimpleNamespace(run=fake_run_always_jstoken),
                    log_callback=None,
                    stall_timeout_seconds=60,
                    command_callback=None,
                    _run_storage_command=lambda cmd, **_kw: fake_run_always_jstoken(cmd),
                    _upload_error_code=lambda _res, default="RCLONE_ACCESS_FAILED": default,
                )
                result_fail = mixin._storage_transfer({"job_id": "job-jstoken-fail", "payload": plan})

            self.assertEqual(result_fail["outcome"], "failed")
            self.assertIn("jsToken not found", result_fail["legs"][0]["error"])
            self.assertIn("TeraBox gagal mengambil jsToken", result_fail["legs"][0]["error"])

            # 4. Invalid cookie headers (non-ASCII, bad key, missing ndus) are rejected with 422
            for bad in (
                'browserid=abc; ndus=DUMMY_NDUS_123456; note=\u201csmart\u201d',
                'bad key=1; ndus=DUMMY_NDUS_123456',
                'browserid=abc; lang=en;',
            ):
                with self.assertRaises(DomainError):
                    TeraBoxShareService._parse_cookie(bad)

            # 5. Pre-transfer lsjson --stat also falls back to Tor on jsToken not found, and secrets are redacted
            stat_envs: list[dict[str, str] | None] = []

            def fake_run_stat_tor(cmd, **kwargs):
                env = kwargs.get("env")
                if cmd[1:3] == ["lsjson", "--stat"]:
                    stat_envs.append(env)
                    if env is None:
                        return SimpleNamespace(
                            returncode=1,
                            stdout='{"level":"error","msg":"Failed to lsjson: jsToken not found"}',
                            stderr="",
                        )
                    return SimpleNamespace(returncode=3, stdout="", stderr="directory not found")
                if cmd[1] == "copyto":
                    return SimpleNamespace(
                        returncode=1,
                        stdout="",
                        stderr="fatal proxy error http://aria2:SECRET_TOK_999@tts-1:8118 permission denied for clip_429.mp4",
                    )
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")

            with patch("tme3bot.worker.executor_storage.RcloneRunner") as runner_cls:
                runner_cls._ready_tor_proxy_targets.return_value = ([fake_target], ["tts-1"])
                runner_cls._build_tor_proxy_env.return_value = {"HTTPS_PROXY": "http://aria2:SECRET_TOK_999@tts-1:8118"}
                runner_cls._transfer_log_callback.return_value = None
                runner_cls.return_value = SimpleNamespace(
                    runner=SimpleNamespace(run=fake_run_stat_tor),
                    log_callback=None,
                    stall_timeout_seconds=60,
                    command_callback=None,
                    _run_storage_command=lambda cmd, **_kw: fake_run_stat_tor(cmd),
                    _upload_error_code=lambda _res, default="RCLONE_ACCESS_FAILED": default,
                )
                res_redact = mixin._storage_transfer({"job_id": "job-redact", "payload": plan})

            self.assertGreaterEqual(len(stat_envs), 2)
            self.assertIsNone(stat_envs[0])
            self.assertIsNotNone(stat_envs[1])
            self.assertEqual(res_redact["outcome"], "failed")
            self.assertNotIn("SECRET_TOK_999", res_redact["legs"][0]["error"])
            self.assertIn("permission denied", res_redact["legs"][0]["error"])

    def test_230_cross_endpoint_preflight_multi_dest_move_sync_partial_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "workspace"
            src_dir = ws / "src"
            src_dir.mkdir(parents=True)
            (src_dir / "dup.bin").write_bytes(b"same-6")   # 6 bytes
            (src_dir / "diff.bin").write_bytes(b"diff-new")  # 8 bytes

            rc = _FakeRcloneAdapter()
            rc.files["cloudA"] = {
                "target/src/dup.bin": b"same-6",
                "target/src/diff.bin": b"old",  # 3 bytes
            }
            rc.files["cloudB"] = {
                "backup/src/dup.bin": b"same-6",
                "backup/src/extra.bin": b"extra-file",
            }
            tg = _FakeTelegramAdapter()
            tg.add_item(item_id=1, display_name="dup.bin", folder_path="tg/src", content=b"same-6", folder_id=10)

            events: list[tuple[str, int]] = []

            def emit_fn(prog: dict[str, Any]) -> None:
                counters = prog.get("counters") if isinstance(prog.get("counters"), dict) else {}
                events.append((str(prog.get("phase") or ""), int(counters.get("skipped") or 0)))

            # 1) Multi-destination Move: preflight phase emits skips across ALL destinations before first write!
            move_plan = {
                "mode": "move",
                "source": {"kind": "workspace", "label": "Workspace", "path": "src"},
                "items": [{"path": "src", "name": "src", "is_dir": True}],
                "routes": [
                    {
                        "destination_id": "dA",
                        "method": "relay",
                        "destination": {"kind": "rclone", "label": "CloudA", "remote": "cloudA", "path": "target"},
                    },
                    {
                        "destination_id": "dB",
                        "method": "relay",
                        "destination": {"kind": "rclone", "label": "CloudB", "remote": "cloudB", "path": "backup"},
                    },
                    {
                        "destination_id": "dTG",
                        "method": "relay",
                        "destination": {"kind": "telegram", "label": "Telegram", "folder_path": "tg", "folder_id": 10},
                    },
                ],
            }
            res_move = StorageTransferExecutor(
                workspace_root=ws, rclone=rc, telegram=tg, emit_progress=emit_fn
            ).execute("job-230-move", move_plan)

            preflight_idx = next(i for i, (ph, _) in enumerate(events) if ph == "preflight")
            first_transfer_idx = next(
                i for i, (ph, _) in enumerate(events) if ph == "transferring"
            )
            self.assertLess(preflight_idx, first_transfer_idx)
            # dup.bin skipped on all 3 destinations in preflight before any transfer!
            self.assertEqual(events[preflight_idx][1], 3)
            self.assertEqual(res_move["summary"]["skipped_duplicate_legs"], 3)
            self.assertEqual(res_move["summary"]["succeeded_legs"], 3)  # diff.bin -> CloudA (suffixed), CloudB, Telegram
            self.assertIn("target/src/diff (1).bin", rc.files["cloudA"])
            self.assertEqual(rc.files["cloudA"]["target/src/diff.bin"], b"old")
            # All 3 legs succeeded/skipped -> source dup.bin & diff.bin deleted!
            self.assertFalse((src_dir / "dup.bin").exists())
            self.assertFalse((src_dir / "diff.bin").exists())

            # 2) Sync with partial source inventory must NOT prune extra.bin on CloudB!
            (src_dir / "dup.bin").write_bytes(b"same-6")
            (src_dir / "diff.bin").write_bytes(b"diff-new")
            sync_plan = {
                "mode": "sync",
                "_source_inventory_complete": False,
                "source": {"kind": "workspace", "label": "Workspace", "path": "src"},
                "items": [{"path": "src", "name": "src", "is_dir": True}],
                "routes": [
                    {
                        "destination_id": "dB",
                        "method": "relay",
                        "destination": {"kind": "rclone", "label": "CloudB", "remote": "cloudB", "path": "backup"},
                    }
                ],
            }
            res_sync = StorageTransferExecutor(
                workspace_root=ws, rclone=rc
            ).execute("job-230-sync-partial", sync_plan)
            self.assertEqual(res_sync["summary"]["sync_deleted"], 0)
            self.assertIn("backup/src/extra.bin", rc.files["cloudB"])

            # 3) Retry only preflights & transfers unfinished legs
            completed_keys = {
                leg["leg_key"]
                for leg in res_move["legs"]
                if leg["destination_id"] in {"dA", "dB"}
            }
            retry_exec = StorageTransferExecutor(workspace_root=ws, rclone=rc, telegram=tg)
            # Only dTG legs remain unfinished; remove one tg item so it transfers, keep dup.bin
            res_retry = retry_exec.execute(
                "job-230-retry",
                {**move_plan, "completed_leg_keys": sorted(completed_keys)},
            )
            resumed = [l for l in res_retry["legs"] if l.get("resumed_skipped")]
            self.assertEqual(len(resumed), len(completed_keys))

    def test_rclone_json_zero_speed_stall_detection_in_subprocess_runner(self) -> None:
        from tme3bot.tdl import CommandProgress, SubprocessRunner

        class _FakeClock:
            def __init__(self) -> None:
                self.now = 100.0

            def monotonic(self) -> float:
                return self.now

            def sleep(self, seconds: float) -> None:
                self.now += seconds

        from tme3bot.rclone import RcloneRunner

        clock = _FakeClock()
        runner = SubprocessRunner(clock=clock)
        runner._transfer_bytes_parser = RcloneRunner._parse_json_transfer_bytes
        runner._reset_transfer_tracking(started_monotonic=clock.monotonic())

        clock.now = 110.0
        line_progress = (
            '{"level":"notice","stats":{"bytes":1048576,"speed":50000,'
            '"transferring":[{"bytes":1048576,"name":"clip.7z.002","size":2097152,"speed":50000}]}}'
        )
        runner._record_transfer_progress(CommandProgress(line=line_progress, stream_name="stdout", updated_at=clock.now))
        self.assertFalse(runner._is_transfer_stalled(180))

        clock.now = 120.0
        line_done_bytes = (
            '{"level":"notice","stats":{"bytes":2097152,"speed":1e-166,'
            '"transferring":[{"bytes":2097152,"name":"clip.7z.002","size":2097152,"speed":0}]}}'
        )
        runner._record_transfer_progress(CommandProgress(line=line_done_bytes, stream_name="stdout", updated_at=clock.now))
        clock.now = 305.0
        runner._record_transfer_progress(CommandProgress(line=line_done_bytes, stream_name="stdout", updated_at=clock.now))
        self.assertTrue(runner._is_transfer_stalled(180))

    def test_rclone_transfer_zero_speed_stall_falls_back_to_tts_tor(self) -> None:
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from tme3bot.tdl import TDLTransferStalledError
        from tme3bot.worker.executor_storage import StorageExecutorMixin

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            cfg = ws / "rclone.conf"
            cfg.write_text("[gdrive1]\ntype = drive\n[terabox]\ntype = terabox\n", encoding="utf-8")
            seen_calls: list[tuple[list[str], dict[str, object]]] = []
            logged: list[str] = []

            def fake_run(self_runner, cmd, **kwargs):
                if cmd[1:3] == ["lsjson", "--stat"]:
                    return SimpleNamespace(returncode=3, stdout="", stderr="directory not found")
                if cmd[1] == "lsjson":
                    return SimpleNamespace(returncode=0, stdout="[]", stderr="")
                if cmd[1] == "copyto":
                    seen_calls.append((list(cmd), dict(kwargs)))
                    if kwargs.get("env") is None:
                        raise TDLTransferStalledError(cmd, 1, "", "", 180, 487800011)
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            dummy = SimpleNamespace(
                config=SimpleNamespace(
                    utility_workspace_root=str(ws),
                    rclone_config_path=str(cfg),
                    job_stall_timeout_seconds=600,
                ),
                _lock=threading.RLock(),
                _rclone_runners={},
                _append_job_log=lambda line: logged.append(str(line)),
                _command_callback=lambda **kw: None,
                _storage_download_cancelled=lambda jid: False,
                publisher=SimpleNamespace(emit=lambda *a, **kw: None),
                profile_manager=SimpleNamespace(list_profiles=lambda: []),
            )
            tor_target = SimpleNamespace(host="tts-1", proxy_port=8118, token="tok123")
            payload = {
                "mode": "copy",
                "source": {"kind": "rclone", "remote": "gdrive1", "path": "src", "label": "gdrive1:/src"},
                "items": [{"path": "src/file.7z.002", "name": "file.7z.002", "size": 100, "is_dir": False}],
                "destinations": [{"kind": "rclone", "remote": "terabox", "path": "dst", "label": "terabox:/dst"}],
                "routes": [
                    {
                        "destination_id": "dest-tb",
                        "method": "worker_relay",
                        "destination": {"kind": "rclone", "remote": "terabox", "path": "dst", "label": "terabox:/dst"},
                    }
                ],
            }
            with (
                patch("tme3bot.tdl.SubprocessRunner.run", new=fake_run),
                patch("tme3bot.worker.executor_storage.RcloneRunner._ready_tor_proxy_targets", return_value=([tor_target], ["tts-1"])),
                patch(
                    "tme3bot.worker.executor_storage.RcloneRunner._build_tor_proxy_env",
                    return_value={"HTTP_PROXY": "http://aria2:tok123@tts-1:8118", "HTTPS_PROXY": "http://aria2:tok123@tts-1:8118"},
                ),
            ):
                result = StorageExecutorMixin._storage_transfer(dummy, {"job_id": "job-stall-tor", "payload": payload})

            self.assertEqual(result["outcome"], "succeeded")
            self.assertEqual(len(seen_calls), 2)
            direct_cmd, direct_kwargs = seen_calls[0]
            tor_cmd, tor_kwargs = seen_calls[1]
            self.assertIn("--contimeout", direct_cmd)
            self.assertIn("--timeout", direct_cmd)
            self.assertIn("180s", direct_cmd)
            self.assertGreaterEqual(int(direct_kwargs.get("transfer_stall_timeout_seconds") or 0), 30)
            self.assertIsNotNone(direct_kwargs.get("transfer_bytes_parser"))
            self.assertIsNone(direct_kwargs.get("env"))
            self.assertIsNotNone(tor_kwargs.get("env"))
            self.assertTrue(any("Fallback via Tor tts-1:8118 berhasil" in line for line in logged))

    def test_multi_service_destinations_execute_in_parallel(self) -> None:
        import threading

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            barrier = threading.Barrier(2, timeout=3.0)
            started_remotes: list[str] = []
            lock = threading.Lock()

            class _ParallelFakeRclone:
                def list_files(self, remote, path, *, recursive=True, allow_missing=False):
                    return []

                def stat_file(self, remote, path):
                    if remote == "src_cloud":
                        return {"path": path, "name": "demo.bin", "size": 100, "is_dir": False}
                    return None

                def copy_relay(self, src_remote, src_path, dst_remote, dst_path):
                    with lock:
                        started_remotes.append(dst_remote)
                    barrier.wait()

            executor = StorageTransferExecutor(
                workspace_root=ws,
                rclone=_ParallelFakeRclone(),
            )
            payload = {
                "mode": "copy",
                "source": {"kind": "rclone", "remote": "src_cloud", "path": "in", "label": "src_cloud:/in"},
                "items": [{"path": "in/demo.bin", "name": "demo.bin", "size": 100, "is_dir": False}],
                "routes": [
                    {
                        "destination_id": "d1",
                        "method": "worker_relay",
                        "destination": {"kind": "rclone", "remote": "gdrive", "path": "out", "label": "gdrive:/out"},
                    },
                    {
                        "destination_id": "d2",
                        "method": "worker_relay",
                        "destination": {"kind": "rclone", "remote": "terabox", "path": "out", "label": "terabox:/out"},
                    },
                ],
            }
            res = executor.execute("job-par-1", payload)
            self.assertEqual(res["outcome"], "succeeded")
            self.assertEqual(len(res["legs"]), 2)
            self.assertEqual(set(started_remotes), {"gdrive", "terabox"})

    def test_provider_side_copy_skips_zero_speed_watchdog(self) -> None:
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from tme3bot.worker.executor_storage import StorageExecutorMixin

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            cfg = ws / "rclone.conf"
            cfg.write_text("[gdrive1]\ntype = drive\n[gdrive2]\ntype = drive\n", encoding="utf-8")
            seen_calls: list[tuple[list[str], dict[str, object]]] = []

            def fake_run(self_runner, cmd, **kwargs):
                if cmd[1:3] == ["lsjson", "--stat"]:
                    return SimpleNamespace(returncode=3, stdout="", stderr="directory not found")
                if cmd[1] == "lsjson":
                    return SimpleNamespace(returncode=0, stdout="[]", stderr="")
                if cmd[1] == "copyto":
                    seen_calls.append((list(cmd), dict(kwargs)))
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            dummy = SimpleNamespace(
                config=SimpleNamespace(
                    utility_workspace_root=str(ws),
                    rclone_config_path=str(cfg),
                    job_stall_timeout_seconds=600,
                ),
                _lock=threading.RLock(),
                _rclone_runners={},
                _append_job_log=lambda _line: None,
                _command_callback=lambda **_kw: None,
                _storage_download_cancelled=lambda _jid: False,
                publisher=SimpleNamespace(emit=lambda *a, **kw: None),
                profile_manager=SimpleNamespace(list_profiles=lambda: []),
            )
            payload = {
                "mode": "copy",
                "source": {"kind": "rclone", "remote": "gdrive1", "path": "src", "label": "gdrive1:/src"},
                "items": [{"path": "src/big.7z", "name": "big.7z", "size": 500, "is_dir": False}],
                "destinations": [{"kind": "rclone", "remote": "gdrive2", "path": "dst", "label": "gdrive2:/dst"}],
                "routes": [
                    {
                        "destination_id": "dest-gd2",
                        "method": "provider_side",
                        "server_side_across_configs": True,
                        "destination": {"kind": "rclone", "remote": "gdrive2", "path": "dst", "label": "gdrive2:/dst"},
                    }
                ],
            }
            with patch("tme3bot.tdl.SubprocessRunner.run", new=fake_run):
                result = StorageExecutorMixin._storage_transfer(dummy, {"job_id": "job-server-side", "payload": payload})

            self.assertEqual(result["outcome"], "succeeded")
            self.assertEqual(len(seen_calls), 1)
            cmd, kwargs = seen_calls[0]
            self.assertNotIn("--timeout", cmd)
            self.assertNotIn("transfer_stall_timeout_seconds", kwargs)
            self.assertNotIn("transfer_bytes_parser", kwargs)


    def test_telegram_transfer_derives_channel_id_from_tdl_access_target_when_worker_env_empty(self) -> None:
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch
        from tme3bot.worker.executor_storage import StorageExecutorMixin

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            src_dir = ws / "src"
            src_dir.mkdir(parents=True, exist_ok=True)
            sample = src_dir / "sample.bin"
            sample.write_bytes(b"hello-telegram-transfer")

            emitted: list[tuple[str, str, str, dict]] = []
            reader_init_kwargs: list[dict] = []

            class FakeTelegramReader:
                def __init__(self, **kwargs):
                    reader_init_kwargs.append(kwargs)

                def list_folder_items(self, **kwargs):
                    return []

                def find_existing_item(self, **kwargs):
                    return None

                def record_uploaded(self, item):
                    return None

            fake_runtime = SimpleNamespace(
                config=SimpleNamespace(
                    storage_channel_ref="",
                    storage_channel_id=0,
                ),
                upload_operation_lock=threading.RLock(),
                upload_tdl_client=SimpleNamespace(
                    upload=lambda local_path, target_chat, caption: SimpleNamespace(message_id=4242)
                ),
            )

            dummy = SimpleNamespace(
                config=SimpleNamespace(
                    utility_workspace_root=str(ws),
                    rclone_config_path=str(ws / "rclone.conf"),
                    job_stall_timeout_seconds=600,
                ),
                _lock=threading.RLock(),
                _rclone_runners={},
                _append_job_log=lambda _line: None,
                _command_callback=lambda **_kw: None,
                _storage_download_cancelled=lambda _jid: False,
                publisher=SimpleNamespace(
                    emit=lambda jid, status, event_type, result=None, **kw: emitted.append(
                        (jid, status, event_type, dict(result or {}))
                    )
                ),
                profile_manager=SimpleNamespace(
                    list_profiles=lambda: ["default"],
                    runtime=lambda profile: fake_runtime,
                ),
            )
            payload = {
                "mode": "copy",
                "tdl_access_target": "1588718424",
                "_tdl_sender_profile": "default",
                "_tdl_sender_profiles": ["default"],
                "owner_user_id": 1,
                "owner_profile": "default",
                "source": {"kind": "workspace", "path": "src", "label": "Workspace:/src"},
                "items": [{"path": "src/sample.bin", "name": "sample.bin", "size": 23, "is_dir": False}],
                "destinations": [{"kind": "telegram", "folder_id": 80, "folder_path": "blackmail", "label": "Telegram:/blackmail"}],
                "routes": [
                    {
                        "destination_id": "dest-tg",
                        "method": "worker_relay",
                        "destination": {"kind": "telegram", "folder_id": 80, "folder_path": "blackmail", "label": "Telegram:/blackmail"},
                    }
                ],
            }
            with patch("tme3bot.worker.telegram_transfer_reader.LiveTelegramTransferReader", new=FakeTelegramReader):
                result = StorageExecutorMixin._storage_transfer(
                    dummy, {"job_id": "job-tg-fallback", "payload": payload}
                )

            self.assertEqual(result["outcome"], "succeeded")
            self.assertEqual(len(reader_init_kwargs), 1)
            self.assertEqual(reader_init_kwargs[0]["target_chat"], "1588718424")
            self.assertEqual(reader_init_kwargs[0]["expected_channel_id"], -1001588718424)
            uploaded_events = [r for (_j, _s, ev, r) in emitted if ev == "storage.item_uploaded"]
            self.assertEqual(len(uploaded_events), 1)
            self.assertEqual(uploaded_events[0]["item"]["channel_id"], -1001588718424)
            self.assertEqual(uploaded_events[0]["item"]["channel_message_id"], 4242)

    def test_parallel_transfer_emits_active_items_and_aggregates_speed_and_eta(self) -> None:
        import threading, time
        from tme3bot.worker.storage_transfer_executor import StorageTransferExecutor

        barrier = threading.Barrier(2, timeout=5.0)
        emitted: list[dict] = []

        class _ParallelStatsRclone:
            def __init__(self) -> None:
                self._local = threading.local()

            def set_progress_callback(self, cb) -> None:
                self._local.cb = cb

            def list_files(self, remote, path, *, recursive=True, allow_missing=False):
                return []

            def stat_file(self, remote, path):
                return None

            def copy_server_side(self, *a, **kw):
                raise AssertionError("not used")

            def download_to_local(self, remote, remote_path, local_path):
                local_path.parent.mkdir(parents=True, exist_ok=True)
                local_path.write_bytes(b"x" * 1000)

            def upload_from_local(self, local_path, remote, remote_path):
                cb = getattr(self._local, "cb", None)
                speed = 2_000_000 if remote == "gdrive" else 3_000_000
                cur = 400_000 if remote == "gdrive" else 600_000
                if callable(cb):
                    cb({
                        "bytes_current": cur,
                        "bytes_total": 1_000_000,
                        "percent": cur * 100.0 / 1_000_000,
                        "speed_bps": speed,
                        "eta_seconds": 1,
                    })
                barrier.wait()
                # Emit once more after both threads have registered in-flight speed
                time.sleep(0.05)
                if callable(cb):
                    cb({
                        "bytes_current": cur,
                        "bytes_total": 1_000_000,
                        "percent": cur * 100.0 / 1_000_000,
                        "speed_bps": speed,
                        "eta_seconds": 1,
                    })

            def delete_file(self, remote, remote_path):
                pass

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            src = ws / "src"
            src.mkdir()
            (src / "movie.mkv").write_bytes(b"a" * 1000)

            executor = StorageTransferExecutor(
                workspace_root=ws,
                rclone=_ParallelStatsRclone(),
                telegram=None,
                emit_progress=lambda p: emitted.append(dict(p)),
            )
            payload = {
                "mode": "copy",
                "source": {"kind": "workspace", "path": "src", "label": "Workspace:/src"},
                "items": [{"path": "src/movie.mkv", "name": "movie.mkv", "size": 1_000_000, "is_dir": False}],
                "destinations": [
                    {"kind": "rclone", "remote": "gdrive", "path": "out", "label": "gdrive:/out"},
                    {"kind": "rclone", "remote": "terabox", "path": "out", "label": "terabox:/out"},
                ],
                "routes": [
                    {
                        "destination_id": "d1",
                        "method": "worker_relay",
                        "destination": {"kind": "rclone", "remote": "gdrive", "path": "out", "label": "gdrive:/out"},
                    },
                    {
                        "destination_id": "d2",
                        "method": "worker_relay",
                        "destination": {"kind": "rclone", "remote": "terabox", "path": "out", "label": "terabox:/out"},
                    },
                ],
            }
            res = executor.execute("job-par-active", payload)
            self.assertEqual(res["outcome"], "succeeded")

            both_active = [
                p for p in emitted
                if isinstance(p.get("active_items"), list)
                and len(p["active_items"]) == 2
                and all(item.get("status") == "transferring" for item in p["active_items"])
                and (p.get("transfer") or {}).get("speed_bps") == 5_000_000
            ]
            self.assertTrue(both_active, f"Expected parallel active_items with aggregated 5_000_000 B/s; got {emitted[-3:]}")
            sample = both_active[0]
            dest_labels = {item["destination_label"] for item in sample["active_items"]}
            self.assertEqual(dest_labels, {"gdrive:/out", "terabox:/out"})
            # Total bytes = 2_000_000, in-flight = 1_000_000, remaining = 1_000_000, speed = 5_000_000 -> eta = 0 or 1
            self.assertIsNotNone(sample["transfer"].get("eta_seconds"))

    def test_parallel_transfer_holds_done_card_until_next_file_and_shows_telegram_uploading_card(self) -> None:
        import threading, time
        from tme3bot.worker.storage_transfer_executor import StorageTransferExecutor

        terabox_done = threading.Event()
        allow_tg_finish = threading.Event()
        emitted: list[dict] = []

        class _FastRclone:
            def set_progress_callback(self, cb) -> None:
                pass

            def list_files(self, remote, path, *, recursive=True, allow_missing=False):
                return []

            def stat_file(self, remote, path):
                return None

            def copy_server_side(self, *a, **kw):
                raise AssertionError("not used")

            def download_to_local(self, remote, remote_path, local_path):
                local_path.parent.mkdir(parents=True, exist_ok=True)
                local_path.write_bytes(b"x" * 500)

            def upload_from_local(self, local_path, remote, remote_path):
                terabox_done.set()

            def delete_file(self, remote, remote_path):
                pass

        class _SlowTelegram:
            def list_folder_items(self, **kw):
                return []

            def find_existing_item(self, **kw):
                return None

            def upload_item(self, local_path, *, folder_id, folder_path, display_name, keywords=""):
                terabox_done.wait(timeout=5.0)
                time.sleep(0.05)
                allow_tg_finish.set()
                return {"item_id": "tg-1", "message_id": 101}

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            src = ws / "src"
            src.mkdir()
            (src / "a.7z").write_bytes(b"a" * 500)

            executor = StorageTransferExecutor(
                workspace_root=ws,
                rclone=_FastRclone(),
                telegram=_SlowTelegram(),
                emit_progress=lambda p: emitted.append(dict(p)),
            )
            payload = {
                "mode": "copy",
                "_tdl_sender_profile": "default",
                "owner_profile": "default",
                "source": {"kind": "workspace", "path": "src", "label": "Workspace:/src"},
                "items": [{"path": "src/a.7z", "name": "a.7z", "size": 500, "is_dir": False}],
                "destinations": [
                    {"kind": "rclone", "remote": "terabox", "path": "bm", "label": "terabox:/bm"},
                    {"kind": "telegram", "folder_id": 80, "folder_path": "bm", "label": "Telegram:/bm"},
                ],
                "routes": [
                    {
                        "destination_id": "d-tb",
                        "method": "worker_relay",
                        "destination": {"kind": "rclone", "remote": "terabox", "path": "bm", "label": "terabox:/bm"},
                    },
                    {
                        "destination_id": "d-tg",
                        "method": "worker_relay",
                        "destination": {"kind": "telegram", "folder_id": 80, "folder_path": "bm", "label": "Telegram:/bm"},
                    },
                ],
            }
            res = executor.execute("job-par-tg", payload)
            self.assertEqual(res["outcome"], "succeeded")

            held_snapshots = [
                p for p in emitted
                if isinstance(p.get("active_items"), list)
                and len(p["active_items"]) == 2
                and any(
                    i.get("destination_label") == "terabox:/bm" and i.get("status") == "done"
                    for i in p["active_items"]
                )
                and any(
                    i.get("destination_label") == "Telegram:/bm"
                    and i.get("status") == "uploading"
                    and i.get("indeterminate") is True
                    and i.get("profile") == "default"
                    for i in p["active_items"]
                )
            ]
            self.assertTrue(held_snapshots, f"Expected terabox=done held alongside Telegram=uploading; got {emitted[-4:]}")

    def test_failed_leg_emits_live_error_in_active_items_and_recent_errors_before_job_finishes(self) -> None:
        from tme3bot.worker.storage_transfer_executor import StorageTransferExecutor

        emitted: list[dict] = []

        class _FailFirstRclone:
            def set_progress_callback(self, cb) -> None:
                pass

            def list_files(self, remote, path, *, recursive=True, allow_missing=False):
                return []

            def stat_file(self, remote, path):
                return None

            def upload_from_local(self, local_path, remote, remote_path):
                if local_path.name == "bad.bin":
                    raise RuntimeError("403 Quota exceeded on terabox")

            def delete_file(self, remote, remote_path):
                pass

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            src = ws / "src"
            src.mkdir()
            (src / "bad.bin").write_bytes(b"123")
            (src / "good.bin").write_bytes(b"456")

            executor = StorageTransferExecutor(
                workspace_root=ws,
                rclone=_FailFirstRclone(),
                telegram=None,
                emit_progress=lambda p: emitted.append(dict(p)),
            )
            payload = {
                "mode": "copy",
                "source": {"kind": "workspace", "path": "src", "label": "Workspace:/src"},
                "items": [
                    {"path": "src/bad.bin", "name": "bad.bin", "size": 3, "is_dir": False},
                    {"path": "src/good.bin", "name": "good.bin", "size": 3, "is_dir": False},
                ],
                "destinations": [{"kind": "rclone", "remote": "terabox", "path": "out", "label": "terabox:/out"}],
                "routes": [
                    {
                        "destination_id": "d-tb",
                        "method": "worker_relay",
                        "destination": {"kind": "rclone", "remote": "terabox", "path": "out", "label": "terabox:/out"},
                    }
                ],
            }
            res = executor.execute("job-err-live", payload)
            self.assertEqual(res["outcome"], "partial_failure")

            during_good = [
                p for p in emitted
                if p.get("phase") == "transferring"
                and any(
                    item.get("name") == "good.bin" and item.get("status") == "transferring"
                    for item in (p.get("active_items") or [])
                )
            ]
            self.assertTrue(during_good, "Expected progress event while transferring good.bin")
            recent = (during_good[0].get("storage_transfer") or {}).get("recent_errors") or []
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["name"], "bad.bin")
            self.assertIn("Quota exceeded", recent[0]["error"])

    def test_progress_reporter_attaches_recent_errors_to_milestones_and_subsequent_snapshots(self) -> None:
        from tme3bot.progress_reporter import ProgressReporter

        events: list[tuple[str, dict]] = []

        class _FakePublisher:
            def emit(self, job_id, status, event_type, progress=None, result=None, error=None, transient=False):
                events.append((event_type, dict(progress or {})))

        reporter = ProgressReporter(_FakePublisher(), "job-batch-1", min_interval_seconds=0.0)
        snap1 = reporter.report(phase="extracting", message="Ekstrak a.zip", item={"name": "a.zip"}, force=True)
        self.assertNotIn("recent_errors", snap1)

        reporter.milestone(
            "archive_failed",
            progress=snap1,
            error={"item": "a.zip", "message": "Wrong password", "code": "BAD_PASSWORD"},
        )
        snap2 = reporter.report(phase="extracting", message="Ekstrak b.zip", item={"name": "b.zip"}, force=True)

        milestone_events = [p for (ev, p) in events if ev == "archive_failed"]
        self.assertEqual(len(milestone_events), 1)
        self.assertEqual(milestone_events[0]["recent_errors"][0]["name"], "a.zip")
        self.assertEqual(milestone_events[0]["recent_errors"][0]["error"], "Wrong password")
        self.assertEqual(snap2["recent_errors"][0]["name"], "a.zip")
        self.assertEqual(snap2["recent_errors"][0]["code"], "BAD_PASSWORD")

if __name__ == "__main__":
    unittest.main()
