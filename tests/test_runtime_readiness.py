import hashlib
import tempfile
import unittest
from pathlib import Path

from tme3bot.application.runtime_readiness import RuntimeReadinessGate
from tme3bot.infrastructure.runtime_readiness_store import RuntimeReadinessStore


class RuntimeReadinessStoreTests(unittest.TestCase):
    def make_cell(self, profile, fingerprint, *, ready=True, reason_code=""):
        return {
            "profile": profile,
            "ready": ready,
            "reason_code": reason_code,
            "fingerprint": fingerprint,
        }

    def test_export_snapshot_persists_and_partial_scan_preserves_other_workers(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            store = RuntimeReadinessStore(path)
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[
                    {"worker": "local", "status": "success"},
                    {"worker": "remote-1", "status": "success"},
                ],
                profiles={
                    "local": [self.make_cell("default", "a" * 64)],
                    "remote-1": [self.make_cell("archive", "b" * 64)],
                },
            )

            restored = RuntimeReadinessStore(path)
            first_snapshot = restored.snapshot()
            self.assertEqual(len(first_snapshot["cells"]), 2)
            self.assertEqual(
                restored.cell("local", "default", "export")["fingerprint"],
                "a" * 64,
            )

            restored.apply_export_scan(
                checked_at="2026-10-23T11:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "c" * 64)]},
            )

            snapshot = restored.snapshot()
            self.assertEqual(
                {(item["worker"], item["profile"]) for item in snapshot["cells"]},
                {("local", "default"), ("remote-1", "archive")},
            )
            self.assertEqual(
                restored.cell("local", "default", "export")["fingerprint"],
                "c" * 64,
            )
            self.assertNotIn("fingerprint", restored.public_snapshot()["cells"][0])
            self.assertEqual(
                restored.cell("remote-1", "archive", "export")["status"],
                "ready",
            )

    def test_worker_runtime_attempt_is_safe_and_does_not_change_other_cells(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            store = RuntimeReadinessStore(path)
            store.upsert_cell(
                worker="local",
                profile=None,
                runtime="tts_helper",
                ready=True,
                fingerprint="a" * 64,
                checked_at="2026-10-31T10:00:00Z",
            )

            store.upsert_cell(
                worker="local",
                profile=None,
                runtime="resolver",
                ready=True,
                fingerprint="b" * 64,
                checked_at="2026-10-31T10:05:00Z",
                last_attempt={
                    "target": {"worker": "local", "profile": None, "runtime": "resolver"},
                    "checked_at": "2026-10-31T10:05:00Z",
                    "phase": "runtime_probe",
                    "checks": [{"name": "resolver", "status": "ready", "reason_code": ""}],
                    "reason_code": "",
                    "dependencies": [],
                    "cleanup": {"status": "not_needed", "reason_code": ""},
                    "stdout": "must-not-be-stored",
                    "session": "must-not-be-stored",
                },
            )

            restored = RuntimeReadinessStore(path)
            resolver = restored.cell("local", None, "resolver")
            helper = restored.cell("local", None, "tts_helper")
            self.assertEqual(resolver["last_attempt"]["phase"], "runtime_probe")
            self.assertEqual(resolver["last_attempt"]["checks"][0]["name"], "resolver")
            self.assertEqual(helper["checked_at"], "2026-10-31T10:00:00Z")
            public_resolver = next(
                item for item in restored.public_snapshot()["cells"]
                if item["runtime"] == "resolver"
            )
            self.assertEqual(public_resolver["last_attempt"]["target"]["worker"], "local")
            self.assertNotIn("stdout", public_resolver["last_attempt"])
            self.assertNotIn("session", public_resolver["last_attempt"])

    def test_worker_fqdn_is_preserved_in_runtime_readiness(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            worker = "bot.utama.naufix.space"
            self.assertTrue(
                store.upsert_cell(
                    worker=worker,
                    profile=None,
                    runtime="resolver",
                    ready=True,
                    fingerprint="a" * 64,
                )
            )
            self.assertEqual(store.cell(worker, None, "resolver")["worker"], worker)

    def test_real_command_result_updates_only_its_cell_without_a_fingerprint(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [
                    self.make_cell("default", "a" * 64),
                    self.make_cell("archive", "b" * 64),
                ]},
            )
            store.apply_profile_lane_scan(
                runtime="download",
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [
                    {"profile": "default", "ready": True, "fingerprint": "c" * 64},
                    {"profile": "archive", "ready": True, "fingerprint": "d" * 64},
                ]},
            )
            gate = RuntimeReadinessGate(store)

            self.assertTrue(gate.record_command_result(
                worker="local",
                profile="default",
                runtime="download",
                succeeded=False,
                reason_code="TDL_SESSION_UNAUTHORIZED",
                checked_at="2026-10-23T11:00:00Z",
            ))
            failed = store.cell("local", "default", "download")
            self.assertEqual(failed["status"], "not_ready")
            self.assertEqual(failed["reason_code"], "TDL_SESSION_UNAUTHORIZED")
            self.assertEqual(failed["last_attempt"]["phase"], "job_result")
            self.assertEqual(store.cell("local", "default", "export")["status"], "ready")
            self.assertEqual(store.cell("local", "archive", "download")["status"], "ready")

            self.assertTrue(gate.record_command_result(
                worker="local",
                profile="default",
                runtime="download",
                succeeded=True,
                checked_at="2026-10-23T11:05:00Z",
            ))
            recovered = store.cell("local", "default", "download")
            self.assertEqual(recovered["status"], "ready")
            self.assertEqual(recovered["fingerprint"], "")
            self.assertEqual(recovered["session_fingerprint"], "")
            self.assertEqual(recovered["last_attempt"]["phase"], "job_result")

    def test_quick_mode_targeted_upsert_preserves_sibling_cell_and_sanitizes_log(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            store = RuntimeReadinessStore(path)
            store.apply_export_scan(
                checked_at="2026-10-31T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": []},
            )
            store.upsert_quick_mode_cell(
                worker="local",
                profile="default",
                ready=True,
                fingerprint="a" * 64,
                session_fingerprint="b" * 64,
                destination_fingerprint="c" * 64,
                rclone_destination_fingerprint="d" * 64,
                sender_profiles=["default"],
                sender_session_fingerprints={"default": "e" * 64},
                checked_at="2026-10-31T10:01:00Z",
                last_attempt={
                    "checked_at": "2026-10-31T10:01:00Z",
                    "phase": "derived_readiness",
                    "checks": [{"name": "export", "status": "ready"}],
                    "dependencies": ["export"],
                    "stdout": "must-not-be-stored",
                    "session": "must-not-be-stored",
                },
            )
            store.upsert_quick_mode_cell(
                worker="local",
                profile="archive",
                ready=False,
                reason_code="QUICK_MODE_EVIDENCE_INCOMPLETE",
                checked_at="2026-10-31T10:02:00Z",
            )

            restored = RuntimeReadinessStore(path)
            self.assertEqual(restored.cell("local", "default", "quick_mode")["status"], "ready")
            self.assertIsNone(restored.cell("local", "archive", "quick_mode"))
            public = restored.public_snapshot()
            self.assertIn("last_attempt", str(public))
            self.assertNotIn("must-not-be-stored", str(public))
            self.assertNotIn("a" * 64, str(public))

    def test_download_and_upload_cells_replace_only_successfully_scanned_workers(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[
                    {"worker": "local", "status": "success"},
                    {"worker": "remote-1", "status": "success"},
                ],
                profiles={},
            )
            ready_cell = {
                "profile": "default",
                "ready": True,
                "fingerprint": "d" * 64,
                "session_fingerprint": "a" * 64,
            }
            store.apply_profile_lane_scan(
                runtime="download",
                checked_at="2026-10-23T10:05:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [ready_cell]},
            )
            store.apply_profile_lane_scan(
                runtime="upload",
                checked_at="2026-10-23T10:05:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [ready_cell]},
            )

            gate = RuntimeReadinessGate(store)
            self.assertEqual(gate.require_download("default", "local")["status"], "ready")
            self.assertEqual(gate.require_upload("default", "local")["status"], "ready")
            self.assertIsNone(store.cell("remote-1", "default", "download"))
            self.assertEqual(
                gate.require_download("default", "remote-1")["reason_code"],
                "RUNTIME_NOT_SCANNED",
            )

            store.apply_profile_lane_scan(
                runtime="download",
                checked_at="2026-10-23T11:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [{"profile": "default", "ready": False, "reason_code": "PROFILE_CANARY_DOWNLOAD_FAILED"}]},
            )
            self.assertEqual(store.cell("local", "default", "download")["status"], "not_ready")
            self.assertEqual(store.cell("local", "default", "upload")["status"], "ready")

    def test_runtime_failure_invalidates_only_affected_profile_lane_and_storage_proof(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "a" * 64)]},
            )
            lane = {
                "profile": "default", "ready": True, "fingerprint": "b" * 64,
                "session_fingerprint": "a" * 64,
            }
            for runtime in ("download", "upload"):
                store.apply_profile_lane_scan(
                    runtime=runtime,
                    checked_at="2026-10-23T10:00:00Z",
                    workers=[{"worker": "local", "status": "success"}],
                    profiles={"local": [lane]},
                )
            store.apply_storage_scan(
                checked_at="2026-10-23T10:00:00Z",
                profiles={"local": [{
                    "profile": "default", "ready": True, "fingerprint": "c" * 64,
                    "session_fingerprint": "a" * 64, "destination_fingerprint": "e" * 64,
                }]},
            )
            gate = RuntimeReadinessGate(store)

            self.assertTrue(gate.record_download_failure(
                worker="local", profile="default", error_code="TDL_SESSION_UNAUTHORIZED"
            ))
            self.assertEqual(store.cell("local", "default", "download")["status"], "not_ready")
            self.assertEqual(store.cell("local", "default", "upload")["status"], "ready")
            self.assertEqual(store.cell("local", "default", "storage")["status"], "ready")

            self.assertTrue(gate.record_storage_failure(
                worker="local", profile="default", error_code="CHAT_WRITE_FORBIDDEN"
            ))
            self.assertEqual(store.cell("local", "default", "upload")["status"], "not_ready")
            self.assertEqual(store.cell("local", "default", "storage")["status"], "not_ready")
            self.assertEqual(store.cell("local", "default", "export")["status"], "ready")

    def test_failed_worker_scan_is_separate_from_persisted_export_readiness(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[
                    {"worker": "local", "status": "success"},
                    {"worker": "remote-1", "status": "success"},
                ],
                profiles={
                    "local": [self.make_cell("default", "a" * 64)],
                    "remote-1": [self.make_cell("archive", "b" * 64)],
                },
            )

            store.apply_export_scan(
                checked_at="2026-10-23T11:00:00Z",
                workers=[
                    {"worker": "local", "status": "success"},
                    {
                        "worker": "remote-1",
                        "status": "failed",
                        "error_code": "WORKER_UNAVAILABLE",
                    },
                ],
                profiles={"local": [self.make_cell("default", "a" * 64)]},
            )

            local = store.cell("local", "default", "export")
            remote = store.cell("remote-1", "archive", "export")
            self.assertEqual(local["status"], "ready")
            self.assertEqual(remote["status"], "ready")
            self.assertEqual(store.worker("remote-1")["status"], "failed")
            cell = RuntimeReadinessGate(store).require_export("archive", "remote-1")
            self.assertEqual(cell["status"], "ready")

    def test_export_readiness_is_informational_and_missing_cell_does_not_probe(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "a" * 64)]},
            )
            gate = RuntimeReadinessGate(store)

            cell = gate.require_export("default", "local")

            self.assertEqual(cell["status"], "ready")
            missing = gate.require_export("archive", "local")
            self.assertEqual(missing["status"], "not_ready")
            self.assertEqual(missing["reason_code"], "RUNTIME_NOT_SCANNED")

    def test_resolver_scan_persists_worker_only_cell_and_failure_is_scoped(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            store = RuntimeReadinessStore(path)
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "a" * 64)]},
            )
            store.apply_resolver_scan(
                checked_at="2026-10-23T10:05:00Z",
                workers={"local": {
                    "ready": True,
                    "fingerprint": "b" * 64,
                }},
            )

            restored = RuntimeReadinessStore(path)
            gate = RuntimeReadinessGate(restored)
            self.assertEqual(gate.require_resolver("local")["status"], "ready")
            public = restored.public_snapshot()
            resolver = next(cell for cell in public["cells"] if cell["runtime"] == "resolver")
            self.assertIsNone(resolver["profile"])
            self.assertNotIn("fingerprint", resolver)

            self.assertTrue(gate.record_resolver_failure(
                worker="local", error_code="RESOLVER_RUNTIME_UNAVAILABLE"
            ))
            self.assertEqual(restored.cell("local", None, "resolver")["status"], "not_ready")
            self.assertEqual(restored.cell("local", "default", "export")["status"], "ready")
            self.assertEqual(gate.require_resolver("local")["status"], "not_ready")

            self.assertFalse(gate.record_resolver_failure(
                worker="local", error_code="SAFELINK_URL_INVALID"
            ))

    def test_rclone_storage_readiness_is_worker_only_and_scoped_to_remote_root(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            store = RuntimeReadinessStore(path)
            root = "googledrive:backup"
            root_fingerprint = hashlib.sha256(root.encode("utf-8")).hexdigest()
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[
                    {"worker": "local", "status": "success"},
                    {"worker": "remote-1", "status": "success"},
                ],
                profiles={
                    "local": [self.make_cell("default", "a" * 64)],
                    "remote-1": [self.make_cell("default", "b" * 64)],
                },
            )
            store.upsert_cell(
                worker="local",
                profile=None,
                runtime="rclone_storage",
                ready=True,
                fingerprint="e" * 64,
                destination_fingerprint=root_fingerprint,
                checked_at="2026-10-23T10:05:00Z",
            )
            store.upsert_cell(
                worker="remote-1",
                profile=None,
                runtime="rclone_storage",
                ready=True,
                fingerprint="f" * 64,
                destination_fingerprint=root_fingerprint,
                checked_at="2026-10-23T10:05:00Z",
            )

            restored = RuntimeReadinessStore(path)
            gate = RuntimeReadinessGate(restored)
            self.assertEqual(
                gate.require_rclone_storage("local", root)["status"], "ready"
            )
            cell = gate.require_rclone_storage("remote-1", root)
            self.assertEqual(cell["status"], "ready")
            self.assertEqual(cell["destination_fingerprint"], root_fingerprint)

            public_cell = next(
                item for item in restored.public_snapshot()["cells"]
                if item["runtime"] == "rclone_storage"
            )
            self.assertIsNone(public_cell["profile"])
            self.assertNotIn("fingerprint", public_cell)
            self.assertNotIn("destination_fingerprint", public_cell)

            self.assertEqual(
                gate.require_rclone_storage("remote-1", "googledrive:other")["status"],
                "ready",
            )
            restored.upsert_cell(
                worker="remote-1",
                profile=None,
                runtime="rclone_storage",
                ready=False,
                reason_code="RCLONE_ACCESS_FAILED",
            )
            self.assertEqual(
                restored.cell("remote-1", None, "rclone_storage")["status"],
                "not_ready",
            )
            self.assertEqual(
                restored.cell("local", None, "rclone_storage")["status"], "ready"
            )
            self.assertEqual(
                restored.cell("local", "default", "export")["status"], "ready"
            )
            self.assertEqual(
                restored.cell("remote-1", "default", "export")["status"],
                "ready",
            )

    def test_quick_mode_scan_persists_separate_private_cells_and_scopes_invalidation(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            store = RuntimeReadinessStore(path)
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "a" * 64)]},
            )

            store.apply_quickmode_scan(
                checked_at="2026-10-23T10:05:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [{
                    "profile": "default",
                    "ready": True,
                    "fingerprint": "b" * 64,
                    "session_fingerprint": "a" * 64,
                    "destination_fingerprint": "c" * 64,
                    "rclone_destination_fingerprint": "e" * 64,
                    "sender_profiles": ["upload"],
                    "sender_session_fingerprints": {"upload": "d" * 64},
                }]},
            )
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

            restored = RuntimeReadinessStore(path)
            quick = restored.cell("local", "default", "quick_mode")
            self.assertEqual(quick["status"], "ready")
            self.assertEqual(quick["sender_session_fingerprints"], {"upload": "d" * 64})
            self.assertEqual(restored.cell("local", "default", "export")["fingerprint"], "a" * 64)
            public = restored.public_snapshot()
            self.assertNotIn("sender_session_fingerprints", str(public))
            self.assertNotIn("fingerprint", public["cells"][0])

            restored.apply_quickmode_scan(
                checked_at="2026-10-23T11:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [{
                    "profile": "default", "ready": False,
                    "reason_code": "TDL_ACCESS_NOT_VERIFIED",
                }]},
            )
            self.assertIsNone(restored.cell("local", "default", "quick_mode"))
            self.assertEqual(restored.cell("local", "default", "export")["status"], "ready")

    def test_quick_mode_readiness_is_informational_and_does_not_require_dependency_cells(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "a" * 64)]},
            )
            gate = RuntimeReadinessGate(store)

            missing = gate.require_quick_mode("default", "local")
            self.assertEqual(missing["status"], "not_ready")
            self.assertEqual(missing["reason_code"], "RUNTIME_NOT_SCANNED")
            self.assertEqual(gate.require_export("default", "local")["status"], "ready")

            store.apply_quickmode_scan(
                checked_at="2026-10-23T10:05:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [{
                    "profile": "default", "ready": True,
                    "fingerprint": "b" * 64,
                    "session_fingerprint": "a" * 64,
                    "destination_fingerprint": "c" * 64,
                    "rclone_destination_fingerprint": "e" * 64,
                    "sender_profiles": ["upload"],
                    "sender_session_fingerprints": {"upload": "d" * 64},
                }]},
            )
            store.upsert_cell(
                worker="local", profile=None, runtime="quick_mode_runtime",
                ready=True, fingerprint="f" * 64,
            )
            cell = gate.require_quick_mode("default", "local")
            self.assertEqual(cell["status"], "ready")
            self.assertEqual(cell["sender_session_fingerprints"], {"upload": "d" * 64})

    def test_quick_mode_access_failure_invalidates_only_matching_cell(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [
                    self.make_cell("default", "a" * 64),
                    self.make_cell("archive", "f" * 64),
                ]},
            )
            quick_cells = [{
                "profile": profile,
                "ready": True,
                "fingerprint": fingerprint,
                "session_fingerprint": session,
                "destination_fingerprint": "c" * 64,
                "rclone_destination_fingerprint": "e" * 64,
                "sender_profiles": ["upload"],
                "sender_session_fingerprints": {"upload": "d" * 64},
            } for profile, fingerprint, session in (
                ("default", "b" * 64, "a" * 64),
                ("archive", "1" * 64, "f" * 64),
            )]
            store.apply_quickmode_scan(
                checked_at="2026-10-23T10:05:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": quick_cells},
            )
            store.upsert_cell(
                worker="local", profile=None, runtime="quick_mode_runtime",
                ready=True, fingerprint="e" * 64,
            )
            gate = RuntimeReadinessGate(store)

            self.assertFalse(gate.record_quick_mode_failure(
                worker="local", profile="default", error_code="INVALID_CHAT_REF"
            ))
            self.assertEqual(store.cell("local", "default", "quick_mode")["status"], "ready")
            self.assertTrue(gate.record_quick_mode_failure(
                worker="local", profile="default", error_code="TDL_SESSION_UNAUTHORIZED"
            ))

            self.assertEqual(store.cell("local", "default", "quick_mode")["status"], "not_ready")
            self.assertEqual(store.cell("local", "archive", "quick_mode")["status"], "ready")
            self.assertEqual(store.cell("local", "default", "export")["status"], "ready")

    def test_storage_scan_persists_sender_cells_and_invalidates_only_failed_profile(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            store = RuntimeReadinessStore(path)
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [
                    self.make_cell("default", "a" * 64),
                    self.make_cell("archive", "b" * 64),
                ]},
            )
            store.apply_storage_scan(
                checked_at="2026-10-23T10:05:00Z",
                profiles={"local": [
                    {
                        "profile": "default", "ready": True,
                        "fingerprint": "1" * 64,
                        "session_fingerprint": "2" * 64,
                        "destination_fingerprint": "3" * 64,
                    },
                    {
                        "profile": "archive", "ready": False,
                        "reason_code": "TDL_ACCESS_NOT_VERIFIED",
                    },
                ]},
            )
            restored = RuntimeReadinessStore(path)
            self.assertEqual(
                RuntimeReadinessGate(restored).require_storage("default", "local")["status"],
                "ready",
            )
            self.assertNotIn("session_fingerprint", str(restored.public_snapshot()))
            self.assertNotIn("fingerprint", restored.public_snapshot()["cells"][0])

            gate = RuntimeReadinessGate(restored)
            self.assertFalse(gate.record_storage_failure(
                worker="local", profile="default", error_code="STORAGE_PATH_INVALID"
            ))
            self.assertFalse(gate.record_storage_failure(
                worker="local", profile="default", error_code="TDL_ACCESS_TARGET_UNAVAILABLE"
            ))
            self.assertTrue(gate.record_storage_failure(
                worker="local", profile="default", error_code="CHAT_WRITE_FORBIDDEN"
            ))
            self.assertEqual(restored.cell("local", "default", "storage")["status"], "not_ready")
            self.assertIsNone(restored.cell("local", "archive", "storage"))
            self.assertEqual(restored.cell("local", "default", "export")["status"], "ready")

    def test_quick_mode_runtime_failure_codes_invalidate_only_matching_cell(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [
                    self.make_cell("default", "a" * 64),
                    self.make_cell("archive", "f" * 64),
                ]},
            )
            store.apply_quickmode_scan(
                checked_at="2026-10-23T10:05:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [{
                    "profile": profile,
                    "ready": True,
                    "fingerprint": fingerprint,
                    "session_fingerprint": session,
                    "destination_fingerprint": "c" * 64,
                    "rclone_destination_fingerprint": "e" * 64,
                    "sender_profiles": ["upload"],
                    "sender_session_fingerprints": {"upload": "d" * 64},
                } for profile, fingerprint, session in (
                    ("default", "b" * 64, "a" * 64),
                    ("archive", "1" * 64, "f" * 64),
                )]},
            )
            store.upsert_cell(
                worker="local", profile=None, runtime="quick_mode_runtime",
                ready=True, fingerprint="e" * 64,
            )
            gate = RuntimeReadinessGate(store)

            self.assertFalse(gate.record_quick_mode_failure(
                worker="local", profile="default", error_code="TTS_RUNTIME_UNAVAILABLE"
            ))
            self.assertTrue(gate.record_quick_mode_failure(
                worker="local", profile="default", error_code="UTILITY_PROCESS_STALLED"
            ))

            self.assertEqual(store.cell("local", "default", "quick_mode")["status"], "ready")
            self.assertEqual(store.cell("local", "archive", "quick_mode")["status"], "ready")
            self.assertEqual(store.cell("local", None, "quick_mode_runtime")["status"], "not_ready")
            self.assertEqual(store.cell("local", "default", "export")["status"], "ready")

    def test_explicit_rescan_replaces_old_fingerprint_without_affecting_other_workers(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[
                    {"worker": "local", "status": "success"},
                    {"worker": "remote-1", "status": "success"},
                ],
                profiles={
                    "local": [self.make_cell("default", "a" * 64)],
                    "remote-1": [self.make_cell("archive", "b" * 64)],
                },
            )
            gate = RuntimeReadinessGate(store)

            store.apply_export_scan(
                checked_at="2026-10-23T11:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "c" * 64)]},
            )

            self.assertEqual(store.cell("local", "default", "export")["fingerprint"], "c" * 64)
            self.assertEqual(store.cell("remote-1", "archive", "export")["fingerprint"], "b" * 64)
            self.assertEqual(gate.require_export("default", "local")["status"], "ready")

    def test_runtime_failure_invalidation_is_scoped_to_one_cell(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={
                    "local": [
                        self.make_cell("default", "a" * 64),
                        self.make_cell("archive", "b" * 64),
                    ]
                },
            )

            store.invalidate(
                worker="local",
                profile="default",
                runtime="export",
                reason_code="PROFILE_SESSION_UNAVAILABLE",
                checked_at="2026-10-23T11:00:00Z",
            )

            default = store.cell("local", "default", "export")
            archive = store.cell("local", "archive", "export")
            self.assertEqual(default["status"], "not_ready")
            self.assertEqual(default["fingerprint"], "")
            self.assertEqual(default["reason_code"], "PROFILE_SESSION_UNAVAILABLE")
            self.assertEqual(archive["status"], "ready")

    def test_worker_failure_marks_worker_offline_without_erasing_profile_evidence(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "a" * 64)]},
            )

            RuntimeReadinessGate(store).record_export_failure(
                worker="local",
                profile="default",
                error_code="WORKER_UNAVAILABLE",
            )

            self.assertEqual(store.worker("local")["status"], "failed")
            self.assertEqual(store.cell("local", "default", "export")["status"], "ready")
            self.assertEqual(
                RuntimeReadinessGate(store).require_export("default", "local")["status"],
                "ready",
            )

    def test_worker_scoped_runtime_cell_supports_missing_profile(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": []},
            )

            self.assertTrue(store.upsert_cell(
                worker="local",
                profile=None,
                runtime="utility",
                ready=True,
                fingerprint="c" * 64,
            ))

            cell = RuntimeReadinessGate(store).require(
                runtime="utility", profile=None, worker="local"
            )
            self.assertIsNone(cell["profile"])
            self.assertEqual(cell["status"], "ready")
            self.assertTrue(any(
                item["profile"] is None
                for item in store.public_snapshot()["cells"]
            ))
            self.assertNotIn("fingerprint", repr(store.public_snapshot()))

    def test_utility_failure_invalidates_only_worker_scoped_utility_cell(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "a" * 64)]},
            )
            store.upsert_cell(
                worker="local", profile=None, runtime="utility", ready=True,
                fingerprint="b" * 64,
            )
            gate = RuntimeReadinessGate(store)

            self.assertFalse(gate.record_utility_failure(
                worker="local", error_code="UTILITY_PATH_INVALID"
            ))
            self.assertEqual(store.cell("local", None, "utility")["status"], "ready")
            self.assertTrue(gate.record_utility_failure(
                worker="local", error_code="UTILITY_RUNTIME_UNAVAILABLE"
            ))
            self.assertEqual(store.cell("local", None, "utility")["status"], "not_ready")
            self.assertEqual(store.cell("local", "default", "export")["status"], "ready")

    def test_tts_failure_invalidates_only_matching_worker_profile_runtime(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            store = RuntimeReadinessStore(path)
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [
                    self.make_cell("default", "a" * 64),
                    self.make_cell("archive", "b" * 64),
                ]},
            )
            for profile, fingerprint in (("default", "c" * 64), ("archive", "d" * 64)):
                store.upsert_cell(
                    worker="local", profile=profile, runtime="tts", ready=True,
                    fingerprint=fingerprint,
                )
            store.upsert_cell(
                worker="local", profile=None, runtime="tts_helper",
                ready=True, fingerprint="e" * 64,
            )
            gate = RuntimeReadinessGate(store)

            self.assertFalse(gate.record_tts_failure(
                worker="local", profile="default", error_code="TTS_TEXT_INVALID"
            ))
            self.assertFalse(gate.record_tts_failure(
                worker="local", profile="default", error_code="TTS_ERROR"
            ))
            self.assertTrue(gate.record_tts_failure(
                worker="local", profile="default", error_code="TTS_HELPER_UNAVAILABLE"
            ))

            self.assertEqual(store.cell("local", "default", "tts")["status"], "ready")
            self.assertEqual(store.cell("local", "archive", "tts")["status"], "ready")
            self.assertEqual(store.cell("local", None, "tts_helper")["status"], "not_ready")
            self.assertEqual(store.cell("local", "default", "export")["status"], "ready")
            self.assertEqual(gate.require_tts("default", "local")["status"], "ready")

    def test_tts_session_fingerprint_is_persisted_privately(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            store = RuntimeReadinessStore(path)
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": []},
            )

            store.apply_tts_scan(
                checked_at="2026-10-23T10:00:00Z",
                profiles={"local": [{
                    "profile": "default",
                    "ready": True,
                    "fingerprint": "c" * 64,
                    "session_fingerprint": "a" * 64,
                    "destination_fingerprint": "d" * 64,
                }]},
            )

            restored = RuntimeReadinessStore(path)
            self.assertEqual(restored.cell("local", "default", "tts")["session_fingerprint"], "a" * 64)
            self.assertEqual(restored.cell("local", "default", "tts")["destination_fingerprint"], "d" * 64)
            self.assertNotIn("session_fingerprint", repr(store.public_snapshot()))
            self.assertNotIn("destination_fingerprint", repr(store.public_snapshot()))

    def test_profile_mutation_forgets_stale_cells_without_marking_runtime_failed(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [self.make_cell("default", "a" * 64)]},
            )
            store.apply_tts_scan(
                checked_at="2026-10-23T10:00:00Z",
                profiles={"local": [{
                    "profile": "default",
                    "ready": True,
                    "fingerprint": "b" * 64,
                    "session_fingerprint": "a" * 64,
                    "destination_fingerprint": "c" * 64,
                }]},
            )
            store.apply_storage_scan(
                checked_at="2026-10-23T10:00:00Z",
                profiles={"local": [{
                    "profile": "default", "ready": True,
                    "fingerprint": "d" * 64,
                    "session_fingerprint": "a" * 64,
                    "destination_fingerprint": "c" * 64,
                }]},
            )
            for runtime in ("download", "upload"):
                store.apply_profile_lane_scan(
                    runtime=runtime,
                    checked_at="2026-10-23T10:00:00Z",
                    workers=[{"worker": "local", "status": "success"}],
                    profiles={"local": [{
                        "profile": "default", "ready": True,
                        "fingerprint": "f" * 64,
                        "session_fingerprint": "a" * 64,
                    }]},
                )
            store.apply_quickmode_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[{"worker": "local", "status": "success"}],
                profiles={"local": [
                    {
                        "profile": profile,
                        "ready": True,
                        "fingerprint": fingerprint,
                        "session_fingerprint": session,
                        "destination_fingerprint": "c" * 64,
                        "rclone_destination_fingerprint": "e" * 64,
                        "sender_profiles": [sender],
                        "sender_session_fingerprints": {sender: "d" * 64},
                    }
                    for profile, fingerprint, session, sender in (
                        ("default", "1" * 64, "a" * 64, "default"),
                        ("archive", "2" * 64, "b" * 64, "default"),
                        ("other", "3" * 64, "f" * 64, "other"),
                    )
                ]},
            )

            self.assertTrue(RuntimeReadinessGate(store).invalidate_profile_mutation(
                worker="local", profile="default"
            ))

            self.assertIsNone(store.cell("local", "default", "export"))
            self.assertIsNone(store.cell("local", "default", "tts"))
            self.assertIsNone(store.cell("local", "default", "storage"))
            self.assertIsNone(store.cell("local", "default", "download"))
            self.assertIsNone(store.cell("local", "default", "upload"))
            self.assertIsNone(store.cell("local", "default", "quick_mode"))
            self.assertIsNone(store.cell("local", "archive", "quick_mode"))
            self.assertEqual(store.cell("local", "other", "quick_mode")["status"], "ready")

    def test_legacy_fingerprint_readiness_errors_restore_as_unscanned(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "runtime-readiness.json"
            path.write_text(
                '{"checked_at":"old","workers":[],"cells":[{'
                '"worker":"local","profile":"default","runtime":"upload",'
                '"status":"not_ready","checked_at":"old",'
                '"reason_code":"PROFILE_UPLOAD_SESSION_CHANGED",'
                '"last_attempt":{"target":{"worker":"local","profile":"default",'
                '"runtime":"upload"},"checked_at":"old","phase":"job_result",'
                '"checks":[{"name":"upload","status":"not_ready",'
                '"reason_code":"TDL_ACCESS_NOT_VERIFIED"}],'
                '"reason_code":"PROFILE_UPLOAD_SESSION_CHANGED","dependencies":[],'
                '"cleanup":{"status":"not_needed","reason_code":""}}}]}'
                ,
                encoding="utf-8",
            )

            cell = RuntimeReadinessStore(path).cell("local", "default", "upload")

            self.assertIsNone(cell)
            self.assertEqual(
                RuntimeReadinessGate(RuntimeReadinessStore(path)).require_upload(
                    "default", "local"
                )["reason_code"],
                "RUNTIME_NOT_SCANNED",
            )

    def test_tts_scan_replaces_only_successful_workers_and_drops_removed_profiles(self):
        with tempfile.TemporaryDirectory() as raw:
            store = RuntimeReadinessStore(Path(raw) / "runtime-readiness.json")
            store.apply_export_scan(
                checked_at="2026-10-23T10:00:00Z",
                workers=[
                    {"worker": "local", "status": "success"},
                    {"worker": "remote-1", "status": "success"},
                ],
                profiles={"local": [], "remote-1": []},
            )
            for worker, profile, fingerprint in (
                ("local", "default", "a" * 64),
                ("local", "archive", "b" * 64),
                ("remote-1", "default", "c" * 64),
            ):
                store.upsert_cell(
                    worker=worker, profile=profile, runtime="tts", ready=True,
                    fingerprint=fingerprint, session_fingerprint=fingerprint,
                )

            store.apply_tts_scan(
                checked_at="2026-10-23T11:00:00Z",
                profiles={"local": [{
                    "profile": "default", "ready": False,
                    "reason_code": "TDL_ACCESS_NOT_VERIFIED",
                }]},
            )

            cells = store.snapshot()["cells"]
            self.assertEqual(
                {(item["worker"], item["profile"]) for item in cells if item["runtime"] == "tts"},
                {("remote-1", "default")},
            )
            self.assertIsNone(store.cell("local", "default", "tts"))
            self.assertEqual(store.cell("remote-1", "default", "tts")["status"], "ready")


if __name__ == "__main__":
    unittest.main()
