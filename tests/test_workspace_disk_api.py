from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from tme3bot.api.worker import create_worker_app
from tme3bot.worker.executor_workspace import WorkspaceExecutorMixin


class _FakeWorkspaceExecutor(WorkspaceExecutorMixin):
    def __init__(self, workspace_root: Path):
        self.config = SimpleNamespace(utility_workspace_root=str(workspace_root))


class WorkspaceDiskApiTests(unittest.TestCase):
    def test_worker_internal_workspace_disk_returns_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executor = _FakeWorkspaceExecutor(root)
            usage = SimpleNamespace(total=100 * 1024**3, used=40 * 1024**3, free=60 * 1024**3)
            with patch("shutil.disk_usage", return_value=usage):
                result = executor.workspace_disk()

            self.assertEqual(result["path"], "/workspace")
            self.assertEqual(result["total_bytes"], 100 * 1024**3)
            self.assertEqual(result["used_bytes"], 40 * 1024**3)
            self.assertEqual(result["free_bytes"], 60 * 1024**3)
            self.assertEqual(result["used_percent"], 40.0)

            app = create_worker_app(
                SimpleNamespace(
                    config=SimpleNamespace(worker_api_token="w-tok", public_download_url=""),
                    executor=executor,
                    worker_runtime_settings=None,
                )
            )
            client = TestClient(app)
            unauth = client.get("/internal/v1/workspace/disk")
            self.assertEqual(unauth.status_code, 401)
            with patch("shutil.disk_usage", return_value=usage):
                ok = client.get(
                    "/internal/v1/workspace/disk",
                    headers={"Authorization": "Bearer w-tok"},
                )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["free_bytes"], 60 * 1024**3)

    def test_gateway_workspace_disk_aggregates_enabled_workers_and_handles_unreachable(self):
        workers = {
            "bot.worker1.naufix.space": {
                "name": "bot.worker1.naufix.space",
                "url": "https://bot.worker1.naufix.space",
                "token": "t1",
                "enabled": True,
            },
            "bot.worker2.naufix.space": {
                "name": "bot.worker2.naufix.space",
                "url": "https://bot.worker2.naufix.space",
                "token": "t2",
                "enabled": True,
            },
            "bot.worker-disabled.naufix.space": {
                "name": "bot.worker-disabled.naufix.space",
                "url": "https://bot.worker-disabled.naufix.space",
                "token": "t3",
                "enabled": False,
            },
        }

        class _FakeRegistry:
            def list(self):
                return workers

            def get(self, name: str):
                return workers.get(name)

        seen_timeouts: list[float] = []

        class _FakeDispatcher:
            def workspace_disk(self, worker: str, *, timeout: float = 5.0):
                seen_timeouts.append(timeout)
                if worker == "bot.worker1.naufix.space":
                    return {
                        "path": "/workspace",
                        "total_bytes": 30 * 1024**3,
                        "used_bytes": 10 * 1024**3,
                        "free_bytes": 20 * 1024**3,
                        "used_percent": 33.3,
                    }
                raise RuntimeError("timed out")

        actor = SimpleNamespace(telegram_user_id=1, profile="default", role="operator")
        context = SimpleNamespace(
            config=SimpleNamespace(gateway_mode="full"),
            worker_registry=_FakeRegistry(),
            worker_dispatcher=_FakeDispatcher(),
        )
        # Verify route via app routes directly using a minimal FastAPI app
        from fastapi import FastAPI
        from tme3bot.api.routes.workers import register_workers

        app = FastAPI()
        register_workers(
            app,
            context,
            current_actor=lambda: actor,
        )
        client = TestClient(app)
        resp = client.get("/api/v1/workers/workspace-disk")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(seen_timeouts, [5.0, 5.0])
        items = resp.json()["items"]
        self.assertEqual([item["worker"] for item in items], [
            "bot.worker1.naufix.space",
            "bot.worker2.naufix.space",
        ])
        self.assertTrue(items[0]["reachable"])
        self.assertEqual(items[0]["free_bytes"], 20 * 1024**3)
        self.assertFalse(items[1]["reachable"])
        self.assertEqual(items[1]["error"], "Tidak terjangkau")


if __name__ == "__main__":
    unittest.main()
