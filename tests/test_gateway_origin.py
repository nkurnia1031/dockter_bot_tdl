import json
import sqlite3
import threading
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from tme3bot.api.worker import WorkerContext, create_worker_app
from tme3bot.application.gateway_origin_updates import GatewayOriginUpdates
from tme3bot.infrastructure.http_client import JsonHttpError
from tme3bot.worker.gateway_origin import GatewayOrigin
from tme3bot.worker.command_store import WorkerCommandStore
from tme3bot.worker.executor_support import WorkerEventPublisher
from tme3bot.worker.profile_distribution_events import ProfileDistributionEventReporter
from tme3bot.worker_registry import WorkerRegistry


class GatewayOriginTests(unittest.TestCase):
    def test_gateway_cutover_keeps_worker_job_running_and_replays_event_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worker_origin_path = root / "gateway-origin.json"
            worker_origin = GatewayOrigin(
                worker_origin_path, "https://gateway-old.example"
            )
            worker_client = TestClient(
                create_worker_app(
                    WorkerContext(
                        SimpleNamespace(worker_api_token="worker-token"),
                        object(),
                        worker_origin,
                    )
                )
            )

            registry = WorkerRegistry(root / "workers.json")
            registry.upsert(
                "remote-2", "https://worker-api.example", "worker-token"
            )
            registry.migrate_identity(
                "remote-2", "worker-api.example", preserve_previous_alias=True
            )

            class Dispatcher:
                def update_gateway_origin(self, worker, origin):
                    self_name = registry.resolve_name(worker)
                    if self_name != "worker-api.example":
                        raise AssertionError("Gateway selected the wrong worker")
                    response = worker_client.put(
                        "/internal/v1/gateway/origin",
                        headers={"Authorization": "Bearer worker-token"},
                        json={"origin": origin},
                    )
                    response.raise_for_status()
                    return response.json()

            fixed_now = datetime(2026, 11, 30, tzinfo=timezone.utc)
            cutover = GatewayOriginUpdates(
                registry,
                Dispatcher(),
                clock=lambda: fixed_now,
            ).update(
                "https://gateway-new.example",
                workers=["remote-2"],
            )
            self.assertEqual(cutover["items"][0]["status"], "acknowledged")
            self.assertEqual(worker_origin.get(), "https://gateway-new.example")
            self.assertEqual(
                GatewayOrigin(worker_origin_path, "https://gateway-old.example").get(),
                "https://gateway-new.example",
            )

            journal = WorkerCommandStore(root / "worker-journal.sqlite3")
            envelope = {
                "command_id": "cutover-command",
                "operation_id": "cutover-operation",
                "job_id": "cutover-job",
                "attempt": 1,
                "dispatch_token": "dispatch-token",
                "event_sequence_start": 1,
                "execution_plan": {"resource_keys": []},
                "job": {
                    "kind": "export",
                    "profile": "default",
                    "actor_user_id": 42,
                    "worker": "worker-api.example",
                    "payload": {"url": "https://t.me/c/1/2"},
                },
            }
            journal.accept(envelope)
            journal.set_status("cutover-command", "running")
            publisher = WorkerEventPublisher(worker_origin.get, "internal-token")
            publisher.attach_outbox(journal)
            publisher.bind_job_worker("cutover-job", "worker-api.example")
            publisher.bind_command(
                "cutover-job", "cutover-command", 1, "dispatch-token"
            )

            gateway_db = root / "gateway-events.sqlite3"
            with sqlite3.connect(gateway_db) as db:
                db.execute(
                    "CREATE TABLE applied_events (job_id TEXT, sequence INTEGER, "
                    "PRIMARY KEY(job_id, sequence))"
                )

            first_request = threading.Event()
            reconnect = threading.Event()
            event_applied = threading.Event()
            event_acknowledged = threading.Event()
            requests = []
            retry_schedule = []
            attempts = {"count": 0}
            original_retry = journal.retry_event

            class FixedDateTime:
                @classmethod
                def now(cls, tz=None):
                    return fixed_now

            def request_json(origin, token, method, path, payload, **_kwargs):
                self.assertEqual(origin, "https://gateway-new.example")
                self.assertEqual(token, "internal-token")
                self.assertEqual(method, "POST")
                self.assertEqual(path, "/internal/v1/jobs/cutover-job/events")
                requests.append((origin, payload["sequence"]))
                attempts["count"] += 1
                if attempts["count"] == 1:
                    first_request.set()
                    if not reconnect.wait(3):
                        raise TimeoutError("Gateway did not reconnect")
                    raise ConnectionError("Gateway was offline")

                with sqlite3.connect(gateway_db) as db:
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO applied_events(job_id, sequence) "
                        "VALUES (?, ?)",
                        ("cutover-job", payload["sequence"]),
                    ).rowcount
                if inserted:
                    event_applied.set()
                if attempts["count"] == 2:
                    # Gateway applied the event, but its acknowledgement was lost.
                    raise TimeoutError("Gateway acknowledgement was lost")
                event_acknowledged.set()
                return {"accepted": True}

            def retry_with_controlled_clock(event_id, lease_token, error_type):
                with journal._write_transaction() as db:
                    db.execute(
                        "UPDATE worker_event_outbox SET attempts=100 WHERE id=?",
                        (event_id,),
                    )
                with patch(
                    "tme3bot.worker.command_store.datetime", FixedDateTime
                ):
                    retried = original_retry(event_id, lease_token, error_type)
                if retried:
                    with journal._db() as db:
                        scheduled = db.execute(
                            "SELECT available_at FROM worker_event_outbox WHERE id=?",
                            (event_id,),
                        ).fetchone()["available_at"]
                    retry_schedule.append(datetime.fromisoformat(scheduled))
                    with journal._write_transaction() as db:
                        db.execute(
                            "UPDATE worker_event_outbox SET available_at=? WHERE id=?",
                            (
                                (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                                event_id,
                            ),
                        )
                return retried

            work = []
            try:
                with patch(
                    "tme3bot.worker.executor_support.request_json",
                    side_effect=request_json,
                ), patch.object(
                    journal, "retry_event", side_effect=retry_with_controlled_clock
                ):
                    publisher.start_sender()
                    journal.mark_running("cutover-command")
                    work.append("accepted job executed")
                    publisher.emit(
                        "cutover-job",
                        "succeeded",
                        "command.completed",
                        result={"value": {"items_completed": 1}},
                    )
                    journal.finish("cutover-command", "succeeded")

                    self.assertTrue(first_request.wait(3))
                    self.assertEqual(work, ["accepted job executed"])
                    self.assertEqual(journal.get("cutover-command")["status"], "succeeded")
                    self.assertEqual(journal.pending_event_count(), 1)
                    self.assertEqual(worker_origin.get(), "https://gateway-new.example")

                    reconnect.set()
                    self.assertTrue(event_applied.wait(3))
                    self.assertTrue(event_acknowledged.wait(3))
                    deadline = time.monotonic() + 2
                    while journal.pending_event_count() and time.monotonic() < deadline:
                        time.sleep(0.01)
            finally:
                reconnect.set()
                publisher.stop_sender()
                worker_client.close()

            self.assertEqual(len(requests), 3)
            self.assertEqual(
                requests,
                [
                    ("https://gateway-new.example", 2),
                    ("https://gateway-new.example", 2),
                    ("https://gateway-new.example", 2),
                ],
            )
            self.assertEqual(
                retry_schedule,
                [fixed_now + timedelta(seconds=60), fixed_now + timedelta(seconds=60)],
            )
            with sqlite3.connect(gateway_db) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM applied_events").fetchone()[0], 1
                )
            self.assertEqual(journal.pending_event_count(), 0)

    def test_worker_gateway_origin_requires_auth_and_persists_before_acknowledging(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gateway-origin.json"
            origin = GatewayOrigin(path, "https://gateway-old.example")
            config = SimpleNamespace(worker_api_token="worker-token")
            client = TestClient(create_worker_app(WorkerContext(config, object(), origin)))

            denied = client.put(
                "/internal/v1/gateway/origin",
                json={"origin": "https://gateway-new.example"},
            )
            self.assertEqual(denied.status_code, 401)

            invalid = client.put(
                "/internal/v1/gateway/origin",
                headers={"Authorization": "Bearer worker-token"},
                json={"origin": "http://gateway-new.example"},
            )
            self.assertEqual(invalid.status_code, 422)

            updated = client.put(
                "/internal/v1/gateway/origin",
                headers={"Authorization": "Bearer worker-token"},
                json={"origin": "https://Gateway-New.Example/"},
            )

            self.assertEqual(updated.status_code, 200)
            self.assertEqual(
                updated.json(),
                {"origin": "https://gateway-new.example", "applied": True},
            )
            self.assertEqual(origin.get(), "https://gateway-new.example")
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"origin": "https://gateway-new.example"},
            )
            self.assertEqual(
                GatewayOrigin(path, "https://fallback.example").get(),
                "https://gateway-new.example",
            )

    def test_gateway_records_only_acknowledged_worker_endpoint_updates(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = WorkerRegistry(Path(directory) / "workers.json")
            registry.upsert("remote-one", "https://worker-one.example", "token-one")
            registry.migrate_identity(
                "remote-one", "worker-one.example", preserve_previous_alias=True
            )
            registry.upsert("remote-two", "https://worker-two.example", "token-two")

            class Dispatcher:
                def update_gateway_origin(self, worker, origin):
                    if worker == "remote-two":
                        raise JsonHttpError(503, "unavailable", kind="network")
                    return {"origin": origin, "applied": True}

            instant = datetime(2026, 11, 30, tzinfo=timezone.utc)
            updates = GatewayOriginUpdates(
                registry, Dispatcher(), clock=lambda: instant
            )

            result = updates.update(
                "https://gateway-new.example",
                workers=["remote-one", "remote-two"],
            )

            self.assertEqual(result["origin"], "https://gateway-new.example")
            self.assertEqual(
                [item["worker"] for item in result["items"]],
                ["worker-one.example", "remote-two"],
            )
            self.assertEqual(
                [item["status"] for item in result["items"]],
                ["acknowledged", "unapplied"],
            )
            stored = registry.list()
            self.assertEqual(
                stored["worker-one.example"]["gateway_origin_update"],
                {
                    "origin": "https://gateway-new.example",
                    "status": "acknowledged",
                    "requested_at": instant.isoformat(),
                    "acknowledged_at": instant.isoformat(),
                    "error_code": "",
                },
            )
            failed = stored["remote-two"]["gateway_origin_update"]
            self.assertEqual(failed["status"], "unapplied")
            self.assertIsNone(failed["acknowledged_at"])
            self.assertEqual(failed["error_code"], "NETWORK_ERROR")

    def test_profile_distribution_outbox_uses_authenticated_gateway_http_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = SimpleNamespace(
                state_file=root / "state.json",
                backend_api_url="https://gateway-old.example",
                live_backend_origin=lambda: "https://gateway-new.example",
                backend_internal_token="internal-token",
                backup_node_name="worker-api.example",
            )
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = b'{"accepted":true}'
            response.headers = {}
            opener = MagicMock()
            opener.open.return_value = response

            reporter = ProfileDistributionEventReporter(
                config, worker_token_provider=lambda: "worker-token"
            )
            with patch(
                "tme3bot.worker.profile_distribution_events.build_opener",
                return_value=opener,
            ):
                reporter.report_external_event(
                    run_id="distribution-run",
                    sequence=1,
                    profile="archive",
                    revision=7,
                    phase="queued",
                    status="running",
                    distribution_operation_id="12345678-1234-1234-1234-123456789abc",
                )

            request = opener.open.call_args.args[0]
            self.assertEqual(
                request.full_url,
                "https://gateway-new.example/internal/v1/profile-distributions/12345678-1234-1234-1234-123456789abc/events",
            )
            self.assertEqual(request.get_header("Authorization"), "Bearer internal-token")
            self.assertEqual(request.get_header("X-worker-name"), "worker-api.example")
            self.assertEqual(request.get_header("X-worker-token"), "worker-token")
            self.assertEqual(
                request.get_header("User-agent"), "tme3bot-worker-client/1"
            )


if __name__ == "__main__":
    unittest.main()
