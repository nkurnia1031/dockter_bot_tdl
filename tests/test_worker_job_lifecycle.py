import unittest
import threading
import io
import subprocess
import json
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from tme3bot.worker.executor import (
    WORKER_JOB_HANDLER_METHODS,
    WorkerJobExecutor,
)
from tme3bot.worker.job_lifecycle import WORKER_JOB_LIFECYCLE, lifecycle_policy
from tme3bot.tdl import SubprocessRunner, preflight_command
from tme3bot.worker.executor_support import (
    JobLogSnapshot,
    JobOwnerCommandCallback,
    ScopedCommandMilestoneRecorder,
    WorkerEventPublisher,
)
from tme3bot.worker.command_store import WorkerCommandStore
from tme3bot.utility import UtilityResult, UtilityRunner
from tme3bot.worker import executor_backup_verify


class _BlockingFakeProcess:
    pid = 987654

    def __init__(self, *, binary_output: bool) -> None:
        self.stdout = io.BytesIO() if binary_output else io.StringIO()
        self.stderr = io.BytesIO()
        self.returncode: int | None = None
        self.finished = threading.Event()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None and not self.finished.wait(timeout):
            raise subprocess.TimeoutExpired("fake-process", timeout)
        return self.returncode


class WorkerJobLifecycleContractTests(unittest.TestCase):
    def _active_cancel_executor(self, kind, payload, profiles, runtimes):
        calls = []
        emitted = []
        executor = object.__new__(WorkerJobExecutor)
        executor._durable_admission_lock = threading.RLock()
        executor.command_store = SimpleNamespace(
            request_cancel_by_job=lambda job_id, **_kwargs: (
                calls.append(job_id)
                or {"command_id": "command-1", "status": "cancelling"}
            )
        )
        executor._lock = threading.RLock()
        executor._process_control_lock = threading.RLock()
        executor._active = {"job-1": ("default", kind)}
        executor._active_commands = {
            "job-1": {"kind": kind, "profile": "default", "payload": payload}
        }
        executor._utility_runners = {}
        executor._rclone_runners = {}
        executor._quick_export_clients = {}
        executor._quick_download_clients = {}
        executor._quick_active = set()
        executor._quick_thumbnail_builders = {}
        executor._pause_events = {}
        executor._paused_pending_ids = set()
        executor._cancel_requested = set()
        executor._finalizing = set()
        executor._jobs = SimpleNamespace(cancel_pending=lambda _job_id: False)
        executor.publisher = SimpleNamespace(
            emit=lambda *args, **kwargs: emitted.append((args, kwargs)),
            begin=lambda *args, **kwargs: None,
        )
        executor.profile_manager = SimpleNamespace(
            runtime=lambda profile: runtimes[profile],
            list_profiles=lambda: list(profiles),
        )
        executor.available_storage_profiles = lambda: list(profiles)
        executor._write_quick_log_line = lambda *_args: None
        return executor, calls, emitted

    def test_every_registered_handler_has_a_complete_lifecycle_policy(self):
        self.assertEqual(set(WORKER_JOB_HANDLER_METHODS), set(WORKER_JOB_LIFECYCLE))

        for kind, method_name in WORKER_JOB_HANDLER_METHODS.items():
            with self.subTest(kind=kind):
                policy = lifecycle_policy(kind)
                self.assertTrue(callable(getattr(WorkerJobExecutor, method_name)))
                self.assertTrue(policy.cooperative_checkpoint)
                self.assertTrue(policy.external_effects)
                self.assertTrue(policy.restart_policy)
                self.assertIn("succeeded", policy.terminal_events)
                self.assertIn("failed", policy.terminal_events)
                if policy.cancel_supported:
                    self.assertTrue(policy.cancel_resources)
                    self.assertIn("cancelled", policy.terminal_events)
                else:
                    self.assertFalse(policy.cancel_resources)
                    self.assertNotIn("cancelled", policy.terminal_events)

    def test_unregistered_job_kind_cannot_silently_inherit_a_policy(self):
        with self.assertRaisesRegex(ValueError, "Lifecycle policy tidak terdaftar"):
            lifecycle_policy("new_worker_handler")

    def test_worker_fallback_queue_fences_artifact_delete_with_download(self):
        executor = object.__new__(WorkerJobExecutor)
        executor.config = SimpleNamespace(backup_node_name="local")
        executor.profile_manager = SimpleNamespace(list_profiles=lambda: ["default"])
        delete_keys = executor._resource_keys_for_command(
            {
                "kind": "artifact_delete",
                "profile": "default",
                "worker": "local",
                "payload": {"artifact_keys": ["export.json"]},
            }
        )
        download_keys = executor._resource_keys_for_command(
            {
                "kind": "download",
                "profile": "default",
                "worker": "local",
                "payload": {"artifact_keys": ["export.json"]},
            }
        )
        self.assertEqual(
            delete_keys & download_keys,
            {"worker:local:artifact:export.json"},
        )

    def test_subprocess_cancel_only_interrupts_the_requested_job_owner(self):
        runner = SubprocessRunner()

        class RunningProcess:
            def poll(self):
                return None

        runner._current_process = RunningProcess()
        runner._current_owner = "other-job"
        with patch.object(SubprocessRunner, "_interrupt_process") as interrupt:
            self.assertFalse(runner.interrupt_current("target-job"))
            interrupt.assert_not_called()

            runner._current_owner = "target-job"
            self.assertTrue(runner.interrupt_current("target-job"))
            interrupt.assert_called_once_with(runner._current_process)

    def test_tdl_cancel_cannot_miss_process_between_spawn_and_owner_registration(self):
        spawn_started = threading.Event()
        allow_spawn = threading.Event()
        interrupted = threading.Event()
        cancel_done = threading.Event()
        process = _BlockingFakeProcess(binary_output=True)
        run_errors = []
        cancel_results = []
        runner = SubprocessRunner()

        def fake_popen(*_args, **_kwargs):
            spawn_started.set()
            self.assertTrue(allow_spawn.wait(3))
            return process

        def fake_interrupt(target):
            self.assertIs(target, process)
            target.returncode = -2
            target.finished.set()
            interrupted.set()

        def run():
            try:
                runner.run(
                    ["fake-tdl"],
                    command_callback=JobOwnerCommandCallback("job-race"),
                    quiet_output=True,
                )
            except Exception as exc:  # pragma: no cover - asserted below
                run_errors.append(exc)

        with patch("tme3bot.tdl.subprocess.Popen", side_effect=fake_popen), patch.object(
            SubprocessRunner, "_interrupt_process", side_effect=fake_interrupt
        ):
            run_thread = threading.Thread(target=run)
            run_thread.start()
            self.assertTrue(spawn_started.wait(2))
            cancel_thread = threading.Thread(
                target=lambda: (
                    cancel_results.append(runner.interrupt_current("job-race")),
                    cancel_done.set(),
                )
            )
            cancel_thread.start()
            self.assertFalse(cancel_done.wait(0.05))
            allow_spawn.set()
            run_thread.join(3)
            cancel_thread.join(3)

        self.assertFalse(run_thread.is_alive())
        self.assertFalse(cancel_thread.is_alive())
        self.assertEqual(cancel_results, [True])
        self.assertTrue(interrupted.is_set())
        self.assertEqual(run_errors, [])

    def test_utility_cancel_cannot_miss_process_between_spawn_and_registration(self):
        spawn_started = threading.Event()
        allow_spawn = threading.Event()
        interrupted = threading.Event()
        cancel_done = threading.Event()
        process = _BlockingFakeProcess(binary_output=False)
        runner = UtilityRunner(Path("utility"), command_callback=JobOwnerCommandCallback("utility-race"))
        run_errors = []
        cancel_results = []

        def fake_popen(*_args, **_kwargs):
            spawn_started.set()
            self.assertTrue(allow_spawn.wait(3))
            return process

        def fake_terminate(target):
            self.assertIs(target, process)
            target.returncode = -2
            target.finished.set()
            interrupted.set()

        def run():
            try:
                runner._command(["fake-utility"], Path("/var/tmp"), "utility-race")
            except Exception as exc:
                run_errors.append(exc)

        def fake_killpg(_process_group, _signal):
            fake_terminate(process)

        with patch("tme3bot.utility.subprocess.Popen", side_effect=fake_popen), patch(
            "tme3bot.utility.os.getpgid", return_value=123
        ), patch("tme3bot.utility.os.killpg", side_effect=fake_killpg):
            run_thread = threading.Thread(target=run)
            run_thread.start()
            self.assertTrue(spawn_started.wait(2))
            cancel_thread = threading.Thread(
                target=lambda: (
                    cancel_results.append(runner.cancel_current("utility-race")),
                    cancel_done.set(),
                )
            )
            cancel_thread.start()
            self.assertFalse(cancel_done.wait(0.05))
            allow_spawn.set()
            run_thread.join(3)
            cancel_thread.join(3)

        self.assertFalse(run_thread.is_alive())
        self.assertFalse(cancel_thread.is_alive())
        self.assertEqual(cancel_results, [True])
        self.assertTrue(interrupted.is_set())
        self.assertEqual(len(run_errors), 1)
        self.assertIn("exit code -2", str(run_errors[0]))

    def test_durable_handoff_does_not_cancel_a_non_cancellable_running_kind(self):
        with TemporaryDirectory(prefix="lifecycle-cancel-handoff-", dir="/var/tmp") as root:
            store = WorkerCommandStore(Path(root) / "commands.sqlite3")
            envelope = {
                "command_id": "clear-failed-command",
                "operation_id": "operation-1",
                "job_id": "clear-failed-job",
                "attempt": 1,
                "dispatch_token": "private-token",
                "job": {
                    "kind": "download_clear_failed",
                    "profile": "default",
                    "worker": "local",
                    "actor_user_id": 1,
                    "payload": {},
                },
            }
            store.accept(envelope)
            store.set_status("clear-failed-command", "running", only_from=("accepted",))
            executor = object.__new__(WorkerJobExecutor)
            executor._durable_admission_lock = threading.RLock()
            executor.command_store = store
            executor._lock = threading.RLock()
            executor._active = {}
            executor._active_commands = {}
            executor._utility_runners = {}
            executor._rclone_runners = {}
            executor._quick_export_clients = {}
            executor._quick_download_clients = {}
            executor._pause_events = {}
            executor._paused_pending_ids = set()
            executor._cancel_requested = set()
            executor._jobs = SimpleNamespace(cancel_pending=lambda _job_id: False)

            self.assertFalse(executor.cancel("clear-failed-job"))
            self.assertEqual(store.get("clear-failed-command")["status"], "running")
            self.assertNotIn("clear-failed-job", executor._cancel_requested)

    def test_cancel_is_rejected_after_worker_enters_finalization(self):
        executor, cancel_calls, _emitted = self._active_cancel_executor(
            "storage_upload", {}, ["default"],
            {"default": SimpleNamespace(upload_tdl_client=SimpleNamespace())},
        )
        executor._finalizing.add("job-1")

        self.assertFalse(executor.cancel("job-1"))
        self.assertEqual(cancel_calls, [])
        self.assertNotIn("job-1", executor._cancel_requested)

    def test_cancel_request_precedes_interrupt_and_blocks_pause_or_resume(self):
        emitted = []
        interrupt_observations = []
        executor, _cancel_calls, _ = self._active_cancel_executor(
            "utility", {}, ["default"], {"default": SimpleNamespace()}
        )
        executor.publisher.emit = lambda *args, **kwargs: emitted.append((args, kwargs))
        executor.publisher.begin = lambda *args, **kwargs: emitted.append(("begin", args, kwargs))
        executor._jobs.pause_pending = lambda _job_id: False
        executor._jobs.is_active = lambda _job_id: True
        executor._jobs.resume_pending = lambda *_args, **_kwargs: False
        executor._quick_terminal_phase = lambda _command, fallback: fallback
        executor._set_job_process_paused = lambda *_args: None
        executor._utility_runners["job-1"] = SimpleNamespace(
            cancel_current=lambda *_args: (
                interrupt_observations.append(
                    any(event[0][2] == "cancel.requested" for event in emitted if event[0] != "begin")
                )
                or True
            )
        )

        self.assertTrue(executor.cancel("job-1"))
        self.assertEqual(interrupt_observations, [True])
        self.assertFalse(executor.pause("job-1"))
        self.assertFalse(any(event[0][2] == "paused" for event in emitted if event[0] != "begin"))

        late_pause = threading.Event()
        late_pause.set()
        executor._pause_events["job-1"] = late_pause
        emitted_before_resume = len(emitted)
        self.assertFalse(executor.resume("job-1", event_sequence_start=99))
        self.assertFalse(late_pause.is_set())
        self.assertEqual(len(emitted), emitted_before_resume)
        self.assertFalse(any(event[0] == "begin" for event in emitted))

    def test_cancel_can_win_while_pause_process_callback_is_slow(self):
        pause_entered = threading.Event()
        release_pause = threading.Event()
        cancel_finished = threading.Event()
        process_control_calls = []
        cancel_results = []

        class UtilityRunner:
            def cancel_current(self, owner_job_id=None):
                return owner_job_id == "job-1"

        executor, _, emitted = self._active_cancel_executor(
            "utility", {}, ["default"], {"default": SimpleNamespace()}
        )
        executor._utility_runners = {"job-1": UtilityRunner()}
        executor._jobs = SimpleNamespace(
            pause_pending=lambda _job_id: False,
            resume_pending=lambda _job_id, **_kwargs: False,
            cancel_pending=lambda _job_id: False,
            is_active=lambda _job_id: True,
        )

        def set_process_paused(_job_id, paused):
            process_control_calls.append(paused)
            if paused:
                pause_entered.set()
                release_pause.wait(timeout=2)

        executor._set_job_process_paused = set_process_paused
        pause_results = []
        pause_thread = threading.Thread(
            target=lambda: pause_results.append(executor.pause("job-1"))
        )
        cancel_thread = threading.Thread(
            target=lambda: (
                cancel_results.append(executor.cancel("job-1")),
                cancel_finished.set(),
            )
        )
        pause_thread.start()
        try:
            self.assertTrue(pause_entered.wait(timeout=1))
            cancel_thread.start()
            self.assertTrue(cancel_finished.wait(timeout=1))
        finally:
            release_pause.set()
            pause_thread.join(timeout=2)
            if cancel_thread.ident is not None:
                cancel_thread.join(timeout=2)

        self.assertEqual(cancel_results, [True])
        self.assertEqual(pause_results, [False])
        # Cancel itself may unpause before interrupting a stopped child, but
        # the stale Pause callback must not issue a second unpause afterward.
        self.assertEqual(process_control_calls, [True, False])
        self.assertFalse(any(event[0][1] == "paused" for event in emitted))

    def test_pause_and_resume_callbacks_are_serialized(self):
        pause_entered = threading.Event()
        release_pause = threading.Event()
        resume_attempted = threading.Event()
        process_control_calls = []

        class ObservedControlLock:
            def __init__(self):
                self.lock = threading.RLock()

            def __enter__(self):
                if threading.current_thread().name == "resume-control-test":
                    resume_attempted.set()
                self.lock.acquire()
                return self

            def __exit__(self, *_args):
                self.lock.release()

        executor, _, emitted = self._active_cancel_executor(
            "utility", {}, ["default"], {"default": SimpleNamespace()}
        )
        executor._process_control_lock = ObservedControlLock()
        executor._jobs = SimpleNamespace(
            pause_pending=lambda _job_id: False,
            resume_pending=lambda _job_id, **_kwargs: False,
            is_active=lambda _job_id: True,
        )
        executor._quick_terminal_phase = lambda _command, fallback: fallback

        def set_process_paused(_job_id, paused):
            process_control_calls.append(paused)
            if paused:
                pause_entered.set()
                release_pause.wait(timeout=2)

        executor._set_job_process_paused = set_process_paused
        pause_results = []
        resume_results = []
        pause_thread = threading.Thread(
            target=lambda: pause_results.append(executor.pause("job-1"))
        )

        def resume_job():
            resume_results.append(executor.resume("job-1"))

        resume_thread = threading.Thread(
            target=resume_job, name="resume-control-test"
        )
        pause_thread.start()
        try:
            self.assertTrue(pause_entered.wait(timeout=1))
            resume_thread.start()
            self.assertTrue(resume_attempted.wait(timeout=1))
            self.assertEqual(process_control_calls, [True])
        finally:
            release_pause.set()
            pause_thread.join(timeout=2)
            if resume_thread.ident is not None:
                resume_thread.join(timeout=2)

        self.assertEqual(pause_results, [True])
        self.assertEqual(resume_results, [True])
        self.assertEqual(process_control_calls, [True, False])
        self.assertTrue(any(event[0][1] == "paused" for event in emitted))
        self.assertTrue(any(event[0][2] == "resumed" for event in emitted))

    def test_accepted_cancel_wins_when_handler_returns_after_last_checkpoint(self):
        executor = object.__new__(WorkerJobExecutor)
        executor._lock = threading.RLock()
        executor._cancel_requested = {"job-1"}
        executor._cancel_observed = set()
        executor._cancel_confirmed = set()
        executor._finalizing = set()

        self.assertTrue(executor._cancellation_was_effective("job-1"))
        executor._finalizing.add("job-1")
        self.assertTrue(executor._cancellation_was_effective("job-1"))

    def test_worker_checkpoint_makes_cancel_effective_for_terminal_status(self):
        executor = object.__new__(WorkerJobExecutor)
        executor._lock = threading.RLock()
        executor._cancel_requested = {"job-1"}
        executor._cancel_observed = set()
        executor._cancel_confirmed = set()
        executor._finalizing = set()

        self.assertTrue(executor._job_cancelled("job-1"))
        self.assertTrue(executor._cancellation_was_effective("job-1"))

    def test_failed_export_cleanup_emits_durable_per_file_outcomes(self):
        emitted = []
        service = SimpleNamespace(
            clear_failed_exports=lambda on_item: (
                on_item("started", "one.json"),
                on_item("deleted", "one.json"),
                on_item("started", "two.json"),
                on_item("missing", "two.json"),
                1,
            )[-1]
        )
        executor = object.__new__(WorkerJobExecutor)
        executor.profile_manager = SimpleNamespace(
            runtime=lambda _profile: SimpleNamespace(download_service=service)
        )
        executor.publisher = SimpleNamespace(
            emit=lambda *args, **kwargs: emitted.append((args, kwargs))
        )

        result = executor._download_clear_failed(
            {"job_id": "clear-job", "profile": "default"}
        )

        self.assertEqual(result, {"deleted": 1})
        self.assertEqual(
            [(event[0][2], event[1]["result"]["artifact_key"]) for event in emitted],
            [
                ("artifact.clear_failed.started", "one.json"),
                ("artifact.clear_failed.deleted", "one.json"),
                ("artifact.clear_failed.started", "two.json"),
                ("artifact.clear_failed.missing", "two.json"),
            ],
        )

    def test_artifact_delete_outcomes_survive_restart_before_reconciliation_terminal(self):
        with TemporaryDirectory(prefix="artifact-recovery-", dir="/var/tmp") as root:
            root_path = Path(root)
            pending = root_path / "pending"
            failed = root_path / "failed"
            pending.mkdir()
            failed.mkdir()
            (pending / "one.json").write_text("{}", encoding="utf-8")
            (pending / "two.json").write_text("{}", encoding="utf-8")
            (pending / "three.json").write_text("{}", encoding="utf-8")

            store = WorkerCommandStore(root_path / "commands.sqlite3")
            envelope = {
                "command_id": "artifact-delete-command",
                "operation_id": "operation-1",
                "job_id": "artifact-delete-job",
                "attempt": 1,
                "dispatch_token": "private-dispatch-token",
                "event_sequence_start": 1,
                "job": {
                    "kind": "artifact_delete",
                    "profile": "default",
                    "worker": "local",
                    "actor_user_id": 1,
                    "payload": {"artifact_keys": ["one.json", "two.json", "three.json"]},
                },
            }
            store.accept(envelope)
            store.set_status(
                "artifact-delete-command", "running", only_from=("accepted",)
            )
            publisher = WorkerEventPublisher("http://unused", "unused")
            publisher.attach_outbox(store)
            publisher.begin("artifact-delete-job", 1)
            publisher.bind_command(
                "artifact-delete-job", "artifact-delete-command", 1, "private-dispatch-token"
            )
            publisher.bind_job_worker("artifact-delete-job", "local")
            executor = object.__new__(WorkerJobExecutor)
            executor.command_store = store
            executor.publisher = publisher
            executor.profile_manager = SimpleNamespace(
                runtime=lambda _profile: SimpleNamespace(
                    config=SimpleNamespace(
                        export_pending_dir=pending,
                        export_failed_dir=failed,
                    )
                )
            )
            executor._job_cancelled = lambda _job_id: False

            result = executor._artifact_delete(
                {
                    "job_id": "artifact-delete-job",
                    "profile": "default",
                    "payload": {"artifact_keys": ["one.json"]},
                }
            )
            self.assertEqual(
                result, {"deleted": ["one.json"], "missing": [], "failed": []}
            )
            self.assertFalse((pending / "one.json").exists())

            # This is the durable intent for the next item when the process
            # disappears between unlink and its completion event.
            publisher.emit(
                "artifact-delete-job",
                "running",
                "artifact.delete.started",
                result={"artifact_key": "two.json"},
            )
            publisher.emit(
                "artifact-delete-job",
                "running",
                "artifact.delete.started",
                result={"artifact_key": "three.json"},
            )
            # Simulate a worker restart after unlink committed but before the
            # corresponding completion event reached the durable outbox.
            (pending / "three.json").unlink()
            store.recover_startup()
            executor._publish_command_recoveries()
            # A process restart in the old emit→mark gap used to append a
            # second terminal event. The recovery outbox/fence now commit as
            # one SQLite transaction, so another startup is a no-op.
            executor._publish_command_recoveries()

            with store._db() as db:
                rows = db.execute(
                    "SELECT sequence,event_json FROM worker_event_outbox "
                    "WHERE job_id=? ORDER BY sequence",
                    ("artifact-delete-job",),
                ).fetchall()
            events = [json.loads(row["event_json"]) for row in rows]
            event_types = [event["event_type"] for event in events]
            self.assertEqual(
                event_types,
                [
                    "artifact.delete.started",
                    "artifact.delete.completed",
                    "artifact.delete.started",
                    "artifact.delete.started",
                    "artifact.delete.missing",
                    "worker.restart_interrupted",
                ],
            )
            self.assertEqual(events[1]["result"]["artifact_key"], "one.json")
            self.assertEqual(events[2]["result"]["artifact_key"], "two.json")
            self.assertEqual(events[3]["result"]["artifact_key"], "three.json")
            self.assertEqual(events[4]["result"]["artifact_key"], "three.json")
            recovered_items = events[-1]["result"]["value"]["artifact_delete_recovery"]["items"]
            self.assertEqual(
                recovered_items,
                [
                    {"artifact_key": "two.json", "status": "present"},
                    {"artifact_key": "three.json", "status": "missing"},
                ],
            )
            self.assertEqual(
                events[-1]["progress"]["restart_recovery"]["status"],
                "needs_reconciliation",
            )

    def test_artifact_delete_reports_unlink_failure_without_hiding_catalog_item(self):
        with TemporaryDirectory(prefix="artifact-delete-failure-", dir="/var/tmp") as root:
            root_path = Path(root)
            pending = root_path / "pending"
            failed = root_path / "failed"
            pending.mkdir()
            failed.mkdir()
            (pending / "blocked.json").write_text("{}", encoding="utf-8")
            emitted = []
            executor = object.__new__(WorkerJobExecutor)
            executor.profile_manager = SimpleNamespace(
                runtime=lambda _profile: SimpleNamespace(
                    config=SimpleNamespace(
                        export_pending_dir=pending,
                        export_failed_dir=failed,
                    )
                )
            )
            executor.publisher = SimpleNamespace(
                emit=lambda *args, **kwargs: emitted.append((args, kwargs))
            )
            executor._job_cancelled = lambda _job_id: False
            original_unlink = Path.unlink

            def deny_one_file(path, *args, **kwargs):
                if path.name == "blocked.json":
                    raise PermissionError("do not expose this filesystem detail")
                return original_unlink(path, *args, **kwargs)

            with patch.object(Path, "unlink", deny_one_file):
                result = executor._artifact_delete(
                    {
                        "job_id": "delete-job",
                        "profile": "default",
                        "payload": {"artifact_key": "blocked.json"},
                    }
                )

            self.assertEqual(
                result,
                {
                    "deleted": [],
                    "missing": [],
                    "failed": [
                        {"artifact_key": "blocked.json", "reason_code": "UNLINK_FAILED"}
                    ],
                },
            )
            self.assertTrue((pending / "blocked.json").is_file())
            self.assertEqual(
                [call[0][2] for call in emitted],
                ["artifact.delete.started", "artifact.delete.failed"],
            )
            self.assertNotIn("do not expose", str(emitted))

    def test_storage_recovery_batches_and_terminal_event_are_fenced_together(self):
        with TemporaryDirectory(prefix="storage-recovery-fence-", dir="/var/tmp") as root:
            store = WorkerCommandStore(Path(root) / "commands.sqlite3")
            envelope = {
                "command_id": "storage-recovery-command",
                "operation_id": "operation-1",
                "job_id": "storage-recovery-job",
                "attempt": 1,
                "dispatch_token": "private-token",
                "event_sequence_start": 5,
                "job": {
                    "kind": "storage_upload",
                    "profile": "default",
                    "worker": "local",
                    "actor_user_id": 1,
                    "payload": {
                        "provider": "telegram",
                        "transfer_mode": "copy",
                        "folder_path": "batch",
                    },
                },
            }
            store.accept(envelope)
            store.set_status(
                "storage-recovery-command", "running", only_from=("accepted",)
            )
            store.record_storage_upload_item(
                "storage-recovery-command",
                "one.bin",
                file_name="one.bin",
                status="succeeded",
                attempt=1,
                profile="default",
                result_item={"provider": "telegram", "channel_message_id": 71},
            )
            store.recover_startup()
            publisher = WorkerEventPublisher("http://unused", "unused")
            publisher.attach_outbox(store)
            executor = object.__new__(WorkerJobExecutor)
            executor.command_store = store
            executor.publisher = publisher

            executor._publish_storage_upload_recoveries()
            executor._publish_storage_upload_recoveries()

            with store._db() as db:
                rows = db.execute(
                    "SELECT sequence,event_json FROM worker_event_outbox "
                    "WHERE job_id=? ORDER BY sequence",
                    ("storage-recovery-job",),
                ).fetchall()
                command = db.execute(
                    "SELECT phase FROM worker_commands WHERE command_id=?",
                    ("storage-recovery-command",),
                ).fetchone()
            events = [json.loads(row["event_json"]) for row in rows]
            self.assertEqual(
                [event["event_type"] for event in events],
                ["storage.recovery_batch", "storage.batch_interrupted"],
            )
            self.assertEqual([row["sequence"] for row in rows], [6, 7])
            self.assertEqual(command["phase"], "reconciliation_reported")

    def test_storage_upload_cancel_targets_upload_clients_of_local_senders(self):
        calls = {"default": [], "ruth2": []}
        emitted = []

        class TdlClient:
            def __init__(self, profile):
                self.profile = profile

            def interrupt_current(self, owner_job_id=None):
                calls[self.profile].append(owner_job_id)
                return self.profile == "ruth2"

        runtimes = {
            profile: SimpleNamespace(
                upload_tdl_client=TdlClient(profile),
                export_tdl_client=SimpleNamespace(
                    interrupt_current=lambda *_args: self.fail("export lane must not be interrupted")
                ),
            )
            for profile in calls
        }
        executor = object.__new__(WorkerJobExecutor)
        executor._durable_admission_lock = threading.RLock()
        executor.command_store = SimpleNamespace(
            request_cancel_by_job=lambda job_id, **_kwargs: {
                "command_id": "command-1",
                "status": "cancelling",
            }
        )
        executor._lock = threading.RLock()
        executor._active = {"job-1": ("default", "storage_upload")}
        executor._active_commands = {
            "job-1": {
                "kind": "storage_upload",
                "payload": {"_tdl_sender_profiles": ["ruth2", "default"]},
            }
        }
        executor._utility_runners = {}
        executor._rclone_runners = {}
        executor._quick_export_clients = {}
        executor._quick_download_clients = {}
        executor._quick_active = set()
        executor._quick_thumbnail_builders = {}
        executor._pause_events = {}
        executor._paused_pending_ids = set()
        executor._cancel_requested = set()
        executor._jobs = SimpleNamespace(cancel_pending=lambda _job_id: False)
        executor.publisher = SimpleNamespace(
            emit=lambda *args, **kwargs: emitted.append((args, kwargs))
        )
        executor.profile_manager = SimpleNamespace(runtime=lambda profile: runtimes[profile])
        executor.available_storage_profiles = lambda: ["default", "ruth2"]
        executor._write_quick_log_line = lambda *_args: None
        executor._pause_events = {}
        executor._paused_pending_ids = set()

        self.assertTrue(executor.cancel("job-1"))
        self.assertEqual(calls, {"default": ["job-1"], "ruth2": ["job-1"]})
        self.assertEqual(emitted[0][0][2], "cancel.requested")

    def test_lite_storage_upload_cancel_targets_current_worker_inventory(self):
        calls = {"default": [], "ruth2": []}

        class TdlClient:
            def __init__(self, profile):
                self.profile = profile

            def interrupt_current(self, owner_job_id=None):
                calls[self.profile].append(owner_job_id)
                return self.profile == "ruth2"

        runtimes = {
            profile: SimpleNamespace(upload_tdl_client=TdlClient(profile))
            for profile in calls
        }
        executor, _requests, emitted = self._active_cancel_executor(
            "storage_upload",
            {
                "_tdl_sender_profiles_use_worker_inventory": True,
                "_tdl_sender_profiles": ["default"],
            },
            ["default", "ruth2"],
            runtimes,
        )

        self.assertTrue(executor.cancel("job-1"))
        self.assertEqual(calls, {"default": ["job-1"], "ruth2": ["job-1"]})
        self.assertEqual(emitted[0][0][2], "cancel.requested")

    def test_non_cancellable_active_job_is_not_marked_cancelling(self):
        requested = []
        executor = object.__new__(WorkerJobExecutor)
        executor._lock = threading.RLock()
        executor._active = {"job-1": ("default", "download_clear_failed")}
        executor._active_commands = {}
        executor._pause_events = {}
        executor._paused_pending_ids = set()
        executor.command_store = SimpleNamespace(
            request_cancel_by_job=lambda job_id: requested.append(job_id)
        )
        executor._durable_admission_lock = threading.RLock()

        self.assertFalse(executor.cancel("job-1"))
        self.assertEqual(requested, [])

    def test_late_cancel_for_old_attempt_does_not_interrupt_active_retry(self):
        with TemporaryDirectory() as folder:
            store = WorkerCommandStore(Path(folder) / "commands.db")
            first = {
                "command_id": "retry-command-1",
                "job_id": "retry-job",
                "attempt": 1,
                "dispatch_token": "token-1",
                "job": {
                    "kind": "export",
                    "profile": "default",
                    "worker": "local",
                    "actor_user_id": 42,
                    "payload": {},
                },
            }
            store.accept(first)
            store.finish("retry-command-1", "cancelled")
            second = {**first, "command_id": "retry-command-2", "attempt": 2, "dispatch_token": "token-2"}
            store.accept(second)

            executor = object.__new__(WorkerJobExecutor)
            executor._durable_admission_lock = threading.RLock()
            executor.command_store = store
            executor._lock = threading.RLock()
            executor._active = {"retry-job": ("default", "export")}
            executor._active_commands = {"retry-job": {"kind": "export", "attempt": 2}}
            executor._finalizing = set()
            executor._cancel_requested = set()

            self.assertFalse(executor.cancel("retry-job", attempt=1))
            self.assertNotIn("retry-job", executor._cancel_requested)
            self.assertEqual(store.get("retry-command-2")["status"], "accepted")

    def test_late_cancel_for_old_attempt_does_not_remove_queued_or_paused_retry(self):
        for paused in (False, True):
            with self.subTest(paused=paused), TemporaryDirectory() as folder:
                store = WorkerCommandStore(Path(folder) / "commands.db")
                first = {
                    "command_id": "retry-command-1",
                    "job_id": "retry-job",
                    "attempt": 1,
                    "dispatch_token": "token-1",
                    "job": {
                        "kind": "export",
                        "profile": "default",
                        "worker": "local",
                        "actor_user_id": 42,
                        "payload": {},
                    },
                }
                store.accept(first)
                store.finish("retry-command-1", "cancelled")
                store.accept({
                    **first,
                    "command_id": "retry-command-2",
                    "attempt": 2,
                    "dispatch_token": "token-2",
                })
                pending_cancel_calls = []
                pause_event = threading.Event()
                if paused:
                    pause_event.set()
                executor = object.__new__(WorkerJobExecutor)
                executor._durable_admission_lock = threading.RLock()
                executor.command_store = store
                executor._lock = threading.RLock()
                executor._active = {}
                executor._active_commands = {}
                executor._finalizing = set()
                executor._cancel_requested = set()
                executor._pause_events = {"retry-job": pause_event} if paused else {}
                executor._paused_pending_ids = {"retry-job"} if paused else set()
                executor._jobs = SimpleNamespace(
                    cancel_pending=lambda job_id: pending_cancel_calls.append(job_id) or True
                )

                self.assertFalse(executor.cancel("retry-job", attempt=1))
                self.assertEqual(pending_cancel_calls, [])
                self.assertEqual(store.get("retry-command-2")["status"], "accepted")
                if paused:
                    self.assertTrue(pause_event.is_set())
                    self.assertIn("retry-job", executor._paused_pending_ids)

    def test_tts_cancel_targets_selected_and_fallback_export_clients(self):
        calls = {"default": [], "archive": []}

        class TdlClient:
            def __init__(self, profile):
                self.profile = profile

            def interrupt_current(self, owner_job_id=None):
                calls[self.profile].append(owner_job_id)
                return self.profile == "archive"

        runtimes = {
            profile: SimpleNamespace(export_tdl_client=TdlClient(profile))
            for profile in calls
        }
        executor, _, emitted = self._active_cancel_executor(
            "tts", {"_tdl_sender_profiles": ["archive"]}, ["default", "archive"], runtimes
        )

        self.assertTrue(executor.cancel("job-1"))
        self.assertEqual(calls, {"default": ["job-1"], "archive": ["job-1"]})
        self.assertEqual(emitted[0][0][2], "cancel.requested")

    def test_backup_node_cancel_targets_the_actual_sorted_uploader(self):
        calls = {"default": [], "archive": []}
        archive_calls = []

        class TdlClient:
            def __init__(self, profile):
                self.profile = profile

            def interrupt_current(self, owner_job_id=None):
                calls[self.profile].append(owner_job_id)
                return True

        runtimes = {
            profile: SimpleNamespace(export_tdl_client=TdlClient(profile))
            for profile in calls
        }
        executor, _, emitted = self._active_cancel_executor(
            "backup_node", {}, ["default", "archive"], runtimes
        )
        executor._backup_services = {
            "job-1": SimpleNamespace(
                cancel_current=lambda owner_job_id: archive_calls.append(owner_job_id) or True
            )
        }

        self.assertTrue(executor.cancel("job-1"))
        self.assertEqual(calls, {"default": [], "archive": ["job-1"]})
        self.assertEqual(archive_calls, ["job-1"])
        self.assertEqual(emitted[0][0][2], "cancel.requested")

    def test_backup_verify_binds_tdl_process_to_job_and_preflight(self):
        observed = []

        class Recorder:
            job_id = "backup-verify-job"

            def preflight(self):
                observed.append("preflight")

            def command_started(self, command, log_prefix, context=None):
                observed.append(("started", command, context))
                return "command-1"

            def command_completed(self, *args, **kwargs):
                return None

        class Client:
            output_callback = None
            command_callback = None
            progress_callback = None

        with TemporaryDirectory(prefix="backup-verify-test-", dir="/var/tmp") as root:
            client = Client()
            runtime = SimpleNamespace(
                export_operation_lock=threading.RLock(),
                download_operation_lock=threading.RLock(),
                export_tdl_client=client,
            )
            emitted = []
            executor = object.__new__(WorkerJobExecutor)
            executor.config = SimpleNamespace(backup_node_name="local", temp_root=root)
            executor.profile_manager = SimpleNamespace(runtime=lambda _profile: runtime)
            executor.publisher = SimpleNamespace(
                emit=lambda *args, **kwargs: emitted.append((args, kwargs))
            )
            executor._job_log = SimpleNamespace(audit=Recorder())
            executor._append_job_log = lambda *_args: None
            executor.diagnose_profile_tdl = lambda _profile: {"ready": True}
            executor._profile_sessions = SimpleNamespace(test_backup_session=lambda *_args: True)

            def fake_download(active_client, **_kwargs):
                callback = active_client.command_callback
                self.assertEqual(callback.job_id, "backup-verify-job")
                callback.preflight()
                callback.command_started(["tdl", "export"], "backup verification")

            command = {
                "job_id": "backup-verify-job",
                "profile": "default",
                "payload": {
                    "run_id": "run-1",
                    "node_name": "local",
                    "parts": [],
                    "run_record": {},
                    "password": "temporary",
                    "channel_ref": "-1001",
                },
            }
            with (
                patch.object(executor_backup_verify, "download_backup_parts", fake_download),
                patch.object(
                    executor_backup_verify,
                    "verify_profile_backup",
                    return_value={"status": "verified", "part_count": 0},
                ),
            ):
                result = executor._backup_verify(command)

        self.assertEqual(result["report"]["status"], "verified")
        self.assertEqual(observed[0], "preflight")
        self.assertEqual(observed[1][0], "started")
        self.assertEqual(observed[1][2], {"profile": "default", "runtime": "backup_verify"})

    def test_scoped_command_callback_preserves_job_owner_and_preflight(self):
        calls = []

        class Recorder:
            job_id = "job-owner"

            def preflight(self):
                calls.append("preflight")

            def command_started(self, command, log_prefix, context=None):
                return None

            def command_completed(self, *args, **kwargs):
                return None

        callback = ScopedCommandMilestoneRecorder(Recorder(), runtime="download")
        self.assertEqual(callback.job_id, "job-owner")
        preflight_command(callback)
        self.assertEqual(calls, ["preflight"])

    def test_cancel_checkpoint_prevents_a_following_subprocess_from_spawning(self):
        class CancelledBeforeCommand:
            job_id = "job-owner"

            def preflight(self):
                raise RuntimeError("cancelled before next command")

        with patch("tme3bot.tdl.subprocess.Popen") as spawn:
            with self.assertRaisesRegex(RuntimeError, "before next command"):
                SubprocessRunner().run(
                    ["example-command"],
                    command_callback=CancelledBeforeCommand(),
                )
        spawn.assert_not_called()

    def test_recovery_publishes_one_failed_worker_outcome_without_replaying_command(self):
        emitted = []
        marked = []
        command = {
            "command_id": "command-1",
            "job_id": "job-1",
            "attempt": 2,
            "dispatch_token": "private-dispatch-token",
            "event_sequence_start": 41,
            "kind": "storage_download",
            "worker": "remote-1",
            "phase": "needs_reconciliation",
            "checkpoint": {"progress": {"phase": "downloading"}},
        }
        executor = object.__new__(WorkerJobExecutor)
        executor.command_store = SimpleNamespace(
            list_recovery_commands=lambda: [command],
            mark_recovery_reported=lambda command_id: marked.append(command_id) or True,
        )
        executor.publisher = SimpleNamespace(
            begin=lambda *args: emitted.append(("begin", args)),
            bind_command=lambda *args: emitted.append(("bind", args)),
            bind_job_worker=lambda *args: emitted.append(("worker", args)),
            emit=lambda *args, **kwargs: emitted.append(("emit", args, kwargs)),
        )

        executor._publish_command_recoveries()

        event = next(item for item in emitted if item[0] == "emit")
        self.assertIn(("begin", ("job-1", 41)), emitted)
        self.assertEqual(event[1][1], "failed")
        self.assertEqual(event[1][2], "worker.restart_interrupted")
        self.assertEqual(event[2]["progress"]["previous_phase"], "downloading")
        self.assertEqual(
            event[2]["error"]["code"], "WORKER_RESTART_RECONCILIATION_REQUIRED"
        )
        self.assertNotIn("private-dispatch-token", str(event))
        self.assertEqual(marked, ["command-1"])


class WorkerJobCompactionLoggingTests(unittest.TestCase):
    def _minimal_executor(self):
        emitted = []
        executor = object.__new__(WorkerJobExecutor)
        executor.config = SimpleNamespace(
            backup_node_name="local",
            rclone_config_path="/tmp/rclone.conf",
            job_stall_timeout_seconds=600,
        )
        executor._lock = threading.RLock()
        executor._process_control_lock = threading.RLock()
        executor._quick_log_state_lock = threading.RLock()
        executor._quick_log_paths = {}
        executor._quick_log_locks = {}
        executor._quick_log_named_progress = {}
        executor._active = {}
        executor._active_commands = {}
        executor._pause_events = {}
        executor._log_snapshots = {}
        executor._known = set()
        executor._utility_runners = {}
        executor._rclone_runners = {}
        executor._quick_thumbnail_builders = {}
        executor._quick_export_clients = {}
        executor._quick_download_clients = {}
        executor._quick_active = set()
        executor._quick_stage_jobs = {}
        executor._cancel_requested = set()
        executor._cancel_observed = set()
        executor._cancel_confirmed = set()
        executor._finalizing = set()
        executor._paused_pending_ids = set()
        executor._job_log = threading.local()
        executor.command_store = SimpleNamespace(
            mark_running=lambda _cid: None,
            get=lambda _cid: None,
            finish=lambda _cid, _status: None,
        )
        executor.publisher = SimpleNamespace(
            emit=lambda *args, **kwargs: emitted.append((args, kwargs)),
            forget=lambda _jid: None,
            unregister_audit_callback=lambda _jid: None,
        )
        executor._before_job_command = lambda _jid: None
        executor._quick_log_path = lambda _cmd: None
        executor._append_job_log = lambda line: executor._job_log.snapshot.add(line)
        executor._wait_if_paused = lambda _jid: None
        executor._worker_heartbeat_loop = lambda *_args: None
        executor._require_local_job_session = lambda _cmd: None
        executor._cancellation_was_effective = (
            lambda jid, cancelled_before_execute=False: jid in executor._cancel_requested
        )
        executor._quick_terminal_phase = lambda _cmd, fallback: fallback
        executor._quick_staging_path = lambda _cmd: None
        executor._cancel_error = lambda _cmd: "Job dibatalkan."
        executor._failed = lambda cmd, exc, **_kwargs: emitted.append(
            ((str(cmd["job_id"]), "failed", "failed"), {"error": {"message": str(exc)}})
        )
        return executor, emitted

    def test_job_log_snapshot_strips_tme3_progress_and_tail_value_bounds_lines_and_bytes(self) -> None:
        snapshot = JobLogSnapshot()
        snapshot.add('TME3_PROGRESS {"phase":"extracting","percent":15}')
        snapshot.add('   TME3_PROGRESS {"phase":"converting","percent":80}')
        snapshot.add("TME3_PROGRESS")
        for idx in range(350):
            snapshot.add(f"line-{idx:03d}")

        full = snapshot.value()
        self.assertEqual(full["line_count"], 350)
        self.assertFalse(any("TME3_PROGRESS" in line for line in full["lines"]))

        tail = snapshot.tail_value(max_lines=300, max_characters=131_072)
        self.assertEqual(tail["order"], "newest_first")
        self.assertTrue(tail["truncated"])
        self.assertEqual(tail["line_count"], 300)
        self.assertEqual(len(tail["lines"]), 300)
        self.assertEqual(tail["lines"][0], "line-349")
        self.assertEqual(tail["lines"][-1], "line-050")
        self.assertFalse(any("TME3_PROGRESS" in line for line in tail["lines"]))

        byte_snapshot = JobLogSnapshot()
        for idx in range(200):
            byte_snapshot.add(f"{idx:03d}-" + ("x" * 996))
        byte_tail = byte_snapshot.tail_value(max_lines=300, max_characters=131_072)
        self.assertTrue(byte_tail["truncated"])
        self.assertLessEqual(sum(len(line) + 1 for line in byte_tail["lines"]), 131_072)
        self.assertEqual(byte_tail["line_count"], len(byte_tail["lines"]))
        self.assertEqual(byte_tail["lines"][0][:3], "199")

    def test_run_omits_log_snapshot_on_succeeded_and_emits_bounded_snapshot_on_failed_and_cancelled(self) -> None:
        # 1) Succeeded job must NOT emit log.snapshot
        executor_ok, emitted_ok = self._minimal_executor()

        def ok_execute(_cmd):
            for idx in range(320):
                executor_ok._job_log.snapshot.add(f"ok-line-{idx}")
            executor_ok._job_log.snapshot.add('TME3_PROGRESS {"phase":"done"}')
            return {}

        executor_ok._execute = ok_execute
        executor_ok._run({"job_id": "job-ok", "profile": "default", "kind": "export", "payload": {}}, set())
        self.assertFalse(any(call[0][2] == "log.snapshot" for call in emitted_ok))
        self.assertEqual(emitted_ok[-1][0][1:], ("succeeded", "completed"))

        # 2) Failed job via utility outcome AND via exception MUST emit bounded log.snapshot (300 lines, no TME3_PROGRESS)
        for mode in ("utility_outcome", "storage_outcome", "exception"):
            executor_err, emitted_err = self._minimal_executor()

            def err_execute(_cmd, *, _mode=mode):
                executor_err._job_log.snapshot.add('TME3_PROGRESS {"phase":"failing"}')
                for idx in range(325):
                    executor_err._job_log.snapshot.add(f"err-{_mode}-{idx:03d}")
                if _mode == "utility_outcome":
                    return {
                        "utility": "extract",
                        "outcome": "failed",
                        "summary": {"archives_processed": 1, "archives_succeeded": 0, "archives_failed": 1},
                    }
                if _mode == "storage_outcome":
                    return {"outcome": "partial_failure", "total": 2, "succeeded": 1}
                raise RuntimeError("boom failure")

            executor_err._execute = err_execute
            kind = "utility" if mode == "utility_outcome" else "storage_upload" if mode == "storage_outcome" else "export"
            payload = {"utility": "extract"} if mode == "utility_outcome" else {}
            executor_err._run({"job_id": f"job-{mode}", "profile": "default", "kind": kind, "payload": payload}, set())
            snapshots = [call for call in emitted_err if call[0][2] == "log.snapshot"]
            self.assertEqual(len(snapshots), 1, f"expected one log.snapshot for {mode}")
            log_payload = snapshots[0][1]["result"]["log"]
            self.assertEqual(log_payload["line_count"], 300)
            self.assertTrue(log_payload["truncated"])
            self.assertEqual(log_payload["order"], "newest_first")
            self.assertFalse(any("TME3_PROGRESS" in line for line in log_payload["lines"]))
            snapshot_idx = emitted_err.index(snapshots[0])
            terminal_idx = next(i for i, c in enumerate(emitted_err) if c[0][1] == "failed")
            self.assertLess(snapshot_idx, terminal_idx)

        # 3) Cancelled job MUST emit bounded log.snapshot
        executor_cancel, emitted_cancel = self._minimal_executor()

        def cancel_execute(_cmd):
            for idx in range(310):
                executor_cancel._job_log.snapshot.add(f"cancel-line-{idx}")
            executor_cancel._cancel_requested.add("job-cancel")
            return {}

        executor_cancel._execute = cancel_execute
        executor_cancel._run({"job_id": "job-cancel", "profile": "default", "kind": "export", "payload": {}}, set())
        cancel_snapshots = [call for call in emitted_cancel if call[0][2] == "log.snapshot"]
        self.assertEqual(len(cancel_snapshots), 1)
        self.assertEqual(cancel_snapshots[0][1]["result"]["log"]["line_count"], 300)
        cancel_idx = emitted_cancel.index(cancel_snapshots[0])
        term_cancel_idx = next(i for i, c in enumerate(emitted_cancel) if c[0][1] == "cancelled")
        self.assertLess(cancel_idx, term_cancel_idx)

    def test_utility_executor_omits_archive_completed_and_item_completed_for_non_media_utility(self) -> None:
        executor, emitted = self._minimal_executor()
        executor._command_callback = lambda: None
        with TemporaryDirectory(prefix="utility-milestones-", dir="/var/tmp") as root:
            folder = Path(root) / "extract-dir"
            folder.mkdir()
            executor._workspace_path = lambda raw, require_absolute=True: Path(raw)

            class FakeRunner:
                def __init__(self, *_args, progress_callback=None, **_kwargs):
                    self.progress_callback = progress_callback

                def run(self, *_args, **_kwargs):
                    assert self.progress_callback is not None
                    self.progress_callback({"phase": "archive_completed", "name": "ok.7z", "index": 1, "total": 2})
                    self.progress_callback({"phase": "item_completed", "name": "ok.bin", "index": 1, "total": 2})
                    self.progress_callback({"phase": "item_skipped", "name": "skip.bin", "index": 1, "total": 2})
                    self.progress_callback({"phase": "archive_failed", "name": "bad.7z", "error": "Wrong password", "index": 2, "total": 2})
                    self.progress_callback({"phase": "item_failed", "name": "bad.bin", "error": "Corrupt", "index": 2, "total": 2})
                    return UtilityResult(
                        utility="extract",
                        succeeded=[],
                        failed={str(folder): "1 arsip gagal"},
                        details=[],
                        summary={"archives_processed": 2, "archives_succeeded": 1, "archives_partial": 0, "archives_failed": 1},
                        outcome="partial_failure",
                        archive_results=[],
                    )

            with patch("tme3bot.worker.executor_utility.UtilityRunner", FakeRunner):
                executor._utility(
                    {
                        "job_id": "utility-extract-1",
                        "profile": "default",
                        "payload": {"utility": "extract", "folders": [str(folder)]},
                    }
                )

        event_types = [call[0][2] for call in emitted]
        self.assertNotIn("archive_completed", event_types)
        self.assertNotIn("item_completed", event_types)
        self.assertNotIn("item_skipped", event_types)
        self.assertIn("archive_failed", event_types)
        self.assertIn("item_failed", event_types)

    def test_backup_verify_omits_backup_verify_report_milestone(self) -> None:
        executor, emitted = self._minimal_executor()
        with TemporaryDirectory(prefix="backup-verify-omit-", dir="/var/tmp") as root:
            executor.config = SimpleNamespace(backup_node_name="local", temp_root=root)
            executor.profile_manager = SimpleNamespace(
                runtime=lambda _p: SimpleNamespace(
                    export_operation_lock=threading.RLock(),
                    download_operation_lock=threading.RLock(),
                    export_tdl_client=SimpleNamespace(
                        output_callback=None,
                        command_callback=None,
                        progress_callback=None,
                    ),
                )
            )
            executor.diagnose_profile_tdl = lambda _p: {"ready": True}
            executor._profile_sessions = SimpleNamespace(test_backup_session=lambda *_args: True)

            command = {
                "job_id": "backup-verify-no-milestone",
                "profile": "default",
                "payload": {
                    "run_id": "run-1",
                    "node_name": "local",
                    "parts": [],
                    "run_record": {},
                    "password": "temporary",
                    "channel_ref": "-1001",
                },
            }
            with (
                patch.object(executor_backup_verify, "download_backup_parts", lambda *a, **k: None),
                patch.object(
                    executor_backup_verify,
                    "verify_profile_backup",
                    return_value={"status": "verified", "part_count": 0},
                ),
            ):
                result = executor._backup_verify(command)

        self.assertEqual(result["report"]["status"], "verified")
        self.assertNotIn("backup.verify.report", [call[0][2] for call in emitted])

    def test_command_completed_and_quick_log_strip_tme3_progress(self) -> None:
        from tme3bot.worker.executor_support import CommandMilestoneRecorder

        emitted = []
        publisher = SimpleNamespace(emit=lambda *args, **kwargs: emitted.append((args, kwargs)))
        recorder = CommandMilestoneRecorder(publisher, "cmd-progress-1", [])
        recorder.command_completed(
            ["ffmpeg", "-i", "in.mkv"],
            1,
            'before\nTME3_PROGRESS {"phase":"converting","percent":10}\n  TME3_PROGRESS {"x":1}\nTME3_PROGRESS\nafter',
            1.2,
            "utility-video",
        )
        self.assertEqual(len(emitted), 1)
        output_tail = emitted[0][1]["result"]["output_tail"]
        self.assertEqual(output_tail, ["before", "after"])

        executor, _ = self._minimal_executor()
        with TemporaryDirectory(prefix="quick-log-strip-", dir="/var/tmp") as root:
            log_path = Path(root) / "quick.log"
            executor._write_quick_log_line("q-1", 'TME3_PROGRESS {"phase":"exporting"}', fallback_path=log_path)
            executor._write_quick_log_line("q-1", "real quick line", fallback_path=log_path)
            contents = log_path.read_text(encoding="utf-8")
        self.assertNotIn("TME3_PROGRESS", contents)
        self.assertIn("real quick line", contents)


if __name__ == "__main__":
    unittest.main()
