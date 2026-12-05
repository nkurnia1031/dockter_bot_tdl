from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tme3bot.application.job_scheduler import build_execution_plan
from tme3bot.domain.models import Job, JobEvent, JobStatus
from tme3bot.infrastructure.job_store import SqliteJobRepository
from tme3bot.worker.executor import WorkerJobExecutor


class UtilityCpuModeSchedulingTests(unittest.TestCase):
    def _create_utility_job(
        self,
        store: SqliteJobRepository,
        *,
        job_id: str,
        worker: str,
        utility: str,
        folder: str,
        cpu_mode: str = "safe",
    ) -> list[str]:
        payload = {
            "utility": utility,
            "folders": [folder],
            "video_options": {
                "codec": "h265",
                "resolution": "720p",
                "crf": 30,
                "speed": "veryfast",
                "cpu_mode": cpu_mode,
            },
        }
        plan = build_execution_plan(
            "utility",
            "default",
            worker,
            payload,
        )
        store.create(
            Job(
                id=job_id,
                kind="utility",
                profile="default",
                worker=worker,
                actor_user_id=1,
                status=JobStatus.QUEUED,
                payload=payload,
            )
        )
        store.save_execution_plan(
            job_id,
            plan.as_dict(),
            payload,
        )
        return sorted(plan.resource_keys)

    def test_aggressive_video_jobs_share_single_per_worker_slot_across_running_and_paused(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SqliteJobRepository(Path(temp_dir) / "gateway.db")

            keys_agg1 = self._create_utility_job(
                store,
                job_id="agg-1",
                worker="worker-5",
                utility="video_convert",
                folder="/workspace/a",
                cpu_mode="aggressive",
            )
            keys_agg2 = self._create_utility_job(
                store,
                job_id="agg-2",
                worker="worker-5",
                utility="media_pipeline",
                folder="/workspace/b",
                cpu_mode="aggressive",
            )
            keys_safe = self._create_utility_job(
                store,
                job_id="safe-1",
                worker="worker-5",
                utility="video_convert",
                folder="/workspace/c",
                cpu_mode="safe",
            )
            keys_other_worker = self._create_utility_job(
                store,
                job_id="agg-w3",
                worker="worker-3",
                utility="video_convert",
                folder="/workspace/a",
                cpu_mode="aggressive",
            )

            self.assertIn("worker:worker-5:utility:video_aggressive", keys_agg1)
            self.assertIn("worker:worker-5:utility:video_aggressive", keys_agg2)
            self.assertNotIn("worker:worker-5:utility:video_aggressive", keys_safe)
            self.assertIn("worker:worker-3:utility:video_aggressive", keys_other_worker)

            # First aggressive job on worker-5 is admitted.
            admit_1 = store.try_acquire_execution("agg-1")
            self.assertTrue(admit_1["admitted"])
            store.append_event(
                JobEvent(job_id="agg-1", sequence=1, status=JobStatus.RUNNING, event_type="status")
            )

            # Second aggressive job on a different folder of worker-5 must wait.
            admit_2 = store.try_acquire_execution("agg-2")
            self.assertFalse(admit_2["admitted"])
            self.assertIn("video_aggressive", str(admit_2.get("blocked_reason") or ""))

            # Safe job on another folder of worker-5 is still admitted concurrently.
            admit_safe = store.try_acquire_execution("safe-1")
            self.assertTrue(admit_safe["admitted"])

            # Aggressive job on a different worker is admitted concurrently.
            admit_other = store.try_acquire_execution("agg-w3")
            self.assertTrue(admit_other["admitted"])

            # While agg-1 is paused, its aggressive slot remains held.
            store.append_event(
                JobEvent(job_id="agg-1", sequence=2, status=JobStatus.PAUSED, event_type="status")
            )
            admit_2_while_paused = store.try_acquire_execution("agg-2")
            self.assertFalse(admit_2_while_paused["admitted"])

            # Once agg-1 finishes/cancels and releases resources, agg-2 is admitted.
            store.append_event(
                JobEvent(job_id="agg-1", sequence=3, status=JobStatus.CANCELLED, event_type="status")
            )
            store.release_execution("agg-1")
            admit_2_after_release = store.try_acquire_execution("agg-2")
            self.assertTrue(admit_2_after_release["admitted"])

    def test_worker_executor_fallback_resource_keys_match_aggressive_slot(self):
        executor = object.__new__(WorkerJobExecutor)
        executor.config = SimpleNamespace(backup_node_name="worker-5")

        agg_keys = executor._resource_keys_for_command(
            {
                "kind": "utility",
                "profile": "default",
                "payload": {
                    "utility": "video_convert",
                    "folders": ["/workspace/a"],
                    "video_options": {"codec": "h265", "cpu_mode": "aggressive"},
                },
            }
        )
        safe_keys = executor._resource_keys_for_command(
            {
                "kind": "utility",
                "profile": "default",
                "payload": {
                    "utility": "video_convert",
                    "folders": ["/workspace/b"],
                    "video_options": {"codec": "h265", "cpu_mode": "safe"},
                },
            }
        )
        self.assertIn("worker:worker-5:utility:video_aggressive", agg_keys)
        self.assertNotIn("worker:worker-5:utility:video_aggressive", safe_keys)


if __name__ == "__main__":
    unittest.main()
