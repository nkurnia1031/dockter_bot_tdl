from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import patch

from tme3bot.infrastructure.http_client import JsonHttpError
from tme3bot.worker.executor_support import WorkerEventPublisher


class _FakeOutbox:
    """Minimal FIFO outbox mirroring WorkerCommandJournal claim/ack/retry semantics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: list[dict] = []
        self.acked: list[tuple[int, bool, str]] = []
        self.retried: list[tuple[int, str]] = []

    def enqueue(self, event_id: int, job_id: str, sequence: int, payload: dict) -> None:
        with self._lock:
            self._events.append(
                {
                    "id": event_id,
                    "job_id": job_id,
                    "sequence": sequence,
                    "payload": payload,
                    "status": "pending",
                    "lease": None,
                }
            )

    def claim_event(self):
        with self._lock:
            for item in self._events:
                if item["status"] == "pending":
                    item["status"] = "sending"
                    item["lease"] = f"lease-{item['id']}"
                    return (
                        item["id"],
                        item["job_id"],
                        item["sequence"],
                        item["payload"],
                        item["lease"],
                    )
            return None

    def acknowledge_event(
        self, event_id: int, lease_token: str, *, accepted: bool = True, reason: str = ""
    ) -> bool:
        with self._lock:
            for item in self._events:
                if item["id"] == event_id and item["lease"] == lease_token:
                    item["status"] = "delivered" if accepted else "dropped"
                    self.acked.append((event_id, accepted, reason))
                    return True
            return False

    def retry_event(self, event_id: int, lease_token: str, error_type: str) -> bool:
        with self._lock:
            for item in self._events:
                if item["id"] == event_id and item["lease"] == lease_token:
                    item["status"] = "pending"
                    item["lease"] = None
                    self.retried.append((event_id, error_type))
                    return True
            return False

    def event_delivery_stats(self) -> dict:
        with self._lock:
            pending = sum(1 for e in self._events if e["status"] == "pending")
            sending = sum(1 for e in self._events if e["status"] == "sending")
            return {
                "pending": pending,
                "sending": sending,
                "expired_leases": 0,
                "oldest_age_seconds": 0.0,
                "max_retry_count": len(self.retried),
                "last_error_type": self.retried[-1][1] if self.retried else "",
            }


class WorkerEventOutbox404Tests(unittest.TestCase):
    def test_404_event_is_dropped_and_does_not_block_subsequent_job_events(self) -> None:
        outbox = _FakeOutbox()
        outbox.enqueue(1, "orphan-job-404", 1, {"status": "running", "event_type": "progress"})
        outbox.enqueue(2, "fresh-job-200", 1, {"status": "succeeded", "event_type": "completed"})

        delivered_paths: list[str] = []

        def fake_request_json(
            base_url: str,
            token: str,
            method: str,
            path: str,
            payload: dict | None = None,
            *,
            timeout: float = 8.0,
        ) -> dict:
            del base_url, token, method, payload, timeout
            delivered_paths.append(path)
            if "orphan-job-404" in path:
                raise JsonHttpError(404, "Job tidak ditemukan.", kind="http")
            return {"accepted": True}

        with patch(
            "tme3bot.worker.executor_support.request_json",
            side_effect=fake_request_json,
        ):
            publisher = WorkerEventPublisher("https://gateway.example", "tok")
            publisher.attach_outbox(outbox)
            publisher.start_sender()
            try:
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    if any("fresh-job-200" in p for p in delivered_paths):
                        break
                    time.sleep(0.02)
            finally:
                publisher.stop_sender(timeout=2.0)

        self.assertTrue(
            any("fresh-job-200" in p for p in delivered_paths),
            f"Fresh job event was blocked by 404 orphan! Retries={len(outbox.retried)}",
        )
        self.assertIn((1, False, "job_not_found"), outbox.acked)
        self.assertIn((2, True, ""), outbox.acked)
        self.assertEqual(outbox.retried, [])

    def test_gateway_client_ssl_context_auto_discovers_persistent_volume_mtls_for_workers(
        self,
    ) -> None:
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock
        from tme3bot.infrastructure.http_client import gateway_client_ssl_context

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            cert = root / "client.crt"
            key = root / "client.key"
            cert.write_text("CERT", encoding="utf-8")
            key.write_text("KEY", encoding="utf-8")
            candidates = ((str(cert), str(key)),)

            fake_ctx = MagicMock()
            # 1. Without BACKEND_API_URL (e.g., Gateway process), must NOT auto-load
            with patch.dict(os.environ, {}, clear=True):
                self.assertIsNone(gateway_client_ssl_context(default_candidates=candidates))

            # 2. With BACKEND_API_URL (worker process) and no GATEWAY_CLIENT_CERT env,
            # must auto-discover persistent volume /data/mtls/client.{crt,key}
            with (
                patch.dict(os.environ, {"BACKEND_API_URL": "https://ui.utama.naufix.space"}, clear=True),
                patch("tme3bot.infrastructure.http_client.ssl.create_default_context", return_value=fake_ctx),
            ):
                ctx = gateway_client_ssl_context(default_candidates=candidates)
                self.assertIs(ctx, fake_ctx)
                fake_ctx.load_cert_chain.assert_called_once_with(
                    certfile=str(cert), keyfile=str(key)
                )


if __name__ == "__main__":
    unittest.main()
