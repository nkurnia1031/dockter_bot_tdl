import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from tme3bot.application.job_scheduler import build_execution_plan
from tme3bot.domain.models import DomainError
from tme3bot.rclone import RcloneError, RcloneRunner
from tme3bot.tdl import TDLTransferStalledError
from tme3bot.worker.command_store import WorkerCommandStore
from tme3bot.worker.executor import WorkerJobExecutor
from tme3bot.worker.executor_storage import StorageExecutorMixin


class _UploadMetrics:
    def __init__(self, parallel=False):
        self.lock = threading.Lock()
        self.barrier = threading.Barrier(2) if parallel else None
        self.active = {}
        self.maximum = {}
        self.total_active = 0
        self.maximum_total = 0
        self.next_message_id = 100
        self.upload_order = []
        self.workspace = None
        self.workspace_files_at_upload = []


class _UploadNoProgressTimeout(TDLTransferStalledError):
    def __init__(self, transferred_bytes=0):
        super().__init__([], -15, "", "", 60, transferred_bytes)


class _UploadClient:
    def __init__(self, profile, metrics, behavior=None):
        self.profile = profile
        self.metrics = metrics
        self.behavior = behavior or {}
        self.stall_timeout_seconds = 0
        self.uploads = []
        self.captions = {}
        self.export_messages = []
        self.export_calls = []

    def upload(self, path, _target, _caption, *, status_callback=None, **_kwargs):
        path = Path(path)
        self.uploads.append(path.name)
        self.captions[path.name] = _caption
        action = self.behavior.get((self.profile, path.name), self.behavior.get(path.name))
        if action == "pre_send_failure":
            raise RuntimeError("failure before tdl starts upload")
        if action == "denied":
            raise RuntimeError("CHAT_WRITE_FORBIDDEN")
        if action in {"stall_no_progress", "stall_after_progress", "stall_after_progress_found"}:
            if status_callback:
                status_callback("uploading")
            with self.metrics.lock:
                self.metrics.upload_order.append((self.profile, path.name))
            transferred_bytes = 0 if action == "stall_no_progress" else 128
            if action == "stall_after_progress_found":
                self.export_messages.append({
                    "id": self.metrics.next_message_id,
                    "date": time.time(),
                    "file_name": path.name,
                    "caption": _caption,
                })
                self.metrics.next_message_id += 1
            raise _UploadNoProgressTimeout(transferred_bytes)
        if status_callback:
            status_callback("uploading")
        with self.metrics.lock:
            if self.metrics.workspace is not None:
                current_files = {
                    item.relative_to(self.metrics.workspace).as_posix()
                    for item in self.metrics.workspace.rglob("*")
                    if item.is_file()
                }
                self.metrics.workspace_files_at_upload.append(
                    (self.profile, path.name, current_files)
                )
            self.metrics.active[self.profile] = self.metrics.active.get(self.profile, 0) + 1
            self.metrics.maximum[self.profile] = max(
                self.metrics.maximum.get(self.profile, 0),
                self.metrics.active[self.profile],
            )
            self.metrics.total_active += 1
            self.metrics.maximum_total = max(
                self.metrics.maximum_total, self.metrics.total_active
            )
            self.metrics.upload_order.append((self.profile, path.name))
            message_id = self.metrics.next_message_id
            self.metrics.next_message_id += 1
        try:
            if self.metrics.barrier is not None:
                self.metrics.barrier.wait(timeout=3)
            if action == "ambiguous_failure":
                raise RuntimeError("connection lost after upload started")
            time.sleep(0.02)
            if action != "no_verify":
                self.export_messages.append({
                    "id": message_id,
                    "date": time.time(),
                    "file_name": path.name,
                    "caption": _caption,
                })
            if status_callback:
                status_callback("uploaded")
            return SimpleNamespace(message_id=message_id)
        finally:
            with self.metrics.lock:
                self.metrics.active[self.profile] -= 1
                self.metrics.total_active -= 1

    def export_messages_by_time(self, target, start, end, export_path, *, with_content=True):
        self.export_calls.append((target, start, end, with_content, Path(export_path).name))
        if self.behavior.get("reconcile_export") == "failure":
            raise RuntimeError("private runner failure detail")
        return SimpleNamespace(messages=self.export_messages)


class _FakeRcloneRunner:
    behavior = {}
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.transfer_callback = kwargs.get("transfer_callback")
        self.copies = []
        self.verifications = []
        self.copy_file_lists = []
        self.instances.append(self)

    _remote_path = staticmethod(RcloneRunner._remote_path)

    def copy_folder(
        self, source, _destination, _config, *, files_from0, expected_paths, **kwargs
    ):
        files = list(expected_paths)
        self.copy_file_lists.append(Path(files_from0).read_bytes().split(b"\0")[:-1])
        self.copies.extend(files)
        if self.behavior.get("definite_failure"):
            raise RcloneError("simulated rclone startup failure", code="RCLONE_RUNTIME_UNAVAILABLE")
        copied = set(self.behavior.get("copied_paths", set(files)))
        copied.difference_update(self.behavior.get("existing", set()))
        completed_paths = kwargs.get("completed_paths")
        if isinstance(completed_paths, set):
            completed_paths.update(copied)
        transfer_callback = self.transfer_callback
        if transfer_callback is not None:
            completed_bytes = 0
            transfers_complete = 0
            for relative in files:
                if relative not in copied:
                    continue
                size = (Path(source) / relative).stat().st_size
                transfer_callback({
                    "name": Path(relative).name,
                    "bytes_current": size // 2,
                    "bytes_total": size,
                    "speed_bps": 100,
                    "eta_seconds": 2,
                    "percent": 50,
                    "batch_bytes_current": completed_bytes + size // 2,
                    "batch_speed_bps": 100,
                    "batch_eta_seconds": 2,
                    "batch_transfers_complete": transfers_complete,
                    "index": 1,
                    "total": 1,
                })
                completed_bytes += size
                transfers_complete += 1
                transfer_callback({
                    "name": Path(relative).name,
                    "bytes_current": size,
                    "bytes_total": size,
                    "speed_bps": 100,
                    "eta_seconds": 0,
                    "percent": 100,
                    "batch_bytes_current": completed_bytes,
                    "batch_speed_bps": 100,
                    "batch_eta_seconds": 0,
                    "batch_transfers_complete": transfers_complete,
                    "index": 1,
                    "total": 1,
                })
        mutate = self.behavior.get("mutate")
        if mutate:
            Path(mutate).write_text("changed during upload", encoding="utf-8")
        if self.behavior.get("ambiguous"):
            raise RuntimeError("simulated timeout after transfer started")
        if self.behavior.get("rate_limited"):
            raise RcloneError("simulated Google Drive HTTP 429", code="RCLONE_RATE_LIMITED")
        return copied

    def verify_folder_files(
        self, _source, _destination, _config, *, expected_paths, **kwargs
    ):
        del kwargs
        files = list(expected_paths)
        self.verifications.extend(files)
        if not self.behavior.get("verified", True):
            return {
                "complete": False, "verified": [], "missing": [], "different": [],
                "errors": [], "reason_code": "RCLONE_VERIFY_UNAVAILABLE",
            }
        missing = set(self.behavior.get("missing_paths", set()))
        different = set(self.behavior.get("different_paths", set()))
        verified = set(files) - missing - different
        return {
            "complete": not missing and not different,
            "verified": sorted(verified),
            "missing": sorted(missing),
            "different": sorted(different),
            "errors": [],
            "reason_code": "RCLONE_SIZE_MISMATCH" if missing or different else "",
        }


class _BatchUploader(StorageExecutorMixin):
    def __init__(self, workspace, command_store, *, parallel=False, behavior=None):
        self.workspace = workspace
        self.command_store = command_store
        self._lock = threading.RLock()
        self._cancel_requested = set()
        self.events = []
        self.metrics = _UploadMetrics(parallel=parallel)
        self.metrics.workspace = workspace
        self.session_fingerprints = {"default": "a" * 64, "archive": "b" * 64}
        self.config = SimpleNamespace(
            utility_workspace_root=workspace.parent,
            profile_root=workspace.parent,
            rclone_config_path=str(workspace.parent / "rclone.conf"),
        )
        self.runtimes = {}
        for profile, message_id in (("default", 10), ("archive", 20)):
            client = _UploadClient(profile, self.metrics, behavior)
            self.runtimes[profile] = SimpleNamespace(
                config=SimpleNamespace(
                    storage_channel_ref="-100123",
                    storage_channel_id=1000 + message_id,
                ),
                upload_tdl_client=client,
                export_tdl_client=client,
                export_operation_lock=threading.RLock(),
                upload_operation_lock=threading.RLock(),
            )
        self.profile_manager = SimpleNamespace(
            list_profiles=lambda: list(self.runtimes),
            runtime=lambda profile: self.runtimes[profile],
        )
        self.publisher = SimpleNamespace(
            emit=lambda *args, **kwargs: self.events.append((args, kwargs))
        )
        self._rclone_runners = {}

    @staticmethod
    def _quick_workspace(config):
        return Path(config.utility_workspace_root)

    @staticmethod
    def _command_callback(*, profile=None, runtime=None):
        del profile, runtime
        return None

    def available_storage_profiles(self):
        return list(self.runtimes)

    def available_storage_session_fingerprints(self, profiles=None):
        selected = profiles if profiles is not None else self.available_storage_profiles()
        return {
            profile: self.session_fingerprints[profile]
            for profile in selected
            if profile in self.session_fingerprints
        }

    def _workspace_path(self, raw):
        return Path(raw)

    @staticmethod
    @contextmanager
    def _capture_tdl_output(_client, **_kwargs):
        yield

    @staticmethod
    @contextmanager
    def _capture_tdl_progress(_client, _callback):
        yield

    def _append_job_log(self, _message):
        return None

    def command(self, workspace, command_id="storage-command"):
        envelope = {
            "command_id": command_id,
            "operation_id": "storage-operation",
            "job_id": "storage-job",
            "attempt": 1,
            "dispatch_token": "dispatch-token",
            "execution_plan": {"resource_keys": ["worker:local:kind:storage_upload"]},
            "job": {
                "kind": "storage_upload",
                "profile": "default",
                "actor_user_id": 42,
                "worker": "local",
                "payload": {},
            },
        }
        self.command_store.accept(envelope)
        self.command_store.set_status(command_id, "running", only_from=("accepted",))
        return {
            "job_id": "storage-job",
            "command_id": command_id,
            "kind": "storage_upload",
            "profile": "default",
            "payload": {
                "batch_id": "batch-1",
                "folder_path": str(workspace),
                "destination_folder_id": "folder-1",
                "destination_folder_path": "",
                "owner_user_id": 42,
                "owner_profile": "default",
                "keywords": "",
                "preserve_structure": False,
                "root_files_only": False,
                "allowed_names": [],
                "photo_names": [],
                "rclone_upload": False,
                "tdl_access_target": "-100123",
                "_tdl_sender_profiles": ["default", "archive"],
                "_tdl_sender_session_fingerprints": dict(self.session_fingerprints),
            },
        }


class StorageUploadBatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "source"
        self.workspace.mkdir()
        self.store = WorkerCommandStore(self.root / "worker.sqlite3")
        self.reconcile_scenario = 0

    def tearDown(self):
        self.temp.cleanup()

    def _add_files(self, *names):
        for name in names:
            (self.workspace / name).write_text(f"body:{name}", encoding="utf-8")

    def _rclone_command(self, uploader, *, transfer_mode="copy", target="nested"):
        command = uploader.command(self.workspace)
        command["payload"].update({
            "provider": "rclone", "rclone_destination": "remote:backup",
            "rclone_path": target, "transfer_mode": transfer_mode,
            "move_confirmed": transfer_mode == "move",
            "preserve_structure": True,
        })
        return command

    def test_rclone_upload_skips_existing_target_and_continues_without_overwriting(self):
        self._add_files("conflict.bin", "success.bin")
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {"existing": {"conflict.bin"}}
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader)
        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            result = uploader._storage_upload(command)
        self.assertEqual(result["provider"], "rclone")
        self.assertEqual(result["succeeded"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["items"][0]["status"], "skipped")
        self.assertEqual(result["items"][0]["upload_status"], "skipped")
        self.assertEqual(result["items"][0]["reason_code"], "STORAGE_TARGET_EXISTS")
        self.assertEqual(result["failed"], [])
        self.assertEqual(
            _FakeRcloneRunner.instances[0].copies,
            ["conflict.bin", "success.bin"],
        )
        persisted = {item["path"]: item for item in self.store.storage_upload_items("storage-command")}
        self.assertEqual(persisted["conflict.bin"]["status"], "skipped")
        self.assertEqual(persisted["success.bin"]["status"], "succeeded")

    def test_rclone_upload_preserves_colon_and_backslash_in_filename(self):
        file_name = r"colon:name\part.bin"
        self._add_files(file_name)
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {}
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader)

        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            result = uploader._storage_upload(command)

        self.assertEqual(result["items"][0]["path"], file_name)
        self.assertEqual(result["items"][0]["target_path"], "nested/" + file_name)
        self.assertEqual(_FakeRcloneRunner.instances[0].copies, [file_name])
        self.assertEqual(_FakeRcloneRunner.instances[0].verifications, [file_name])

    def test_rclone_move_keeps_source_when_target_already_exists(self):
        self._add_files("already-there.bin", "new.bin")
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {
            "existing": {"already-there.bin"},
            "different_paths": {"already-there.bin"},
        }
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader, transfer_mode="move")

        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            result = uploader._storage_upload(command)

        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(
            _FakeRcloneRunner.instances[0].copies,
            ["already-there.bin", "new.bin"],
        )
        self.assertTrue((self.workspace / "already-there.bin").exists())
        skipped = next(item for item in result["items"] if item["name"] == "already-there.bin")
        self.assertEqual(skipped["cleanup_status"], "retained_existing_target")
        persisted = {item["path"]: item for item in self.store.storage_upload_items("storage-command")}
        self.assertEqual(persisted["already-there.bin"]["status"], "skipped")

    def test_rclone_move_deletes_source_when_ignore_existing_skips_verified_target(self):
        self._add_files("raced.bin")
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {
            "copied_paths": set(),
            "verified": True,
        }
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader, transfer_mode="move")

        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            result = uploader._storage_upload(command)

        item = result["items"][0]
        self.assertEqual(item["status"], "skipped")
        self.assertEqual(item["reason_code"], "STORAGE_TARGET_EXISTS")
        self.assertTrue(item["verified_name_size"])
        self.assertEqual(item["cleanup_status"], "deleted")
        self.assertFalse((self.workspace / "raced.bin").exists())

    def test_move_skip_retains_replacement_during_telegram_preflight(self):
        for durable in (False, True):
            with self.subTest(durable=durable):
                path = self.workspace / "a.bin"
                path.write_bytes(b"old")
                store = WorkerCommandStore(self.root / f"move-{durable}.sqlite3")
                uploader = _BatchUploader(self.workspace, store)
                command = uploader.command(self.workspace)
                if not durable:
                    command.pop("command_id", None)
                command["payload"].update(transfer_mode="move", _telegram_target_inventory={
                    "complete": True,
                    "items": [{"relative_path": "a.bin", "name": "a.bin", "kind": "file", "size": 3}],
                })
                plan = uploader._plan_telegram_upload_preflight

                def replace_after_plan(**kwargs):
                    decisions = plan(**kwargs)
                    replacement = self.workspace / "new.bin"
                    replacement.write_bytes(b"new")
                    replacement.replace(path)
                    return decisions

                uploader._plan_telegram_upload_preflight = replace_after_plan
                result = uploader._storage_upload(command)
                self.assertEqual(result["skipped"], 1)
                self.assertEqual(path.read_bytes(), b"new")

    def test_telegram_upload_skips_only_the_existing_file_in_the_same_folder(self):
        for relative in ("nested/already.bin", "nested/new.bin", "other/other.txt"):
            path = self.workspace / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"body:{relative}", encoding="utf-8")
        uploader = _BatchUploader(self.workspace, self.store)
        command = uploader.command(self.workspace)
        command["payload"].update({
            "destination_folder_path": "destination",
            "preserve_structure": True,
            "transfer_mode": "move",
            "_existing_storage_target_paths": ["nested/already.bin"],
        })

        result = uploader._storage_upload(command)

        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual(result["skipped"], 1)
        uploaded_names = [
            name
            for runtime in uploader.runtimes.values()
            for name in runtime.upload_tdl_client.uploads
        ]
        self.assertCountEqual(uploaded_names, ["new.bin", "other.txt"])
        skipped = next(item for item in result["items"] if item["path"] == "nested/already.bin")
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual(skipped["reason_code"], "STORAGE_TARGET_EXISTS")
        self.assertEqual(skipped["cleanup_status"], "retained_existing_target")
        self.assertTrue((self.workspace / "nested/already.bin").exists())
        self.assertFalse((self.workspace / "nested/new.bin").exists())
        persisted = {
            item["path"]: item
            for item in self.store.storage_upload_items("storage-command")
        }
        self.assertEqual(persisted["nested/already.bin"]["status"], "skipped")
        self.assertEqual(persisted["nested/new.bin"]["profile"], "default")
        self.assertEqual(persisted["other/other.txt"]["profile"], "archive")

    def test_telegram_upload_skips_duplicate_target_paths_within_flattened_batch(self):
        for relative in ("a/same.txt", "b/same.txt", "b/other.txt"):
            path = self.workspace / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"body:{relative}", encoding="utf-8")
        uploader = _BatchUploader(self.workspace, self.store)
        command = uploader.command(self.workspace)
        command["payload"]["preserve_structure"] = False

        result = uploader._storage_upload(command)

        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual(result["skipped"], 1)
        same_target = [item for item in result["items"] if item["name"] == "same.txt"]
        self.assertEqual([item["status"] for item in same_target].count("succeeded"), 1)
        self.assertEqual([item["status"] for item in same_target].count("skipped"), 1)

    def test_legacy_telegram_upload_skips_existing_target_and_continues(self):
        self._add_files("already-there.bin", "new.bin")
        uploader = _BatchUploader(self.workspace, self.store)
        command = uploader.command(self.workspace)
        command.pop("command_id")
        command["payload"].update({
            "_existing_storage_target_paths": ["already-there.bin"],
        })

        result = uploader._storage_upload(command)

        self.assertEqual(result["succeeded"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertTrue((self.workspace / "already-there.bin").exists())
        self.assertTrue((self.workspace / "new.bin").exists())
        skipped = result["skipped_items"][0]
        self.assertEqual(skipped["reason_code"], "STORAGE_TARGET_EXISTS")
        self.assertEqual(skipped["cleanup_status"], "not_requested")

    def test_telegram_upload_without_tdl_telemetry_is_reported_as_indeterminate(self):
        self._add_files("large.bin")
        uploader = _BatchUploader(self.workspace, self.store)
        real_reporter = __import__(
            "tme3bot.progress_reporter", fromlist=["ProgressReporter"]
        ).ProgressReporter

        def unthrottled_reporter(publisher, job_id):
            return real_reporter(publisher, job_id, min_interval_seconds=0)

        with patch(
            "tme3bot.worker.executor_storage.ProgressReporter",
            side_effect=unthrottled_reporter,
        ):
            uploader._storage_upload(uploader.command(self.workspace))

        snapshots = [
            kwargs["progress"]
            for args, kwargs in uploader.events
            if len(args) > 2 and args[2] == "progress.snapshot"
        ]
        active = next(snapshot for snapshot in snapshots if snapshot.get("active_items"))
        self.assertTrue(active["indeterminate"])
        self.assertTrue(active["active_items"][0]["indeterminate"])
        self.assertNotIn("percent", active["active_items"][0])

    def test_telegram_upload_uses_worker_upload_timeout_override(self):
        self._add_files("large.bin")
        uploader = _BatchUploader(self.workspace, self.store)
        uploader.runtime_settings = SimpleNamespace(
            operational_settings=lambda: {"tdl_upload_stall_timeout_seconds": 2400}
        )

        uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(
            uploader.runtimes["default"].upload_tdl_client.stall_timeout_seconds,
            2400,
        )

    def test_telegram_batch_bytes_only_count_confirmed_uploads(self):
        self._add_files("a-confirmed.bin", "z-ambiguous.bin")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={"z-ambiguous.bin": "ambiguous_failure"},
        )
        real_reporter = __import__(
            "tme3bot.progress_reporter", fromlist=["ProgressReporter"]
        ).ProgressReporter

        def unthrottled_reporter(publisher, job_id):
            return real_reporter(publisher, job_id, min_interval_seconds=0)

        with patch(
            "tme3bot.worker.executor_storage.ProgressReporter",
            side_effect=unthrottled_reporter,
        ):
            result = uploader._storage_upload(uploader.command(self.workspace))

        snapshots = [
            kwargs["progress"]
            for args, kwargs in uploader.events
            if len(args) > 2 and args[2] == "progress.snapshot"
        ]
        final = snapshots[-1]
        confirmed_bytes = (self.workspace / "a-confirmed.bin").stat().st_size
        total_bytes = sum(path.stat().st_size for path in self.workspace.iterdir())
        self.assertEqual(result["outcome"], "partial_failure")
        self.assertEqual(final["overall"]["current"], 2)
        self.assertEqual(final["overall"]["bytes_current"], confirmed_bytes)
        self.assertAlmostEqual(
            final["overall"]["percent"], confirmed_bytes * 100 / total_bytes
        )

    def test_rclone_storage_upload_publishes_active_file_and_batch_transfer_metrics(self):
        self._add_files("one.bin", "two.bin")
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {}
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader)
        real_reporter = __import__("tme3bot.progress_reporter", fromlist=["ProgressReporter"]).ProgressReporter

        def unthrottled_reporter(publisher, job_id):
            return real_reporter(publisher, job_id, min_interval_seconds=0)

        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner), patch(
            "tme3bot.worker.executor_storage.ProgressReporter", side_effect=unthrottled_reporter
        ):
            uploader._storage_upload(command)

        progress = [
            values["progress"] for _args, values in uploader.events
            if values.get("progress", {}).get("message", "").startswith("Mengupload ")
        ]
        active = next(value for value in progress if value["item"].get("percent") == 50)
        self.assertEqual(active["item"]["name"], "one.bin")
        self.assertEqual(active["overall"]["files_total"], 2)
        self.assertEqual(active["overall"]["bytes_total"], 24)
        self.assertEqual(active["transfer"]["bytes_current"], 6)
        self.assertEqual(active["transfer"]["speed_bps"], 100)
        self.assertEqual(active["transfer"]["eta_seconds"], 2)
        completed = next(
            value for value in progress
            if value["item"].get("percent") == 100
            and value["item"].get("name") == "two.bin"
        )
        self.assertEqual(completed["overall"]["files_current"], 2)
        self.assertEqual(completed["overall"]["files_total"], 2)
        self.assertEqual(completed["overall"]["bytes_current"], 24)

    def test_rclone_move_checkpoints_success_before_deleting_unchanged_source(self):
        self._add_files("stable.bin", "changed.bin")
        changed = self.workspace / "changed.bin"
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {"mutate": str(changed), "verified": True}
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader, transfer_mode="move")
        cleanup_checkpoint = []
        original_cleanup = uploader._storage_move_cleanup

        def assert_durable_success_before_cleanup(path, root, identity):
            item = next(
                value for value in self.store.storage_upload_items("storage-command")
                if value["path"] == Path(path).relative_to(self.workspace).as_posix()
            )
            cleanup_checkpoint.append(item)
            self.assertEqual(item["status"], "succeeded")
            self.assertEqual(item["uploaded_item"]["cleanup_status"], "pending")
            return original_cleanup(path, root, identity)

        uploader._storage_move_cleanup = assert_durable_success_before_cleanup
        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            result = uploader._storage_upload(command)
        items = {item["name"]: item for item in result["items"]}
        self.assertFalse((self.workspace / "stable.bin").exists())
        self.assertEqual(items["stable.bin"]["cleanup_status"], "deleted")
        self.assertTrue(changed.exists())
        self.assertEqual(items["changed.bin"]["cleanup_status"], "skipped_source_changed")
        self.assertEqual(len(cleanup_checkpoint), 2)
        self.assertTrue(all(item["verification_method"] == "name_size" for item in result["items"]))

    def test_rclone_move_recovers_checkpoint_when_process_stops_after_source_delete(self):
        self._add_files("deleted-after-checkpoint.bin")
        source = self.workspace / "deleted-after-checkpoint.bin"
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader, transfer_mode="move")
        original_cleanup = uploader._storage_move_cleanup

        def delete_then_stop(path, root, identity):
            status = original_cleanup(path, root, identity)
            raise RuntimeError(f"simulated stop after cleanup: {status}")

        uploader._storage_move_cleanup = delete_then_stop
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {"verified": True}
        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            with self.assertRaisesRegex(RuntimeError, "simulated stop after cleanup"):
                uploader._storage_upload(command)

        checkpoint = self.store.storage_upload_items("storage-command")[0]
        self.assertEqual(checkpoint["status"], "succeeded")
        self.assertEqual(checkpoint["uploaded_item"]["cleanup_status"], "pending")
        self.assertFalse(source.exists())

        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            recovered = uploader.reconcile_rclone_storage_recovery(
                "storage-command", str(self.workspace), "remote:backup",
                self.store.storage_upload_items("storage-command"),
            )

        self.assertEqual(recovered[0]["status"], "succeeded")
        self.assertEqual(recovered[0]["uploaded_item"]["cleanup_status"], "deleted")
        self.assertEqual(_FakeRcloneRunner.instances[-1].verifications, [])

    def test_ambiguous_rclone_attempt_is_verified_without_automatic_resend(self):
        self._add_files("uncertain.bin")
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {"ambiguous": True, "verified": False}
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader, transfer_mode="move")
        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            first = uploader._storage_upload(command)
            second = uploader._storage_upload(command)
        self.assertEqual(first["items"][0]["status"], "needs_reconciliation")
        self.assertEqual(second["items"][0]["status"], "needs_reconciliation")
        self.assertEqual(sum(len(runner.copies) for runner in _FakeRcloneRunner.instances), 1)
        self.assertEqual(
            [name for runner in _FakeRcloneRunner.instances for name in runner.verifications],
            ["uncertain.bin", "uncertain.bin"],
        )
        self.assertTrue((self.workspace / "uncertain.bin").exists())

    def test_definite_rclone_start_failure_is_failed_without_cleanup(self):
        self._add_files("not_started.bin")
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {"definite_failure": True}
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader, transfer_mode="move")
        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            result = uploader._storage_upload(command)
        item = result["items"][0]
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["error_code"], "RCLONE_RUNTIME_UNAVAILABLE")
        self.assertEqual(item["cleanup_status"], "retained_upload_failed")
        self.assertEqual(_FakeRcloneRunner.instances[0].verifications, [])
        self.assertTrue((self.workspace / "not_started.bin").exists())

    def test_rclone_rate_limited_batch_preserves_rate_limit_code_for_missing_files_and_keeps_sources(self):
        self._add_files("ok.bin", "throttled.bin", "prior_ambiguous.bin")
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader, transfer_mode="move")
        prior_path = self.workspace / "prior_ambiguous.bin"
        self.store.record_storage_upload_item(
            "storage-command",
            "prior_ambiguous.bin",
            file_name="prior_ambiguous.bin",
            status="needs_reconciliation",
            attempt=1,
            result_item={
                "path": "prior_ambiguous.bin",
                "name": "prior_ambiguous.bin",
                "provider": "rclone",
                "target_path": "nested/prior_ambiguous.bin",
                "status": "needs_reconciliation",
                "upload_status": "needs_reconciliation",
                "cleanup_status": "retained_ambiguous",
                "source_identity": uploader._storage_source_identity(prior_path),
                "transfer_mode": "move",
                "rclone_path": "nested",
                "preserve_structure": True,
                "target_relative": "prior_ambiguous.bin",
            },
        )
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {
            "copied_paths": {"ok.bin"},
            "rate_limited": True,
            "missing_paths": {"throttled.bin", "prior_ambiguous.bin"},
        }
        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            result = uploader._storage_upload(command)
        by_name = {item["name"]: item for item in result["items"]}
        self.assertEqual(by_name["ok.bin"]["status"], "succeeded")
        self.assertFalse((self.workspace / "ok.bin").exists())

        failed = by_name["throttled.bin"]
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(failed["retryable"])
        self.assertEqual(failed["error_code"], "RCLONE_RATE_LIMITED")
        self.assertEqual(failed["reason_code"], "RCLONE_UPLOAD_NOT_PRESENT")
        self.assertEqual(failed["cleanup_status"], "retained_upload_failed")
        self.assertTrue((self.workspace / "throttled.bin").exists())

        prior = by_name["prior_ambiguous.bin"]
        self.assertEqual(prior["status"], "failed")
        self.assertTrue(prior["retryable"])
        self.assertEqual(prior["error_code"], "RCLONE_UPLOAD_NOT_PRESENT")
        self.assertEqual(prior["cleanup_status"], "retained_upload_failed")
        self.assertTrue(prior_path.exists())

    def test_rclone_restart_recovery_verifies_checkpoint_without_resending(self):
        self._add_files("recovered.bin")
        source = self.workspace / "recovered.bin"
        uploader = _BatchUploader(self.workspace, self.store)
        command = self._rclone_command(uploader, transfer_mode="move")
        identity = uploader._storage_source_identity(source)
        self.store.record_storage_upload_item(
            "storage-command", "recovered.bin", file_name="recovered.bin",
            status="needs_reconciliation", attempt=1,
            result_item={
                "path": "recovered.bin", "name": "recovered.bin", "provider": "rclone",
                "target_path": "nested/recovered.bin", "status": "needs_reconciliation",
                "upload_status": "needs_reconciliation", "cleanup_status": "retained_ambiguous",
                "source_identity": identity, "transfer_mode": "move",
                "rclone_path": "nested", "preserve_structure": True,
                "target_relative": "recovered.bin",
            },
        )
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {"verified": True}
        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            items = uploader.reconcile_rclone_storage_recovery(
                "storage-command", str(self.workspace), "remote:backup",
                self.store.storage_upload_items("storage-command"),
            )
        self.assertEqual(items[0]["status"], "succeeded")
        self.assertEqual(items[0]["uploaded_item"]["cleanup_status"], "retained_unconfirmed")
        self.assertTrue(source.exists())
        self.assertEqual(_FakeRcloneRunner.instances[0].copies, [])
        self.assertEqual(_FakeRcloneRunner.instances[0].verifications, ["recovered.bin"])

    def test_rclone_restart_recovery_marks_proven_missing_target_retryable(self):
        self._add_files("missing-after-restart.bin")
        source = self.workspace / "missing-after-restart.bin"
        uploader = _BatchUploader(self.workspace, self.store)
        self._rclone_command(uploader, transfer_mode="move")
        identity = uploader._storage_source_identity(source)
        self.store.record_storage_upload_item(
            "storage-command", "missing-after-restart.bin", file_name=source.name,
            status="needs_reconciliation", attempt=2,
            result_item={
                "path": source.name, "name": source.name, "provider": "rclone",
                "target_path": f"nested/{source.name}", "status": "needs_reconciliation",
                "upload_status": "needs_reconciliation", "cleanup_status": "retained_ambiguous",
                "source_identity": identity, "transfer_mode": "move",
                "rclone_path": "nested", "preserve_structure": True,
            },
        )
        _FakeRcloneRunner.instances = []
        _FakeRcloneRunner.behavior = {"missing_paths": {source.name}}

        with patch("tme3bot.worker.executor_storage.RcloneRunner", _FakeRcloneRunner):
            items = uploader.reconcile_rclone_storage_recovery(
                "storage-command", str(self.workspace), "remote:backup",
                self.store.storage_upload_items("storage-command"),
            )

        item = items[0]
        self.assertEqual(item["status"], "failed")
        self.assertTrue(item["retryable"])
        self.assertEqual(item["error_code"], "RCLONE_UPLOAD_NOT_PRESENT")
        self.assertEqual(item["uploaded_item"]["cleanup_status"], "retained_upload_failed")
        self.assertTrue(source.exists())

    def test_rclone_worker_admission_does_not_require_tdl_upload_profile(self):
        executor = object.__new__(WorkerJobExecutor)
        executor._require_local_job_session({
            "kind": "storage_upload", "profile": "default",
            "payload": {"provider": "rclone"},
        })
        plan = build_execution_plan(
            "storage_upload", "default", "remote-1", {"provider": "rclone"}
        )
        self.assertEqual(
            plan.resource_keys,
            frozenset({"worker:remote-1:rclone:storage"}),
        )

    def test_telegram_storage_batches_share_tdl_lane_without_reserving_export_or_download(self):
        sender_profiles = ["default", "archive"]
        first = build_execution_plan(
            "storage_upload", "default", "local",
            {"_tdl_sender_profiles": sender_profiles, "priority": "next"},
        )
        second = build_execution_plan(
            "storage_upload", "archive", "local",
            {"_tdl_sender_profiles": sender_profiles},
        )
        export = build_execution_plan("export", "default", "local", {})
        download = build_execution_plan("download", "default", "local", {})

        self.assertTrue(first.resource_keys & second.resource_keys)
        self.assertFalse(first.resource_keys & export.resource_keys)
        self.assertFalse(first.resource_keys & download.resource_keys)
        self.assertEqual(first.lane, "tdl-storage")
        self.assertEqual(first.priority, 100)
        self.assertEqual(second.priority, 100)

    def test_copy_uploads_to_different_clouds_share_folder_but_move_is_exclusive(self):
        telegram_copy = build_execution_plan(
            "storage_upload", "default", "local",
            {"provider": "telegram", "folder_path": "/workspace/shared", "transfer_mode": "copy"},
        )
        rclone_copy = build_execution_plan(
            "storage_upload", "default", "local",
            {"provider": "rclone", "folder_path": "/workspace/shared", "transfer_mode": "copy"},
        )
        rclone_move = build_execution_plan(
            "storage_upload", "default", "local",
            {"provider": "rclone", "folder_path": "/workspace/shared", "transfer_mode": "move"},
        )
        workspace = "worker:local:workspace:/workspace/shared"

        self.assertIn("shared:" + workspace, telegram_copy.resource_keys)
        self.assertIn("shared:" + workspace, rclone_copy.resource_keys)
        self.assertIn("exclusive:" + workspace, rclone_move.resource_keys)
        self.assertIn("worker:local:tdl:storage", telegram_copy.resource_keys)
        self.assertIn("worker:local:rclone:storage", rclone_copy.resource_keys)
        self.assertNotIn("worker:local:kind:storage_upload", telegram_copy.resource_keys)
        self.assertNotIn("worker:local:kind:storage_upload", rclone_copy.resource_keys)
        self.assertEqual(
            telegram_copy.resource_keys & rclone_copy.resource_keys,
            frozenset({"shared:" + workspace}),
        )

    def test_worker_fallback_plan_uses_provider_lane_and_transfer_mode_lock(self):
        executor = object.__new__(WorkerJobExecutor)
        executor.config = SimpleNamespace(backup_node_name="local")
        command = {
            "kind": "storage_upload", "profile": "default", "worker": "local",
            "payload": {
                "provider": "rclone", "folder_path": "/workspace/shared", "transfer_mode": "move",
            },
        }

        fallback_keys = executor._resource_keys_for_command(command)
        planned_keys = build_execution_plan(
            command["kind"], command["profile"], command["worker"], command["payload"]
        ).resource_keys

        self.assertEqual(fallback_keys, set(planned_keys))
        self.assertEqual(
            fallback_keys,
            {
                "worker:local:rclone:storage",
                "exclusive:worker:local:workspace:/workspace/shared",
            },
        )

    def test_worker_rclone_reconciliation_uses_matching_rclone_and_move_locks(self):
        executor = object.__new__(WorkerJobExecutor)
        executor.config = SimpleNamespace(backup_node_name="local")
        command = {
            "kind": "storage_reconcile", "profile": "default", "worker": "local",
            "payload": {
                "_storage_reconcile_provider": "rclone",
                "folder_path": "/workspace/shared",
                "transfer_mode": "move",
            },
        }

        actual = executor._resource_keys_for_command(command)
        expected = build_execution_plan(
            command["kind"], command["profile"], command["worker"], command["payload"]
        ).resource_keys
        self.assertEqual(actual, set(expected))
        self.assertEqual(
            actual,
            {
                "worker:local:kind:storage_reconcile",
                "worker:local:rclone:storage",
                "exclusive:worker:local:workspace:/workspace/shared",
            },
        )

    def test_rclone_management_jobs_share_storage_resource_lock_with_transfers(self):
        manage = build_execution_plan(
            "storage_rclone_manage", "default", "local",
            {"action": "copy", "sources": [{"path": "archive/a.zip"}]},
        )
        upload = build_execution_plan(
            "storage_upload", "default", "local", {"provider": "rclone"},
        )
        download = build_execution_plan(
            "storage_download", "default", "local", {"provider": "rclone"},
        )

        self.assertIn("worker:local:rclone:storage", manage.resource_keys)
        self.assertTrue(manage.resource_keys & upload.resource_keys)
        self.assertTrue(manage.resource_keys & download.resource_keys)
        self.assertEqual(manage.lane, "rclone-storage-manage")

    def test_storage_download_and_upload_share_workspace_path_locks(self):
        download = build_execution_plan(
            "storage_download", "default", "local",
            {"provider": "telegram", "destination_path": "/workspace/shared/downloads"},
        )
        upload = build_execution_plan(
            "storage_upload", "default", "local",
            {"provider": "telegram", "folder_path": "/workspace/shared"},
        )
        utility = build_execution_plan(
            "utility", "default", "local", {"folders": ["/workspace/shared"]},
        )
        sibling_upload = build_execution_plan(
            "storage_upload", "default", "local",
            {"provider": "telegram", "folder_path": "/workspace/other"},
        )

        self.assertIn("worker:local:workspace:/workspace/shared/downloads", download.resource_keys)
        self.assertIn("shared:worker:local:workspace:/workspace/shared", upload.resource_keys)
        self.assertTrue(download.resource_keys & utility.resource_keys)
        self.assertFalse(download.resource_keys & sibling_upload.resource_keys)

    def test_durable_batch_rotates_profiles_for_one_active_file_at_a_time(self):
        self._add_files("one.txt", "two.txt", "three.txt")
        uploader = _BatchUploader(self.workspace, self.store, parallel=False)

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["succeeded"], 3)
        self.assertEqual(uploader.metrics.maximum_total, 1)
        self.assertEqual(uploader.metrics.maximum, {"default": 1, "archive": 1})
        self.assertEqual(
            uploader.metrics.upload_order,
            [("default", "one.txt"), ("archive", "three.txt"), ("default", "two.txt")],
        )
        progress_snapshots = [
            kwargs.get("progress", {})
            for args, kwargs in uploader.events
            if len(args) > 2 and args[2] == "progress.snapshot"
        ]
        active_items = [snapshot.get("active_items") or [] for snapshot in progress_snapshots]
        self.assertTrue(active_items)
        self.assertLessEqual(max(map(len, active_items)), 1)
        active_pairs = {
            (item.get("profile"), item.get("name"))
            for items in active_items
            for item in items
        }
        self.assertEqual(
            active_pairs,
            set(uploader.metrics.upload_order),
        )
        items = self.store.storage_upload_items("storage-command")
        self.assertEqual([item["name"] for item in items], ["one.txt", "three.txt", "two.txt"])
        self.assertTrue(all(item["status"] == "succeeded" for item in items))
        self.assertTrue(all(len(item["attempts"]) == 1 for item in items))
        self.assertEqual(
            {item["name"]: item["profile"] for item in items},
            {"one.txt": "default", "three.txt": "archive", "two.txt": "default"},
        )

    def test_durable_upload_holds_sender_session_against_profile_deletion_between_files(self):
        self._add_files("one.txt", "two.txt")
        uploader = _BatchUploader(self.workspace, self.store, parallel=False)
        uploader.profile_manager.profile_operation_locks = lambda profile: (
            uploader.runtimes[profile].export_operation_lock,
            threading.RLock(),
        )
        uploader.profile_manager.profile_upload_operation_lock = lambda profile: (
            uploader.runtimes[profile].upload_operation_lock
        )
        first_file_succeeded = threading.Event()
        continue_upload = threading.Event()
        original_record = self.store.record_storage_upload_item

        def pause_after_first_success(command_id, relative_path, **kwargs):
            original_record(command_id, relative_path, **kwargs)
            if (
                relative_path == "one.txt"
                and kwargs.get("profile") == "archive"
                and kwargs.get("status") == "succeeded"
            ):
                first_file_succeeded.set()
                if not continue_upload.wait(timeout=3):
                    raise TimeoutError("test did not release the upload lane")

        self.store.record_storage_upload_item = pause_after_first_success
        result_holder = {}

        def run_upload():
            command = uploader.command(self.workspace)
            command["payload"]["_tdl_sender_profiles"] = ["archive"]
            result_holder["result"] = uploader._storage_upload(command)

        upload_thread = threading.Thread(target=run_upload, daemon=True)
        upload_thread.start()
        try:
            self.assertTrue(first_file_succeeded.wait(timeout=3))
            deleted_profiles = []
            executor = object.__new__(WorkerJobExecutor)
            executor.profile_manager = uploader.profile_manager
            executor.config = SimpleNamespace(default_profile="default")
            executor._profile_sessions = SimpleNamespace(
                delete_local_profile=lambda profile: (
                    deleted_profiles.append(profile) or {"deleted": True}
                )
            )
            executor.upload_lane_preparer = SimpleNamespace(
                reserve_profile_deletion=lambda _profile: True,
                release_profile_deletion=lambda *_args, **_kwargs: None,
            )
            with self.assertRaises(DomainError) as busy:
                executor.delete_local_profile("archive")
            self.assertEqual(busy.exception.code, "PROFILE_SESSION_BUSY")
            self.assertEqual(deleted_profiles, [])
        finally:
            continue_upload.set()
            upload_thread.join(timeout=5)

        self.assertFalse(upload_thread.is_alive())
        self.assertEqual(result_holder["result"]["outcome"], "succeeded")
        self.assertEqual(result_holder["result"]["succeeded"], 2)

    def test_durable_batch_falls_back_only_after_access_denial_and_removes_denied_sender(self):
        self._add_files("one.txt", "two.txt", "three.txt")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={("default", "one.txt"): "denied"},
        )

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(uploader.runtimes["default"].upload_tdl_client.uploads, ["one.txt"])
        self.assertEqual(
            uploader.runtimes["archive"].upload_tdl_client.uploads,
            ["one.txt", "three.txt", "two.txt"],
        )
        self.assertEqual(uploader.metrics.maximum_total, 1)
        items = {item["name"]: item for item in self.store.storage_upload_items("storage-command")}
        self.assertEqual(items["one.txt"]["profile"], "archive")
        self.assertEqual(items["two.txt"]["profile"], "archive")
        self.assertEqual(items["three.txt"]["profile"], "archive")

    def test_durable_upload_tries_next_profile_after_one_minute_without_byte_progress(self):
        self._add_files("slow.bin")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={("default", "slow.bin"): "stall_no_progress"},
        )

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "succeeded", result)
        self.assertEqual(
            uploader.metrics.upload_order,
            [("default", "slow.bin"), ("archive", "slow.bin")],
        )
        self.assertEqual(result["items"][0]["profile"], "archive")
        self.assertEqual(self.store.storage_upload_items("storage-command")[0]["status"], "succeeded")

    def test_durable_upload_fails_after_every_profile_stalls_without_bytes(self):
        self._add_files("slow.bin")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={
                ("default", "slow.bin"): "stall_no_progress",
                ("archive", "slow.bin"): "stall_no_progress",
            },
        )

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "failed", result)
        self.assertEqual(
            uploader.metrics.upload_order,
            [("default", "slow.bin"), ("archive", "slow.bin")],
        )
        self.assertEqual(result["items"][0]["status"], "failed")
        self.assertEqual(result["items"][0]["error_code"], "TDL_UPLOAD_NO_PROGRESS_ALL_PROFILES")
        persisted = self.store.storage_upload_items("storage-command")[0]
        self.assertEqual(persisted["status"], "failed")
        self.assertTrue(persisted["retryable"])

    def test_durable_upload_verifies_partial_stall_before_switching_profile(self):
        self._add_files("slow.bin")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={("default", "slow.bin"): "stall_after_progress"},
        )

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "succeeded", result)
        self.assertEqual(
            uploader.metrics.upload_order,
            [("default", "slow.bin"), ("archive", "slow.bin")],
        )
        self.assertEqual(result["items"][0]["profile"], "archive")
        self.assertEqual(len(uploader.runtimes["default"].upload_tdl_client.export_calls), 1)

    def test_durable_upload_accepts_partial_stall_when_export_finds_file(self):
        self._add_files("slow.bin")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={("default", "slow.bin"): "stall_after_progress_found"},
        )

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "succeeded", result)
        self.assertEqual(uploader.metrics.upload_order, [("default", "slow.bin")])
        self.assertEqual(result["items"][0]["profile"], "default")

    def test_durable_upload_stops_ambiguous_when_partial_export_fails(self):
        self._add_files("slow.bin")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={
                ("default", "slow.bin"): "stall_after_progress",
                "reconcile_export": "failure",
            },
        )

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "needs_reconciliation", result)
        self.assertEqual(uploader.metrics.upload_order, [("default", "slow.bin")])
        self.assertEqual(result["items"][0]["status"], "needs_reconciliation")

    def test_durable_telegram_move_removes_each_file_before_starting_the_next(self):
        self._add_files("one.txt", "two.txt")
        uploader = _BatchUploader(self.workspace, self.store)
        command = uploader.command(self.workspace)
        command["payload"].update({"transfer_mode": "move", "move_confirmed": True})

        result = uploader._storage_upload(command)

        self.assertEqual(result["outcome"], "succeeded")
        self.assertFalse((self.workspace / "one.txt").exists())
        self.assertFalse((self.workspace / "two.txt").exists())
        second_upload = next(
            observed
            for observed in uploader.metrics.workspace_files_at_upload
            if observed[1] == "two.txt"
        )
        self.assertNotIn("one.txt", second_upload[2])
        self.assertIn("two.txt", second_upload[2])

    def test_durable_batch_checkpoints_successful_files_through_callback(self):
        self._add_files("one.txt", "two.txt")
        uploader = _BatchUploader(self.workspace, self.store, parallel=False)
        checkpoints = []

        result = uploader._storage_upload(
            uploader.command(self.workspace),
            upload_item_callback=lambda items: checkpoints.append(
                [item["original_name"] for item in items]
            ),
        )

        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(len(checkpoints), 2)
        self.assertEqual(set(checkpoints[-1]), {"one.txt", "two.txt"})
        for previous, current in zip(checkpoints, checkpoints[1:]):
            self.assertTrue(set(previous).issubset(current))

    def test_telegram_upload_requires_export_match_and_never_retries_unverified_file(self):
        self._add_files("unmatched.zip")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={"unmatched.zip": "no_verify"},
        )

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["succeeded"], 0)
        self.assertEqual(result["outcome"], "needs_reconciliation")
        item = result["items"][0]
        self.assertEqual(item["status"], "needs_reconciliation")
        self.assertEqual(item["error_code"], "TELEGRAM_UPLOAD_NOT_FOUND")
        self.assertFalse(item["retryable"])
        self.assertEqual(
            [name for _profile, name in uploader.metrics.upload_order],
            ["unmatched.zip"],
        )
        persisted = self.store.storage_upload_items("storage-command")
        self.assertEqual(persisted[0]["status"], "needs_reconciliation")

    def test_batch_reports_partial_failure_and_marks_only_pre_send_failure_retryable(self):
        self._add_files("safe.txt", "ambiguous.txt", "success.txt")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={
                "safe.txt": "pre_send_failure",
                "ambiguous.txt": "ambiguous_failure",
            },
        )

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "partial_failure", result)
        self.assertEqual(result["succeeded"], 1)
        items = {item["name"]: item for item in result["items"]}
        self.assertEqual(items["safe.txt"]["status"], "failed")
        self.assertTrue(items["safe.txt"]["retryable"])
        self.assertEqual(items["ambiguous.txt"]["status"], "needs_reconciliation")
        self.assertFalse(items["ambiguous.txt"]["retryable"])
        self.assertEqual(
            [attempt for attempt in uploader.metrics.upload_order if attempt[1] == "ambiguous.txt"],
            [("default", "ambiguous.txt")],
        )
        self.assertEqual(items["success.txt"]["status"], "succeeded")
        persisted = {item["name"]: item for item in self.store.storage_upload_items("storage-command")}
        self.assertEqual(persisted["ambiguous.txt"]["status"], "needs_reconciliation")
        self.assertFalse(persisted["ambiguous.txt"]["retryable"])

    def test_all_failed_batch_reports_reconciliation_and_keeps_safe_retry_available(self):
        self._add_files("safe.txt", "ambiguous.txt")
        uploader = _BatchUploader(
            self.workspace,
            self.store,
            behavior={
                "safe.txt": "pre_send_failure",
                "ambiguous.txt": "ambiguous_failure",
            },
        )

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "needs_reconciliation")
        self.assertEqual(result["succeeded"], 0)
        self.assertTrue(result["retryable"])
        statuses = {item["name"]: item["status"] for item in result["items"]}
        self.assertEqual(statuses, {
            "ambiguous.txt": "needs_reconciliation",
            "safe.txt": "failed",
        })

    def test_changed_upload_session_does_not_block_a_real_upload_attempt(self):
        self._add_files("safe.txt")
        uploader = _BatchUploader(self.workspace, self.store)
        uploader.session_fingerprints["default"] = "c" * 64
        command = uploader.command(self.workspace)
        command["payload"]["_tdl_sender_profiles"] = ["default"]
        command["payload"]["_tdl_sender_session_fingerprints"] = {"default": "a" * 64}

        result = uploader._storage_upload(command)

        self.assertEqual(result["outcome"], "succeeded")
        self.assertFalse(result["items"][0]["retryable"])
        self.assertEqual(
            uploader.runtimes["default"].upload_tdl_client.uploads, ["safe.txt"]
        )

    def test_missing_verified_lane_keeps_every_file_safe_to_retry(self):
        self._add_files("one.txt", "two.txt")
        uploader = _BatchUploader(self.workspace, self.store)
        uploader.available_storage_profiles = lambda: []

        result = uploader._storage_upload(uploader.command(self.workspace))

        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["succeeded"], 2)
        self.assertTrue(all(not item["retryable"] for item in result["items"]))
        self.assertTrue(all(item["profile"] in {"default", "archive"} for item in result["items"]))

    def test_restart_reports_completed_and_pending_files_without_replaying_ambiguous_file(self):
        command_id = "recover-storage"
        self.store.accept({
            "command_id": command_id,
            "operation_id": "storage-operation",
            "job_id": "storage-job-recover",
            "attempt": 1,
            "dispatch_token": "dispatch-token",
            "event_sequence_start": 81,
            "execution_plan": {"resource_keys": ["worker:local:kind:storage_upload"]},
            "job": {
                "kind": "storage_upload",
                "profile": "default",
                "actor_user_id": 42,
                "worker": "local",
                "payload": {},
            },
        })
        self.store.set_status(command_id, "running", only_from=("accepted",))
        self.store.record_storage_upload_item(
            command_id,
            "done.txt",
            file_name="done.txt",
            status="succeeded",
            attempt=1,
            profile="default",
            message_id=44,
            result_item={"upload_id": "done-upload", "channel_message_id": 44},
        )
        self.store.record_storage_upload_item(
            command_id,
            "waiting.txt",
            file_name="waiting.txt",
            status="pending",
            attempt=0,
            retryable=True,
        )
        self.store.record_storage_upload_item(
            command_id,
            "already-there.txt",
            file_name="already-there.txt",
            status="skipped",
            attempt=1,
            result_item={
                "name": "already-there.txt",
                "status": "skipped",
                "upload_status": "skipped",
                "reason_code": "STORAGE_TARGET_EXISTS",
                "reason": "File sudah ada di tujuan.",
            },
        )
        self.store.record_storage_upload_item(
            command_id,
            "uncertain.txt",
            file_name="uncertain.txt",
            status="sending",
            attempt=1,
            profile="archive",
        )
        self.store.recover_startup()
        emitted = []
        publisher = SimpleNamespace(
            begin=lambda *args: emitted.append(("begin", args)),
            bind_command=lambda *args: emitted.append(("bind_command", args)),
            bind_job_worker=lambda *args: emitted.append(("bind_job_worker", args)),
            emit=lambda *args, **kwargs: emitted.append(("emit", args, kwargs)),
        )
        executor = object.__new__(WorkerJobExecutor)
        executor.command_store = self.store
        executor.publisher = publisher

        executor._publish_storage_upload_recoveries()
        executor._publish_storage_upload_recoveries()

        self.assertIn(("begin", ("storage-job-recover", 81)), emitted)

        recovery_events = [
            (event[1], event[2])
            for event in emitted
            if event[0] == "emit"
            and len(event[1]) > 2
            and event[1][2] == "storage.recovery_batch"
        ]
        terminal_events = [
            (event[1], event[2])
            for event in emitted
            if event[0] == "emit"
            and len(event[1]) > 2
            and event[1][2] == "storage.batch_interrupted"
        ]
        self.assertEqual(len(recovery_events), 1)
        self.assertEqual(len(recovery_events[0][1]["result"]["items"]), 1)
        self.assertEqual(
            recovery_events[0][1]["result"]["items"][0]["upload_id"],
            "done-upload",
        )
        self.assertEqual(len(terminal_events), 1)
        result_items = terminal_events[0][1]["result"]["value"]["items"]
        item_status = {item["name"]: item for item in result_items}
        self.assertEqual(item_status["done.txt"]["status"], "succeeded")
        self.assertEqual(item_status["already-there.txt"]["status"], "skipped")
        self.assertEqual(item_status["already-there.txt"]["reason_code"], "STORAGE_TARGET_EXISTS")
        self.assertEqual(item_status["waiting.txt"]["status"], "pending")
        self.assertTrue(item_status["waiting.txt"]["retryable"])
        self.assertEqual(item_status["uncertain.txt"]["status"], "needs_reconciliation")
        self.assertFalse(item_status["uncertain.txt"]["retryable"])
        self.assertEqual(terminal_events[0][1]["result"]["value"]["skipped"], 1)
        self.assertEqual(self.store.list_storage_reconciliation_commands(), [])

    def test_storage_restart_catalog_recovery_is_chunked_before_terminal_result(self):
        command_id = "recover-many-storage"
        self.store.accept({
            "command_id": command_id,
            "operation_id": "storage-operation-many",
            "job_id": "storage-job-many",
            "attempt": 1,
            "dispatch_token": "dispatch-token",
            "event_sequence_start": 101,
            "execution_plan": {"resource_keys": ["worker:local:kind:storage_upload"]},
            "job": {
                "kind": "storage_upload",
                "profile": "default",
                "actor_user_id": 42,
                "worker": "local",
                "payload": {},
            },
        })
        self.store.set_status(command_id, "running", only_from=("accepted",))
        for index in range(101):
            name = f"file-{index:03}.txt"
            self.store.record_storage_upload_item(
                command_id,
                name,
                file_name=name,
                status="succeeded",
                attempt=1,
                profile="default",
                message_id=index + 1,
                result_item={"upload_id": f"upload-{index}", "channel_message_id": index + 1},
            )
        self.store.recover_startup()

        emitted = []
        publisher = SimpleNamespace(
            begin=lambda *args: emitted.append(("begin", args)),
            bind_command=lambda *args: emitted.append(("bind_command", args)),
            bind_job_worker=lambda *args: emitted.append(("bind_job_worker", args)),
            emit=lambda *args, **kwargs: emitted.append(("emit", args, kwargs)),
        )
        executor = object.__new__(WorkerJobExecutor)
        executor.command_store = self.store
        executor.publisher = publisher
        executor._publish_storage_upload_recoveries()

        batches = [
            call for call in emitted
            if call[0] == "emit" and call[1][2] == "storage.recovery_batch"
        ]
        terminal = [
            call for call in emitted
            if call[0] == "emit" and call[1][2] == "storage.batch_interrupted"
        ]
        self.assertEqual([len(call[2]["result"]["items"]) for call in batches], [100, 1])
        self.assertEqual(len(terminal), 1)
        self.assertLess(emitted.index(batches[0]), emitted.index(terminal[0]))

    def _prepare_reconcile(self, names, messages, *, caption_override=False, export_failure=False):
        self.reconcile_scenario += 1
        scenario_root = self.root / f"reconcile-{self.reconcile_scenario}"
        workspace = scenario_root / "source"
        workspace.mkdir(parents=True)
        store = WorkerCommandStore(scenario_root / "worker.sqlite3")
        for name in names:
            (workspace / name).write_text(f"body:{name}", encoding="utf-8")
        behavior = {name: "ambiguous_failure" for name in names}
        if export_failure:
            behavior["reconcile_export"] = "failure"
        uploader = _BatchUploader(workspace, store, behavior=behavior)
        command = uploader.command(workspace)
        if caption_override:
            command["payload"].update(
                caption_override=True,
                caption="same exact caption",
            )
        upload_result = uploader._storage_upload(command)
        source_items = store.storage_upload_items_for_job("storage-job")["items"]
        for runtime in uploader.runtimes.values():
            runtime.upload_tdl_client.export_messages = messages
        reconcile_command = {
            "job_id": "reconcile-job",
            "kind": "storage_reconcile",
            "profile": "default",
            "payload": {
                "source_job_id": "storage-job",
                "start_timestamp": 100,
                "end_timestamp": 200,
                "tdl_access_target": "-100123",
                "_tdl_sender_profiles": ["default", "archive"],
                "_tdl_sender_session_fingerprints": dict(uploader.session_fingerprints),
                "_storage_reconcile_items": [
                    {
                        "index": index,
                        "path": item["path"],
                        "name": item["name"],
                        "profile": item["profile"],
                    }
                    for index, item in enumerate(upload_result["items"])
                ],
            },
        }
        return uploader, upload_result, source_items, reconcile_command, store

    def test_reconciliation_matches_filename_within_job_time_range(self):
        uploader, upload_result, source_items, command, _store = self._prepare_reconcile(
            ["one.txt"], []
        )
        result = uploader._storage_reconcile(command)
        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["items"][0]["status"], "failed")
        self.assertTrue(result["items"][0]["retryable"])
        self.assertNotIn("path", result["items"][0])
        self.assertNotIn(source_items[0]["caption"], repr(result))
        profile = upload_result["items"][0]["profile"]
        self.assertEqual(
            uploader.runtimes[profile].upload_tdl_client.export_calls[0][:4],
            ("-100123", 100, 200, True),
        )

        uploader, _upload_result, _source_items, command, _store = self._prepare_reconcile(
            ["one.txt"], [{"id": 7, "file_name": "one.txt", "caption": "unrelated"}]
        )
        result = uploader._storage_reconcile(command)
        self.assertEqual(result["items"][0]["status"], "succeeded")
        self.assertFalse(result["items"][0]["retryable"])
        self.assertEqual(result["items"][0]["match_count"], 1)

    def test_reconciliation_matches_each_filename_independently_of_caption(self):
        uploader, _upload_result, _source_items, command, _store = self._prepare_reconcile(
            ["one.txt", "two.txt"],
            [{"id": 7, "file_name": "one.txt", "caption": "same exact caption"}],
            caption_override=True,
        )
        result = uploader._storage_reconcile(command)
        by_name = {item["name"]: item for item in result["items"]}
        self.assertEqual(by_name["one.txt"]["status"], "succeeded")
        self.assertEqual(by_name["two.txt"]["status"], "failed")
        self.assertTrue(by_name["two.txt"]["retryable"])

        uploader, _upload_result, _source_items, command, _store = self._prepare_reconcile(
            ["one.txt", "two.txt"],
            [
                {"id": 7, "file_name": "one.txt", "caption": "same exact caption"},
                {"id": 8, "file_name": "two.txt", "caption": "same exact caption"},
            ],
            caption_override=True,
        )
        result = uploader._storage_reconcile(command)
        by_name = {item["name"]: item for item in result["items"]}
        self.assertEqual(by_name["one.txt"]["status"], "succeeded")
        self.assertEqual(by_name["two.txt"]["status"], "succeeded")
        self.assertEqual(by_name["one.txt"]["match_count"], 1)
        self.assertEqual(by_name["two.txt"]["match_count"], 1)

    def test_reconciliation_export_failure_and_incomplete_restart_stay_ambiguous(self):
        uploader, _upload_result, _source_items, command, store = self._prepare_reconcile(
            ["one.txt"], [{"id": 7}]
        )
        reopened = WorkerCommandStore(store.path)
        reopened.recover_startup()
        uploader.command_store = reopened
        result = uploader._storage_reconcile(command)
        self.assertEqual(result["items"][0]["status"], "needs_reconciliation")
        self.assertFalse(result["items"][0]["retryable"])

        uploader, _upload_result, source_items, command, _store = self._prepare_reconcile(
            ["one.txt"],
            [{"id": 7, "caption": "unrelated"}],
            export_failure=True,
        )
        result = uploader._storage_reconcile(command)
        self.assertEqual(result["items"][0]["status"], "needs_reconciliation")
        self.assertFalse(result["items"][0]["retryable"])
        self.assertNotIn("private runner failure detail", repr(result))
        self.assertNotIn(source_items[0]["caption"], repr(result))

    def test_lite_reconciliation_uses_current_worker_inventory_not_stale_checkpoint(self):
        uploader, _upload_result, _source_items, command, _store = self._prepare_reconcile(
            ["one.txt"], []
        )
        command["payload"]["_tdl_sender_profiles_use_worker_inventory"] = True
        command["payload"]["_tdl_sender_profiles"] = ["removed-profile"]
        uploader.runtimes["archive"].upload_tdl_client.export_messages = [{
            "id": 17,
            "file_name": "one.txt",
            "caption": "one.txt",
        }]
        default_client = uploader.runtimes["default"].upload_tdl_client

        def denied_export(*args, **kwargs):
            default_client.export_calls.append((
                args[0], args[1], args[2], kwargs.get("with_content"), "messages.json"
            ))
            raise RuntimeError("default profile cannot access this worker lane")

        default_client.export_messages_by_time = denied_export

        result = uploader._storage_reconcile(command)

        self.assertEqual(result["outcome"], "succeeded")
        self.assertEqual(result["items"][0]["status"], "succeeded")
        self.assertEqual(len(default_client.export_calls), 1)
        self.assertEqual(
            uploader.runtimes["archive"].upload_tdl_client.export_calls[0][:4],
            ("-100123", 100, 200, True),
        )

    def test_rclone_reconciliation_verifies_durable_target_without_uploading_again(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace = root / "workspace"
            selected_folder = workspace / "storage"
            source = selected_folder / "nested" / "archive.bin"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"known uploaded content")
            uploader = _BatchUploader(workspace, command_store=None)
            uploader._workspace_path = lambda _path: selected_folder
            identity = StorageExecutorMixin._storage_source_identity(source)

            class _SourceCommandStore:
                def storage_upload_items_for_job(self, job_id):
                    self.job_id = job_id
                    return {
                        "command_id": "source-command",
                        "items": [{
                            "path": "nested/archive.bin",
                            "name": "archive.bin",
                            "status": "needs_reconciliation",
                            "uploaded_item": {
                                "provider": "rclone",
                                "target_path": "quickmode/nested/archive.bin",
                                "source_identity": identity,
                                "transfer_mode": "move",
                            },
                        }],
                    }

            uploader.command_store = _SourceCommandStore()

            class _VerifyOnlyRcloneRunner:
                instances = []

                def __init__(self, **kwargs):
                    self.kwargs = kwargs
                    self.verify_calls = []
                    self.instances.append(self)

                _remote_path = staticmethod(RcloneRunner._remote_path)

                def verify_folder_files(
                    self, source_dir, destination, _config, *, expected_paths, **_kwargs
                ):
                    paths = list(expected_paths)
                    self.verify_calls.append((Path(source_dir).resolve(), destination, paths))
                    return {
                        "complete": True,
                        "verified": paths,
                        "missing": [],
                        "different": [],
                        "errors": [],
                    }

                def copy_folder(self, *_args, **_kwargs):
                    raise AssertionError("reconciliation must never upload again")

            command = {
                "job_id": "rclone-reconcile-job",
                "kind": "storage_reconcile",
                "profile": "default",
                "payload": {
                    "source_job_id": "rclone-source-job",
                    "_storage_reconcile_provider": "rclone",
                    "folder_path": str(selected_folder),
                    "rclone_destination": "googledrive:backup",
                    "start_timestamp": 100,
                    "end_timestamp": 200,
                    "_storage_reconcile_items": [{
                        "index": 0,
                        "path": "nested/archive.bin",
                        "name": "archive.bin",
                        "target_path": "quickmode/nested/archive.bin",
                    }],
                },
            }
            with patch("tme3bot.worker.executor_storage.RcloneRunner", _VerifyOnlyRcloneRunner):
                result = uploader._storage_reconcile(command)

            self.assertEqual(result["outcome"], "succeeded")
            self.assertEqual(result["provider"], "rclone")
            self.assertEqual(result["items"][0]["status"], "succeeded")
            self.assertEqual(result["items"][0]["target_path"], "quickmode/nested/archive.bin")
            runner = _VerifyOnlyRcloneRunner.instances[-1]
            self.assertEqual(
                runner.verify_calls,
                [
                    (
                        selected_folder.resolve(),
                        "googledrive:backup/quickmode",
                        ["nested/archive.bin"],
                    )
                ],
            )
            source.write_bytes(b"changed since the upload checkpoint")
            runner_count = len(_VerifyOnlyRcloneRunner.instances)
            changed_result = uploader._storage_reconcile(command)
            self.assertEqual(changed_result["items"][0]["status"], "needs_reconciliation")
            self.assertEqual(len(_VerifyOnlyRcloneRunner.instances), runner_count)

    def test_reconciled_move_cleanup_deletes_only_when_saved_identity_still_matches(self):
        with TemporaryDirectory() as temp:
            workspace = Path(temp) / "workspace"
            selected_folder = workspace / "storage"
            selected_folder.mkdir(parents=True)
            relative_name = r"archive\part.bin"
            source = selected_folder / relative_name
            source.write_bytes(b"original")
            identity = StorageExecutorMixin._storage_source_identity(source)
            saved_upload = {
                "provider": "rclone",
                "target_path": "quickmode/" + relative_name,
                "source_identity": identity,
                "transfer_mode": "move",
                "cleanup_status": "retained_ambiguous",
            }

            class _CleanupStore:
                def __init__(self):
                    self.updated = []

                def storage_upload_items_for_job(self, job_id):
                    self.job_id = job_id
                    return {
                        "command_id": "source-command",
                        "items": [{
                            "path": relative_name,
                            "name": relative_name,
                            "status": "succeeded",
                            "attempt": 1,
                            "uploaded_item": dict(saved_upload),
                        }],
                    }

                def record_storage_upload_item(self, *args, **kwargs):
                    self.updated.append((args, kwargs))

            store = _CleanupStore()
            uploader = _BatchUploader(workspace, store)
            uploader._workspace_path = lambda _path: selected_folder

            source.write_bytes(b"changed after upload")
            retained = uploader.storage_move_cleanup_reconciled(
                "rclone-source-job", str(selected_folder), relative_name
            )
            self.assertEqual(retained["cleanup_status"], "skipped_source_changed")
            self.assertTrue(source.is_file())

            source.write_bytes(b"original")
            fresh_identity = StorageExecutorMixin._storage_source_identity(source)
            saved_upload["source_identity"] = fresh_identity
            deleted = uploader.storage_move_cleanup_reconciled(
                "rclone-source-job", str(selected_folder), relative_name
            )
            self.assertEqual(deleted["cleanup_status"], "deleted")
            self.assertFalse(source.exists())
            self.assertEqual(len(store.updated), 2)
            self.assertEqual(store.updated[-1][1]["result_item"]["provider"], "rclone")

    def test_telegram_upload_preflight_emits_skips_before_first_write_renames_diff_size_and_handles_partial_move(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace" / "batch"
            (root / "sub").mkdir(parents=True)
            (root / "sub" / "dup.mp4").write_bytes(b"123456")       # 6 bytes -> matches live target -> skip & move-cleanup
            (root / "sub" / "diff.mp4").write_bytes(b"123456789")   # 9 bytes != 4 bytes -> suffixed diff (1).mp4
            (root / "sub" / "unverified.mp4").write_bytes(b"abcd")  # not in partial listing & exact check fails -> preflight_failed
            (root / "sub" / "new.mp4").write_bytes(b"new-bytes")    # exact check returns None -> uploaded

            store = StorageUploadBatchTests._MemoryStore(Path(tmp) / "store.db") if hasattr(StorageUploadBatchTests, "_MemoryStore") else None
            # Reuse _BatchUploader + store from StorageUploadBatchTests pattern
            from tme3bot.worker.command_store import WorkerCommandStore
            cmd_store = WorkerCommandStore(Path(tmp) / "commands.db")
            uploader = _BatchUploader(root, cmd_store)

            event_log: list[str] = []
            orig_emit = uploader.publisher.emit

            def tracked_emit(job_id, status, event_type, **kwargs):
                event_log.append(f"event:{event_type}")
                return orig_emit(job_id, status, event_type, **kwargs)

            uploader.publisher.emit = tracked_emit

            for runtime in uploader.runtimes.values():
                orig_upload = runtime.upload_tdl_client.upload

                def tracked_upload(path, target_chat, caption, *args, _orig=orig_upload, **kwargs):
                    event_log.append(f"write:{path.name}")
                    return _orig(path, target_chat, caption, *args, **kwargs)

                runtime.upload_tdl_client.upload = tracked_upload

            class _LiveAdapter:
                def list_folder_items(self, *, folder_id=None, folder_path="", recursive=True):
                    raise TimeoutError("partial telegram listing")

                def find_existing_item(self, *, folder_path="", display_name=""):
                    if display_name in {"new.mp4", "diff (1).mp4"}:
                        return None
                    raise TimeoutError("exact check timed out")

            uploader._storage_transfer_telegram_adapter = _LiveAdapter()

            command = uploader.command(root)
            command["payload"].update({
                "destination_folder_path": "dest",
                "preserve_structure": True,
                "transfer_mode": "move",
                "_telegram_target_inventory": {
                    "complete": False,
                    "items": [
                        {"relative_path": "sub", "name": "sub", "kind": "dir"},
                        {"relative_path": "sub/dup.mp4", "name": "dup.mp4", "kind": "file", "size": 6},
                        {"relative_path": "sub/diff.mp4", "name": "diff.mp4", "kind": "file", "size": 4},
                    ],
                },
            })

            result = uploader._storage_upload(command)

            # All proven skips must be emitted BEFORE the first write call
            first_write_idx = next(i for i, e in enumerate(event_log) if e.startswith("write:"))
            first_skip_idx = next(i for i, e in enumerate(event_log) if e == "event:storage.item_skipped")
            self.assertLess(first_skip_idx, first_write_idx)

            self.assertEqual(result["skipped"], 1)
            self.assertEqual(result["succeeded"], 2)  # diff (1).mp4 + new.mp4
            self.assertEqual(len(result["failed"]), 1)  # unverified.mp4

            # Move cleanup: dup.mp4 (proven size-matched duplicate) & uploaded files deleted; unverified retained!
            self.assertFalse((root / "sub" / "dup.mp4").exists())
            self.assertFalse((root / "sub" / "diff.mp4").exists())
            self.assertFalse((root / "sub" / "new.mp4").exists())
            self.assertTrue((root / "sub" / "unverified.mp4").exists())

            # Suffixed display_name used for diff.mp4
            uploaded_names = {item["display_name"] for item in result["uploaded_items"]}
            self.assertIn("diff (1).mp4", uploaded_names)
            self.assertIn("new.mp4", uploaded_names)

    def test_rclone_upload_preflight_skips_before_copy_renames_diff_size_and_handles_partial_move(self):
        import tempfile
        from tme3bot.storage_preflight import InventoryItem, InventorySnapshot
        from tme3bot.worker.command_store import WorkerCommandStore

        call_order: list[str] = []

        class PreflightUploadRcloneRunner(_FakeRcloneRunner):
            uploaded_sizes: dict[str, int] = {}

            def list_remote_inventory(self, destination, rel_path, config_path, *, config_root, recursive=True):
                return InventorySnapshot(
                    items=[
                        InventoryItem(rel_path="sub", name="sub", kind="dir"),
                        InventoryItem(rel_path="sub/dup.bin", name="dup.bin", kind="file", size=5),
                        InventoryItem(rel_path="sub/diff.bin", name="diff.bin", kind="file", size=2),
                    ],
                    complete=False,
                    error="partial rclone list",
                )

            def stat_remote_file(self, destination, base_rel, item_rel, config_path, *, config_root):
                full_target = "/".join(p for p in (base_rel.strip("/"), item_rel.strip("/")) if p)
                if full_target in self.uploaded_sizes:
                    return InventoryItem(
                        rel_path=item_rel,
                        name=item_rel.rsplit("/", 1)[-1],
                        kind="file",
                        size=self.uploaded_sizes[full_target],
                    )
                if item_rel in {"sub/new.bin", "sub/diff (1).bin"}:
                    return None
                raise RcloneError("unverified", code="RCLONE_ACCESS_FAILED")

            def copy_file_to_remote(self, local_path, destination, target_rel, config_path, *, config_root):
                self.uploaded_sizes[target_rel] = local_path.stat().st_size
                call_order.append(f"copyto:{target_rel}")

            def copy_folder(self, source, _destination, _config, *, files_from0, expected_paths, **kwargs):
                for p in expected_paths:
                    call_order.append(f"copy_folder:{p}")
                return super().copy_folder(source, _destination, _config, files_from0=files_from0, expected_paths=expected_paths, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace" / "rc-batch"
            (root / "sub").mkdir(parents=True)
            (root / "sub" / "dup.bin").write_bytes(b"12345")
            (root / "sub" / "diff.bin").write_bytes(b"1234567")
            (root / "sub" / "unverified.bin").write_bytes(b"abcd")
            (root / "sub" / "new.bin").write_bytes(b"new123")

            cmd_store = WorkerCommandStore(Path(tmp) / "commands.db")
            uploader = _BatchUploader(root, cmd_store)
            orig_emit = uploader.publisher.emit
            uploader.publisher.emit = lambda jid, st, et, **kw: (
                call_order.append(f"event:{et}"),
                orig_emit(jid, st, et, **kw),
            )

            _FakeRcloneRunner.instances = []
            _FakeRcloneRunner.behavior = {}
            command = uploader.command(root)
            command["payload"].update({
                "provider": "rclone",
                "rclone_destination": "drive:backup",
                "rclone_path": "target",
                "preserve_structure": True,
                "transfer_mode": "move",
            })
            with patch("tme3bot.worker.executor_storage.RcloneRunner", PreflightUploadRcloneRunner):
                result = uploader._storage_upload(command)

            first_write_idx = next(
                i for i, e in enumerate(call_order) if e.startswith("copyto:") or e.startswith("copy_folder:")
            )
            first_skip_idx = next(i for i, e in enumerate(call_order) if e == "event:storage.item_skipped")
            self.assertLess(first_skip_idx, first_write_idx)
            self.assertEqual(result["skipped"], 1)
            self.assertEqual(result["succeeded"], 2)  # diff (1).bin + new.bin
            self.assertEqual(len(result["failed"]), 1)  # unverified.bin
            self.assertIn("copyto:target/sub/diff (1).bin", call_order)
            self.assertIn("copy_folder:sub/new.bin", call_order)
            self.assertFalse((root / "sub" / "dup.bin").exists())
            self.assertFalse((root / "sub" / "diff.bin").exists())
            self.assertFalse((root / "sub" / "new.bin").exists())
            self.assertTrue((root / "sub" / "unverified.bin").exists())


if __name__ == "__main__":
    unittest.main()
