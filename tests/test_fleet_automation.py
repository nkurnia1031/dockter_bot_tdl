from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class FleetAgentTests(unittest.TestCase):
    def test_write_rclone_config_validates_sha256_and_ini_and_sets_0600(self) -> None:
        from tme3bot.worker.fleet_agent import rclone_config_sha256, write_rclone_config

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cfg_path = root / ".config" / "rclone.conf"
            raw = b"[googledrive]\ntype = drive\n\n[pikpak]\ntype = webdav\n"
            expected_sha = hashlib.sha256(raw).hexdigest()
            b64 = base64.b64encode(raw).decode("ascii")

            self.assertEqual(rclone_config_sha256(cfg_path, config_root=root), "")

            result = write_rclone_config(
                cfg_path,
                config_root=root,
                content_b64=b64,
                expected_sha256=expected_sha,
            )
            self.assertEqual(result["ok"], True)
            self.assertEqual(result["sha256"], expected_sha)
            self.assertEqual(result["remotes_count"], 2)
            self.assertEqual(rclone_config_sha256(cfg_path, config_root=root), expected_sha)
            self.assertEqual(os.stat(cfg_path).st_mode & 0o777, 0o600)

            with self.assertRaises(ValueError):
                write_rclone_config(
                    cfg_path,
                    config_root=root,
                    content_b64=b64,
                    expected_sha256="0" * 64,
                )

    def test_queue_upgrade_request_blocks_when_busy_and_writes_request_when_idle(self) -> None:
        from tme3bot.worker.fleet_agent import queue_upgrade_request, read_upgrade_agent_status

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / ".worker-updater-installed").write_text("1\n", encoding="utf-8")

            with self.assertRaises(ValueError):
                queue_upgrade_request(
                    root,
                    target_tag="not-a-sha",
                    current_sha="aaaaaaaaaaaa",
                    active_jobs_count=0,
                )

            with self.assertRaises(RuntimeError):
                queue_upgrade_request(
                    root,
                    target_tag="f53b24f3e428",
                    current_sha="aaaaaaaaaaaa",
                    active_jobs_count=2,
                    force=False,
                )

            queued = queue_upgrade_request(
                root,
                target_tag="f53b24f3e428",
                current_sha="aaaaaaaaaaaa",
                active_jobs_count=0,
                force=False,
            )
            self.assertEqual(queued["target_tag"], "f53b24f3e428")
            req_file = root / ".worker-upgrade-request.json"
            self.assertTrue(req_file.is_file())
            self.assertEqual(json.loads(req_file.read_text(encoding="utf-8"))["target_tag"], "f53b24f3e428")

            status = read_upgrade_agent_status(root)
            self.assertTrue(status["installed"])
            self.assertEqual(status["pending_target_tag"], "f53b24f3e428")


class FleetReconcilerTests(unittest.TestCase):
    def _make_harness(self, *, active_jobs: int = 0, worker_sha: str = "74ec6e7d4f5f"):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        rclone_conf = root / "rclone.conf"
        rclone_bytes = b"[googledrive]\ntype = drive\n"
        rclone_conf.write_bytes(rclone_bytes)

        class FakeDispatcher:
            def __init__(self):
                self.upgrade_calls = []
                self.rclone_sync_calls = []

            def capabilities(self, worker: str):
                return {
                    "local_profiles": ["default"],
                    "build_sha": worker_sha,
                    "rclone_config_sha256": "0" * 64,
                    "active_jobs_count": active_jobs,
                    "upgrade_agent": {"installed": True, "pending_target_tag": "", "last_status": ""},
                }

            def request_worker_upgrade(self, worker: str, target_tag: str, *, force: bool = False):
                self.upgrade_calls.append((worker, target_tag, force))
                return {"ok": True, "queued": {"target_tag": target_tag}}

            def sync_worker_rclone_config(self, worker: str, content_b64: str, sha256: str):
                self.rclone_sync_calls.append((worker, content_b64, sha256))
                return {"ok": True, "sha256": sha256, "remotes_count": 1}

        class FakeRegistry:
            def list(self):
                return {
                    "bot.worker5.naufix.space": {
                        "url": "https://bot.worker5.naufix.space",
                        "token": "t" * 32,
                        "enabled": True,
                    }
                }

        class FakeVaultStore:
            def list_profiles(self):
                return [
                    {"profile": "default", "revision": 1, "bundle_sha256": "a" * 64, "telegram_user_id": 1},
                    {"profile": "irang", "revision": 2, "bundle_sha256": "b" * 64, "telegram_user_id": 1},
                    {"profile": "ruth2", "revision": 3, "bundle_sha256": "c" * 64, "telegram_user_id": 1},
                ]

            def desired_revision(self, profile: str):
                for item in self.list_profiles():
                    if item["profile"] == profile:
                        return item
                return None

            def bundle_for_revision(self, profile: str, revision: int):
                return Path("/tmp/fake.tar.gz")

        class FakeProvisioner:
            def __init__(self):
                self.store = FakeVaultStore()

        class FakeDistStore:
            def __init__(self):
                self.created = []

            def create(self, **kwargs):
                self.created.append(kwargs)
                return {"id": f"op-{len(self.created)}", **kwargs}, True

        class FakeDistService:
            def __init__(self):
                self.wakes = 0

            def wake(self):
                self.wakes += 1

        dispatcher = FakeDispatcher()
        registry = FakeRegistry()
        provisioner = FakeProvisioner()
        dist_store = FakeDistStore()
        dist_service = FakeDistService()
        return {
            "dispatcher": dispatcher,
            "registry": registry,
            "provisioner": provisioner,
            "dist_store": dist_store,
            "dist_service": dist_service,
            "rclone_conf": rclone_conf,
            "rclone_sha": hashlib.sha256(rclone_bytes).hexdigest(),
        }

    def test_fleet_reconciler_detects_image_profile_and_rclone_drift_and_remediates(self) -> None:
        from tme3bot.application.fleet_reconciler import FleetReconciler

        h = self._make_harness(active_jobs=0, worker_sha="74ec6e7d4f5f")
        reconciler = FleetReconciler(
            worker_registry=h["registry"],
            worker_dispatcher=h["dispatcher"],
            profile_provisioner=h["provisioner"],
            profile_distribution_store=h["dist_store"],
            profile_distribution_service=h["dist_service"],
            rclone_config_path=h["rclone_conf"],
            desired_build_sha_fn=lambda: "f53b24f3e428",
        )

        status = reconciler.fleet_status()
        self.assertEqual(status["desired_build_sha"], "f53b24f3e428")
        self.assertEqual(len(status["workers"]), 1)
        w5 = status["workers"][0]
        self.assertTrue(w5["reachable"])
        self.assertTrue(w5["image_outdated"])
        self.assertEqual(w5["missing_profiles"], ["irang", "ruth2"])
        self.assertTrue(w5["rclone_outdated"])

        outcome = reconciler.reconcile_worker("bot.worker5.naufix.space", actor_user_id=1)
        self.assertEqual(outcome["rclone_action"], "synced")
        self.assertEqual(len(h["dispatcher"].rclone_sync_calls), 1)
        self.assertEqual(h["dispatcher"].rclone_sync_calls[0][2], h["rclone_sha"])
        self.assertEqual(outcome["profiles_queued"], ["irang", "ruth2"])
        self.assertEqual(h["dist_service"].wakes, 2)
        self.assertEqual(outcome["image_action"], "upgrade_queued")
        self.assertEqual(
            h["dispatcher"].upgrade_calls,
            [("bot.worker5.naufix.space", "f53b24f3e428", False)],
        )

    def test_fleet_reconciler_defers_image_upgrade_when_worker_is_busy_unless_forced(self) -> None:
        from tme3bot.application.fleet_reconciler import FleetReconciler

        h = self._make_harness(active_jobs=2, worker_sha="74ec6e7d4f5f")
        reconciler = FleetReconciler(
            worker_registry=h["registry"],
            worker_dispatcher=h["dispatcher"],
            profile_provisioner=h["provisioner"],
            profile_distribution_store=h["dist_store"],
            profile_distribution_service=h["dist_service"],
            rclone_config_path=h["rclone_conf"],
            desired_build_sha_fn=lambda: "f53b24f3e428",
        )

        outcome = reconciler.reconcile_worker(
            "bot.worker5.naufix.space",
            apply_profiles=False,
            apply_rclone=False,
            force=False,
        )
        self.assertEqual(outcome["image_action"], "deferred_busy")
        self.assertEqual(h["dispatcher"].upgrade_calls, [])


if __name__ == "__main__":
    unittest.main()
