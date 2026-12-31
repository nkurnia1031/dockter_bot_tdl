from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from tme3bot.api.backend import BackendContext, create_backend_app
from tme3bot.domain.models import Actor, DomainError


class _FakeAuth:
    def decode_access(self, token: str):
        if token == "valid-token":
            return {"telegram_user_id": 1}
        raise DomainError("UNAUTHORIZED", "Invalid token", status_code=401)


class _FakeControlPlane:
    def actor(self, user_id: int) -> Actor:
        return Actor(telegram_user_id=user_id, profile="default")


def _make_client(state_file: Path) -> TestClient:
    context = BackendContext(
        config=SimpleNamespace(
            gateway_mode="full",
            state_file=state_file,
            web_cors_origins=(),
            cookie_secure=False,
        ),
        control_plane=_FakeControlPlane(),
        auth=_FakeAuth(),
        profile_manager=None,
        storage_catalog=None,
        worker_registry=None,
        utility_folders=None,
        utility_settings=None,
    )
    app = create_backend_app(context)
    return TestClient(app)


class OciAutoteraApiTests(unittest.TestCase):
    def test_requires_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = _make_client(Path(tmp) / "state.json")
            resp = client.get("/api/v1/runtime/oci-autotera")
            self.assertEqual(resp.status_code, 401)

    def test_returns_unavailable_when_missing_or_invalid_or_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            client = _make_client(data_dir / "state.json")
            headers = {"Authorization": "Bearer valid-token"}

            # Missing
            resp = client.get("/api/v1/runtime/oci-autotera", headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"available": False})

            # Invalid JSON
            report = data_dir / "oci_autotera_report.json"
            report.write_text("{broken", encoding="utf-8")
            resp = client.get("/api/v1/runtime/oci-autotera", headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"available": False})

            # Non-dict JSON
            report.write_text("[]", encoding="utf-8")
            resp = client.get("/api/v1/runtime/oci-autotera", headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"available": False})

            # Oversized (> 256 KiB)
            report.write_text(json.dumps({"blob": "x" * (260 * 1024)}), encoding="utf-8")
            resp = client.get("/api/v1/runtime/oci-autotera", headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"available": False})

            # Symlink rejected
            target = data_dir / "secret.json"
            target.write_text(json.dumps({"status": "RUNNING"}), encoding="utf-8")
            report.unlink()
            report.symlink_to(target)
            resp = client.get("/api/v1/runtime/oci-autotera", headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json(), {"available": False})

    def test_returns_valid_report_payload_and_respects_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            report = data_dir / "oci_autotera_report.json"
            report.write_text(
                json.dumps(
                    {
                        "status": "CAPACITY_FULL",
                        "active": True,
                        "display_name": "instance-20261230-1937",
                        "total_attempts": 5,
                        "capacity_full_count": 5,
                        "recent_attempts": [{"attempt": 5, "status": "CAPACITY_FULL"}],
                    }
                ),
                encoding="utf-8",
            )
            client = _make_client(data_dir / "state.json")
            headers = {"Authorization": "Bearer valid-token"}

            resp = client.get("/api/v1/runtime/oci-autotera", headers=headers)
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertTrue(body["available"])
            self.assertEqual(body["status"], "CAPACITY_FULL")
            self.assertEqual(body["total_attempts"], 5)

            # Env override
            alt = data_dir / "alt.json"
            alt.write_text(json.dumps({"status": "SUCCEEDED", "total_attempts": 9}), encoding="utf-8")
            with patch.dict(os.environ, {"OCI_AUTOTERA_REPORT_FILE": str(alt)}):
                resp2 = client.get("/api/v1/runtime/oci-autotera", headers=headers)
            self.assertEqual(resp2.status_code, 200)
            self.assertEqual(resp2.json()["status"], "SUCCEEDED")
            self.assertEqual(resp2.json()["total_attempts"], 9)


if __name__ == "__main__":
    unittest.main()
