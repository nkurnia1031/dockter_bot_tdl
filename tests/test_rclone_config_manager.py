from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from tme3bot.api.routes.pikpak import register_pikpak
from tme3bot.api.routes.storage import register_storage
from tme3bot.domain.models import DomainError
from tme3bot.infrastructure.terabox_store import SqliteTeraBoxSessionStore
from tme3bot.rclone_config_manager import RcloneConfigManager, SECRET_SENTINEL
from tme3bot.terabox import TeraBoxClient, TeraBoxShareService


class _FakeFleetReconciler:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def reconcile_all(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "desired_build_sha": "abcdef123456",
            "results": [
                {
                    "worker": "bot.worker1.naufix.space",
                    "reachable": True,
                    "rclone_action": "synced",
                    "image_action": "skipped",
                    "profiles_queued": [],
                    "errors": [],
                }
            ],
        }


class RcloneConfigManagerTests(unittest.TestCase):
    def _make_harness(self, temp_dir: str):
        root = Path(temp_dir)
        conf_path = root / ".config" / "rclone.conf"
        conf_path.parent.mkdir(parents=True, exist_ok=True)
        conf_path.write_text(
            "[googledrive]\n"
            "type = drive\n"
            "client_id = cid-123\n"
            "client_secret = gdrive-secret-xyz\n"
            "token = {\"access_token\":\"tok-secret\"}\n",
            encoding="utf-8",
        )
        os.chmod(conf_path, 0o600)

        db_path = root / "storage.db"
        key_path = root / "terabox.key"
        terabox_store = SqliteTeraBoxSessionStore(db_path, key_path)
        terabox_service = TeraBoxShareService(terabox_store, TeraBoxClient())
        reconciler = _FakeFleetReconciler()
        manager = RcloneConfigManager(conf_path)

        probe_calls: list[tuple[str, str]] = []
        probe_error: list[Exception] = []

        def fake_browse(worker: str, destination: str, **kwargs):
            del kwargs
            probe_calls.append((worker, destination))
            if probe_error:
                raise probe_error[0]
            return {
                "path": "",
                "breadcrumbs": [],
                "items": [{"name": "folderA", "is_dir": True}],
                "total": 1,
                "backend_type": "drive" if destination.startswith("googledrive") else "terabox",
                "trash_supported": destination.startswith("googledrive"),
                "permanent_delete_supported": True,
            }

        readiness_events: list[dict[str, object]] = []

        class _Gate:
            def record_command_result(self, **kwargs):
                readiness_events.append(kwargs)

        context = SimpleNamespace(
            config=SimpleNamespace(rclone_config_path=conf_path),
            control_plane=SimpleNamespace(
                resolve_target=lambda actor, worker=None: ("default", worker or "bot.worker1.naufix.space"),
                runtime_readiness_gate=_Gate(),
            ),
            worker_dispatcher=SimpleNamespace(rclone_storage_browse=fake_browse),
            worker_registry=SimpleNamespace(list=lambda: {"bot.worker1.naufix.space": {"enabled": True}}),
            utility_settings=SimpleNamespace(get=lambda: {"rclone_destination": "googledrive:backup"}),
            fleet_reconciler=reconciler,
            terabox_share_service=terabox_service,
            rclone_config_manager=manager,
        )

        app = FastAPI()

        @app.exception_handler(DomainError)
        def _handle_domain(_req, exc: DomainError):
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": {"code": exc.code, "message": exc.message}},
            )

        actor_fn = lambda: SimpleNamespace(telegram_user_id=101, profile="default")
        register_storage(
            app,
            context,
            _active_storage_item=lambda *a, **kw: None,
            _deliver_storage_telegram=lambda *a, **kw: None,
            _model_dict=lambda m: m.model_dump(),
            _require_storage_folders_idle=lambda *a, **kw: None,
            _storage_item=lambda *a, **kw: None,
            current_actor=actor_fn,
            job_dict=lambda j: j,
            require_service=lambda: None,
        )
        register_pikpak(app, context, current_actor=actor_fn)
        return TestClient(app), conf_path, reconciler, terabox_store, probe_calls, probe_error, readiness_events

    def test_masks_secrets_on_read_and_preserves_existing_secrets_when_saving_ini(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, conf_path, reconciler, _, _, _, _ = self._make_harness(temp_dir)
            res = client.get("/api/v1/storage/rclone/config")
            self.assertEqual(res.status_code, 200)
            data = res.json()
            self.assertNotIn("gdrive-secret-xyz", res.text)
            self.assertNotIn("tok-secret", res.text)
            self.assertIn(SECRET_SENTINEL, data["masked_ini"])
            gd = next(item for item in data["remotes"] if item["name"] == "googledrive")
            self.assertEqual(gd["options"]["client_id"], "cid-123")
            self.assertEqual(gd["options"]["client_secret"], SECRET_SENTINEL)
            self.assertTrue(gd["secret_keys"])

            # Save modified INI adding an extra remote while leaving placeholders unchanged
            updated_ini = data["masked_ini"] + "\n[webdav-extra]\ntype = webdav\nurl = https://dav.example\npass = super-secret-pw\n"
            save_res = client.put("/api/v1/storage/rclone/config/ini", json={"ini": updated_ini})
            self.assertEqual(save_res.status_code, 200)
            self.assertNotIn("super-secret-pw", save_res.text)
            self.assertEqual(save_res.json()["sync"]["results"][0]["rclone_action"], "synced")
            self.assertEqual(len(reconciler.calls), 1)
            self.assertEqual(
                reconciler.calls[0],
                {"apply_image": False, "apply_profiles": False, "apply_rclone": True, "force": False},
            )

            raw_disk = conf_path.read_text(encoding="utf-8")
            self.assertIn("gdrive-secret-xyz", raw_disk)
            self.assertIn("tok-secret", raw_disk)
            self.assertIn("super-secret-pw", raw_disk)
            self.assertEqual(stat.S_IMODE(conf_path.stat().st_mode), 0o600)

            # Reject sentinel submitted for a brand-new secret that does not exist on disk
            bad_ini = f"[newremote]\ntype = terabox\ncookie = {SECRET_SENTINEL}\n"
            bad_res = client.put("/api/v1/storage/rclone/config/ini", json={"ini": bad_ini})
            self.assertEqual(bad_res.status_code, 422)
            self.assertEqual(bad_res.json()["error"]["code"], "RCLONE_CONFIG_SECRET_MISSING")

    def test_remote_crud_import_probe_and_nonempty_file_when_all_deleted(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, conf_path, reconciler, _, probe_calls, probe_error, readiness_events = self._make_harness(temp_dir)

            # Create manual terabox alias (allowed)
            put_alias = client.put(
                "/api/v1/storage/rclone/config/remotes/terabox-cadangan",
                json={"type": "terabox", "options": {"cookie": "ndus-cadangan-999", "upload_threads": "2"}},
            )
            self.assertEqual(put_alias.status_code, 200)
            self.assertNotIn("ndus-cadangan-999", put_alias.text)
            self.assertIn("cookie = ndus-cadangan-999", conf_path.read_text(encoding="utf-8"))

            # Update existing remote without re-entering secret preserves cookie
            upd_alias = client.put(
                "/api/v1/storage/rclone/config/remotes/terabox-cadangan",
                json={"type": "terabox", "options": {"cookie": "", "upload_threads": "3"}},
            )
            self.assertEqual(upd_alias.status_code, 200)
            disk_after = conf_path.read_text(encoding="utf-8")
            self.assertIn("ndus-cadangan-999", disk_after)
            self.assertIn("upload_threads = 3", disk_after)

            # Import INI block merges cleanly
            imp = client.post(
                "/api/v1/storage/rclone/config/import",
                json={"ini": "[pikpak1]\ntype = pikpak\nuser = alice\npass = secret-pp\n"},
            )
            self.assertEqual(imp.status_code, 200)
            self.assertIn("secret-pp", conf_path.read_text(encoding="utf-8"))

            # Probe connection success & failure (does NOT mutate global rclone_storage readiness)
            ok_probe = client.post(
                "/api/v1/storage/rclone/config/probe",
                json={"remote": "terabox-cadangan", "worker": "bot.worker1.naufix.space"},
            )
            self.assertEqual(ok_probe.status_code, 200)
            self.assertTrue(ok_probe.json()["ok"])
            self.assertEqual(probe_calls[-1], ("bot.worker1.naufix.space", "terabox-cadangan:"))
            self.assertEqual(readiness_events, [])

            probe_error.append(DomainError("RCLONE_ACCESS_FAILED", "Invalid cookie ndus-cadangan-999", status_code=503))
            bad_probe = client.post(
                "/api/v1/storage/rclone/config/probe",
                json={"remote": "terabox-cadangan", "worker": "bot.worker1.naufix.space"},
            )
            self.assertEqual(bad_probe.status_code, 200)
            self.assertFalse(bad_probe.json()["ok"])
            self.assertEqual(bad_probe.json()["error_code"], "RCLONE_ACCESS_FAILED")
            self.assertNotIn("ndus-cadangan-999", bad_probe.text)
            self.assertEqual(readiness_events, [])

            # Delete all remotes -> file remains valid non-empty INI
            for name in ("googledrive", "terabox-cadangan", "pikpak1"):
                del_res = client.delete(f"/api/v1/storage/rclone/config/remotes/{name}")
                self.assertEqual(del_res.status_code, 200)
            self.assertTrue(conf_path.read_text(encoding="utf-8").strip())
            self.assertEqual(del_res.json()["config"]["remotes"], [])
            self.assertGreaterEqual(len(reconciler.calls), 5)

    def test_terabox_session_auto_syncs_and_protects_managed_terabox_remote(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, conf_path, reconciler, _, _, _, _ = self._make_harness(temp_dir)

            # Saving Sesi TeraBox creates [terabox] in rclone.conf and pushes to workers
            save_sess = client.put(
                "/api/v1/pikpak/terabox/session",
                json={"cookie": "ndus=Y2qwEgjteHuiDJ5sMeyhW_vSYswQWRNdUFEIT1Ud"},
            )
            self.assertEqual(save_sess.status_code, 200)
            disk = conf_path.read_text(encoding="utf-8")
            self.assertIn("[terabox]", disk)
            self.assertIn("type = terabox", disk)
            self.assertIn("cookie = Y2qwEgjteHuiDJ5sMeyhW_vSYswQWRNdUFEIT1Ud", disk)
            self.assertEqual(len(reconciler.calls), 1)

            # Config Manager shows [terabox] as managed & masks cookie
            cfg = client.get("/api/v1/storage/rclone/config").json()
            tb = next(item for item in cfg["remotes"] if item["name"] == "terabox")
            self.assertTrue(tb["managed"])
            self.assertEqual(tb["options"]["cookie"], SECRET_SENTINEL)
            self.assertNotIn("Y2qwEgjteHuiDJ5sMeyhW_vSYswQWRNdUFEIT1Ud", str(cfg))

            # Direct edit/delete of [terabox] via Config Manager or INI is rejected with 409
            edit_tb = client.put(
                "/api/v1/storage/rclone/config/remotes/terabox",
                json={"type": "terabox", "options": {"cookie": "override"}},
            )
            self.assertEqual(edit_tb.status_code, 409)
            self.assertEqual(edit_tb.json()["error"]["code"], "RCLONE_MANAGED_REMOTE_PROTECTED")

            ini_drop_tb = client.put(
                "/api/v1/storage/rclone/config/ini",
                json={"ini": "[googledrive]\ntype = drive\nclient_id = cid-123\n"},
            )
            self.assertEqual(ini_drop_tb.status_code, 409)
            self.assertEqual(ini_drop_tb.json()["error"]["code"], "RCLONE_MANAGED_REMOTE_PROTECTED")

            del_tb = client.delete("/api/v1/storage/rclone/config/remotes/terabox")
            self.assertEqual(del_tb.status_code, 409)
            self.assertEqual(del_tb.json()["error"]["code"], "RCLONE_MANAGED_REMOTE_PROTECTED")

            # Deleting Sesi TeraBox removes [terabox] from rclone.conf and pushes to workers
            rm_sess = client.delete("/api/v1/pikpak/terabox/session")
            self.assertEqual(rm_sess.status_code, 200)
            self.assertNotIn("[terabox]", conf_path.read_text(encoding="utf-8"))
            self.assertEqual(len(reconciler.calls), 2)

    def test_rejects_default_section_leak_and_masks_url_credentials(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, conf_path, _, _, _, _, _ = self._make_harness(temp_dir)
            untyped_default = (
                "[DEFAULT]\nleaked_key = should-not-spread\n\n"
                "[dav]\ntype = webdav\nurl = https://alice:secretPass@dav.example.com/root\n"
            )
            bad_res = client.post("/api/v1/storage/rclone/config/import", json={"ini": untyped_default})
            self.assertEqual(bad_res.status_code, 422)

            ini_payload = (
                "[DEFAULT]\ntype = drive\nleaked_key = should-not-spread\n\n"
                "[dav]\ntype = webdav\nurl = https://alice:secretPass@dav.example.com/root\n"
            )
            res = client.post("/api/v1/storage/rclone/config/import", json={"ini": ini_payload})
            self.assertEqual(res.status_code, 200)
            self.assertNotIn("secretPass", res.text)
            dav = next(item for item in res.json()["config"]["remotes"] if item["name"] == "dav")
            self.assertNotIn("leaked_key", dav["options"])
            self.assertEqual(dav["options"]["url"], f"https://alice:{SECRET_SENTINEL}@dav.example.com/root")

            # Updating unrelated option in dav preserves embedded URL password
            upd = client.put(
                "/api/v1/storage/rclone/config/remotes/dav",
                json={"type": "webdav", "options": {"url": dav["options"]["url"], "vendor": "other"}},
            )
            self.assertEqual(upd.status_code, 200)
            self.assertIn("https://alice:secretPass@dav.example.com/root", conf_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
