import hashlib
import threading
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from tme3bot.api.backend import job_dict
from tme3bot.application.control_plane import ControlPlane
from tme3bot.application.job_scheduler import build_execution_plan
from tme3bot.domain.models import Actor, DomainError, Job, JobEvent, JobStatus, utc_now
from tme3bot.infrastructure.job_store import SqliteJobRepository
from tme3bot.application.runtime_readiness import RuntimeReadinessGate
from tme3bot.infrastructure.runtime_readiness_store import RuntimeReadinessStore
from tme3bot.infrastructure.tdl_access_store import SqliteTdlAccessStore
from tme3bot.storage_catalog import StorageCatalog, build_storage_caption
from tme3bot.resource_locks import resource_sets_conflict
from tme3bot.domain.worker_contract import CAP_SHARED_EXPORT_CURSOR
from tme3bot.worker_registry import WorkerRegistry


class FakeProfiles:
    def __init__(self):
        self.route = "local"

    def worker_route(self, profile):
        return self.route

    def set_worker_route(self, profile, route):
        self.route = route
        return route

    def list_profiles(self):
        return ["default", "archive", "other"]


class FakeJobSecretStore:
    def encrypt_job_secret(self, job_id, key, value):
        del job_id, key
        return value.encode("utf-8")

    def decrypt_job_secret(self, job_id, key, ciphertext):
        del job_id, key
        return bytes(ciphertext).decode("utf-8")


class FakeDispatcher:
    def __init__(self):
        self.commands = []
        self.durable_commands = []
        self.cancelled_jobs = []
        self.cancel_result = True
        self.resume_result = False
        self.health_checks = []
        self.health_result = {"healthy": True}
        self.health_error = None

    def dispatch(self, worker, command):
        self.commands.append(command)

    def dispatch_command(self, worker, envelope):
        self.durable_commands.append(envelope)
        job = envelope["job"]
        self.dispatch(worker, {
            "job_id": envelope["job_id"],
            "attempt": envelope["attempt"],
            "kind": job["kind"],
            "profile": job["profile"],
            "actor_user_id": job["actor_user_id"],
            "worker": job["worker"],
            "payload": job["payload"],
            "execution": envelope["execution_plan"],
            "event_sequence_start": envelope["event_sequence_start"],
        })
        return {"accepted": True}

    def cancel(self, worker, job_id):
        self.cancelled_jobs.append((worker, job_id))
        return self.cancel_result

    def check_worker_fast(self, worker, *, timeout=2.5):
        del timeout
        self.health_checks.append(worker)
        if self.health_error is not None:
            raise self.health_error
        return dict(self.health_result)

    def cancel_with_timeout(self, worker, job_id, *, timeout_seconds):
        del timeout_seconds
        return self.cancel(worker, job_id)

    def cancel_attempt_with_timeout(
        self, worker, job_id, attempt, *, timeout_seconds
    ):
        del attempt, timeout_seconds
        return self.cancel(worker, job_id)

    def resume(self, worker, job_id, event_sequence_start):
        del worker, job_id, event_sequence_start
        return self.resume_result

    def capabilities(self, worker):
        fingerprints = {
            "default": "a" * 64,
            "archive": "b" * 64,
            "other": "c" * 64,
        }
        return {
            "tts": worker == "tts-ready",
            "capabilities": ["tts"] if worker == "tts-ready" else [],
            "profiles": list(fingerprints),
            "export_profiles": list(fingerprints),
            "available_storage_profiles": list(fingerprints),
            "storage_upload_fingerprints": fingerprints,
        }


class FakeBackupCatalog:
    def __init__(self, run_status="complete", *, node="remote-2"):
        self.run = {"run_id": "run-abc", "node_name": node, "started_at": "2026-10-11T01:00:00+00:00", "status": run_status}

    def backup_runs(self, node_name=None, limit=50):
        del limit
        return [self.run] if node_name == self.run["node_name"] else []

    def backup_parts(self, run_id, node_name):
        if run_id != self.run["run_id"] or node_name != self.run["node_name"]:
            return []
        return [{
            "part_name": "backup-remote.7z.001",
            "channel_id": -100123456,
            "channel_message_id": 733,
            "file_size": 1024,
            "sha256": "a" * 64,
            "status": "active",
        }]


class FailingDispatcher(FakeDispatcher):
    def dispatch(self, worker, command):
        del worker, command
        raise RuntimeError("worker offline")


class IncompatibleDispatcher(FakeDispatcher):
    def dispatch(self, worker, command):
        del worker, command
        raise DomainError(
            "WORKER_INCOMPATIBLE", "Worker perlu diperbarui.", status_code=409
        )


class FakeExportCursorGate:
    def __init__(self):
        self.enabled = False
        self.leases = set()
        self.committed = set()

    def lease_for_job(self, job_id):
        return {"lease_attempt": 1} if job_id in self.leases else None

    def job_has_active_lease(self, job_id):
        return job_id in self.leases

    def completion_applied(self, job_id, attempt=None):
        del attempt
        return job_id in self.committed

    def finish_job(self, job_id, **kwargs):
        del kwargs
        self.leases.discard(job_id)
        return True


class ControlPlaneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.jobs = SqliteJobRepository(Path(self.temp.name) / "jobs.db")
        self.profiles = FakeProfiles()
        self.dispatcher = FakeDispatcher()
        self.control = ControlPlane(self.jobs, self.dispatcher, self.profiles)
        self.actor = Actor(42, "default")

    def _create_queued_command_job(
        self, job_id, *, storage=False, dispatch_started=False, resource_keys=()
    ):
        payload = {"folder_path": "/workspace/biasa"} if storage else {"url": "https://t.me/c/1/2"}
        job = Job(
            id=job_id,
            kind="storage_upload" if storage else "export",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.QUEUED,
            payload=payload,
        )
        dispatch = {
            "command_id": f"command-{job_id}",
            "dispatch_token": f"token-{job_id}",
            "dispatch_started": dispatch_started,
        }
        command_payload = (
            {"_storage_durable_dispatch": dispatch, **payload}
            if storage
            else {
                "dispatch_mode": "durable",
                "command_id": dispatch["command_id"],
                "dispatch_token": dispatch["dispatch_token"],
                "dispatch_started": dispatch_started,
                "attempt": 1,
                "profile": "default",
                "payload": payload,
            }
        )
        self.jobs.create_with_private_values(
            job,
            {},
            execution_plan={
                "resource_keys": list(resource_keys),
                "queue_group": "export",
                "priority": 100,
                "lane": "export",
            },
            command_payload=command_payload,
        )
        return job

    def tearDown(self):
        self.temp.cleanup()

    def attach_resolver_readiness(self, control, workers):
        store = RuntimeReadinessStore(
            Path(self.temp.name) / f"resolver-readiness-{id(control)}.json"
        )
        store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": name, "status": "success"} for name in workers],
            profiles={},
        )
        store.apply_resolver_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=workers,
        )
        control.runtime_readiness_gate = RuntimeReadinessGate(store)
        return store

    def authorize_quick_mode_storage(
        self, control=None, dispatcher=None, workers=("local",)
    ):
        control = control or self.control
        dispatcher = dispatcher or self.dispatcher
        store = SqliteTdlAccessStore(
            Path(self.temp.name) / f"quick-storage-access-{id(control)}.db"
        )
        control.tdl_access_store = store
        control.tdl_access_target_resolver = lambda purpose: (
            "-100123" if purpose == "storage" else ""
        )
        control.runtime_settings_store = FakeJobSecretStore()
        for worker in workers:
            capabilities = dispatcher.capabilities(worker)
            fingerprints = capabilities["storage_upload_fingerprints"]
            inventory_hash = store.inventory_fingerprint(
                capabilities["available_storage_profiles"], fingerprints
            )
            store.replace_results(
                worker,
                "storage",
                store.destination_fingerprint("-100123"),
                inventory_hash,
                [
                    {"profile": profile, "ready": True}
                    for profile in capabilities["available_storage_profiles"]
                ],
                session_fingerprints=fingerprints,
            )

    def attach_storage_readiness(self, *, profiles=("default", "archive", "other")):
        runtime_store = RuntimeReadinessStore(
            Path(self.temp.name) / f"storage-readiness-{id(self.control)}.json"
        )
        capabilities = self.dispatcher.capabilities("local")
        fingerprints = capabilities["storage_upload_fingerprints"]
        runtime_store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [
                {"profile": profile, "ready": True, "fingerprint": fingerprints[profile]}
                for profile in fingerprints
            ]},
        )
        destination_hash = self.control.tdl_access_store.destination_fingerprint("-100123")
        runtime_store.apply_storage_scan(
            checked_at="2026-10-23T10:05:00Z",
            profiles={"local": [
                {
                    "profile": profile,
                    "ready": True,
                    "fingerprint": hashlib.sha256(profile.encode()).hexdigest(),
                    "session_fingerprint": fingerprints[profile],
                    "destination_fingerprint": destination_hash,
                }
                for profile in profiles
            ]},
        )
        runtime_store.apply_profile_lane_scan(
            runtime="upload",
            checked_at="2026-10-23T10:05:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [
                {
                    "profile": profile,
                    "ready": True,
                    "fingerprint": hashlib.sha256(f"upload:{profile}".encode()).hexdigest(),
                    "session_fingerprint": fingerprints[profile],
                }
                for profile in profiles
            ]},
        )
        self.control.runtime_readiness_gate = RuntimeReadinessGate(runtime_store)
        return runtime_store

    def test_quick_mode_pins_verified_storage_target_and_hides_fingerprints(self):
        self.authorize_quick_mode_storage()

        job = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/3", "quick_mode": True},
        )

        worker_payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(worker_payload["_quick_storage_tdl_access_target"], "-100123")
        self.assertEqual(
            worker_payload["_quick_storage_sender_profiles"],
            ["archive", "default", "other"],
        )
        self.assertNotIn("_quick_storage_sender_session_fingerprints", worker_payload)
        self.assertNotIn("session_fingerprint", str(worker_payload))
        self.assertNotIn("tdl_sender_session_fingerprints", str(job.payload))
        self.assertNotIn("-100123", str(job.payload))

    def test_quick_mode_dispatches_without_scan_snapshot_or_readiness_probe(self):
        self.authorize_quick_mode_storage()
        store = RuntimeReadinessStore(Path(self.temp.name) / "quick-readiness.json")
        store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [{"profile": "default", "ready": True, "fingerprint": "a" * 64}]},
        )
        self.control.runtime_readiness_gate = RuntimeReadinessGate(store)

        def fail_if_probed(_worker):
            raise AssertionError("Quick Mode must not probe for readiness")

        self.dispatcher.capabilities = fail_if_probed
        quick_job = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/3", "quick_mode": True},
        )
        self.assertEqual(quick_job.status, JobStatus.DISPATCHED)
        self.assertTrue(self.dispatcher.commands[-1]["payload"]["quick_mode"])

        export_job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/4"}
        )
        self.assertEqual(export_job.payload["url"], "https://t.me/c/1/4")

    def test_storage_upload_uses_local_profiles_without_scan_or_readiness_probe(self):
        self.authorize_quick_mode_storage()
        runtime_store = self.attach_storage_readiness()

        def fail_if_probed(_worker):
            raise AssertionError("Storage submit must not probe readiness")

        self.dispatcher.capabilities = fail_if_probed
        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/biasa", "batch_id": "storage-readiness-batch"},
        )

        self.assertEqual(job.profile, "default")
        self.assertEqual(job.worker, "local")
        self.assertEqual(runtime_store.cell("local", "archive", "storage")["status"], "ready")
        payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(set(payload["_tdl_sender_profiles"]), {"archive", "default", "other"})
        self.assertNotIn("_tdl_sender_session_fingerprints", payload)
        self.assertNotIn("tdl_sender_session_fingerprints", str(job.payload))

    def test_lite_storage_upload_marks_worker_inventory_for_cancel_and_runtime_use(self):
        self.control.gateway_mode = "lite"
        self.control.worker_registry = WorkerRegistry(
            Path(self.temp.name) / "lite-storage-upload-workers.json",
            {"remote-1": "https://remote-1.example.test"},
            {"remote-1": "worker-token"},
        )

        class Health:
            def snapshot(self, worker):
                return {"worker": worker, "status": "ready", "healthy": True}

        self.control.worker_health_cache = Health()
        self.authorize_quick_mode_storage(workers=("remote-1",))

        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/biasa", "batch_id": "lite-storage-upload"},
            worker="remote-1",
        )

        self.assertEqual(job.worker, "remote-1")
        payload = self.dispatcher.commands[-1]["payload"]
        self.assertTrue(payload["_tdl_sender_profiles_use_worker_inventory"])
        self.assertEqual(payload["_tdl_sender_profiles"], ["default"])
        self.assertNotIn("_tdl_sender_profiles_use_worker_inventory", job.payload)

        from tme3bot.worker.executor import WorkerJobExecutor

        interrupt_calls = {"default": [], "archive": []}

        class UploadClient:
            def __init__(self, profile):
                self.profile = profile

            def interrupt_current(self, owner_job_id=None):
                interrupt_calls[self.profile].append(owner_job_id)
                return self.profile == "archive"

        runtimes = {
            profile: SimpleNamespace(upload_tdl_client=UploadClient(profile))
            for profile in interrupt_calls
        }
        worker = object.__new__(WorkerJobExecutor)
        worker._durable_admission_lock = threading.RLock()
        worker.command_store = SimpleNamespace(
            request_cancel_by_job=lambda job_id, **_kwargs: {
                "command_id": "lite-storage-command",
                "status": "cancelling",
            }
        )
        worker._lock = threading.RLock()
        worker._active = {job.id: (job.profile, job.kind)}
        worker._active_commands = {job.id: self.dispatcher.commands[-1]}
        worker._finalizing = set()
        worker._cancel_requested = set()
        worker._utility_runners = {}
        worker._rclone_runners = {}
        worker._quick_export_clients = {}
        worker._quick_download_clients = {}
        worker._quick_active = set()
        worker._quick_thumbnail_builders = {}
        worker._backup_services = {}
        worker._pause_events = {}
        worker._paused_pending_ids = set()
        worker._jobs = SimpleNamespace(cancel_pending=lambda _job_id: False)
        worker.publisher = SimpleNamespace(emit=lambda *_args, **_kwargs: None)
        worker.profile_manager = SimpleNamespace(
            list_profiles=lambda: ["default", "archive"],
            runtime=lambda profile: runtimes[profile],
        )
        worker._write_quick_log_line = lambda *_args: None

        self.assertTrue(worker.cancel(job.id))
        self.assertEqual(
            interrupt_calls,
            {"default": [job.id], "archive": [job.id]},
        )

    def test_lite_durable_storage_upload_uses_worker_inventory_without_capability_rpc(self):
        self.control.gateway_mode = "lite"
        self.control.worker_registry = WorkerRegistry(
            Path(self.temp.name) / "lite-durable-storage-workers.json",
            {"remote-1": "https://remote-1.example.test"},
            {"remote-1": "worker-token"},
        )

        class Health:
            def snapshot(self, worker):
                return {"worker": worker, "status": "ready", "healthy": True}

        self.control.worker_health_cache = Health()
        self.control.storage_catalog = SimpleNamespace(folder_path=lambda _folder_id: "")
        self.control.tdl_access_target_resolver = lambda _purpose: "-100123"
        self.control.runtime_settings_store = FakeJobSecretStore()
        self.dispatcher.capabilities = lambda _worker: self.fail(
            "Lite durable Storage submit must not probe worker inventory"
        )

        prepared = self.control.prepare_durable_job(
            self.actor,
            {"worker": "remote-1"},
            {
                "job_kind": "storage_upload",
                "payload": {"folder_path": "/workspace/source", "provider": "telegram"},
            },
        )

        payload = prepared.command_payload["payload"]
        self.assertTrue(payload["_tdl_sender_profiles_use_worker_inventory"])
        self.assertNotIn(
            "_tdl_sender_profiles_use_worker_inventory", prepared.job.payload
        )

    def test_lite_storage_item_and_batch_retry_payloads_keep_worker_inventory_marker(self):
        self.control.gateway_mode = "lite"
        self.control.worker_registry = WorkerRegistry(
            Path(self.temp.name) / "lite-storage-retry-workers.json",
            {"remote-1": "https://remote-1.example.test"},
            {"remote-1": "worker-token"},
        )

        class Health:
            def snapshot(self, worker):
                return {"worker": worker, "status": "ready", "healthy": True}

        self.control.worker_health_cache = Health()
        self.authorize_quick_mode_storage(workers=("remote-1",))

        def source_job(job_id, item_status, retryable):
            source = Job(
                id=job_id,
                kind="storage_upload",
                profile="default",
                actor_user_id=42,
                worker="remote-1",
                status=JobStatus.FAILED,
                payload={"folder_path": "/workspace/storage", "provider": "telegram"},
                result={"value": {"items": [{
                    "path": "retry.txt",
                    "name": "retry.txt",
                    "status": item_status,
                    "attempt": 1,
                    "retryable": retryable,
                }]}},
            )
            self.jobs.create_with_private_values(
                source, {"tdl_storage_chat_ref": b"-100123"}
            )
            return source

        batch_source = source_job("lite-batch-retry-source", "failed", True)
        batch_retry = self.control.retry_job(self.actor, batch_source.id)
        batch_payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(batch_retry.worker, "remote-1")
        self.assertTrue(batch_payload["_tdl_sender_profiles_use_worker_inventory"])
        self.assertNotIn(
            "_tdl_sender_profiles_use_worker_inventory", batch_retry.payload
        )

        item_source = source_job(
            "lite-item-retry-source", "needs_reconciliation", False
        )
        self._attach_confirmed_missing_storage_item(item_source, 0)
        item_retry = self.control.retry_job(
            self.actor, item_source.id, storage_item_index=0
        )
        item_payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(item_retry.worker, "remote-1")
        self.assertTrue(item_payload["_tdl_sender_profiles_use_worker_inventory"])
        self.assertNotIn(
            "_tdl_sender_profiles_use_worker_inventory", item_retry.payload
        )

    def test_telegram_upload_dispatch_includes_catalog_paths_for_the_selected_folder(self):
        self.authorize_quick_mode_storage()

        class UploadTargetCatalog:
            def __init__(self):
                self.request = None

            def upload_target_paths(self, folder_id, *, preserve_structure):
                self.request = (folder_id, preserve_structure)
                return ["nested/already.bin"]

        catalog = UploadTargetCatalog()
        self.control.storage_catalog = catalog
        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {
                "folder_path": "/workspace/biasa",
                "destination_folder_id": 17,
                "preserve_structure": True,
            },
        )

        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(catalog.request, (17, True))
        self.assertEqual(
            self.dispatcher.commands[-1]["payload"]["_existing_storage_target_paths"],
            ["nested/already.bin"],
        )
        self.assertNotIn("_existing_storage_target_paths", job.payload)

    def test_storage_sync_uses_selected_profile_without_session_fingerprint_gate(self):
        self.authorize_quick_mode_storage()
        self.attach_storage_readiness(profiles=("default",))

        class CatalogSnapshot:
            def channel_message_ids(self, channel_id):
                self.channel_id = channel_id
                return [71, 90]

        self.control.storage_catalog = CatalogSnapshot()

        def fail_if_probed(_worker):
            raise AssertionError("Storage sync must use the saved Profile scan")

        self.dispatcher.capabilities = fail_if_probed
        job = self.control.submit_job(
            self.actor,
            "storage_sync",
            {"channel_id": -100123},
            profile="default",
            worker="local",
        )

        payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(job.kind, "storage_sync")
        self.assertEqual(job.profile, "default")
        self.assertEqual(job.worker, "local")
        self.assertEqual(payload["tdl_access_target"], "-100123")
        self.assertNotIn("_tdl_sender_session_fingerprints", payload)
        self.assertEqual(payload["channel_id"], -100123)
        self.assertEqual(payload["_storage_sync_candidate_message_ids"], [71, 90])
        self.assertNotIn("tdl_access_target", str(job.payload))
        self.assertNotIn("session_fingerprint", str(job.payload))
        self.assertNotIn("candidate_message_ids", str(job.payload))

    def test_storage_upload_does_not_filter_local_senders_by_saved_readiness(self):
        self.authorize_quick_mode_storage()
        runtime_store = self.attach_storage_readiness()
        runtime_store.invalidate(
            worker="local",
            profile="archive",
            runtime="upload",
            reason_code="PROFILE_UPLOAD_SESSION_INVALID",
        )

        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/biasa", "batch_id": "storage-lane-filter"},
        )

        sender_profiles = self.dispatcher.commands[-1]["payload"]["_tdl_sender_profiles"]
        self.assertIn("archive", sender_profiles)
        self.assertIn("default", sender_profiles)
        self.assertEqual(job.status, JobStatus.DISPATCHED)

    def test_storage_upload_dispatches_durable_command_with_every_ready_sender_profile(self):
        self.authorize_quick_mode_storage()
        self.attach_storage_readiness()

        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/biasa", "batch_id": "storage-parallel"},
        )

        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(len(self.dispatcher.durable_commands), 1)
        envelope = self.dispatcher.durable_commands[0]
        self.assertEqual(envelope["job"]["kind"], "storage_upload")
        self.assertEqual(
            set(envelope["job"]["payload"]["_tdl_sender_profiles"]),
            {"default", "archive", "other"},
        )
        self.assertNotIn(
            "_storage_durable_dispatch", envelope["job"]["payload"]
        )
        stored_payload = self.jobs.command_payload(job.id)
        dispatch_data = stored_payload["_storage_durable_dispatch"]
        self.assertEqual(envelope["command_id"], dispatch_data["command_id"])
        self.assertEqual(envelope["dispatch_token"], dispatch_data["dispatch_token"])
        self.assertNotIn("_storage_durable_dispatch", self.dispatcher.commands[-1]["payload"])

    def test_dispatch_uses_saved_progress_cursor_without_loading_event_history(self):
        job = Job(
            id="sequence-cursor-dispatch",
            kind="export",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.QUEUED,
            payload={},
        )
        self.jobs.create(job)
        self.jobs.update_progress_snapshot(
            JobEvent(
                job_id=job.id,
                sequence=40,
                status=JobStatus.QUEUED,
                event_type="progress_snapshot",
            )
        )

        event_history_reads = []
        original_events = self.jobs.events

        def record_event_history_read(job_id, *, after_sequence=0):
            event_history_reads.append(job_id)
            return original_events(job_id, after_sequence=after_sequence)

        self.jobs.events = record_event_history_read
        self.control._dispatch_admitted_job(
            self.jobs.get(job.id), {"payload": {}}
        )

        self.assertEqual(self.dispatcher.commands[-1]["event_sequence_start"], 41)
        self.assertEqual(event_history_reads, [])

    def test_export_dispatch_ignores_stale_profile_worker_catalog(self):
        class StaleCatalog:
            @staticmethod
            def snapshot():
                return {"profiles": [{"name": "default", "workers": ["local"]}]}

        registry = WorkerRegistry(
            Path(self.temp.name) / "stale-profile-worker-catalog.json",
            {"local": "http://worker-local", "remote-1": "http://worker-remote"},
            {"local": "local-token", "remote-1": "remote-token"},
        )
        dispatcher = FakeDispatcher()
        control = ControlPlane(
            self.jobs,
            dispatcher,
            self.profiles,
            worker_registry=registry,
            local_profile_catalog=StaleCatalog(),
        )

        job = control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/3"},
            worker="remote-1",
        )

        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(job.profile, "default")
        self.assertEqual(job.worker, "remote-1")
        self.assertEqual(dispatcher.commands[-1]["worker"], "remote-1")

    def test_storage_upload_dispatches_without_storage_readiness_cell(self):
        self.authorize_quick_mode_storage()
        runtime_store = RuntimeReadinessStore(
            Path(self.temp.name) / "storage-no-cell-readiness.json"
        )
        runtime_store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [{"profile": "default", "ready": True, "fingerprint": "a" * 64}]},
        )
        self.control.runtime_readiness_gate = RuntimeReadinessGate(runtime_store)

        def fail_if_probed(_worker):
            raise AssertionError("Storage submit must not probe readiness")

        self.dispatcher.capabilities = fail_if_probed
        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/biasa", "batch_id": "storage-no-cell"},
        )
        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(self.dispatcher.commands[-1]["payload"]["_tdl_sender_profiles"], ["archive", "default", "other"])

    def test_storage_upload_dispatches_when_saved_access_proof_is_stale(self):
        self.authorize_quick_mode_storage()
        runtime_store = self.attach_storage_readiness(profiles=("default",))
        capabilities = self.dispatcher.capabilities("local")
        fingerprints = capabilities["storage_upload_fingerprints"]
        access_store = self.control.tdl_access_store
        destination_hash = access_store.destination_fingerprint("-100123")
        inventory_hash = access_store.inventory_fingerprint(["default"], fingerprints)
        access_store.replace_results(
            "local",
            "storage",
            destination_hash,
            inventory_hash,
            [{"profile": "default", "ready": False}],
            session_fingerprints={"default": fingerprints["default"]},
        )

        def fail_if_probed(_worker):
            raise AssertionError("Storage submit must not refresh access proof online")

        self.dispatcher.capabilities = fail_if_probed
        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/biasa", "batch_id": "storage-stale-proof"},
        )
        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(runtime_store.cell("local", "default", "storage")["status"], "ready")
        self.assertEqual(
            set(self.dispatcher.commands[-1]["payload"]["_tdl_sender_profiles"]),
            {"archive", "default", "other"},
        )

    def test_storage_command_failure_invalidates_only_the_sender_profile(self):
        self.authorize_quick_mode_storage()
        runtime_store = self.attach_storage_readiness()
        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/biasa", "batch_id": "storage-denied-batch"},
        )
        sender_profile = self.dispatcher.commands[-1]["payload"]["_tdl_sender_profile"]
        self.control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=max(event.sequence for event in self.jobs.events(job.id)) + 1,
            status=JobStatus.FAILED,
            event_type="failed",
            error={
                "code": "WORKER_JOB_FAILED",
                "message": "PROFILE_SESSION_UNAVAILABLE: lane belum ada",
            },
        ))
        self.assertEqual(runtime_store.cell("local", sender_profile, "storage")["status"], "ready")
        self.control.append_worker_event(JobEvent(
            job_id=job.id,
            sequence=max(event.sequence for event in self.jobs.events(job.id)) + 1,
            status=JobStatus.RUNNING,
            event_type="command.completed",
            result={
                "runtime": "upload",
                "profile": sender_profile,
                "returncode": 1,
                "output_tail": ["CHAT_WRITE_FORBIDDEN: write access denied"],
            },
        ))

        self.assertEqual(runtime_store.cell("local", sender_profile, "storage")["status"], "not_ready")
        self.assertEqual(runtime_store.cell("local", sender_profile, "upload")["status"], "not_ready")
        for profile in {"default", "archive", "other"} - {sender_profile}:
            self.assertEqual(runtime_store.cell("local", profile, "storage")["status"], "ready")
        self.assertEqual(runtime_store.cell("local", sender_profile, "export")["status"], "ready")

        self.control.append_worker_event(JobEvent(
            job_id=job.id,
            sequence=max(event.sequence for event in self.jobs.events(job.id)) + 1,
            status=JobStatus.RUNNING,
            event_type="command.completed",
            result={
                "runtime": "upload",
                "profile": sender_profile,
                "returncode": 0,
                "output_tail": ["Uploaded successfully"],
            },
        ))
        self.assertEqual(runtime_store.cell("local", sender_profile, "upload")["status"], "ready")
        self.assertEqual(runtime_store.cell("local", sender_profile, "storage")["status"], "ready")
        self.control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=max(event.sequence for event in self.jobs.events(job.id)) + 1,
            status=JobStatus.FAILED,
            event_type="failed",
            error={
                "code": "WORKER_JOB_FAILED",
                "message": "PROFILE_SESSION_UNAVAILABLE: later stage failed",
            },
        ))
        self.assertEqual(runtime_store.cell("local", sender_profile, "upload")["status"], "ready")
        self.assertEqual(runtime_store.cell("local", sender_profile, "storage")["status"], "ready")
        for profile in {"default", "archive", "other"} - {sender_profile}:
            self.assertEqual(runtime_store.cell("local", profile, "storage")["status"], "ready")

    def test_storage_recovery_batch_applies_catalog_before_terminal_and_is_idempotent(self):
        catalog = StorageCatalog(Path(self.temp.name) / "storage-recovery.db")
        self.control.storage_catalog = catalog
        job = Job(
            id="storage-recovery-job",
            kind="storage_upload",
            profile="default",
            actor_user_id=self.actor.telegram_user_id,
            worker="local",
            status=JobStatus.DISPATCHED,
            payload={},
        )
        self.jobs.create(job)
        recovered_item = {
            "upload_id": "recovered-upload-1",
            "owner_user_id": self.actor.telegram_user_id,
            "owner_profile": "default",
            "channel_id": -1001,
            "channel_message_id": 901,
            "original_name": "recovered.txt",
            "display_name": "recovered.txt",
            "folder_id": None,
            "relative_folder": "restored",
            "folder": "restored",
            "keywords": "",
            "caption": build_storage_caption("restored", "recovered.txt", ""),
            "file_size": 17,
            "mime_type": "text/plain",
            "sha256": "",
        }
        recovery_event = JobEvent(
            job_id=job.id,
            sequence=1,
            status=JobStatus.RUNNING,
            event_type="storage.recovery_batch",
            result={"items": [recovered_item]},
        )

        self.control.append_worker_event(recovery_event)
        self.control.append_worker_event(recovery_event)
        terminal = self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=2,
                status=JobStatus.FAILED,
                event_type="storage.batch_interrupted",
                result={"value": {"outcome": "needs_reconciliation", "items": []}},
            )
        )

        matches = catalog.search("recovered")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].upload_id, "recovered-upload-1")
        self.assertEqual(matches[0].folder, "restored")
        self.assertEqual(terminal.status, JobStatus.FAILED)

    def test_storage_dispatch_failure_marks_worker_offline_without_clearing_profile_cells(self):
        self.authorize_quick_mode_storage()
        runtime_store = self.attach_storage_readiness()

        def fail_dispatch(_worker, _command):
            raise RuntimeError("worker offline")

        self.dispatcher.dispatch = fail_dispatch
        with self.assertRaises(DomainError):
            self.control.submit_job(
                self.actor,
                "storage_upload",
                {"folder_path": "/workspace/biasa", "batch_id": "storage-dispatch-failure"},
            )

        self.assertEqual(runtime_store.worker("local")["status"], "success")
        self.assertEqual(runtime_store.cell("local", "archive", "storage")["status"], "ready")

    def test_storage_session_fingerprint_diagnostic_does_not_invalidate_readiness(self):
        self.authorize_quick_mode_storage()
        runtime_store = self.attach_storage_readiness()
        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/biasa", "batch_id": "storage-session-change"},
        )
        sender_profile = self.dispatcher.commands[-1]["payload"]["_tdl_sender_profile"]
        sequence = max(event.sequence for event in self.jobs.events(job.id)) + 1

        self.control.append_worker_event(JobEvent(
            job_id=job.id,
            sequence=sequence,
            status=JobStatus.FAILED,
            event_type="storage.batch_completed",
            result={"value": {"items": [{
                "profile": sender_profile,
                "status": "failed",
                "error_code": "PROFILE_UPLOAD_SESSION_CHANGED",
            }]}},
            error={"code": "STORAGE_UPLOAD_FAILED", "message": "All files failed."},
        ))

        self.assertEqual(runtime_store.cell("local", sender_profile, "storage")["status"], "ready")
        for profile in {"default", "archive", "other"} - {sender_profile}:
            self.assertEqual(runtime_store.cell("local", profile, "storage")["status"], "ready")

    def test_quick_mode_profile_denied_invalidates_quick_cell_and_storage_proof_on_running_event(self):
        self.authorize_quick_mode_storage()
        job = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/8", "quick_mode": True},
        )
        store = RuntimeReadinessStore(Path(self.temp.name) / "quick-denial-readiness.json")
        store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [
                {"profile": "default", "ready": True, "fingerprint": "a" * 64},
                {"profile": "archive", "ready": True, "fingerprint": "b" * 64},
            ]},
        )
        store.apply_quickmode_scan(
            checked_at="2026-10-23T10:05:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [
                {
                    "profile": "default", "ready": True, "fingerprint": "1" * 64,
                    "session_fingerprint": "a" * 64,
                    "destination_fingerprint": "2" * 64,
                    "rclone_destination_fingerprint": "3" * 64,
                    "sender_profiles": ["default", "archive", "other"],
                    "sender_session_fingerprints": {"default": "a" * 64, "archive": "b" * 64, "other": "c" * 64},
                },
                {
                    "profile": "archive", "ready": True, "fingerprint": "4" * 64,
                    "session_fingerprint": "b" * 64,
                    "destination_fingerprint": "2" * 64,
                    "rclone_destination_fingerprint": "3" * 64,
                    "sender_profiles": ["default", "archive", "other"],
                    "sender_session_fingerprints": {"default": "a" * 64, "archive": "b" * 64, "other": "c" * 64},
                },
                {
                    "profile": "other", "ready": True, "fingerprint": "5" * 64,
                    "session_fingerprint": "c" * 64,
                    "destination_fingerprint": "2" * 64,
                    "rclone_destination_fingerprint": "3" * 64,
                    "sender_profiles": ["archive", "other"],
                    "sender_session_fingerprints": {"archive": "b" * 64, "other": "c" * 64},
                },
            ]},
        )
        store.apply_storage_scan(
            checked_at="2026-10-23T10:05:00Z",
            profiles={"local": [
                {
                    "profile": profile, "ready": True,
                    "fingerprint": str(index) * 64,
                    "session_fingerprint": session,
                    "destination_fingerprint": "2" * 64,
                }
                for index, (profile, session) in enumerate((
                    ("default", "a" * 64),
                    ("archive", "b" * 64),
                    ("other", "c" * 64),
                ), start=1)
            ]},
        )
        self.control.runtime_readiness_gate = RuntimeReadinessGate(store)

        self.control.append_worker_event(JobEvent(
            job_id=job.id,
            sequence=max((item.sequence for item in self.jobs.events(job.id)), default=0) + 1,
            status=JobStatus.RUNNING,
            event_type="tdl_access.profile_denied",
            result={"profile": "default", "error_code": "CHAT_WRITE_FORBIDDEN"},
        ))

        self.assertEqual(store.cell("local", "default", "quick_mode")["status"], "not_ready")
        self.assertEqual(store.cell("local", "archive", "quick_mode")["status"], "not_ready")
        self.assertEqual(store.cell("local", "other", "quick_mode")["status"], "ready")
        self.assertEqual(store.cell("local", "default", "storage")["status"], "not_ready")
        self.assertEqual(store.cell("local", "archive", "storage")["status"], "ready")
        self.assertEqual(store.cell("local", "default", "export")["status"], "ready")
        status = self.control.tdl_access_verification_status("local", "storage")
        self.assertNotIn("default", status["verified_profiles"])
        self.assertEqual(status["verified_profiles"], [])

    def test_quick_mode_terminal_runtime_failure_is_scoped_and_input_cancel_keep_cell(self):
        store = RuntimeReadinessStore(Path(self.temp.name) / "quick-terminal-readiness.json")
        store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [
                {"profile": "default", "ready": True, "fingerprint": "a" * 64},
                {"profile": "archive", "ready": True, "fingerprint": "b" * 64},
            ]},
        )
        quick_cells = [{
            "profile": profile,
            "ready": True,
            "fingerprint": fingerprint,
            "session_fingerprint": session,
            "destination_fingerprint": "c" * 64,
            "rclone_destination_fingerprint": "d" * 64,
            "sender_profiles": [profile],
            "sender_session_fingerprints": {profile: session},
        } for profile, fingerprint, session in (
            ("default", "1" * 64, "a" * 64),
            ("archive", "2" * 64, "b" * 64),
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
        store.upsert_cell(
            worker="local", profile=None, runtime="rclone_storage",
            ready=True, fingerprint="f" * 64,
        )
        self.control.runtime_readiness_gate = RuntimeReadinessGate(store)
        job = Job(
            id="quick-terminal-failure",
            kind="export",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.DISPATCHED,
            payload={"quick_mode": True},
        )
        self.jobs.create(job)

        self.control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=1,
            status=JobStatus.RUNNING,
            event_type="command.completed",
            result={
                "runtime": "rclone_storage",
                "returncode": 1,
                "output_tail": ["RCLONE_ACCESS_FAILED: copy failed"],
            },
        ))
        self.assertEqual(store.cell("local", "archive", "quick_mode")["status"], "ready")
        self.assertEqual(store.cell("local", None, "quick_mode_runtime")["status"], "not_ready")
        self.assertEqual(store.cell("local", None, "rclone_storage")["status"], "not_ready")
        self.assertEqual(store.cell("local", "default", "quick_mode")["status"], "not_ready")
        self.assertEqual(store.cell("local", "default", "export")["status"], "ready")

        store.apply_quickmode_scan(
            checked_at="2026-10-23T11:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": quick_cells},
        )
        store.upsert_cell(
            worker="local", profile=None, runtime="quick_mode_runtime",
            ready=True, fingerprint="e" * 64,
        )
        store.upsert_cell(
            worker="local", profile=None, runtime="rclone_storage",
            ready=True, fingerprint="f" * 64,
        )
        self.control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=2,
            status=JobStatus.FAILED,
            event_type="failed",
            error={
                "code": "WORKER_JOB_FAILED",
                "message": "PROFILE_SESSION_UNAVAILABLE: data profil tidak ada",
            },
        ))
        self.control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=3,
            status=JobStatus.CANCELLED,
            event_type="cancelled",
            error={"code": "JOB_TERMINATED", "message": "cancelled by user"},
        ))
        self.assertEqual(store.cell("local", "default", "quick_mode")["status"], "ready")

    def test_storage_sync_does_not_change_write_lane_readiness(self):
        store = RuntimeReadinessStore(Path(self.temp.name) / "storage-sync-readiness.json")
        self.control.runtime_readiness_gate = RuntimeReadinessGate(store)
        store.upsert_cell(worker="local", profile="default", runtime="upload", ready=True)
        store.upsert_cell(worker="local", profile="default", runtime="storage", ready=True)
        job = Job(
            id="storage-sync-readonly",
            kind="storage_sync",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.DISPATCHED,
            payload={},
        )
        self.jobs.create(job)

        for event in (
            JobEvent(
                job_id=job.id, sequence=1, status=JobStatus.SUCCEEDED,
                event_type="completed", result={"value": {"scanned": 4}},
            ),
            JobEvent(
                job_id=job.id, sequence=2, status=JobStatus.FAILED,
                event_type="failed", error={"code": "PROFILE_SESSION_UNAVAILABLE"},
            ),
        ):
            self.control._invalidate_runtime_readiness_from_event(event)

        self.assertEqual(store.cell("local", "default", "upload")["status"], "ready")
        self.assertEqual(store.cell("local", "default", "storage")["status"], "ready")

    def configure_tdl_access(self, control, dispatcher, registry, purposes=("tts", "storage")):
        store = SqliteTdlAccessStore(Path(self.temp.name) / f"tdl-access-{id(control)}.db")
        control.tdl_access_store = store
        control.tdl_access_target_resolver = lambda _purpose: "123456789"
        control.runtime_settings_store = FakeJobSecretStore()
        tts_cells = {}
        worker_rows = []
        for worker in registry.names():
            response = dispatcher.capabilities(worker)
            worker_rows.append({"worker": worker, "status": "success"})
            for purpose in purposes:
                if purpose == "storage":
                    profiles = response.get("available_storage_profiles") or []
                    fingerprints = response.get("storage_upload_fingerprints") or {}
                else:
                    profiles = response.get("export_profiles") or response.get("profiles") or []
                    fingerprints = {
                        profile: f"{(ord(profile[0]) % 16):x}" * 64
                        for profile in profiles if purpose == "tts"
                    }
                destination_hash = store.destination_fingerprint("123456789")
                inventory_hash = store.inventory_fingerprint(
                    profiles,
                    fingerprints if purpose == "storage" else None,
                )
                store.replace_results(
                    worker,
                    purpose,
                    destination_hash,
                    inventory_hash,
                    [{"profile": profile, "ready": True} for profile in profiles],
                    session_fingerprints=fingerprints,
                )
                if purpose == "tts":
                    tts_cells[worker] = [
                        {
                            "profile": profile,
                            "ready": bool(response.get("tts")),
                            "reason_code": "TTS_HELPER_UNAVAILABLE",
                            "fingerprint": "c" * 64,
                            "session_fingerprint": fingerprints[profile],
                            "destination_fingerprint": destination_hash,
                        }
                        for profile in profiles
                    ]
        if "tts" in purposes:
            readiness = RuntimeReadinessStore(
                Path(self.temp.name) / f"runtime-readiness-{id(control)}.json"
            )
            readiness.apply_export_scan(
                checked_at="2026-10-23T00:00:00Z",
                workers=worker_rows,
                profiles={
                    worker: [
                        {
                            "profile": cell["profile"],
                            "ready": True,
                            "fingerprint": cell["session_fingerprint"],
                        }
                        for cell in cells
                    ]
                    for worker, cells in tts_cells.items()
                },
            )
            readiness.apply_tts_scan(
                checked_at="2026-10-23T00:00:00Z",
                profiles=tts_cells,
            )
            for worker in tts_cells:
                response = dispatcher.capabilities(worker)
                helper_ready = response.get("tts") is True
                readiness.upsert_cell(
                    worker=worker,
                    profile=None,
                    runtime="tts_helper",
                    ready=helper_ready,
                    fingerprint="e" * 64 if helper_ready else "",
                    reason_code="" if helper_ready else "TTS_HELPER_UNAVAILABLE",
                    checked_at="2026-10-23T00:00:00Z",
                )
            control.runtime_readiness_gate = RuntimeReadinessGate(readiness)
        return store

    def test_active_job_keeps_original_worker_when_route_changes(self):
        first_job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )

        route = self.control.set_worker_route(self.actor, "remote-1")
        next_job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/3"}
        )

        self.assertEqual(route, "remote-1")
        self.assertEqual(first_job.worker, "local")
        self.assertEqual(next_job.worker, "remote-1")

    def test_backup_verification_payload_is_bound_to_selected_worker_and_run(self):
        control = object.__new__(ControlPlane)
        control.storage_catalog = FakeBackupCatalog()
        payload = control._prepare_durable_payload(
            self.actor, "backup_verify", {"run_id": "run-abc"}, "default", "remote-2"
        )

        self.assertEqual(payload["node_name"], "remote-2")
        self.assertEqual(payload["profile"], "default")
        self.assertEqual(payload["channel_ref"], "123456")
        self.assertEqual(payload["parts"], [])
        public = control._redacted_payload("backup_verify", payload)
        self.assertEqual(public, {
            "run_id": "run-abc",
            "node_name": "remote-2",
            "part_discovery": "tdl_channel_caption_scan",
        })

    def test_backup_verification_can_recover_part_ids_from_channel_when_catalog_metadata_is_incomplete(self):
        control = object.__new__(ControlPlane)
        control.storage_catalog = FakeBackupCatalog()
        control.storage_catalog.backup_parts = lambda run_id, node_name: [{
            "part_name": "backup-remote-2-2026-10-11T072127+0000.7z.001",
            "channel_id": -100123456,
            "channel_message_id": None,
            "file_size": None,
            "sha256": "",
            "status": "metadata_missing",
        }]

        payload = control._prepare_durable_payload(
            self.actor, "backup_verify", {"run_id": "run-abc"}, "default", "remote-2"
        )

        self.assertEqual(payload["channel_ref"], "123456")
        self.assertEqual(payload["parts"], [])

    def test_backup_verification_can_use_configured_channel_without_catalog_part_rows(self):
        class RuntimeSettings:
            def get_values(self, scope, *, include_secrets=False):
                del include_secrets
                return {"backup_channel": "123456"} if scope == "backend" else {}

        control = object.__new__(ControlPlane)
        control.storage_catalog = FakeBackupCatalog()
        control.storage_catalog.backup_parts = lambda _run_id, _node_name: []
        control.runtime_settings_store = RuntimeSettings()

        payload = control._prepare_durable_payload(
            self.actor, "backup_verify", {"run_id": "run-abc"}, "default", "remote-2"
        )

        self.assertEqual(payload["channel_ref"], "123456")
        self.assertEqual(payload["parts"], [])

    def test_backup_verification_rejects_incomplete_run(self):
        control = object.__new__(ControlPlane)
        control.storage_catalog = FakeBackupCatalog(run_status="running")
        with self.assertRaises(DomainError) as raised:
            control._prepare_durable_payload(
                self.actor, "backup_verify", {"run_id": "run-abc"}, "default", "remote-2"
            )
        self.assertEqual(raised.exception.code, "BACKUP_RUN_NOT_COMPLETE")

    def test_same_kind_is_admitted_serially_while_download_lane_can_run(self):
        first = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        second = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/3"}
        )
        download = self.control.submit_job(
            self.actor, "download", {"artifact_ids": []}
        )

        self.assertEqual(first.status.value, "dispatched")
        self.assertEqual(second.status.value, "queued")
        self.assertEqual(download.status.value, "dispatched")
        self.assertEqual(len(self.dispatcher.commands), 2)

    def test_disabled_worker_rejects_new_jobs_and_routes(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "workers.json",
            {"local": "http://worker-local"},
            {"local": "worker-token"},
        )
        registry.set_enabled("local", False)
        self.control.worker_registry = registry

        with self.assertRaises(DomainError) as error:
            self.control.submit_job(self.actor, "export", {"url": "https://t.me/c/1/2"})
        self.assertEqual(error.exception.code, "WORKER_DISABLED")
        with self.assertRaises(DomainError) as route_error:
            self.control.set_worker_route(self.actor, "local")
        self.assertEqual(route_error.exception.code, "WORKER_DISABLED")

    def test_active_job_keeps_stored_worker_name_after_identity_migration(self):
        endpoint = "https://worker-api.example.test"
        registry = WorkerRegistry(
            Path(self.temp.name) / "identity-migration-workers.json",
            {"remote-1": endpoint},
            {"remote-1": "worker-token"},
        )
        job = Job(
            id="identity-migration-active-job",
            kind="export",
            profile="default",
            actor_user_id=42,
            worker="remote-1",
            status=JobStatus.RUNNING,
            payload={"url": "https://t.me/c/1/2"},
        )
        self.jobs.create(job)

        registry.migrate_identity("remote-1", "worker-api.example.test")
        self.control.worker_registry = registry
        stored = self.jobs.get(job.id)

        self.assertEqual(stored.worker, "remote-1")
        self.assertIsNone(registry.get(stored.worker))

    def test_historical_job_remains_queryable_after_identity_migration(self):
        endpoint = "https://worker-api.example.test"
        registry = WorkerRegistry(
            Path(self.temp.name) / "identity-migration-history-workers.json",
            {"remote-1": endpoint},
            {"remote-1": "worker-token"},
        )
        job = Job(
            id="identity-migration-history-job",
            kind="export",
            profile="default",
            actor_user_id=42,
            worker="remote-1",
            status=JobStatus.SUCCEEDED,
            payload={"url": "https://t.me/c/1/2"},
        )
        self.jobs.create(job)

        registry.migrate_identity("remote-1", "worker-api.example.test")
        self.control.worker_registry = registry
        history = self.jobs.list(
            actor_user_id=42,
            statuses=(JobStatus.SUCCEEDED,),
            limit=20,
        )

        self.assertEqual([item.id for item in history], [job.id])
        self.assertEqual(history[0].worker, "remote-1")
        self.assertIsNone(registry.get(history[0].worker))

    def test_tts_routes_to_least_loaded_enabled_worker_and_round_robins_ties(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "tts-workers.json",
            {
                "tts-ready": "http://worker-a",
                "remote": "http://worker-b",
                "tts-off": "http://worker-c",
            },
            {"tts-ready": "a", "remote": "b", "tts-off": "c"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda worker: {
            "tts": worker in {"tts-ready", "remote"},
            "capabilities": ["tts"] if worker in {"tts-ready", "remote"} else [],
            "tts_profiles": ["default", "archive"] if worker in {"tts-ready", "remote"} else [],
            "export_profiles": ["default", "archive"] if worker in {"tts-ready", "remote"} else [],
            "tts_health": {
                "helpers_ready": worker in {"tts-ready", "remote"},
                "helpers": [
                    {"slot": slot, "status": "ready" if worker in {"tts-ready", "remote"} else "helper_unreachable"}
                    for slot in range(1, 4)
                ],
            },
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        self.configure_tdl_access(control, dispatcher, registry)
        dispatcher.capabilities = lambda _worker: self.fail(
            "TTS submission must use the stored readiness snapshot"
        )

        jobs = [
            control.submit_job(self.actor, "tts", {"title": "A", "text": "private text"}),
            control.submit_job(self.actor, "tts", {"title": "B", "text": "private text"}),
            control.submit_job(self.actor, "tts", {"title": "C", "text": "private text"}),
        ]

        self.assertEqual([job.worker for job in jobs], ["remote", "tts-ready", "tts-off"])
        self.assertTrue(all(job.kind == "tts" for job in jobs))
        self.assertNotIn("text", jobs[0].payload)
        internal = self.jobs.command_payload(jobs[0].id)
        self.assertEqual(internal["title"], "A")
        self.assertEqual(internal["text"], "private text")
        self.assertIn(internal["_tdl_sender_profile"], {"default", "archive"})
        self.assertNotIn("tdl_access_target", internal)

    def test_tts_worker_lane_admits_one_job_and_queues_another(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "single-tts-worker.json",
            {"tts-ready": "http://worker-a"},
            {"tts-ready": "a"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda worker: {
            "tts": True,
            "capabilities": ["tts"],
            "tts_profiles": ["default", "archive"],
            "export_profiles": ["default", "archive"],
            "tts_health": {
                "helpers_ready": True,
                "helpers": [{"slot": slot, "status": "ready"} for slot in range(1, 4)],
            },
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        self.configure_tdl_access(control, dispatcher, registry)

        first = control.submit_job(self.actor, "tts", {"title": "A", "text": "one"})
        second = control.submit_job(self.actor, "tts", {"title": "B", "text": "two"}, profile="archive")

        self.assertEqual(first.status, JobStatus.DISPATCHED)
        self.assertEqual(second.status, JobStatus.QUEUED)
        self.assertEqual(first.worker, second.worker)
        self.assertEqual(len(dispatcher.commands), 1)

    def test_tts_dispatches_to_enabled_worker_without_saved_capability_snapshot(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "no-tts-worker.json",
            {"local": "http://worker"},
            {"local": "a"},
        )
        control = ControlPlane(self.jobs, FakeDispatcher(), self.profiles, worker_registry=registry)
        control.tdl_access_target_resolver = lambda _purpose: "123456789"
        control.runtime_settings_store = FakeJobSecretStore()
        job = control.submit_job(self.actor, "tts", {"title": "A", "text": "private text"})
        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(self.jobs.count(kind="tts"), 1)

    def test_tts_dispatches_when_saved_destination_snapshot_is_stale(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "stale-tts-destination.json",
            {"local": "http://worker"},
            {"local": "token"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "tts": True,
            "export_profiles": ["default"],
            "profiles": ["default"],
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        self.configure_tdl_access(control, dispatcher, registry)
        control.tdl_access_target_resolver = lambda _purpose: "987654321"

        job = control.submit_job(self.actor, "tts", {"title": "A", "text": "private text"})
        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(self.jobs.count(kind="tts"), 1)

    def test_tts_dispatches_when_export_session_snapshot_is_stale(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "stale-tts-session.json",
            {"local": "http://worker"},
            {"local": "token"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "tts": True,
            "export_profiles": ["default"],
            "profiles": ["default"],
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        self.configure_tdl_access(control, dispatcher, registry)
        control.runtime_readiness_gate.store.invalidate(
            worker="local",
            profile="default",
            runtime="export",
            reason_code="PROFILE_SESSION_CHANGED",
        )

        job = control.submit_job(self.actor, "tts", {"title": "A", "text": "private text"})
        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(self.jobs.count(kind="tts"), 1)

    def test_full_tts_submission_does_not_trust_worker_inventory_marker(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "full-tts-inventory-marker.json",
            {"local": "http://worker"},
            {"local": "token"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "tts": True,
            "export_profiles": ["default", "archive"],
            "profiles": ["default", "archive"],
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        self.configure_tdl_access(control, dispatcher, registry)

        job = control.submit_job(
            self.actor,
            "tts",
            {
                "title": "A",
                "text": "private text",
                "_tdl_sender_profiles_use_worker_inventory": True,
            },
        )

        self.assertEqual(job.status, JobStatus.DISPATCHED)
        payload = dispatcher.commands[-1]["payload"]
        self.assertEqual(set(payload["_tdl_sender_profiles"]), {"default", "archive"})
        self.assertNotIn("_tdl_sender_profiles_use_worker_inventory", payload)

    def test_tts_helper_failure_invalidates_worker_runtime_not_profile_canaries(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "tts-execution-profile.json",
            {"local": "http://worker"},
            {"local": "token"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "tts": True,
            "export_profiles": ["default", "archive"],
            "profiles": ["default", "archive"],
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        self.configure_tdl_access(control, dispatcher, registry)
        control._tts_sender_round_robin["local"] = 0
        job = control.submit_job(
            self.actor, "tts", {"title": "A", "text": "private text"}
        )
        stored = self.jobs.command_payload(job.id)
        self.assertEqual(job.profile, "default")
        self.assertEqual(stored["_tdl_sender_profile"], "archive")

        control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=1,
            status=JobStatus.FAILED,
            event_type="failed",
            error={
                "code": "WORKER_JOB_FAILED",
                "message": "TTS_HELPER_UNAVAILABLE: helper stopped",
            },
        ))

        store = control.runtime_readiness_gate.store
        self.assertEqual(store.cell("local", None, "tts_helper")["status"], "not_ready")
        self.assertEqual(store.cell("local", "archive", "tts")["status"], "ready")
        self.assertEqual(store.cell("local", "default", "tts")["status"], "ready")

    def test_explicit_false_tts_capability_is_not_overridden_by_a_stale_capability_list(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "stale-tts-capability.json",
            {"local": "http://worker"},
            {"local": "token"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "tts": False,
            "capabilities": ["tts"],
            "tts_profiles": ["default"],
            "export_profiles": ["default"],
            "tts_health": {
                "helpers_ready": True,
                "helpers": [{"slot": slot, "status": "ready"} for slot in range(1, 4)],
            },
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        control.tdl_access_target_resolver = lambda _purpose: "123456789"

        status = control.tts_worker_diagnostics(profile="default")

        self.assertFalse(status[0]["ready"])
        self.assertFalse(status[0]["capability_ready"])
        self.assertEqual(status[0]["reason_code"], "tts_capability_missing")

    def test_safelink_durable_job_auto_routes_and_keeps_input_private(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "resolver-addon-workers.json",
            {
                "worker-a": "http://worker-a",
                "worker-b": "http://worker-b",
                "worker-c": "http://worker-c",
            },
            {"worker-a": "a", "worker-b": "b", "worker-c": "c"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: self.fail(
            "Resolver job admission must not probe live capabilities"
        )
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        self.attach_resolver_readiness(control, {
            "worker-a": {"ready": True, "fingerprint": "a" * 64},
            "worker-b": {"ready": True, "fingerprint": "b" * 64},
            "worker-c": {"ready": False, "reason_code": "RESOLVER_RUNTIME_UNAVAILABLE"},
        })

        prepared = control.prepare_durable_job(
            self.actor,
            {},
            {
                "job_kind": "safelink_resolve",
                "payload": {"url": "https://pndk.to/private-token"},
            },
        )

        self.assertEqual(prepared.job.worker, "worker-a")
        self.assertEqual(prepared.job.payload, {"submitted": True})
        self.assertEqual(
            prepared.command_payload["payload"],
            {"url": "https://pndk.to/private-token"},
        )
        self.assertIn(
            "worker:worker-a:kind:safelink_resolve",
            prepared.execution_plan["resource_keys"],
        )

        manual = control.prepare_durable_job(
            self.actor,
            {"worker": "worker-b"},
            {
                "job_kind": "safelink_resolve",
                "payload": {"url": "https://pndk.to/another"},
            },
        )
        self.assertEqual(manual.job.worker, "worker-b")

    def test_safelink_router_uses_queue_depth_and_deterministic_ties(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "resolver-addon-load-workers.json",
            {"worker-a": "http://worker-a", "worker-b": "http://worker-b", "offline": "http://worker-c"},
            {"worker-a": "a", "worker-b": "b", "offline": "c"},
        )
        dispatcher = FakeDispatcher()
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        self.attach_resolver_readiness(control, {
            "worker-a": {"ready": True, "fingerprint": "a" * 64},
            "worker-b": {"ready": True, "fingerprint": "b" * 64},
            "offline": {"ready": False, "reason_code": "RESOLVER_RUNTIME_UNAVAILABLE"},
        })

        self.assertEqual(control._select_safelink_worker(), "worker-a")
        self.assertEqual(control._select_safelink_worker(), "worker-a")
        self.jobs.create(
            Job(
                id="worker-a-queued",
                kind="safelink_resolve",
                profile="default",
                actor_user_id=42,
                worker="worker-a",
                status=JobStatus.QUEUED,
                payload={"submitted": True},
            )
        )
        self.assertEqual(control._select_safelink_worker(), "worker-b")
        registry.set_enabled("worker-b", False)
        self.assertEqual(control._select_safelink_worker(), "worker-a")

    def test_safelink_manual_selection_rejects_disabled_or_unready_worker(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "resolver-manual-workers.json",
            {"ready": "http://ready", "not-ready": "http://not-ready", "disabled": "http://disabled"},
            {"ready": "a", "not-ready": "b", "disabled": "c"},
        )
        registry.set_enabled("disabled", False)
        control = ControlPlane(
            self.jobs, FakeDispatcher(), self.profiles, worker_registry=registry
        )
        self.attach_resolver_readiness(control, {
            "ready": {"ready": True, "fingerprint": "a" * 64},
            "not-ready": {"ready": False, "reason_code": "RESOLVER_RUNTIME_UNAVAILABLE"},
            "disabled": {"ready": True, "fingerprint": "c" * 64},
        })

        for worker, expected in (("not-ready", "RUNTIME_NOT_READY"), ("disabled", "WORKER_DISABLED")):
            with self.subTest(worker=worker), self.assertRaises(DomainError) as raised:
                control.prepare_durable_job(
                    self.actor,
                    {"worker": worker},
                    {"job_kind": "safelink_resolve", "payload": {"url": "https://pndk.to/code"}},
                )
            self.assertEqual(raised.exception.code, expected)

    def test_safelink_runtime_failure_invalidates_only_its_worker_cell(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "resolver-failure-workers.json",
            {"ready": "http://ready"},
            {"ready": "a"},
        )
        control = ControlPlane(
            self.jobs, FakeDispatcher(), self.profiles, worker_registry=registry
        )
        store = self.attach_resolver_readiness(control, {
            "ready": {"ready": True, "fingerprint": "a" * 64},
        })
        store.apply_export_scan(
            checked_at="2026-10-23T10:01:00Z",
            workers=[{"worker": "ready", "status": "success"}],
            profiles={"ready": [{
                "profile": "default", "ready": True, "fingerprint": "b" * 64,
            }]},
        )
        job = Job(
            id="resolver-runtime-failure",
            kind="safelink_resolve",
            profile="default",
            actor_user_id=42,
            worker="ready",
            status=JobStatus.FAILED,
            payload={"submitted": True},
        )
        self.jobs.create(job)

        control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=1,
            status=JobStatus.FAILED,
            event_type="failed",
            error={"code": "RESOLVER_RUNTIME_UNAVAILABLE", "message": "Addon tidak dapat dihubungi."},
        ))

        self.assertEqual(store.cell("ready", None, "resolver")["status"], "not_ready")
        self.assertEqual(store.cell("ready", "default", "export")["status"], "ready")

        store.upsert_cell(
            worker="ready", profile=None, runtime="resolver", ready=True,
            fingerprint="c" * 64,
        )
        control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=2,
            status=JobStatus.FAILED,
            event_type="failed",
            error={"code": "RESOLVER_FAILED", "message": "Shortlink tidak dapat diproses."},
        ))
        self.assertEqual(store.cell("ready", None, "resolver")["status"], "ready")

    def test_safelink_submit_rejects_untrusted_domains_and_missing_workers(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "no-resolver-workers.json",
            {"ordinary": "http://worker"},
            {"ordinary": "token"},
        )
        control = ControlPlane(self.jobs, FakeDispatcher(), self.profiles, worker_registry=registry)
        with self.assertRaises(DomainError) as unavailable:
            control.prepare_durable_job(
                self.actor,
                {},
                {"job_kind": "safelink_resolve", "payload": {"url": "https://pndk.to/code"}},
            )
        self.assertEqual(unavailable.exception.code, "SAFELINK_WORKER_UNAVAILABLE")

        self.attach_resolver_readiness(control, {
            "ordinary": {"ready": True, "fingerprint": "a" * 64},
        })
        with self.assertRaises(DomainError) as invalid:
            control.prepare_durable_job(
                self.actor,
                {},
                {"job_kind": "safelink_resolve", "payload": {"url": "https://example.com/code"}},
            )
        self.assertEqual(invalid.exception.code, "SAFELINK_URL_INVALID")

    def test_tts_routes_only_to_worker_with_active_profile_tdl_session(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "tts-profile-workers.json",
            {"tts-default": "http://worker-a", "tts-archive": "http://worker-b"},
            {"tts-default": "a", "tts-archive": "b"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda worker: {
            "tts": True,
            "capabilities": ["tts"],
            "tts_profiles": ["default"] if worker == "tts-default" else ["archive"],
            "export_profiles": ["default"] if worker == "tts-default" else ["archive"],
            "tts_health": {
                "ready": True,
                "helpers_ready": True,
                "helpers": [
                    {"slot": slot, "status": "ready", "bootstrap_percent": 100}
                    for slot in range(1, 4)
                ],
            },
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        self.configure_tdl_access(control, dispatcher, registry)

        job = control.submit_job(
            self.actor,
            "tts",
            {"title": "Bab", "text": "Isi"},
            profile="archive",
        )

        self.assertEqual(job.worker, "tts-archive")
        self.assertEqual(job.profile, "default")
        self.assertEqual(dispatcher.commands[-1]["profile"], "archive")

    def test_same_kind_different_profiles_can_run_in_parallel(self):
        first = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}, profile="default"
        )
        second = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/3"}, profile="archive"
        )

        self.assertEqual(first.status.value, "dispatched")
        self.assertEqual(second.status.value, "dispatched")
        self.assertEqual(len(self.dispatcher.commands), 2)

    def test_utility_job_does_not_depend_on_vault_distribution_status(self):
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            RuntimeReadinessStore(Path(self.temp.name) / "utility-unscanned.json")
        )
        job = self.control.submit_job(
            self.actor,
            "utility",
            {"utility": "compress", "folders": ["/workspace/biasa"]},
        )
        self.assertEqual(job.status, JobStatus.DISPATCHED)

    def test_utility_runtime_failure_does_not_use_scan_readiness_snapshot(self):
        store = RuntimeReadinessStore(Path(self.temp.name) / "runtime-readiness.json")
        store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [{
                "profile": "default", "ready": True, "fingerprint": "a" * 64,
            }]},
        )
        store.upsert_cell(
            worker="local", profile=None, runtime="utility", ready=True,
            fingerprint="b" * 64,
        )
        control = ControlPlane(
            self.jobs,
            self.dispatcher,
            self.profiles,
            runtime_readiness_gate=RuntimeReadinessGate(store),
        )
        job = Job(
            id="utility-runtime-failure",
            kind="utility",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={"utility": "compress", "folders": ["/workspace/folder"]},
        )
        self.jobs.create(job)

        control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=1,
            status=JobStatus.FAILED,
            event_type="failed",
            error={
                "code": "WORKER_JOB_FAILED",
                "message": "UTILITY_PATH_INVALID: folder outside workspace",
            },
        ))
        self.assertEqual(store.cell("local", None, "utility")["status"], "ready")

        control._invalidate_runtime_readiness_from_event(JobEvent(
            job_id=job.id,
            sequence=2,
            status=JobStatus.FAILED,
            event_type="failed",
            error={
                "code": "WORKER_JOB_FAILED",
                "message": "UTILITY_RUNTIME_UNAVAILABLE: cannot start process",
            },
        ))
        self.assertEqual(store.cell("local", None, "utility")["status"], "ready")
        self.assertEqual(store.cell("local", "default", "export")["status"], "ready")

    def test_storage_uses_verified_sender_profile_but_keeps_actor_as_job_owner(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "storage-sender-workers.json",
            {"local": "http://worker-local"},
            {"local": "worker-token"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "profiles": ["default"],
            "local_profiles": ["default", "archive"],
            "export_profiles": ["default"],
            "available_storage_profiles": ["default", "archive"],
            "storage_upload_fingerprints": {"default": "a" * 64, "archive": "b" * 64},
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        store = SqliteTdlAccessStore(Path(self.temp.name) / "storage-sender.db")
        control.tdl_access_store = store
        control.tdl_access_target_resolver = lambda purpose: "-100123" if purpose == "storage" else ""
        control.runtime_settings_store = FakeJobSecretStore()
        destination_hash = store.destination_fingerprint("-100123")
        fingerprints = {"default": "a" * 64, "archive": "b" * 64}
        inventory_hash = store.inventory_fingerprint(["default", "archive"], fingerprints)
        store.replace_results(
            "local", "storage", destination_hash, inventory_hash,
            [{"profile": "archive", "ready": True}],
            session_fingerprints=fingerprints,
        )

        job = control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/source"},
            worker="local",
        )
        command = dispatcher.commands[0]
        self.assertEqual(job.profile, "default")
        self.assertEqual(command["profile"], "archive")
        self.assertEqual(command["payload"]["tdl_access_target"], "-100123")
        self.assertNotIn("_tdl_sender_session_fingerprints", command["payload"])
        self.assertNotIn("_tdl_sender_session_fingerprints", job.payload)
        self.assertEqual(job.payload["sender_profile"], "archive")

    def test_storage_submit_is_safe_when_scheduler_scans_during_job_creation(self):
        self.authorize_quick_mode_storage()
        create = self.jobs.create_with_private_values

        def create_and_scan_scheduler(job, private_values, **kwargs):
            created = create(job, private_values, **kwargs)
            self.control._dispatch_pending_jobs()
            return created

        self.jobs.create_with_private_values = create_and_scan_scheduler

        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/source"},
            worker="local",
        )

        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(len(self.dispatcher.commands), 1)
        self.assertEqual(
            self.dispatcher.commands[0]["payload"]["tdl_access_target"], "-100123"
        )
        self.assertNotIn(
            "_tdl_sender_session_fingerprints",
            self.dispatcher.commands[0]["payload"],
        )

    def test_scheduler_does_not_claim_job_already_admitted_by_submitter(self):
        self.authorize_quick_mode_storage()
        dispatch = self.control._dispatch_admitted_job

        def scan_after_submitter_claim(job, command):
            self.control._dispatch_pending_jobs()
            dispatch(job, command)

        self.control._dispatch_admitted_job = scan_after_submitter_claim

        job = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/source"},
            worker="local",
        )

        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(len(self.dispatcher.commands), 1)

    def test_storage_retry_submits_only_confirmed_not_sent_files(self):
        fingerprints = {"default": "a" * 64, "archive": "b" * 64}
        self.dispatcher.capabilities = lambda _worker: {
            "profiles": ["default", "archive"],
            "export_profiles": ["default", "archive"],
            "available_storage_profiles": ["default", "archive"],
            "storage_upload_fingerprints": fingerprints,
        }
        store = SqliteTdlAccessStore(Path(self.temp.name) / "storage-retry.db")
        self.control.tdl_access_store = store
        self.control.tdl_access_target_resolver = lambda _purpose: "-100123"
        self.control.runtime_settings_store = FakeJobSecretStore()
        inventory_hash = store.inventory_fingerprint(list(fingerprints), fingerprints)
        store.replace_results(
            "local",
            "storage",
            store.destination_fingerprint("-100123"),
            inventory_hash,
            [{"profile": profile, "ready": True} for profile in fingerprints],
            session_fingerprints=fingerprints,
        )
        original = self.control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/source"},
            worker="local",
        )
        self.control.append_worker_event(
            JobEvent(
                job_id=original.id,
                sequence=2,
                status=JobStatus.FAILED,
                event_type="storage.batch_completed",
                result={
                    "value": {
                        "outcome": "partial_failure",
                        "items": [
                            {
                                "path": "subdir/safe.txt",
                                "status": "failed",
                                "retryable": True,
                                "attempt": 1,
                            },
                            {
                                "path": "ambiguous.txt",
                                "status": "needs_reconciliation",
                                "retryable": False,
                                "attempt": 1,
                            },
                            {
                                "path": "../outside.txt",
                                "status": "failed",
                                "retryable": True,
                                "attempt": 1,
                            },
                        ],
                    }
                },
            )
        )

        retry = self.control.retry_job(self.actor, original.id)

        self.assertNotEqual(retry.id, original.id)
        self.assertEqual(retry.worker, original.worker)
        retry_payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(retry_payload["_storage_retry_paths"], ["subdir/safe.txt"])
        self.assertEqual(retry_payload["_storage_file_attempts"], {"subdir/safe.txt": 1})
        self.assertEqual(retry_payload["_storage_retry_item_indexes"], {"0": "subdir/safe.txt"})
        self.assertNotIn("ambiguous.txt", retry_payload["_storage_retry_paths"])
        self.assertEqual(self.jobs.get(original.id).status, JobStatus.FAILED)
        self.assertEqual(self.jobs.get(original.id).result["value"]["items"][0]["status"], "retrying")

        # A per-file action for a path already covered by the active batch
        # returns that child job instead of queuing a duplicate send.
        command_count = len(self.dispatcher.commands)
        duplicate = self.control.retry_job(self.actor, original.id, storage_item_index=0)
        self.assertEqual(duplicate.id, retry.id)
        self.assertEqual(len(self.dispatcher.commands), command_count)

        next_sequence = max(event.sequence for event in self.jobs.events(retry.id)) + 1
        self.control.append_worker_event(JobEvent(
            retry.id, next_sequence, JobStatus.RUNNING, "started"
        ))
        self.control.append_worker_event(JobEvent(
            retry.id,
            next_sequence + 1,
            JobStatus.SUCCEEDED,
            "storage.batch_completed",
            result={"value": {"items": [{
                "path": "subdir/safe.txt", "status": "succeeded",
                "upload_status": "succeeded", "attempt": 2,
            }]}},
        ))
        self.assertEqual(self.jobs.get(original.id).result["value"]["items"][0]["status"], "succeeded")

    def test_storage_permission_denial_invalidates_only_the_rejected_readiness_cell(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "storage-denial-workers.json",
            {"local": "http://worker-local"},
            {"local": "worker-token"},
        )
        fingerprints = {"default": "a" * 64, "archive": "b" * 64}
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "profiles": ["default"],
            "export_profiles": ["default"],
            "available_storage_profiles": ["default", "archive"],
            "storage_upload_fingerprints": fingerprints,
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        store = SqliteTdlAccessStore(Path(self.temp.name) / "storage-denial.db")
        control.tdl_access_store = store
        control.tdl_access_target_resolver = lambda _purpose: "-100123"
        control.runtime_settings_store = FakeJobSecretStore()
        destination = store.destination_fingerprint("-100123")
        inventory = store.inventory_fingerprint(list(fingerprints), fingerprints)
        store.replace_results(
            "local",
            "storage",
            destination,
            inventory,
            [
                {"profile": "default", "ready": True},
                {"profile": "archive", "ready": True},
            ],
            session_fingerprints=fingerprints,
        )
        readiness = RuntimeReadinessStore(
            Path(self.temp.name) / "storage-denial-readiness.json"
        )
        for profile in ("default", "archive"):
            for runtime in ("storage", "upload"):
                readiness.upsert_cell(
                    worker="local", profile=profile, runtime=runtime,
                    ready=True, fingerprint="f" * 64,
                )
        control.runtime_readiness_gate = RuntimeReadinessGate(readiness)
        job = control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/source"},
            worker="local",
        )

        control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="tdl_access.profile_denied",
                result={"profile": "default", "error_code": "CHAT_WRITE_FORBIDDEN"},
            )
        )

        self.assertEqual(readiness.cell("local", "default", "storage")["status"], "not_ready")
        self.assertEqual(readiness.cell("local", "default", "upload")["status"], "not_ready")
        self.assertEqual(readiness.cell("local", "archive", "storage")["status"], "ready")
        self.assertEqual(readiness.cell("local", "archive", "upload")["status"], "ready")

    def test_storage_upload_dispatches_without_fingerprinted_lane_or_access_proof(self):
        registry = WorkerRegistry(
            Path(self.temp.name) / "storage-unfingerprinted-workers.json",
            {"local": "http://worker-local"},
            {"local": "worker-token"},
        )
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "profiles": ["default"],
            "export_profiles": ["default"],
            "available_storage_profiles": ["default"],
        }
        control = ControlPlane(self.jobs, dispatcher, self.profiles, worker_registry=registry)
        store = SqliteTdlAccessStore(Path(self.temp.name) / "storage-unfingerprinted.db")
        control.tdl_access_store = store
        control.tdl_access_target_resolver = lambda _purpose: "-100123"
        control.runtime_settings_store = FakeJobSecretStore()

        job = control.submit_job(
            self.actor,
            "storage_upload",
            {"folder_path": "/workspace/source"},
            worker="local",
        )

        self.assertEqual(job.status, JobStatus.DISPATCHED)
        self.assertEqual(self.jobs.count(kind="storage_upload"), 1)
        self.assertEqual(
            dispatcher.commands[-1]["payload"]["_tdl_sender_profiles"],
            ["default"],
        )

    def test_quick_mode_other_profile_can_fill_worker_slot_behind_blocked_profile_queue(self):
        self.authorize_quick_mode_storage()
        first = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/20", "quick_mode": True},
            profile="default",
        )
        same_profile = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/21", "quick_mode": True},
            profile="default",
        )
        other_profile = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/22", "quick_mode": True},
            profile="archive",
        )

        self.assertEqual(first.status.value, "dispatched")
        self.assertEqual(same_profile.status.value, "queued")
        self.assertEqual(other_profile.status.value, "dispatched")
        self.assertEqual(
            [command["job_id"] for command in self.dispatcher.commands],
            [first.id, other_profile.id],
        )
        self.assertEqual(
            self.jobs.quickmode_limits(["local"]),
            [{"worker": "local", "max_concurrent": 2, "active": 2, "queued": 1}],
        )

    def test_export_modes_queue_on_one_worker_but_run_on_different_workers(self):
        self.authorize_quick_mode_storage(workers=("local", "remote-1"))
        normal = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}, worker="local"
        )
        quick_same_worker = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/3", "quick_mode": True},
            worker="local",
        )
        quick_other_worker = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/4", "quick_mode": True},
            worker="remote-1",
        )

        self.assertEqual(normal.status.value, "dispatched")
        self.assertEqual(quick_same_worker.status.value, "queued")
        self.assertEqual(quick_other_worker.status.value, "dispatched")
        self.assertEqual([command["worker"] for command in self.dispatcher.commands], ["local", "remote-1"])

    def test_quick_export_releases_export_lane_before_post_export_phases(self):
        plan = build_execution_plan(
            "export",
            "default",
            "local",
            {"quick_mode": True},
        )

        self.assertEqual(plan.lane, "tdl-quick-export")
        self.assertIn("profile:default:worker:local:tdl:export", plan.resource_keys)
        self.assertNotIn("profile:default:worker:local:tdl:download", plan.resource_keys)
        self.assertNotIn("worker:local:tdl:storage", plan.resource_keys)

        retry_plan = build_execution_plan(
            "export",
            "default",
            "local",
            {
                "quick_mode": True,
                "quick_retry": {"stage_job_id": "stage-1", "retry_phase": "downloading"},
            },
        )
        self.assertIn("worker:local:quick-stage:stage-1", retry_plan.resource_keys)
        self.assertNotIn("profile:default:worker:local:tdl:export", retry_plan.resource_keys)

    def test_empty_tdl_access_candidates_do_not_fall_back_to_gateway_profiles(self):
        plan = build_execution_plan(
            "tdl_access_verify",
            "default",
            "remote-1",
            {"purpose": "storage", "candidate_profiles": []},
            profiles=["gateway-local-profile"],
        )

        self.assertIn("worker:remote-1:kind:tdl_access_verify", plan.resource_keys)
        self.assertNotIn(
            "profile:gateway-local-profile:worker:remote-1:tdl:upload",
            plan.resource_keys,
        )

    def test_rclone_storage_reconciliation_uses_rclone_and_move_workspace_locks(self):
        plan = build_execution_plan(
            "storage_reconcile",
            "default",
            "local",
            {
                "_storage_reconcile_provider": "rclone",
                "folder_path": "/workspace/storage",
                "transfer_mode": "move",
            },
        )
        upload = build_execution_plan(
            "storage_upload",
            "default",
            "local",
            {
                "provider": "rclone",
                "folder_path": "/workspace/storage",
                "transfer_mode": "move",
            },
        )
        self.assertEqual(plan.lane, "rclone-storage-reconcile")
        self.assertIn("worker:local:rclone:storage", plan.resource_keys)
        self.assertIn(
            "exclusive:worker:local:workspace:/workspace/storage",
            plan.resource_keys,
        )
        self.assertNotIn("worker:local:tdl:storage", plan.resource_keys)
        self.assertTrue(resource_sets_conflict(plan.resource_keys, upload.resource_keys))

    def test_artifact_delete_and_download_share_per_file_execution_fence(self):
        key = "export-20261107.json"
        delete_plan = build_execution_plan(
            "artifact_delete", "default", "local", {"artifact_keys": [key]}
        )
        download_plan = build_execution_plan(
            "download", "default", "local", {"artifact_keys": [key]}
        )

        shared = delete_plan.resource_keys & download_plan.resource_keys
        self.assertEqual(
            shared,
            {
                f"worker:local:artifact:{key}",
                "shared:worker:local:artifact-files",
            },
        )

    def test_bulk_artifact_inventory_and_cleanup_fence_per_file_operations(self):
        inventory = build_execution_plan(
            "artifact_inventory", "default", "local", {"inventory_id": "scan-1"}
        )
        clear_failed = build_execution_plan(
            "download_clear_failed", "default", "local", {}
        )
        first_download = build_execution_plan(
            "download",
            "default",
            "local",
            {"artifact_keys": ["one.json"]},
        )
        other_download = build_execution_plan(
            "download",
            "archive",
            "local",
            {"artifact_keys": ["two.json"]},
        )

        self.assertIn("exclusive:worker:local:artifact-files", inventory.resource_keys)
        self.assertIn("exclusive:worker:local:artifact-files", clear_failed.resource_keys)
        self.assertIn("shared:worker:local:artifact-files", first_download.resource_keys)
        self.assertTrue(resource_sets_conflict(inventory.resource_keys, first_download.resource_keys))
        self.assertTrue(resource_sets_conflict(clear_failed.resource_keys, other_download.resource_keys))
        self.assertFalse(resource_sets_conflict(first_download.resource_keys, other_download.resource_keys))

    def test_quickmode_json_ready_keeps_lane_until_shared_cursor_commit(self):
        cursor = FakeExportCursorGate()
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "contract_version": 1,
            "capabilities": [CAP_SHARED_EXPORT_CURSOR],
            "profiles": ["default", "archive", "other"],
            "export_profiles": ["default", "archive", "other"],
            "available_storage_profiles": ["default", "archive", "other"],
            "storage_upload_fingerprints": {
                "default": "a" * 64,
                "archive": "b" * 64,
                "other": "c" * 64,
            },
        }
        control = ControlPlane(
            self.jobs,
            dispatcher,
            self.profiles,
            export_cursor_service=cursor,
        )
        self.authorize_quick_mode_storage(control, dispatcher)
        first = control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2", "quick_mode": True}
        )
        second = control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/3", "quick_mode": True}
        )
        self.assertEqual(first.status, JobStatus.DISPATCHED)
        self.assertEqual(second.status, JobStatus.QUEUED)

        cursor.enabled = True
        cursor.leases.add(first.id)
        control.append_worker_event(
            JobEvent(
                job_id=first.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="export.json_ready",
                progress={"phase": "json_ready"},
                result={"json_name": "export.json", "export_end_id": 10},
            )
        )
        self.assertEqual(self.jobs.get(second.id).status, JobStatus.QUEUED)

        cursor.committed.add(first.id)
        cursor.leases.discard(first.id)
        self.assertTrue(control.on_export_cursor_committed(first.id))
        self.assertEqual(self.jobs.get(second.id).status, JobStatus.DISPATCHED)

    def test_shared_cursor_gate_rejects_worker_without_capability(self):
        cursor = FakeExportCursorGate()
        cursor.enabled = True
        control = ControlPlane(
            self.jobs,
            FakeDispatcher(),
            self.profiles,
            export_cursor_service=cursor,
        )
        with self.assertRaises(DomainError) as raised:
            control.submit_job(
                self.actor, "export", {"url": "https://t.me/c/1/2"}
            )
        self.assertEqual(raised.exception.code, "WORKER_INCOMPATIBLE")
        self.assertEqual(self.jobs.count(kind="export"), 0)

    def test_shared_cursor_dispatch_marks_worker_payload_only_when_enabled(self):
        cursor = FakeExportCursorGate()
        cursor.enabled = True
        dispatcher = FakeDispatcher()
        dispatcher.capabilities = lambda _worker: {
            "contract_version": 1,
            "capabilities": [CAP_SHARED_EXPORT_CURSOR],
        }
        control = ControlPlane(
            self.jobs,
            dispatcher,
            self.profiles,
            export_cursor_service=cursor,
        )

        job = control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )

        self.assertTrue(dispatcher.commands[-1]["payload"]["_shared_export_cursor"])
        self.assertNotIn("_shared_export_cursor", job.payload)

    def test_storage_transfer_worker_payload_receives_private_tdl_target(self):
        from unittest.mock import patch

        with patch.object(
            self.control,
            "private_job_value",
            return_value="-10012345",
        ):
            payload = self.control._worker_payload(
                "transfer-job",
                "storage_transfer",
                {"source": {"kind": "workspace"}},
            )

        self.assertEqual(payload["tdl_access_target"], "-10012345")

    def test_utility_sibling_paths_can_run_but_nested_path_waits(self):
        first = self.control.submit_job(
            self.actor, "utility", {"utility": "compress", "folders": ["/workspace/a"]}
        )
        sibling = self.control.submit_job(
            self.actor, "utility", {"utility": "compress", "folders": ["/workspace/b"]}
        )
        nested = self.control.submit_job(
            self.actor, "utility", {"utility": "compress", "folders": ["/workspace/a/nested"]}
        )

        self.assertEqual(first.status.value, "dispatched")
        self.assertEqual(sibling.status.value, "dispatched")
        self.assertEqual(nested.status.value, "queued")

    def test_terminal_event_releases_lane_and_dispatches_next_job(self):
        first = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        second = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/3"}
        )

        self.assertEqual(second.status.value, "queued")
        self.control.append_worker_event(
            JobEvent(
                job_id=first.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="started",
            )
        )
        self.control.append_worker_event(
            JobEvent(
                job_id=first.id,
                sequence=3,
                status=JobStatus.SUCCEEDED,
                event_type="completed",
                result={"value": {"exported_count": 0}},
            )
        )

        self.assertEqual(self.jobs.get(second.id).status.value, "dispatched")
        self.assertEqual(len(self.dispatcher.commands), 2)

    def test_nested_utility_secrets_are_not_persisted(self):
        job = self.control.submit_job(
            self.actor,
            "utility",
            {
                "utility": "compress",
                "folders": ["/workspace/folder"],
                "password": "extract-secret",
                "settings": {
                    "compress_password": "archive-secret",
                    "compress_size": "45m",
                },
            },
        )

        persisted = self.jobs.get(job.id)
        self.assertEqual(persisted.payload["password"], "***")
        self.assertEqual(
            persisted.payload["settings"]["compress_password"], "***"
        )
        self.assertEqual(
            self.dispatcher.commands[0]["payload"]["password"],
            "extract-secret",
        )

    def test_utility_per_job_size_and_compress_password_overrides(self):
        import json
        from tme3bot.api.schemas import UtilityJobRequest
        from tme3bot.utility import UtilitySettingsStore

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        settings_store = UtilitySettingsStore(Path(temp_dir.name) / "utility_settings.json")
        settings_store.set("move_size", "4g")
        settings_store.set("compress_size", "4g")
        settings_store.set("compress_password", "saved-default-pass")
        self.control.utility_settings = settings_store

        # 1. Pindah with move_size override via UtilityJobRequest does not mutate saved defaults.
        pindah_req = UtilityJobRequest(
            utility="pindah",
            folders=["/workspace/folder-1"],
            move_size="750m",
        ).model_dump()
        pindah_job = self.control.submit_job(self.actor, "utility", pindah_req)
        self.assertEqual(
            self.dispatcher.commands[-1]["payload"]["settings"]["move_size"], "750m"
        )
        self.assertEqual(settings_store.get()["move_size"], "4g")
        self.assertEqual(
            self.jobs.get(pindah_job.id).payload["settings"]["move_size"], "750m"
        )

        # 2. Pindah with blank/omitted move_size falls back to saved default.
        pindah_default_req = UtilityJobRequest(
            utility="pindah",
            folders=["/workspace/folder-2"],
            move_size="   ",
        ).model_dump()
        self.control.submit_job(self.actor, "utility", pindah_default_req)
        self.assertEqual(
            self.dispatcher.commands[-1]["payload"]["settings"]["move_size"], "4g"
        )

        # 3. Compress with compress_size + compress_password overrides; secrets redacted in public payload.
        compress_req = UtilityJobRequest(
            utility="compress",
            folders=["/workspace/folder-3"],
            compress_size="1.5g",
            compress_password="override-secret-99",
        ).model_dump()
        compress_job = self.control.submit_job(self.actor, "utility", compress_req)
        worker_payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(worker_payload["settings"]["compress_size"], "1.5g")
        self.assertEqual(
            worker_payload["settings"]["compress_password"], "override-secret-99"
        )
        self.assertEqual(settings_store.get()["compress_size"], "4g")
        self.assertEqual(settings_store.get()["compress_password"], "saved-default-pass")
        persisted = self.jobs.get(compress_job.id)
        self.assertEqual(persisted.payload["settings"]["compress_password"], "***")
        self.assertNotIn("override-secret-99", json.dumps(persisted.payload))
        self.assertNotIn("saved-default-pass", json.dumps(persisted.payload))

        # 4. Compress with blank overrides falls back to saved defaults.
        compress_default_req = UtilityJobRequest(
            utility="compress",
            folders=["/workspace/folder-4"],
            compress_size="",
            compress_password="   ",
        ).model_dump()
        compress_default_job = self.control.submit_job(
            self.actor, "utility", compress_default_req
        )
        worker_payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(worker_payload["settings"]["compress_size"], "4g")
        self.assertEqual(
            worker_payload["settings"]["compress_password"], "saved-default-pass"
        )
        self.assertNotIn(
            "saved-default-pass",
            json.dumps(self.jobs.get(compress_default_job.id).payload),
        )

        # 5. Extract keeps existing optional password behavior and redacts it.
        extract_req = UtilityJobRequest(
            utility="extract",
            folders=["/workspace/folder-5"],
            password="extract-only-pw",
        ).model_dump()
        extract_job = self.control.submit_job(self.actor, "utility", extract_req)
        self.assertEqual(
            self.dispatcher.commands[-1]["payload"]["password"], "extract-only-pw"
        )
        self.assertEqual(self.jobs.get(extract_job.id).payload["password"], "***")
        self.assertNotIn(
            "extract-only-pw", json.dumps(self.jobs.get(extract_job.id).payload)
        )

        # 6. Validation constraints and utility-type scoping.
        invalid_cases = [
            {"utility": "pindah", "move_size": "not-a-size"},
            {"utility": "compress", "compress_size": "4"},
            {"utility": "compress", "compress_password": "short"},
            {"utility": "compress", "compress_password": "x" * 129},
            {"utility": "pindah", "compress_size": "500m"},
            {"utility": "pindah", "compress_password": "valid-pass-123"},
            {"utility": "compress", "move_size": "500m"},
            {"utility": "extract", "move_size": "500m"},
            {"utility": "extract", "compress_size": "500m"},
            {"utility": "extract", "compress_password": "valid-pass-123"},
        ]
        for case in invalid_cases:
            with self.subTest(case=case):
                with self.assertRaises(DomainError) as ctx:
                    self.control.submit_job(
                        self.actor,
                        "utility",
                        {"folders": ["/workspace/folder"], **case},
                    )
                self.assertEqual(ctx.exception.status_code, 422)
                if "compress_password" in case:
                    self.assertNotIn(case["compress_password"], ctx.exception.message)


    def test_terminate_waits_for_worker_terminal_event(self):
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )

        returned = self.control.cancel_job(self.actor, job.id)

        self.assertEqual(returned.status.value, "dispatched")
        self.assertTrue(self.jobs.has_active("default"))
        self.assertFalse(any(event.status.value == "cancelled" for event in self.jobs.events(job.id)))

    def test_accepted_stop_wins_over_late_worker_success_event(self):
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        running = self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=job.progress_sequence + 1,
                status=JobStatus.RUNNING,
                event_type="started",
            )
        )

        stopped = self.control.cancel_job(self.actor, job.id)
        self.assertEqual(stopped.status, JobStatus.RUNNING)

        completed = self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=running.progress_sequence + 2,
                status=JobStatus.SUCCEEDED,
                event_type="completed",
                result={"value": {"exported_count": 1}},
            )
        )

        self.assertEqual(completed.status, JobStatus.CANCELLED)
        self.assertEqual(completed.error["code"], "JOB_TERMINATED")
        self.assertEqual(
            self.jobs.events(job.id)[-1].event_type,
            "cancelled_after_stop",
        )

        event_count = len(self.jobs.events(job.id))
        replayed = self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=completed.progress_sequence,
                status=JobStatus.SUCCEEDED,
                event_type="completed",
                result={"value": {"exported_count": 1}},
            )
        )
        self.assertEqual(replayed.status, JobStatus.CANCELLED)
        self.assertEqual(len(self.jobs.events(job.id)), event_count)

    def test_rejected_stop_does_not_override_later_worker_success(self):
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        running = self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=job.progress_sequence + 1,
                status=JobStatus.RUNNING,
                event_type="started",
            )
        )
        self.dispatcher.cancel_result = False

        with self.assertRaises(DomainError) as raised:
            self.control.cancel_job(self.actor, job.id)

        self.assertEqual(raised.exception.code, "JOB_NOT_CANCELLABLE")
        self.assertNotIn("backend_cancel_request", self.jobs.get(job.id).progress)
        completed = self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=running.progress_sequence + 1,
                status=JobStatus.SUCCEEDED,
                event_type="completed",
                result={"value": {"exported_count": 1}},
            )
        )
        self.assertEqual(completed.status, JobStatus.SUCCEEDED)

    def test_high_latency_progress_does_not_cancel_job_when_worker_responds(self):
        class Health:
            def __init__(self):
                self.unresponsive = []

            def mark_unresponsive(self, worker, *, reason):
                self.unresponsive = [
                    item for item in self.unresponsive if item[0] != worker
                ]
                self.unresponsive.append((worker, reason))

            def clear_unresponsive(self, worker):
                self.unresponsive = [
                    item for item in self.unresponsive if item[0] != worker
                ]

            def snapshot(self, worker):
                reason = next(
                    (value for name, value in self.unresponsive if name == worker),
                    None,
                )
                status = "unresponsive" if reason else "ready"
                return {
                    "worker": worker,
                    "status": status,
                    "healthy": status == "ready",
                    "reason": reason,
                }

        self.control.worker_health_cache = Health()
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        received_at = utc_now()
        sent_at = received_at - timedelta(milliseconds=335_611)
        self.control.update_worker_progress(
            JobEvent(
                job_id=job.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="progress.snapshot",
                progress={
                    "phase": "downloading",
                    "backend_telemetry": {
                        "worker_sent_at": sent_at.isoformat(),
                        "backend_received_at": received_at.isoformat(),
                        "event_latency_ms": 335_611,
                    },
                },
                created_at=received_at,
            )
        )

        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)
        self.assertEqual(self.jobs.get(job.id).progress.get("backend_cancel_request"), None)
        self.assertEqual(self.dispatcher.cancelled_jobs, [])
        self.assertEqual(self.dispatcher.health_checks, [])
        self.assertEqual(self.control.worker_health_cache.unresponsive, [])

        self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=3,
                status=JobStatus.RUNNING,
                event_type="progress.snapshot",
                progress={
                    "backend_telemetry": {
                        "worker_sent_at": sent_at.isoformat(),
                        "backend_received_at": received_at.isoformat(),
                        "event_latency_ms": 335_611,
                    },
                },
                created_at=received_at,
            )
        )
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)
        self.assertEqual(self.dispatcher.cancelled_jobs, [])
        self.assertEqual(self.dispatcher.health_checks, [])

    def _create_stale_running_job(self, job_id, *, worker="local", now=None, age_seconds=None):
        created_at = (now or utc_now()) - timedelta(
            seconds=(
                self.control.job_stall_timeout_seconds + 1
                if age_seconds is None
                else age_seconds
            )
        )
        job = Job(
            id=job_id,
            kind="utility",
            profile="default",
            actor_user_id=42,
            worker=worker,
            status=JobStatus.RUNNING,
            payload={"utility": "flatten", "folders": ["/workspace/test"]},
            created_at=created_at,
            updated_at=created_at,
        )
        self.jobs.create_with_private_values(job, {})
        return job

    def test_stale_jobs_share_one_probe_per_worker_and_remain_active_if_worker_responds(self):
        now = utc_now()
        first = self._create_stale_running_job("stale-utility-1", now=now)
        second = self._create_stale_running_job("stale-utility-2", now=now)
        self.dispatcher.health_result = {"healthy": True}

        self.control._recover_stale_jobs(now=now)

        self.assertEqual(self.dispatcher.health_checks, ["local"])
        self.assertEqual(self.jobs.get(first.id).status, JobStatus.RUNNING)
        self.assertEqual(self.jobs.get(second.id).status, JobStatus.RUNNING)
        self.assertEqual(self.dispatcher.cancelled_jobs, [])
        self.assertIsNone(self.control._worker_unresponsive_reason("local"))

    def test_stale_job_stays_active_and_worker_is_gated_after_two_failed_probes(self):
        now = utc_now()
        job = self._create_stale_running_job("stale-utility-offline", now=now)
        self.dispatcher.health_error = TimeoutError("worker health probe timed out")

        self.control._recover_stale_jobs(now=now)

        still_active = self.jobs.get(job.id)
        self.assertEqual(still_active.status, JobStatus.RUNNING)
        self.assertIsNone(still_active.error)
        self.assertEqual(self.dispatcher.health_checks, ["local", "local"])
        self.assertEqual(self.dispatcher.cancelled_jobs, [])
        self.assertIsNotNone(self.control._worker_unresponsive_reason("local"))
        self.assertEqual(
            self.dispatcher.health_checks,
            ["local"] * 4,
            "admission confirms the worker again before holding new jobs",
        )
        self.assertTrue(self.jobs.has_active("default"))

    def test_non_stale_job_does_not_probe_worker(self):
        now = utc_now()
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )

        self.control._recover_stale_jobs(now=now)

        self.assertEqual(self.jobs.get(job.id).status, JobStatus.DISPATCHED)
        self.assertEqual(self.dispatcher.health_checks, [])

    def test_high_latency_below_threshold_does_not_force_cancel(self):
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        received_at = utc_now()
        sent_at = received_at - timedelta(milliseconds=1_999)
        self.dispatcher.cancel_result = False

        self.control.update_worker_progress(
            JobEvent(
                job_id=job.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="progress.snapshot",
                progress={
                    "backend_telemetry": {
                        "worker_sent_at": sent_at.isoformat(),
                        "backend_received_at": received_at.isoformat(),
                        "event_latency_ms": 1_999,
                    },
                },
                created_at=received_at,
            )
        )

        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)
        self.assertEqual(self.dispatcher.cancelled_jobs, [])

    def test_high_latency_does_not_fall_back_to_unbounded_cancel(self):
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )

        class LegacyDispatcher:
            def __init__(self):
                self.calls = []

            def cancel(self, worker, job_id):
                self.calls.append((worker, job_id))
                return True

        legacy = LegacyDispatcher()
        self.control.dispatcher = legacy

        accepted = self.control._cancel_worker_attempt_with_timeout(
            job, timeout_seconds=2.5
        )

        self.assertFalse(accepted)
        self.assertEqual(legacy.calls, [])

    def test_accepted_high_latency_cancel_deadline_survives_low_latency_and_restart(self):
        class Health:
            def __init__(self):
                self.unresponsive = []

            def mark_unresponsive(self, worker, *, reason):
                self.unresponsive = [
                    item for item in self.unresponsive if item[0] != worker
                ]
                self.unresponsive.append((worker, reason))

            def clear_unresponsive(self, worker):
                self.unresponsive = [
                    item for item in self.unresponsive if item[0] != worker
                ]

            def snapshot(self, worker):
                reason = next(
                    (value for name, value in self.unresponsive if name == worker),
                    None,
                )
                status = "unresponsive" if reason else "ready"
                return {
                    "worker": worker,
                    "status": status,
                    "healthy": status == "ready",
                    "reason": reason,
                }

        self.control.worker_health_cache = Health()
        self.dispatcher.cancel_result = True
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )

        accepted = self.control._cancel_high_latency_job(job, 335_611)
        self.assertIn(accepted.status, {JobStatus.DISPATCHED, JobStatus.RUNNING})
        request = accepted.progress["backend_cancel_request"]
        self.assertEqual(request["signal_status"], "accepted")
        requested_at = datetime.fromisoformat(request["requested_at"])

        received_at = utc_now()
        self.control.update_worker_progress(
            JobEvent(
                job_id=job.id,
                sequence=self.control._next_job_event_sequence(job.id),
                status=JobStatus.RUNNING,
                event_type="progress.snapshot",
                progress={
                    "backend_telemetry": {
                        "worker_sent_at": (
                            received_at - timedelta(milliseconds=1_000)
                        ).isoformat(),
                        "backend_received_at": received_at.isoformat(),
                        "event_latency_ms": 1_000,
                    },
                },
                created_at=received_at,
            )
        )
        self.assertEqual(
            self.jobs.get(job.id).progress["backend_cancel_request"], request
        )

        restarted = ControlPlane(
            self.jobs,
            self.dispatcher,
            self.profiles,
            job_cancel_grace_seconds=self.control.job_cancel_grace_seconds,
        )
        restarted._recover_stale_jobs(
            now=requested_at
            + timedelta(seconds=self.control.job_cancel_grace_seconds + 1)
        )

        cancelled = self.jobs.get(job.id)
        self.assertEqual(cancelled.status, JobStatus.CANCELLED)
        self.assertEqual(cancelled.error["code"], "WORKER_UNRESPONSIVE")
        self.assertEqual(
            self.jobs.events(job.id)[-1].event_type,
            "backend_cancelled_unresponsive",
        )
        self.assertEqual(self.dispatcher.cancelled_jobs, [("local", job.id)])

    def test_accepted_high_latency_cancel_preserves_next_worker_event_sequence(self):
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        self.jobs.append_event(
            JobEvent(job.id, 2, JobStatus.RUNNING, "started")
        )
        current = self.jobs.get(job.id)
        self.assertIsNotNone(current)
        self.dispatcher.cancel_result = True

        accepted = self.control._cancel_high_latency_job(current, 335_611)
        self.assertEqual(accepted.status, JobStatus.RUNNING)
        self.assertEqual(accepted.progress_sequence, 2)

        terminal = self.control.append_worker_event(
            JobEvent(
                job.id,
                3,
                JobStatus.CANCELLED,
                "cancelled",
                {"phase": "cancelled"},
            )
        )

        self.assertEqual(terminal.status, JobStatus.CANCELLED)
        self.assertEqual(terminal.progress_sequence, 3)
        self.assertEqual(self.jobs.events(job.id)[-1].event_type, "cancelled")

    def test_accepted_high_latency_cancel_does_not_quarantine_healthy_worker(self):
        class Health:
            def __init__(self):
                self.unresponsive = []

            def mark_unresponsive(self, worker, *, reason):
                self.unresponsive = [
                    item for item in self.unresponsive if item[0] != worker
                ]
                self.unresponsive.append((worker, reason))

            def clear_unresponsive(self, worker):
                self.unresponsive = [
                    item for item in self.unresponsive if item[0] != worker
                ]

            def snapshot(self, worker):
                reason = next(
                    (value for name, value in self.unresponsive if name == worker),
                    None,
                )
                status = "unresponsive" if reason else "ready"
                return {
                    "worker": worker,
                    "status": status,
                    "healthy": status == "ready",
                    "reason": reason,
                }

        health = Health()
        self.control.worker_health_cache = health
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )

        class RacingDispatcher:
            def cancel_with_timeout(self, worker, job_id, *, timeout_seconds):
                del job_id, timeout_seconds
                health.mark_unresponsive(
                    worker, reason="event_backlog_cancel_unconfirmed"
                )
                return True

            def check_worker_fast(self, worker, *, timeout=2.5):
                del worker, timeout
                return {"healthy": True}

        self.control.dispatcher = RacingDispatcher()
        accepted = self.control._cancel_high_latency_job(job, 3_000)

        self.assertIn(accepted.status, {JobStatus.DISPATCHED, JobStatus.RUNNING})
        self.assertIsNone(self.control._worker_unresponsive_reason("local"))

    def test_recovery_loop_handles_already_stored_high_latency(self):
        control = ControlPlane(
            self.jobs,
            self.dispatcher,
            self.profiles,
            job_stall_timeout_seconds=600,
        )
        job = control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        received_at = utc_now()
        event = JobEvent(
            job_id=job.id,
            sequence=2,
            status=JobStatus.RUNNING,
            event_type="progress.snapshot",
            progress={
                "backend_telemetry": {
                    "worker_sent_at": (
                        received_at - timedelta(milliseconds=335_611)
                    ).isoformat(),
                    "backend_received_at": received_at.isoformat(),
                    "event_latency_ms": 335_611,
                },
            },
            created_at=received_at,
        )
        observed = control._with_observability(self.jobs.get(job.id), event)
        self.jobs.update_progress_snapshot(observed)
        control._recover_stale_jobs(now=received_at)

        current = self.jobs.get(job.id)
        self.assertEqual(current.status, JobStatus.RUNNING)
        self.assertEqual(current.progress.get("backend_cancel_request"), None)
        self.assertEqual(self.dispatcher.cancelled_jobs, [])
        self.assertEqual(self.dispatcher.health_checks, [])

    def test_recovery_ignores_untagged_legacy_latency_cancel_marker(self):
        job = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        self.jobs.update_progress_metadata(
            job.id,
            {
                "backend_cancel_request": {
                    "requested_at": (utc_now() - timedelta(minutes=2)).isoformat(),
                    "signal_status": "accepted",
                    "latency_ms": 335_611,
                }
            },
        )

        self.control._recover_stale_jobs(now=utc_now() + timedelta(minutes=2))

        self.assertEqual(self.jobs.get(job.id).status, JobStatus.DISPATCHED)
        self.assertEqual(self.dispatcher.cancelled_jobs, [])

        self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="started",
            )
        )
        completed = self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=3,
                status=JobStatus.SUCCEEDED,
                event_type="completed",
                result={"value": {"exported_count": 1}},
            )
        )
        self.assertEqual(completed.status, JobStatus.SUCCEEDED)

    def test_stale_job_is_kept_when_probe_fails_until_worker_stop_is_confirmed(self):
        control = ControlPlane(
            self.jobs,
            self.dispatcher,
            self.profiles,
            job_stall_timeout_seconds=10,
            scheduler_recovery_seconds=5,
        )
        job = control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        stale_at = utc_now() - timedelta(seconds=20)
        control.jobs.append_event(
            JobEvent(
                job_id=job.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="running",
                created_at=stale_at,
            )
        )

        control._recover_stale_jobs(now=stale_at + timedelta(seconds=11))
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)
        self.assertEqual(self.dispatcher.health_checks, ["local"])
        self.assertEqual(self.dispatcher.cancelled_jobs, [])

        # Worker output can arrive just after the first watchdog tick.  It is
        # proof of liveness and must prevent the grace timer from force
        # cancelling a healthy upload.
        control.update_worker_progress(
            JobEvent(
                job_id=job.id,
                sequence=3,
                status=JobStatus.RUNNING,
                event_type="progress.snapshot",
                progress={"heartbeat": True},
                created_at=stale_at + timedelta(seconds=12),
            )
        )
        self.assertNotIn(job.id, control._stale_cancel_requested)

        control._recover_stale_jobs(now=stale_at + timedelta(seconds=17))
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)
        self.assertEqual(self.dispatcher.health_checks, ["local"])

        control._recover_stale_jobs(now=stale_at + timedelta(seconds=30))
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)
        self.assertEqual(self.dispatcher.health_checks, ["local"])

        self.dispatcher.health_error = TimeoutError("worker health probe timed out")
        control._recover_stale_jobs(now=stale_at + timedelta(seconds=42))
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)
        self.assertIsNone(self.jobs.get(job.id).error)
        self.assertEqual(self.dispatcher.health_checks, ["local"] * 3)
        self.assertEqual(self.dispatcher.cancelled_jobs, [])
        self.assertEqual(
            control._worker_unresponsive_reason("local"),
            "stale_worker_probe_unavailable",
        )
        self.assertEqual(self.dispatcher.health_checks, ["local"] * 5)
        self.assertTrue(self.jobs.has_active("default"))

        late = control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=4,
                status=JobStatus.RUNNING,
                event_type="progress.snapshot",
                progress={"heartbeat": True},
            )
        )
        self.assertEqual(late.status, JobStatus.RUNNING)

        # The worker terminal event ends the job; an earlier health failure
        # cannot release its resource fence or pretend the process stopped.
        control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=5,
                status=JobStatus.CANCELLED,
                event_type="cancelled",
            )
        )
        self.assertFalse(self.jobs.has_active("default"))
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.CANCELLED)
        self.assertEqual(self.jobs.events(job.id)[-1].event_type, "cancelled")

    def test_stale_watchdog_revalidates_fresh_progress_before_failing(self):
        control = ControlPlane(
            self.jobs,
            self.dispatcher,
            self.profiles,
            job_stall_timeout_seconds=10,
            job_cancel_grace_seconds=5,
        )
        job = control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        now = utc_now()
        stale_at = now - timedelta(seconds=30)
        self.jobs.append_event(
            JobEvent(
                job_id=job.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="running",
                created_at=stale_at,
            )
        )
        cancel_request = {
            "id": "watchdog-request-1",
            "at": now - timedelta(seconds=6),
            "signal_status": "not_confirmed",
        }
        control._stale_cancel_requested[job.id] = cancel_request

        control.update_worker_progress(
            JobEvent(
                job_id=job.id,
                sequence=3,
                status=JobStatus.RUNNING,
                event_type="progress.snapshot",
                progress={"heartbeat": True},
                created_at=now - timedelta(seconds=1),
            )
        )

        failed = control._fail_stale_job(
            job,
            requested_at=cancel_request,
            now=now,
        )

        self.assertFalse(failed)
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)
        self.assertNotIn(job.id, control._stale_cancel_requested)

    def test_queued_cancel_uses_transient_progress_sequence_cursor(self):
        job = Job(
            id="queued-cancel-cursor",
            kind="export",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.QUEUED,
            payload={"url": "https://t.me/c/1/2"},
        )
        self.jobs.create(job)
        self.jobs.update_progress_snapshot(
            JobEvent(
                job_id=job.id,
                sequence=10,
                status=JobStatus.QUEUED,
                event_type="progress.snapshot",
                progress={"phase": "queued"},
            )
        )

        cancelled = self.control.cancel_job(self.actor, job.id)

        self.assertEqual(cancelled.status, JobStatus.CANCELLED)
        self.assertEqual(self.jobs.get(job.id).progress_sequence, 11)
        self.assertFalse(self.dispatcher.commands)

    def test_queued_preflight_failure_uses_transient_progress_sequence_cursor(self):
        job = Job(
            id="queued-preflight-cursor",
            kind="export",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.QUEUED,
            payload={"url": "https://t.me/c/1/2"},
        )
        self.jobs.create(job)
        self.jobs.update_progress_snapshot(
            JobEvent(
                job_id=job.id,
                sequence=10,
                status=JobStatus.QUEUED,
                event_type="progress.snapshot",
                progress={"phase": "queued"},
            )
        )

        self.control._fail_queued_job(job, "WORKER_INCOMPATIBLE", "old worker")

        failed = self.jobs.get(job.id)
        self.assertEqual(failed.status, JobStatus.FAILED)
        self.assertEqual(failed.progress_sequence, 11)

    def test_durable_queued_cancel_uses_transient_progress_sequence_cursor(self):
        job = Job(
            id="durable-queued-cancel-cursor",
            kind="export",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.QUEUED,
            payload={"url": "https://t.me/c/1/2"},
        )
        self.jobs.create(job)
        self.jobs.update_progress_snapshot(
            JobEvent(
                job_id=job.id,
                sequence=10,
                status=JobStatus.QUEUED,
                event_type="progress.snapshot",
                progress={"phase": "queued"},
            )
        )

        result = self.control.advance_durable_cancel(
            {"private_payload": {"job_id": job.id}}
        )

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.CANCELLED)
        self.assertEqual(self.jobs.get(job.id).progress_sequence, 11)

    def test_dispatch_and_durable_queued_cancel_reserve_one_side_of_boundary(self):
        cancel_first = self._create_queued_command_job("durable-cancel-first")
        self.assertEqual(
            self.jobs.request_queued_cancellation(cancel_first.id),
            "cancel_requested",
        )
        self.assertEqual(
            self.jobs.begin_queued_worker_dispatch(cancel_first.id),
            "cancel_requested",
        )

        dispatch_first = self._create_queued_command_job("durable-dispatch-first")
        self.assertEqual(
            self.jobs.begin_queued_worker_dispatch(dispatch_first.id), "started"
        )
        self.assertEqual(
            self.jobs.request_queued_cancellation(dispatch_first.id),
            "dispatch_started",
        )

    def test_storage_upload_dispatch_and_cancel_share_the_same_atomic_boundary(self):
        job = self._create_queued_command_job(
            "storage-dispatch-boundary", storage=True
        )

        self.assertEqual(
            self.jobs.begin_queued_worker_dispatch(job.id), "started"
        )
        self.assertEqual(
            self.jobs.request_queued_cancellation(job.id), "dispatch_started"
        )

    def test_dispatch_and_queued_cancel_race_has_one_atomic_winner(self):
        job = self._create_queued_command_job("durable-dispatch-cancel-race")
        barrier = threading.Barrier(3)
        outcomes = {}

        def begin_dispatch():
            barrier.wait()
            outcomes["dispatch"] = self.jobs.begin_queued_worker_dispatch(job.id)

        def request_cancel():
            barrier.wait()
            outcomes["cancel"] = self.jobs.request_queued_cancellation(job.id)

        threads = [
            threading.Thread(target=begin_dispatch),
            threading.Thread(target=request_cancel),
        ]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=3)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertIn(
            (outcomes["dispatch"], outcomes["cancel"]),
            {
                ("started", "dispatch_started"),
                ("cancel_requested", "cancel_requested"),
            },
        )

    def test_durable_advance_terminalizes_cancel_intent_without_dispatch(self):
        job = self._create_queued_command_job("durable-advance-cancel-intent")
        self.assertEqual(
            self.jobs.request_queued_cancellation(job.id), "cancel_requested"
        )

        result = self.control.advance_durable_job(
            {"private_payload": {"job_id": job.id}, "attempt": 1}
        )

        self.assertEqual(result["status"], "terminal")
        self.assertEqual(result["reason"], "cancelled_before_dispatch")
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.CANCELLED)
        self.assertFalse(self.dispatcher.durable_commands)

    def test_retry_after_pre_dispatch_cancel_clears_old_marker_and_dispatches(self):
        job = self._create_queued_command_job("durable-retry-after-cancel")
        self.control.cancel_job(self.actor, job.id)
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.CANCELLED)
        self.assertTrue(self.jobs.command_payload(job.id)["cancel_before_dispatch"])

        self.dispatcher.capabilities = lambda _worker: {
            "contract_version": 1,
            "capabilities": [
                "jobs.dispatch.v1", "jobs.events.v1", "jobs.control.v1",
                "jobs.cancel_attempt.v1", "durable_commands_v1"
            ],
        }
        result = self.control.advance_durable_job(
            {"private_payload": {"job_id": job.id}, "attempt": 2}
        )

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.DISPATCHED)
        payload = self.jobs.command_payload(job.id)
        self.assertEqual(payload["attempt"], 2)
        self.assertFalse(payload["cancel_before_dispatch"])
        self.assertTrue(payload["dispatch_started"])
        self.assertEqual(self.dispatcher.durable_commands[-1]["attempt"], 2)

    def test_duplicate_durable_advance_does_not_release_dispatched_job_lease(self):
        job = self._create_queued_command_job(
            "durable-duplicate-advance", resource_keys=["worker:local:export"]
        )
        self.dispatcher.capabilities = lambda _worker: {
            "contract_version": 1,
            "capabilities": [
                "jobs.dispatch.v1", "jobs.events.v1", "jobs.control.v1",
                "jobs.cancel_attempt.v1", "durable_commands_v1"
            ],
        }
        self.assertTrue(self.jobs.try_acquire_execution(job.id)["admitted"])

        def another_advance_won(job_id, **_expected_attempt):
            self.control.append_worker_event(
                JobEvent(
                    job_id=job_id,
                    sequence=1,
                    status=JobStatus.DISPATCHED,
                    event_type="durable_dispatch_accepted",
                ),
                dispatch_pending=False,
            )
            return "not_queued"

        self.jobs.begin_queued_worker_dispatch = another_advance_won
        result = self.control.advance_durable_job(
            {"private_payload": {"job_id": job.id}, "attempt": 1}
        )

        self.assertEqual(result, {"status": "accepted", "reason": "already_dispatched"})
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.DISPATCHED)
        with self.jobs._db() as db:
            leases = db.execute(
                "SELECT COUNT(*) FROM job_resource_leases WHERE job_id=?", (job.id,)
            ).fetchone()[0]
        self.assertEqual(leases, 1)

    def test_dispatch_cancel_race_persists_attempt_intent_until_worker_accepts(self):
        job = self._create_queued_command_job("durable-dispatch-cancel-in-flight")
        self.dispatcher.capabilities = lambda _worker: {
            "contract_version": 1,
            "capabilities": [
                "jobs.dispatch.v1", "jobs.events.v1", "jobs.control.v1",
                "jobs.cancel_attempt.v1", "durable_commands_v1"
            ],
        }
        dispatch_entered = threading.Event()
        release_dispatch = threading.Event()
        original_dispatch = self.dispatcher.dispatch_command
        original_cancel = self.dispatcher.cancel
        cancel_available = {"value": False}

        def blocked_dispatch(worker, envelope):
            dispatch_entered.set()
            if not release_dispatch.wait(timeout=3):
                raise TimeoutError("test dispatch was not released")
            return original_dispatch(worker, envelope)

        def delayed_cancel(worker, job_id):
            self.dispatcher.cancelled_jobs.append((worker, job_id))
            return cancel_available["value"]

        self.dispatcher.dispatch_command = blocked_dispatch
        self.dispatcher.cancel = delayed_cancel
        result = {}
        thread = threading.Thread(
            target=lambda: result.update(
                self.control.advance_durable_job(
                    {"private_payload": {"job_id": job.id}, "attempt": 1}
                )
            )
        )
        thread.start()
        self.assertTrue(dispatch_entered.wait(timeout=3))

        cancelled = self.control.cancel_job(self.actor, job.id)
        self.assertEqual(cancelled.status, JobStatus.QUEUED)
        payload = self.jobs.command_payload(job.id)
        self.assertTrue(payload["cancel_after_dispatch"])
        self.assertFalse(payload["cancel_after_dispatch_accepted"])

        release_dispatch.set()
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("status"), "wait")
        self.assertEqual(result.get("reason"), "cancel_pending")

        cancel_available["value"] = True
        self.control._retry_dispatch_cancel_requests()
        payload = self.jobs.command_payload(job.id)
        self.assertTrue(payload["cancel_after_dispatch_accepted"])
        self.assertEqual(self.dispatcher.cancelled_jobs[-1], ("local", job.id))
        self.dispatcher.cancel = original_cancel

    def test_cancel_queued_durable_job_uses_worker_after_dispatch_boundary(self):
        job = self._create_queued_command_job(
            "durable-cancel-after-start", dispatch_started=True
        )

        current = self.control.cancel_job(self.actor, job.id)

        self.assertEqual(current.status, JobStatus.QUEUED)
        self.assertEqual(self.dispatcher.cancelled_jobs, [("local", job.id)])

    def test_cancel_queued_durable_job_before_dispatch_is_terminalized_locally(self):
        job = self._create_queued_command_job("durable-cancel-before-start")

        current = self.control.cancel_job(self.actor, job.id)

        self.assertEqual(current.status, JobStatus.CANCELLED)
        self.assertFalse(self.dispatcher.cancelled_jobs)
        self.assertTrue(
            self.jobs.command_payload(job.id)["cancel_before_dispatch"]
        )

    def test_cancel_dispatch_attempt_is_retried_after_command_acceptance(self):
        job = self._create_queued_command_job(
            "durable-cancel-attempt-retry", dispatch_started=True
        )
        self.dispatcher.cancel_result = False

        current = self.control.cancel_job(self.actor, job.id)
        self.assertEqual(current.status, JobStatus.QUEUED)
        self.assertTrue(self.control._has_pending_dispatch_cancellation(job.id))
        requests = self.jobs.dispatch_cancel_requests()
        self.assertEqual([(item.id, attempt) for item, attempt in requests], [(job.id, 1)])

        self.dispatcher.cancel_result = True
        self.control._retry_dispatch_cancel_requests()
        payload = self.jobs.command_payload(job.id)
        self.assertTrue(payload["cancel_after_dispatch_accepted"])
        self.assertEqual(self.jobs.dispatch_cancel_requests(), [])

    def test_late_command_result_notifies_runtime_readiness_observer(self):
        store = RuntimeReadinessStore(Path(self.temp.name) / "late-readiness.json")
        store.record_command_result(
            worker="local",
            profile="default",
            runtime="download",
            succeeded=False,
            reason_code="COMMAND_FAILED",
            checked_at="2026-11-06T00:00:00+00:00",
        )
        control = ControlPlane(
            self.jobs,
            self.dispatcher,
            self.profiles,
            runtime_readiness_gate=RuntimeReadinessGate(store),
        )
        job = Job(
            id="stalled-command-readiness",
            kind="download",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={},
            error={"code": "JOB_STALLED", "message": "worker timeout"},
            progress_sequence=4,
        )
        self.jobs.create(job)

        control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=5,
                status=JobStatus.RUNNING,
                event_type="command.completed",
                result={
                    "runtime": "download",
                    "profile": "default",
                    "returncode": 0,
                    "output_tail": [],
                },
            )
        )

        self.assertEqual(
            store.cell("local", "default", "download")["status"],
            "ready",
        )

    def test_dispatch_failure_is_terminal_after_dispatched_event(self):
        control = ControlPlane(self.jobs, FailingDispatcher(), self.profiles)

        with self.assertRaisesRegex(Exception, "tidak dapat menerima job"):
            control.submit_job(self.actor, "export", {"url": "https://t.me/c/1/2"})

        jobs = self.jobs.list(profile="default", limit=10)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].status.value, "failed")
        self.assertEqual([event.sequence for event in self.jobs.events(jobs[0].id)], [1, 2])

    def test_incompatible_worker_failure_keeps_contract_error_code(self):
        control = ControlPlane(self.jobs, IncompatibleDispatcher(), self.profiles)

        with self.assertRaises(DomainError) as raised:
            control.submit_job(self.actor, "export", {"url": "https://t.me/c/1/2"})

        self.assertEqual(raised.exception.code, "WORKER_INCOMPATIBLE")
        job = self.jobs.list(profile="default", limit=10)[0]
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertEqual(self.jobs.events(job.id)[-1].error["code"], "WORKER_INCOMPATIBLE")

    def test_terminate_all_does_not_claim_unconfirmed_workers_stopped(self):
        first = self.control.submit_job(self.actor, "export", {"url": "https://t.me/c/1/2"})
        second = self.control.submit_job(self.actor, "utility", {"utility": "pindah", "folders": ["/workspace/folder"]})
        self.dispatcher.cancel_result = False

        result = self.control.terminate_active_jobs(self.actor)

        self.assertEqual(result, {
            "total": 2,
            "cancel_requested": 0,
            "cancelled_queued": 0,
            "not_confirmed": 2,
        })
        self.assertEqual(self.jobs.get(first.id).status.value, "dispatched")
        self.assertEqual(self.jobs.get(second.id).status.value, "dispatched")

    def test_terminate_quick_mode_filter_does_not_touch_normal_export(self):
        self.authorize_quick_mode_storage()
        normal = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/2"}
        )
        quick = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/3", "quick_mode": True},
        )
        self.dispatcher.cancel_result = False

        result = self.control.terminate_active_jobs(
            self.actor, kind="export", quick_mode=True
        )

        self.assertEqual(result["total"], 1)
        # The normal export owns the lane, so Quick Mode is still queued and
        # can be cancelled locally without asking the worker to stop anything.
        self.assertEqual(self.jobs.get(quick.id).status.value, "cancelled")
        self.assertEqual(self.jobs.get(normal.id).status.value, "dispatched")

    def test_retry_quick_mode_reuses_id_and_keeps_snapshot_and_stage(self):
        self.authorize_quick_mode_storage()
        original = self.control.submit_job(
            self.actor,
            "export",
            {
                "url": "https://t.me/c/1/3",
                "quick_mode": True,
                "quick_settings": {
                    "compress_size": "45m",
                    "compress_password": "secret",
                },
            },
        )
        self.control.append_worker_event(
            JobEvent(
                job_id=original.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="progress",
                progress={"phase": "uploading", "message": "upload"},
            )
        )
        self.control.append_worker_event(
            JobEvent(
                job_id=original.id,
                sequence=3,
                status=JobStatus.FAILED,
                event_type="failed",
                error={"message": "storage offline"},
            )
        )

        retry = self.control.retry_job(self.actor, original.id)

        self.assertEqual(retry.id, original.id)
        self.assertEqual(retry.profile, original.profile)
        self.assertEqual(retry.worker, original.worker)
        self.assertEqual(retry.status.value, "dispatched")
        internal = self.jobs.command_payload(retry.id)
        self.assertEqual(internal["quick_settings"]["compress_size"], "45m")
        self.assertEqual(internal["quick_settings"]["compress_password"], "secret")
        self.assertEqual(internal["quick_retry"]["retry_of"], original.id)
        self.assertEqual(internal["quick_retry"]["retry_phase"], "uploading")
        self.assertEqual(internal["quick_retry"]["stage_job_id"], original.id)
        self.assertEqual(self.jobs.get(original.id).status.value, "dispatched")

    def test_retry_succeeded_starts_a_new_quick_operation_from_exporting(self):
        self.authorize_quick_mode_storage()
        original = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/3", "quick_mode": True},
        )
        self.control.append_worker_event(
            JobEvent(
                job_id=original.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="started",
            )
        )
        self.control.append_worker_event(
            JobEvent(
                job_id=original.id,
                sequence=3,
                status=JobStatus.SUCCEEDED,
                event_type="completed",
            )
        )

        retry = self.control.retry_job(self.actor, original.id)
        internal = self.jobs.command_payload(retry.id)

        self.assertEqual(internal["quick_retry"]["retry_phase"], "exporting")
        self.assertEqual(internal["quick_retry"]["quick_operation_id"], original.id)

    def test_retry_normal_export_reuses_id(self):
        original = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/8"}
        )
        self.control.append_worker_event(
            JobEvent(original.id, 2, JobStatus.FAILED, "failed", error={"message": "tdl"})
        )

        retry = self.control.retry_job(self.actor, original.id)

        self.assertEqual(retry.id, original.id)
        self.assertEqual(retry.status.value, "dispatched")
        internal = self.jobs.command_payload(retry.id)
        self.assertFalse(internal["quick_mode"])
        self.assertEqual(internal["export_retry"]["retry_of"], original.id)
        self.assertEqual(internal["export_retry"]["retry_phase"], "exporting")

    def test_reused_retry_ignores_late_event_from_previous_attempt(self):
        original = self.control.submit_job(
            self.actor, "export", {"url": "https://t.me/c/1/12"}
        )
        self.control.append_worker_event(
            JobEvent(original.id, 2, JobStatus.FAILED, "failed", error={"message": "tdl"})
        )

        retry = self.control.retry_job(self.actor, original.id)
        self.assertEqual(retry.id, original.id)
        current = self.control.append_worker_event(
            JobEvent(original.id, 2, JobStatus.RUNNING, "late_old_attempt")
        )

        self.assertEqual(current.status, JobStatus.DISPATCHED)
        self.assertEqual(self.jobs.get(original.id).status, JobStatus.DISPATCHED)

    def test_legacy_normal_export_without_command_payload_can_be_retried(self):
        legacy = Job(
            id="legacy-export",
            kind="export",
            profile="default",
            actor_user_id=self.actor.telegram_user_id,
            worker="local",
            status=JobStatus.FAILED,
            payload={"url": "https://t.me/c/1/9"},
        )
        self.jobs.create(legacy)

        retry = self.control.retry_job(self.actor, legacy.id)

        self.assertEqual(retry.kind, "export")
        self.assertEqual(retry.worker, "local")
        self.assertEqual(self.jobs.command_payload(retry.id)["url"], "https://t.me/c/1/9")

    def test_retry_persists_message_id_range_for_reexport_without_json(self):
        original = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/100"},
        )
        self.control.append_worker_event(
            JobEvent(
                original.id,
                2,
                JobStatus.RUNNING,
                "export.json_ready",
                progress={
                    "phase": "json_ready",
                    "export_start_id": 100,
                    "export_end_id": 500,
                },
                result={
                    "json_name": "old.json",
                    "export_start_id": 100,
                    "export_end_id": 500,
                },
            )
        )
        self.control.append_worker_event(
            JobEvent(original.id, 3, JobStatus.FAILED, "failed", error={"message": "download"})
        )

        retry = self.control.retry_job(self.actor, original.id)
        metadata = self.jobs.command_payload(retry.id)["export_retry"]

        self.assertEqual(metadata["start_id"], 100)
        self.assertEqual(metadata["end_id"], 500)

    def test_quick_json_ready_releases_export_lane_for_next_quick_job(self):
        self.authorize_quick_mode_storage()
        first = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/10", "quick_mode": True},
        )
        second = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/11", "quick_mode": True},
        )
        self.assertEqual(second.status.value, "queued")

        self.control.append_worker_event(
            JobEvent(
                first.id,
                2,
                JobStatus.RUNNING,
                "export.json_ready",
                progress={"phase": "json_ready"},
            )
        )

        self.assertEqual(self.jobs.get(second.id).status.value, "dispatched")

    def test_quick_mode_limit_is_per_worker_and_resume_rejoins_fifo_with_checkpoint(self):
        self.authorize_quick_mode_storage()
        first = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/31", "quick_mode": True},
        )
        second = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/32", "quick_mode": True},
            profile="archive",
        )
        third = self.control.submit_job(
            self.actor,
            "export",
            {"url": "https://t.me/c/1/33", "quick_mode": True},
            profile="other",
        )

        self.assertEqual([first.status.value, second.status.value, third.status.value], ["dispatched", "dispatched", "queued"])
        self.assertEqual(self.jobs.quickmode_limits(["local"]), [{"worker": "local", "max_concurrent": 2, "active": 2, "queued": 1}])

        self.control.append_worker_event(
            JobEvent(
                first.id,
                2,
                JobStatus.PAUSED,
                "paused",
                {"phase": "downloading", "paused_phase": "downloading", "pause_kind": "worker"},
            )
        )
        self.control.resume_job(self.actor, first.id)
        self.assertEqual(self.jobs.get(third.id).status, JobStatus.DISPATCHED)
        self.assertEqual(self.jobs.get(first.id).status, JobStatus.QUEUED)

        self.control.append_worker_event(JobEvent(second.id, 2, JobStatus.RUNNING, "started"))
        self.control.append_worker_event(JobEvent(second.id, 3, JobStatus.SUCCEEDED, "completed"))

        self.assertEqual(self.jobs.get(first.id).status, JobStatus.DISPATCHED)
        resumed_payload = self.jobs.command_payload(first.id)
        self.assertEqual(resumed_payload["quick_retry"]["stage_job_id"], first.id)
        self.assertEqual(resumed_payload["quick_retry"]["resume_phase"], "auto")
        self.assertEqual(len(self.dispatcher.commands), 4)

    def _create_ambiguous_storage_upload(self, *, worker="local"):
        self.authorize_quick_mode_storage()
        self.attach_storage_readiness()
        source = Job(
            id="storage-source-reconcile",
            kind="storage_upload",
            profile="default",
            actor_user_id=42,
            worker=worker,
            status=JobStatus.FAILED,
            payload={"folder_path": "/workspace/storage", "keywords": "backup"},
            result={"value": {"items": [
                {
                    "path": "matched.txt", "name": "matched.txt",
                    "status": "needs_reconciliation", "attempt": 1,
                    "profile": "default", "retryable": False,
                },
                {
                    "path": "safe.txt", "name": "safe.txt",
                    "status": "needs_reconciliation", "attempt": 2,
                    "profile": "archive", "retryable": False,
                },
            ]}},
            created_at=utc_now() - timedelta(minutes=2),
        )
        self.jobs.create_with_private_values(
            source,
            {
                "tdl_storage_chat_ref": b"-100123",
                "tdl_sender_session_fingerprints": (
                    b'{"default":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
                    b'"archive":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}'
                ),
            },
        )
        return source

    def _attach_confirmed_missing_storage_item(
        self, source, item_index, *, verifier_status=JobStatus.SUCCEEDED, extra_items=None
    ):
        items = source.result["value"]["items"]
        item = items[item_index]
        verifier_id = f"storage-reconcile-proof-{source.id}-{item_index}"
        verifier_result = {
            "value": {
                "source_job_id": source.id,
                "items": [{
                    "index": item_index,
                    "name": item["name"],
                    "status": "failed",
                    "match_count": 0,
                    "retryable": True,
                }] + list(extra_items or []),
            }
        }
        self.jobs.create(Job(
            id=verifier_id,
            kind="storage_reconcile",
            profile=source.profile,
            actor_user_id=source.actor_user_id,
            worker=source.worker,
            status=verifier_status,
            payload={"source_job_id": source.id, "item_index": item_index},
            result=verifier_result,
        ))
        item["reconciliation"] = {
            "job_id": verifier_id,
            "status": "failed",
            "match_count": 0,
        }
        item["status"] = "failed"
        item["retryable"] = True
        source.result["value"]["items"][item_index] = item
        return self.jobs.update_result(source.id, source.result)

    def test_storage_reconciliation_uses_private_original_snapshot_and_deduplicates_active_jobs(self):
        source = self._create_ambiguous_storage_upload()

        reconciliation = self.control.reconcile_storage_upload(self.actor, source.id)
        self.assertEqual(reconciliation.kind, "storage_reconcile")
        self.assertEqual(reconciliation.payload, {"source_job_id": source.id})
        command = self.dispatcher.commands[-1]
        payload = command["payload"]
        self.assertEqual(payload["tdl_access_target"], "-100123")
        self.assertEqual(payload["start_timestamp"], int(source.created_at.timestamp()))
        self.assertEqual(payload["end_timestamp"], int(source.updated_at.timestamp()))
        self.assertNotIn("-100123", repr(reconciliation.payload))
        self.assertNotIn("matched.txt", repr(reconciliation.payload))
        self.assertNotIn("_tdl_sender_session_fingerprints", payload)

        count = len(self.dispatcher.commands)
        duplicate = self.control.reconcile_storage_upload(self.actor, source.id)
        self.assertEqual(duplicate.id, reconciliation.id)
        self.assertEqual(len(self.dispatcher.commands), count)

    def test_storage_reconciliation_targets_one_file_and_serializes_other_item_scans(self):
        source = self._create_ambiguous_storage_upload()

        reconciliation = self.control.reconcile_storage_upload(
            self.actor, source.id, item_index=1
        )

        self.assertEqual(reconciliation.payload, {
            "source_job_id": source.id,
            "item_index": 1,
        })
        worker_payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(
            worker_payload["_storage_reconcile_items"],
            [{"index": 1, "path": "safe.txt", "name": "safe.txt", "profile": "archive"}],
        )
        count = len(self.dispatcher.commands)
        duplicate = self.control.reconcile_storage_upload(
            self.actor, source.id, item_index=1
        )
        self.assertEqual(duplicate.id, reconciliation.id)
        self.assertEqual(len(self.dispatcher.commands), count)

        with self.assertRaises(DomainError) as raised:
            self.control.reconcile_storage_upload(self.actor, source.id, item_index=0)
        self.assertEqual(raised.exception.code, "STORAGE_RECONCILIATION_IN_PROGRESS")

        next_sequence = max(
            event.sequence for event in self.jobs.events(reconciliation.id)
        ) + 1
        self.control.append_worker_event(JobEvent(
            reconciliation.id,
            next_sequence,
            JobStatus.RUNNING,
            "started",
        ))
        self.control.append_worker_event(JobEvent(
            reconciliation.id,
            next_sequence + 1,
            JobStatus.SUCCEEDED,
            "storage.reconciliation_completed",
            result={"value": {
                "source_job_id": source.id,
                "items": [
                    {"index": 0, "name": "matched.txt", "status": "succeeded", "match_count": 1},
                    {"index": 1, "name": "safe.txt", "status": "failed", "match_count": 0, "retryable": True},
                ],
            }},
        ))
        updated_items = self.jobs.get(source.id).result["value"]["items"]
        self.assertEqual(updated_items[0]["status"], "needs_reconciliation")
        self.assertFalse(updated_items[0]["retryable"])
        self.assertEqual(updated_items[1]["status"], "failed")
        self.assertTrue(updated_items[1]["retryable"])

    def test_lite_storage_reconciliation_uses_worker_inventory_without_capability_rpc(self):
        source = self._create_ambiguous_storage_upload(worker="remote-1")
        self.control.gateway_mode = "lite"
        self.control.worker_registry = WorkerRegistry(
            Path(self.temp.name) / "lite-storage-workers.json"
        )
        self.control.worker_registry.upsert(
            "remote-1", "https://remote-1.example.test", "worker-token"
        )

        class Health:
            def snapshot(self, worker):
                return {"worker": worker, "status": "ready", "healthy": True}

        self.control.worker_health_cache = Health()
        capability_calls = []

        def capabilities(worker):
            capability_calls.append(worker)
            raise AssertionError("Lite reconciliation must not probe worker inventory")

        self.dispatcher.capabilities = capabilities

        reconciliation = self.control.reconcile_storage_upload(self.actor, source.id)

        self.assertEqual(reconciliation.worker, "remote-1")
        self.assertEqual(capability_calls, [])
        payload = self.dispatcher.commands[-1]["payload"]
        self.assertTrue(payload["_tdl_sender_profiles_use_worker_inventory"])
        self.assertEqual(payload["_tdl_sender_profiles"], [])
        resource_keys = self.dispatcher.commands[-1]["execution"]["resource_keys"]
        self.assertNotIn(
            "profile:default:worker:remote-1:tdl:upload", resource_keys
        )

    def test_storage_item_retry_submits_only_selected_confirmed_missing_file(self):
        self.authorize_quick_mode_storage()
        self.attach_storage_readiness()
        source = Job(
            id="storage-item-retry-source",
            kind="storage_upload",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={"folder_path": "/workspace/storage"},
            result={"value": {"items": [
                {"path": "already-there.txt", "name": "already-there.txt", "status": "succeeded", "retryable": False},
                {"path": "safe.txt", "name": "safe.txt", "status": "failed", "retryable": True, "attempt": 2},
                {"path": "still-ambiguous.txt", "name": "still-ambiguous.txt", "status": "needs_reconciliation", "retryable": False},
            ]}},
        )
        self.jobs.create_with_private_values(
            source, {"tdl_storage_chat_ref": b"-100123"}
        )
        source = self._attach_confirmed_missing_storage_item(source, 1)

        retry = self.control.retry_job(self.actor, source.id, storage_item_index=1)

        payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(retry.kind, "storage_upload")
        self.assertEqual(payload["_storage_retry_paths"], ["safe.txt"])
        self.assertEqual(payload["_storage_file_attempts"], {"safe.txt": 2})
        retried_item = self.jobs.get(source.id).result["value"]["items"][1]
        self.assertEqual(retried_item["status"], "retrying")
        self.assertEqual(retried_item["retry_job_id"], retry.id)

        command_count = len(self.dispatcher.commands)
        duplicate = self.control.retry_job(self.actor, source.id, storage_item_index=1)
        self.assertEqual(duplicate.id, retry.id)
        self.assertEqual(len(self.dispatcher.commands), command_count)

        next_sequence = max(event.sequence for event in self.jobs.events(retry.id)) + 1
        self.control.append_worker_event(JobEvent(
            retry.id, next_sequence, JobStatus.RUNNING, "started"
        ))
        self.control.append_worker_event(JobEvent(
            retry.id,
            next_sequence + 1,
            JobStatus.SUCCEEDED,
            "storage.batch_completed",
            result={"value": {"items": [{
                "path": "safe.txt", "name": "safe.txt", "status": "succeeded",
                "upload_status": "succeeded", "attempt": 3,
            }]}},
        ))
        retried_item = self.jobs.get(source.id).result["value"]["items"][1]
        self.assertEqual(retried_item["status"], "succeeded")
        self.assertNotIn("retry_job_id", retried_item)

        with self.assertRaises(DomainError) as raised:
            self.control.retry_job(self.actor, source.id, storage_item_index=1)
        self.assertEqual(raised.exception.code, "STORAGE_RETRY_UNAVAILABLE")

        with self.assertRaises(DomainError) as raised:
            self.control.retry_job(self.actor, source.id, storage_item_index=2)
        self.assertEqual(raised.exception.code, "STORAGE_RETRY_UNAVAILABLE")

    def test_storage_item_retry_rejects_pre_send_failure_without_complete_negative_proof(self):
        self.authorize_quick_mode_storage()
        self.attach_storage_readiness()
        source = Job(
            id="storage-item-retry-without-proof",
            kind="storage_upload",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={"folder_path": "/workspace/storage"},
            result={"value": {"items": [{
                "path": "safe.txt", "name": "safe.txt", "status": "failed",
                "retryable": True, "attempt": 1,
            }]}},
        )
        self.jobs.create_with_private_values(
            source, {"tdl_storage_chat_ref": b"-100123"}
        )

        with self.assertRaises(DomainError) as raised:
            self.control.retry_job(self.actor, source.id, storage_item_index=0)

        self.assertEqual(raised.exception.code, "STORAGE_RETRY_REQUIRES_RECONCILIATION")
        self.assertEqual(self.dispatcher.commands, [])

        # Batch Retry keeps its existing behavior for files known to have failed
        # before the send was attempted; only the per-item action needs proof.
        retry = self.control.retry_job(self.actor, source.id)
        self.assertEqual(
            self.dispatcher.commands[-1]["payload"]["_storage_retry_paths"],
            ["safe.txt"],
        )
        self.assertEqual(retry.kind, "storage_upload")

    def test_storage_item_retry_accepts_confirmed_missing_file_from_failed_mixed_reconciliation(self):
        source = self._create_ambiguous_storage_upload()
        source = self._attach_confirmed_missing_storage_item(
            source,
            1,
            verifier_status=JobStatus.FAILED,
            extra_items=[{
                "index": 0,
                "name": "matched.txt",
                "status": "needs_reconciliation",
                "match_count": 0,
                "retryable": False,
            }],
        )

        retry = self.control.retry_job(self.actor, source.id, storage_item_index=1)

        self.assertEqual(retry.kind, "storage_upload")
        self.assertEqual(
            self.dispatcher.commands[-1]["payload"]["_storage_retry_paths"],
            ["safe.txt"],
        )

    def test_storage_item_reconciliation_supports_rclone_provider(self):
        source = Job(
            id="rclone-item-reconcile-source",
            kind="storage_upload",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={
                "provider": "rclone",
                "folder_path": "/workspace/storage",
                "rclone_path": "archive",
                "rclone_destination": "googledrive:backup",
            },
            result={"value": {"items": [{
                "path": "file.bin", "name": "file.bin",
                "status": "needs_reconciliation", "retryable": False,
                "target_path": "archive/file.bin",
                "source_identity": {"device": 1, "inode": 2, "size": 2048, "mtime_ns": 3},
            }]}},
        )
        self.jobs.create(source)

        reconciliation = self.control.reconcile_storage_upload(
            self.actor, source.id, item_index=0
        )

        self.assertEqual(reconciliation.kind, "storage_reconcile")
        payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(payload["item_index"], 0)
        self.assertEqual(payload["_storage_reconcile_provider"], "rclone")
        self.assertEqual(payload["rclone_destination"], "googledrive:backup")
        self.assertEqual(payload["_storage_reconcile_items"], [{
            "index": 0,
            "path": "file.bin",
            "name": "file.bin",
            "profile": "",
            "target_path": "archive/file.bin",
        }])

        next_sequence = max(
            event.sequence for event in self.jobs.events(reconciliation.id)
        ) + 1
        self.control.append_worker_event(
            JobEvent(reconciliation.id, next_sequence, JobStatus.RUNNING, "started")
        )
        self.control.append_worker_event(
            JobEvent(
                reconciliation.id,
                next_sequence + 1,
                JobStatus.SUCCEEDED,
                "storage.reconciliation_completed",
                result={"value": {
                    "source_job_id": source.id,
                    "provider": "rclone",
                    "items": [{
                        "index": 0,
                        "name": "file.bin",
                        "target_path": "archive/file.bin",
                        "status": "failed",
                        "match_count": 0,
                        "retryable": True,
                    }],
                }},
            )
        )

        verified_source = self.jobs.get(source.id)
        verified_item = verified_source.result["value"]["items"][0]
        self.assertEqual(verified_item["status"], "failed")
        self.assertTrue(verified_item["retryable"])

        retry = self.control.retry_job(
            self.actor, source.id, storage_item_index=0
        )
        retry_payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(retry.kind, "storage_upload")
        self.assertEqual(retry_payload["provider"], "rclone")
        self.assertEqual(retry_payload["_storage_retry_paths"], ["file.bin"])
        self.assertEqual(retry_payload["_storage_retry_item_indexes"], {"0": "file.bin"})
        self.assertEqual(retry_payload["rclone_destination"], "googledrive:backup")
        self.assertEqual(retry_payload["rclone_path"], "archive")

    def test_rclone_item_retry_rejects_missing_proof_for_a_different_target_path(self):
        source = Job(
            id="rclone-item-proof-source",
            kind="storage_upload",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={
                "provider": "rclone",
                "folder_path": "/workspace/storage",
                "rclone_destination": "googledrive:backup",
            },
            result={"value": {"items": [{
                "path": "file.bin",
                "name": "file.bin",
                "target_path": "archive/file.bin",
                "status": "failed",
                "retryable": True,
                "reconciliation": {
                    "job_id": "rclone-item-proof-verifier",
                    "status": "failed",
                    "match_count": 0,
                },
            }]}},
        )
        self.jobs.create(source)
        self.jobs.create(Job(
            id="rclone-item-proof-verifier",
            kind="storage_reconcile",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.SUCCEEDED,
            payload={"source_job_id": source.id, "item_index": 0},
            result={"value": {
                "source_job_id": source.id,
                "provider": "rclone",
                "items": [{
                    "index": 0,
                    "name": "file.bin",
                    "target_path": "different/file.bin",
                    "status": "failed",
                    "match_count": 0,
                    "retryable": True,
                }],
            }},
        ))

        with self.assertRaises(DomainError) as raised:
            self.control.retry_job(self.actor, source.id, storage_item_index=0)

        self.assertEqual(raised.exception.code, "STORAGE_RETRY_REQUIRES_RECONCILIATION")
        self.assertEqual(self.dispatcher.commands, [])

    def test_rclone_item_retry_requires_evidence_for_the_exact_destination(self):
        source = Job(
            id="rclone-item-proof-exact-source",
            kind="storage_upload",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={"provider": "rclone", "folder_path": "/workspace/storage",
                     "rclone_destination": "googledrive:backup"},
            result={"value": {"items": [{
                "path": "file.bin", "name": "file.bin",
                "target_path": "archive/file.bin", "status": "failed", "retryable": True,
                "reconciliation": {
                    "job_id": "rclone-item-proof-exact-verifier",
                    "status": "failed", "match_count": 0,
                },
            }]}},
        )
        self.jobs.create(source)
        self.jobs.create(Job(
            id="rclone-item-proof-exact-verifier",
            kind="storage_reconcile",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.SUCCEEDED,
            payload={"source_job_id": source.id, "item_index": 0},
            result={"value": {
                "source_job_id": source.id, "provider": "rclone",
                "items": [{
                    "index": 0, "name": "file.bin", "target_path": "archive/file.bin",
                    "status": "failed", "match_count": 0, "retryable": True,
                }],
            }},
        ))

        retry = self.control.retry_job(self.actor, source.id, storage_item_index=0)

        self.assertEqual(retry.kind, "storage_upload")
        self.assertEqual(self.dispatcher.commands[-1]["payload"]["_storage_retry_paths"], ["file.bin"])

    def test_reconciled_success_is_not_retried_and_only_zero_match_file_uses_original_destination(self):
        source = self._create_ambiguous_storage_upload()
        reconciliation = self.control.reconcile_storage_upload(self.actor, source.id)
        next_sequence = max(
            event.sequence for event in self.jobs.events(reconciliation.id)
        ) + 1
        self.control.append_worker_event(
            JobEvent(reconciliation.id, next_sequence, JobStatus.RUNNING, "started")
        )
        self.control.append_worker_event(
            JobEvent(
                reconciliation.id,
                next_sequence + 1,
                JobStatus.SUCCEEDED,
                "storage.reconciliation_completed",
                result={"value": {
                    "source_job_id": source.id,
                    "items": [
                        {
                            "index": 0, "name": "matched.txt", "profile": "default",
                            "status": "succeeded", "match_count": 1, "retryable": False,
                        },
                        {
                            "index": 1, "name": "safe.txt", "profile": "archive",
                            "status": "failed", "match_count": 0, "retryable": True,
                        },
                    ],
                }},
            )
        )
        updated = self.jobs.get(source.id)
        self.assertEqual(updated.status, JobStatus.FAILED)
        items = updated.result["value"]["items"]
        self.assertEqual(items[0]["status"], "succeeded")
        self.assertFalse(items[0]["retryable"])
        self.assertEqual(items[1]["status"], "failed")
        self.assertTrue(items[1]["retryable"])
        self.assertTrue(job_dict(updated)["retryable"])
        retry = self.control.retry_job(self.actor, source.id)
        retry_command = self.dispatcher.commands[-1]
        self.assertEqual(retry.kind, "storage_upload")
        self.assertEqual(retry_command["payload"]["_storage_retry_paths"], ["safe.txt"])
        self.assertEqual(retry_command["payload"]["tdl_access_target"], "-100123")

    def test_rclone_storage_reconciliation_verifies_original_destination_and_completes_move_job(self):
        source_item = {
            "path": "archive.bin",
            "name": "archive.bin",
            "provider": "rclone",
            "target_path": "quickmode/archive.bin",
            "status": "needs_reconciliation",
            "upload_status": "needs_reconciliation",
            "cleanup_status": "retained_ambiguous",
            "source_identity": {"device": 1, "inode": 2, "size": 4096, "mtime_ns": 3},
            "retryable": False,
        }
        source = Job(
            id="rclone-source-reconcile",
            kind="storage_upload",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={
                "provider": "rclone",
                "rclone_destination": "googledrive:backup",
                "folder_path": "/workspace/storage",
                "transfer_mode": "move",
            },
            result={"value": {
                "outcome": "needs_reconciliation",
                "provider": "rclone",
                "total": 1,
                "succeeded": 0,
                "skipped": 0,
                "failed": [source_item],
                "items": [source_item],
            }},
        )
        self.jobs.create_with_private_values(source, {})
        reconciled_deletes = []
        source_events = []
        self.control.add_event_observer(
            lambda event: source_events.append(event)
            if event.job_id == source.id
            else None
        )
        self.dispatcher.storage_move_cleanup = lambda *args: (
            reconciled_deletes.append(args) or {"cleanup_status": "deleted"}
        )

        reconciliation = self.control.reconcile_storage_upload(self.actor, source.id)
        payload = self.dispatcher.commands[-1]["payload"]
        self.assertEqual(reconciliation.kind, "storage_reconcile")
        self.assertEqual(payload["_storage_reconcile_provider"], "rclone")
        self.assertEqual(payload["rclone_destination"], "googledrive:backup")
        self.assertEqual(payload["folder_path"], "/workspace/storage")
        self.assertEqual(payload["_storage_reconcile_items"][0]["target_path"], "quickmode/archive.bin")
        self.assertNotIn("tdl_access_target", payload)

        next_sequence = max(event.sequence for event in self.jobs.events(reconciliation.id)) + 1
        self.control.append_worker_event(
            JobEvent(reconciliation.id, next_sequence, JobStatus.RUNNING, "started")
        )
        self.control.append_worker_event(
            JobEvent(
                reconciliation.id,
                next_sequence + 1,
                JobStatus.SUCCEEDED,
                "storage.reconciliation_completed",
                result={"value": {
                    "outcome": "succeeded",
                    "provider": "rclone",
                    "source_job_id": source.id,
                    "total": 1,
                    "succeeded": 1,
                    "retryable": 0,
                    "ambiguous": 0,
                    "items": [{
                        "index": 0,
                        "name": "archive.bin",
                        "target_path": "quickmode/archive.bin",
                        "status": "succeeded",
                        "match_count": 1,
                        "retryable": False,
                    }],
                }},
            )
        )

        updated = self.jobs.get(source.id)
        self.assertEqual(updated.status, JobStatus.SUCCEEDED)
        self.assertIsNone(updated.error)
        self.assertEqual(updated.result["value"]["outcome"], "succeeded")
        self.assertEqual(updated.result["value"]["succeeded"], 1)
        self.assertEqual(updated.result["value"]["failed"], [])
        self.assertNotIn("items", updated.result["value"])
        self.assertEqual(updated.result["value"]["cleanup_deleted"], 1)
        self.assertEqual(
            reconciled_deletes,
            [("local", source.id, "/workspace/storage", "archive.bin")],
        )
        self.assertIn(
            "storage.reconciliation_applied",
            [event.event_type for event in self.jobs.events(source.id)],
        )
        self.assertEqual(
            [event.event_type for event in source_events],
            ["storage.reconciliation_applied"],
        )

    def test_absent_job_on_live_worker_is_cancelled_after_two_confirmed_checks(self):
        base = utc_now()
        running = self._create_stale_running_job("vanished-utility-1", now=base, age_seconds=60)
        queued = self.control.submit_job(
            self.actor,
            "utility",
            {"utility": "media_pipeline", "folders": ["/workspace/RealGirls"]},
        )
        # Ensure our vanished job simulates an older running utility job on the same worker.
        snapshot_calls = []

        def fake_active_snapshot(worker):
            snapshot_calls.append(worker)
            return {
                "authoritative": True,
                "boot_id": "boot-after-restart",
                "started_at": base.isoformat(),
                "active_job_ids": [queued.id],
                "pending_outbox_job_ids": [],
            }

        self.dispatcher.active_jobs_snapshot = fake_active_snapshot

        # First authoritative check records absence without cancelling yet.
        self.control._recover_stale_jobs(now=base)
        self.assertEqual(len(snapshot_calls), 1)
        self.assertEqual(self.jobs.get(running.id).status, JobStatus.RUNNING)

        # Within cooldown (< 15s), no extra HTTP call is made and job stays running.
        self.control._recover_stale_jobs(now=base + timedelta(seconds=5))
        self.assertEqual(len(snapshot_calls), 1)
        self.assertEqual(self.jobs.get(running.id).status, JobStatus.RUNNING)

        # Second fresh authoritative check (>= 15s later) confirms absence -> CANCELLED.
        self.control._recover_stale_jobs(now=base + timedelta(seconds=16))
        self.assertEqual(len(snapshot_calls), 2)
        cancelled = self.jobs.get(running.id)
        self.assertEqual(cancelled.status, JobStatus.CANCELLED)
        self.assertEqual(cancelled.error["code"], "WORKER_JOB_NOT_ACTIVE")
        self.assertTrue(cancelled.progress["worker_confirmed_absent"])
        self.assertEqual(cancelled.progress["worker_boot_id"], "boot-after-restart")
        self.assertIn(
            "worker_job_absent",
            [event.event_type for event in self.jobs.events(running.id)],
        )

    def test_active_or_outbox_job_on_live_worker_is_never_cancelled_by_absence(self):
        base = utc_now()
        live_job = self._create_stale_running_job("live-slow-job", now=base, age_seconds=700)
        flushing_job = self._create_stale_running_job("flushing-outbox-job", now=base, age_seconds=700)
        self.dispatcher.active_jobs_snapshot = lambda _worker: {
            "authoritative": True,
            "boot_id": "boot-same",
            "started_at": (base - timedelta(hours=2)).isoformat(),
            "active_job_ids": [live_job.id],
            "pending_outbox_job_ids": [flushing_job.id],
        }

        self.control._recover_stale_jobs(now=base)
        self.control._recover_stale_jobs(now=base + timedelta(seconds=30))

        self.assertEqual(self.jobs.get(live_job.id).status, JobStatus.RUNNING)
        self.assertEqual(self.jobs.get(flushing_job.id).status, JobStatus.RUNNING)

    def test_unreachable_or_legacy_worker_never_cancels_by_absence(self):
        base = utc_now()
        job = self._create_stale_running_job("offline-worker-job", now=base, age_seconds=120)

        def fail_snapshot(_worker):
            raise TimeoutError("worker unreachable")

        self.dispatcher.active_jobs_snapshot = fail_snapshot
        self.control._recover_stale_jobs(now=base)
        self.control._recover_stale_jobs(now=base + timedelta(seconds=30))
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)

        # Older worker returning 404 (None) also never cancels.
        self.dispatcher.active_jobs_snapshot = lambda _worker: None
        self.control._recover_stale_jobs(now=base + timedelta(seconds=60))
        self.control._recover_stale_jobs(now=base + timedelta(seconds=90))
        self.assertEqual(self.jobs.get(job.id).status, JobStatus.RUNNING)

    def test_worker_paused_job_absent_is_cancelled_while_queued_paused_is_preserved(self):
        base = utc_now()
        stale_at = base - timedelta(seconds=90)
        worker_paused = Job(
            id="paused-on-worker-1",
            kind="tts",
            profile="default",
            actor_user_id=self.actor.telegram_user_id,
            worker="local",
            status=JobStatus.PAUSED,
            payload={},
            progress={"pause_kind": "worker", "phase": "synthesizing"},
            created_at=stale_at,
            updated_at=stale_at,
        )
        queued_paused = Job(
            id="paused-in-queue-1",
            kind="tts",
            profile="default",
            actor_user_id=self.actor.telegram_user_id,
            worker="local",
            status=JobStatus.PAUSED,
            payload={},
            progress={"pause_kind": "queued", "phase": "queued"},
            created_at=stale_at,
            updated_at=stale_at,
        )
        self.jobs.create_with_private_values(worker_paused, {})
        self.jobs.create_with_private_values(queued_paused, {})
        self.dispatcher.active_jobs_snapshot = lambda _worker: {
            "authoritative": True,
            "boot_id": "boot-fresh",
            "started_at": base.isoformat(),
            "active_job_ids": [],
            "pending_outbox_job_ids": [],
        }

        self.control._recover_stale_jobs(now=base)
        self.assertEqual(self.jobs.get(worker_paused.id).status, JobStatus.PAUSED)
        self.control._recover_stale_jobs(now=base + timedelta(seconds=16))

        self.assertEqual(self.jobs.get(worker_paused.id).status, JobStatus.CANCELLED)
        self.assertEqual(self.jobs.get(worker_paused.id).error["code"], "WORKER_JOB_NOT_ACTIVE")
        self.assertEqual(self.jobs.get(queued_paused.id).status, JobStatus.PAUSED)

    def test_worker_outbox_replay_matches_after_terminal_compaction(self):
        job = self.control.submit_job(
            self.actor, "utility", {"utility": "extract", "folders": ["/workspace/a"]}
        )
        running = self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=job.progress_sequence + 1,
                status=JobStatus.RUNNING,
                event_type="started",
            )
        )
        raw_result = {
            "value": {
                "utility": "extract",
                "outcome": "succeeded",
                "succeeded": ["/workspace/a"],
                "details": [{"folder": "/workspace/a", "archive_results": [{"name": "ok.7z", "status": "succeeded"}]}],
                "summary": {"archives_succeeded": 1, "archives_failed": 0, "failed_archives": []},
                "archive_results": [{"name": "ok.7z", "status": "succeeded"}],
            }
        }
        terminal_seq = running.progress_sequence + 1
        terminal_event = JobEvent(
            job_id=job.id,
            sequence=terminal_seq,
            status=JobStatus.SUCCEEDED,
            event_type="completed",
            result=raw_result,
        )
        done, inserted = self.control.append_worker_event_result(terminal_event)
        self.assertTrue(inserted)
        self.assertNotIn("archive_results", done.result["value"])

        replayed, replay_inserted = self.control.append_worker_event_result(terminal_event)
        self.assertFalse(replay_inserted)
        self.assertEqual(replayed.status, JobStatus.SUCCEEDED)


if __name__ == "__main__":
    unittest.main()
