from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path


class DownloadStallAutoSkipTests(unittest.TestCase):
    def test_extract_stalled_message_ids_identifies_only_incomplete_active_items(self) -> None:
        from tme3bot.service import extract_stalled_message_ids

        stdout = "\n".join([
            "MEDIA VIP(1934574266):7560 -> /workspace/berlabel/media_mantan_2025-10-15/7560_abc.mp4 ... done! [4.20 MB in 1.2s; 3.5 MB/s]",
            "MEDIA VIP(1934574266):7569 -> /workspace/berlabel/media_mantan_2025-10-15/7569_6302853258360659569.mp4 ... 86.5% [#########################################.......] [12.80 MB in 32m34.54s; ~ETA: 5m18s; 6.70 KB/s]",
            "MEDIA VIP(1934574266):7575 -> /workspace/berlabel/media_mantan_2025-10-15/7575_6303132551493983235.mp4 ... 0.0% [................................................] [0 B in 32m34.011s; 0 B/s]",
        ])
        self.assertEqual(extract_stalled_message_ids(stdout), [7569, 7575])

    def test_filter_export_json_excluding_ids_removes_only_skipped_ids(self) -> None:
        from tme3bot.service import filter_export_json_excluding_ids

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            src = root / "in.json"
            dst = root / "out.json"
            src.write_text(json.dumps({
                "id": 1934574266,
                "messages": [
                    {"id": 7560, "file": "a.mp4"},
                    {"id": 7569, "file": "stuck1.mp4"},
                    {"id": 7575, "file": "stuck2.mp4"},
                    {"id": 7580, "file": "b.mp4"},
                ],
            }), encoding="utf-8")

            remaining = filter_export_json_excluding_ids(src, dst, {7569, 7575})
            self.assertEqual(remaining, 2)
            out = json.loads(dst.read_text(encoding="utf-8"))
            self.assertEqual([m["id"] for m in out["messages"]], [7560, 7580])

    def test_per_item_transfer_tracker_does_not_reset_on_alternating_stalled_files(self) -> None:
        from tme3bot.tdl import SubprocessRunner, parse_tdl_progress_line

        class FakeClock:
            def __init__(self) -> None:
                self.now = 100.0
            def monotonic(self) -> float:
                return self.now
            def sleep(self, sec: float) -> None:
                self.now += sec

        clock = FakeClock()
        runner = SubprocessRunner(clock=clock)
        runner._reset_transfer_tracking()

        line1 = "MEDIA VIP(1934574266):7569 -> /workspace/a/7569_x.mp4 ... 86.5% [####.] [12.80 MB in 10s; 6.70 KB/s]"
        line2 = "MEDIA VIP(1934574266):7575 -> /workspace/a/7575_y.mp4 ... 0.0% [.....] [0 B in 10s; 0 B/s]"

        runner._record_transfer_progress(parse_tdl_progress_line(line1, "stdout"))
        clock.now = 105.0
        runner._record_transfer_progress(parse_tdl_progress_line(line2, "stdout"))

        # Advance 200s while both lines keep repeating with same byte counts
        clock.now = 310.0
        runner._record_transfer_progress(parse_tdl_progress_line(line1, "stdout"))
        runner._record_transfer_progress(parse_tdl_progress_line(line2, "stdout"))

        self.assertTrue(runner._is_transfer_stalled(180))

        # Advancing bytes on file 7575 resets stall timer
        line2_adv = "MEDIA VIP(1934574266):7575 -> /workspace/a/7575_y.mp4 ... 10.0% [#....] [1.50 MB in 3m; 100 KB/s]"
        runner._record_transfer_progress(parse_tdl_progress_line(line2_adv, "stdout"))
        self.assertFalse(runner._is_transfer_stalled(180))

    def test_download_service_retries_once_then_autoskips_stuck_message_ids(self) -> None:
        from tme3bot.config import AppConfig
        from tme3bot.service import BatchDownloadService
        from tme3bot.state import StateStore
        from tme3bot.tdl import TDLTransferStalledError

        class FakeStallingClient:
            def __init__(self) -> None:
                self.calls: list[list[int]] = []

            def download(self, export_path: Path, download_dir: Path) -> None:
                del download_dir
                payload = json.loads(export_path.read_text(encoding="utf-8"))
                msg_ids = [m["id"] for m in payload["messages"]]
                self.calls.append(msg_ids)
                if 7569 in msg_ids:
                    stdout = "\n".join([
                        "MEDIA VIP(1934574266):7560 -> /workspace/a/7560.mp4 ... done! [4.20 MB in 1.2s; 3.5 MB/s]",
                        "MEDIA VIP(1934574266):7569 -> /workspace/a/7569.mp4 ... 86.5% [####.] [12.80 MB in 5m0s; 0 B/s]",
                    ])
                    raise TDLTransferStalledError(
                        ["tdl", "dl"], -15, stdout, "", 300, 12800000
                    )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = AppConfig(
                bot_token="token",
                profile_root=str(root),
                profiles_root=root / "profiles",
                default_profile="default",
                tme3_host="t.me3",
                download_root=root / "downloads",
                export_pending_dir=root / "exports" / "pending",
                export_processing_dir=root / "exports" / "processing",
                export_done_dir=root / "exports" / "done",
                export_failed_dir=root / "exports" / "failed",
                state_file=root / "data" / "state.json",
                legacy_max_json=root / "data" / "max.json",
                database_root=root / "database",
                tdl_export_home=root / "user1",
                tdl_download_home=root / "root",
                tdl_export_storage=root / "database" / "tdl" / "default" / "export" / ".tdl",
                tdl_download_storage=root / "database" / "tdl" / "default" / "download" / ".tdl",
                tdl_export_namespace="default",
                tdl_download_namespace="default",
                tdl_export_stall_timeout_seconds=300,
                tdl_download_stall_timeout_seconds=300,
                temp_root=root / "tmp",
                log_level="INFO",
            )
            for folder in (
                config.download_root,
                config.export_pending_dir,
                config.export_processing_dir,
                config.export_done_dir,
                config.export_failed_dir,
                config.temp_root,
                config.state_file.parent,
            ):
                folder.mkdir(parents=True, exist_ok=True)

            export_json = config.export_pending_dir / "Media_mantan_2025-10-15.json"
            export_json.write_text(
                json.dumps({
                    "id": 1934574266,
                    "messages": [
                        {"id": 7560, "file": "a.mp4"},
                        {"id": 7569, "file": "stuck.mp4"},
                        {"id": 7580, "file": "b.mp4"},
                    ],
                }),
                encoding="utf-8",
            )

            client = FakeStallingClient()
            service = BatchDownloadService(
                config, StateStore(config.state_file, config.legacy_max_json), client
            )
            batch = service.download_pending_exports()

            self.assertEqual(batch.success_count, 1)
            self.assertEqual(batch.failed_count, 0)
            # Call 1: original [7560, 7569, 7580] -> stall on 7569 -> retry once
            # Call 2: original [7560, 7569, 7580] -> stall on 7569 again -> auto-skip 7569
            # Call 3: filtered [7560, 7580] -> succeeds!
            self.assertEqual(
                client.calls,
                [[7560, 7569, 7580], [7560, 7569, 7580], [7560, 7580]],
            )
            self.assertEqual(batch.results[0].skipped_message_ids, (7569,))
            # Temporary filtered file must be cleaned up
            leftover = list(config.export_processing_dir.glob("*autoskip*"))
            self.assertEqual(leftover, [])

    def test_subprocess_runner_stall_watchdog_not_starved_by_fast_output_and_slow_callback(
        self,
    ) -> None:
        import sys
        import time
        from tme3bot.service import extract_stalled_message_ids
        from tme3bot.tdl import SubprocessRunner, TDLTransferStalledError

        # Subprocess emits 20 stalled lines/sec for up to 5s (100 lines total).
        # With a 120ms progress_callback, an unbounded _drain_output() would take
        # 100 * 0.12s = 12s and starve transfer_stall_timeout_seconds=1 completely.
        script = (
            "import sys, time\n"
            "end = time.monotonic() + 5.0\n"
            "i = 0\n"
            "while time.monotonic() < end:\n"
            "    if i % 2 == 0:\n"
            "        sys.stdout.write('MEDIA VIP(1934574266):7569 -> /workspace/a/7569_x.mp4 ... 86.5% [####.] [12.80 MB in 10s; 6.70 KB/s]\\n')\n"
            "    else:\n"
            "        sys.stdout.write('MEDIA VIP(1934574266):7575 -> /workspace/a/7575_y.mp4 ... 0.0% [.....] [0 B in 10s; 0 B/s]\\n')\n"
            "    sys.stdout.flush()\n"
            "    i += 1\n"
            "    time.sleep(0.05)\n"
        )
        callback_calls = 0

        def slow_progress_callback(_progress: object) -> None:
            nonlocal callback_calls
            callback_calls += 1
            time.sleep(0.12)

        runner = SubprocessRunner()
        started = time.monotonic()
        with self.assertRaises(TDLTransferStalledError) as ctx:
            runner.run(
                [sys.executable, "-u", "-c", script],
                env={"TDL_FORCE_PTY": "0"},
                log_prefix="test-starvation",
                stall_timeout_seconds=30,
                transfer_stall_timeout_seconds=1,
                progress_callback=slow_progress_callback,
            )
        elapsed = time.monotonic() - started

        # Must terminate promptly (~1-3s), NOT wait 5s+ or spend 12s draining backlog.
        self.assertLess(elapsed, 4.0, f"Stall watchdog starved: took {elapsed:.2f}s")
        self.assertEqual(extract_stalled_message_ids(ctx.exception.stdout), [7569, 7575])

    def test_soft_throttle_triggers_graduated_cooldown_after_10_distinct_stalled_files(
        self,
    ) -> None:
        from tme3bot.config import AppConfig
        from tme3bot.service import (
            BatchDownloadService,
            SOFT_THROTTLE_COOLDOWN_SECONDS,
        )
        from tme3bot.state import StateStore
        from tme3bot.tdl import TDLTransferStalledError

        # 12 messages in JSON. First 10 stall 2-at-a-time (with NO healthy completions)
        # until 10 distinct IDs have stalled -> triggers 1st cooldown (180s) and restores
        # the throttle-streak IDs. After cooldown #1, account recovers and downloads all 12!
        class FakeThrottledClient:
            def __init__(self) -> None:
                self.recovered = False
                self.calls: list[list[int]] = []

            def download(self, export_path: Path, download_dir: Path) -> None:
                del download_dir
                payload = json.loads(export_path.read_text(encoding="utf-8"))
                msg_ids = [m["id"] for m in payload["messages"]]
                self.calls.append(msg_ids)
                if self.recovered:
                    return
                # Stall the first 2 remaining IDs with 0 B/s and no healthy completions
                stuck = msg_ids[:2]
                lines = [
                    f"MEDIA VIP(1934574266):{mid} -> /workspace/a/{mid}.mp4 ... 0.0% [.....] [0 B in 5m0s; 0 B/s]"
                    for mid in stuck
                ]
                raise TDLTransferStalledError(
                    ["tdl", "dl"], -15, "\n".join(lines), "", 300, 0
                )

        sleeps: list[float] = []
        client = FakeThrottledClient()

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            # Simulate Telegram speed limit lifting during the first cooldown
            client.recovered = True

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = AppConfig(
                bot_token="token",
                profile_root=str(root),
                profiles_root=root / "profiles",
                default_profile="default",
                tme3_host="t.me3",
                download_root=root / "downloads",
                export_pending_dir=root / "exports" / "pending",
                export_processing_dir=root / "exports" / "processing",
                export_done_dir=root / "exports" / "done",
                export_failed_dir=root / "exports" / "failed",
                state_file=root / "data" / "state.json",
                legacy_max_json=root / "data" / "max.json",
                database_root=root / "database",
                tdl_export_home=root / "user1",
                tdl_download_home=root / "root",
                tdl_export_storage=root / "database" / "tdl" / "default" / "export" / ".tdl",
                tdl_download_storage=root / "database" / "tdl" / "default" / "download" / ".tdl",
                tdl_export_namespace="default",
                tdl_download_namespace="default",
                tdl_export_stall_timeout_seconds=300,
                tdl_download_stall_timeout_seconds=300,
                temp_root=root / "tmp",
                log_level="INFO",
            )
            for folder in (
                config.download_root,
                config.export_pending_dir,
                config.export_processing_dir,
                config.export_done_dir,
                config.export_failed_dir,
                config.temp_root,
                config.state_file.parent,
            ):
                folder.mkdir(parents=True, exist_ok=True)

            all_ids = list(range(1001, 1013))
            export_json = config.export_pending_dir / "Media_mantan_throttle.json"
            export_json.write_text(
                json.dumps({
                    "id": 1934574266,
                    "messages": [{"id": mid, "file": f"{mid}.mp4"} for mid in all_ids],
                }),
                encoding="utf-8",
            )

            service = BatchDownloadService(
                config,
                StateStore(config.state_file, config.legacy_max_json),
                client,
                cooldown_sleep=fake_sleep,
            )
            batch = service.download_pending_exports()

            self.assertEqual(batch.success_count, 1)
            self.assertEqual(batch.failed_count, 0)
            # First cooldown must be 180s (3 min)
            self.assertEqual(sleeps, [SOFT_THROTTLE_COOLDOWN_SECONDS[0]])
            # After cooldown, all throttle-streak IDs must be restored (not skipped!)
            self.assertEqual(client.calls[-1], all_ids)
            self.assertEqual(batch.results[0].skipped_message_ids, ())

    def test_soft_throttle_escalates_3m_6m_12m_then_aborts_if_still_throttled(
        self,
    ) -> None:
        from tme3bot.config import AppConfig
        from tme3bot.service import (
            BatchDownloadService,
            SOFT_THROTTLE_COOLDOWN_SECONDS,
        )
        from tme3bot.state import StateStore
        from tme3bot.tdl import TDLTransferStalledError

        class AlwaysThrottledClient:
            def download(self, export_path: Path, download_dir: Path) -> None:
                del download_dir
                payload = json.loads(export_path.read_text(encoding="utf-8"))
                msg_ids = [m["id"] for m in payload["messages"]]
                stuck = msg_ids[:5]
                lines = [
                    f"MEDIA VIP(1934574266):{mid} -> /workspace/a/{mid}.mp4 ... 0.0% [.....] [0 B in 5m0s; 0 B/s]"
                    for mid in stuck
                ]
                raise TDLTransferStalledError(
                    ["tdl", "dl"], -15, "\n".join(lines), "", 300, 0
                )

        sleeps: list[float] = []
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = AppConfig(
                bot_token="token",
                profile_root=str(root),
                profiles_root=root / "profiles",
                default_profile="default",
                tme3_host="t.me3",
                download_root=root / "downloads",
                export_pending_dir=root / "exports" / "pending",
                export_processing_dir=root / "exports" / "processing",
                export_done_dir=root / "exports" / "done",
                export_failed_dir=root / "exports" / "failed",
                state_file=root / "data" / "state.json",
                legacy_max_json=root / "data" / "max.json",
                database_root=root / "database",
                tdl_export_home=root / "user1",
                tdl_download_home=root / "root",
                tdl_export_storage=root / "database" / "tdl" / "default" / "export" / ".tdl",
                tdl_download_storage=root / "database" / "tdl" / "default" / "download" / ".tdl",
                tdl_export_namespace="default",
                tdl_download_namespace="default",
                tdl_export_stall_timeout_seconds=300,
                tdl_download_stall_timeout_seconds=300,
                temp_root=root / "tmp",
                log_level="INFO",
            )
            for folder in (
                config.download_root,
                config.export_pending_dir,
                config.export_processing_dir,
                config.export_done_dir,
                config.export_failed_dir,
                config.temp_root,
                config.state_file.parent,
            ):
                folder.mkdir(parents=True, exist_ok=True)

            export_json = config.export_pending_dir / "Media_mantan_always_throttled.json"
            export_json.write_text(
                json.dumps({
                    "id": 1934574266,
                    "messages": [{"id": mid, "file": f"{mid}.mp4"} for mid in range(2001, 2016)],
                }),
                encoding="utf-8",
            )

            service = BatchDownloadService(
                config,
                StateStore(config.state_file, config.legacy_max_json),
                AlwaysThrottledClient(),
                cooldown_sleep=sleeps.append,
            )
            with self.assertRaises(TDLTransferStalledError):
                service.download_pending_exports()

            self.assertEqual(tuple(sleeps), SOFT_THROTTLE_COOLDOWN_SECONDS)

    def test_progress_tracker_exposes_per_file_stalled_retrying_skipped_and_done_states(
        self,
    ) -> None:
        from tme3bot.progress import DownloadProgressTracker
        from tme3bot.tdl_output import parse_tdl_progress_line
        from dataclasses import replace

        tracker = DownloadProgressTracker()
        tracker.start_batch("download", 1)
        tracker.start_json(1, 1, "Media_mantan_2025-10-15.json", [7560, 7569, 7575])

        p_done = parse_tdl_progress_line(
            "MEDIA VIP(1934574266):7560 -> /workspace/a/7560.mp4 ... done! [4.20 MB in 1.2s; 3.5 MB/s]",
            "stdout",
        )
        p_stuck_t0 = replace(
            parse_tdl_progress_line(
                "MEDIA VIP(1934574266):7569 -> /workspace/a/7569.mp4 ... 86.5% [####.] [12.80 MB in 10s; 300 KB/s]",
                "stdout",
            ),
            updated_at=1000.0,
        )
        p_stuck_t45 = replace(p_stuck_t0, updated_at=1045.0)

        tracker.update_tdl_progress(p_done)
        tracker.update_tdl_progress(p_stuck_t0)
        tracker.update_tdl_progress(p_stuck_t45)

        items = {item["message_id"]: item for item in tracker.snapshot().active_items}
        self.assertEqual(items[7560]["status"], "done")
        self.assertEqual(items[7569]["status"], "stalled")
        self.assertEqual(items[7569]["stalled_seconds"], 45)
        self.assertEqual(items[7569]["speed_bps"], 0.0)

        tracker.mark_items_retrying([7569])
        items = {item["message_id"]: item for item in tracker.snapshot().active_items}
        self.assertEqual(items[7569]["status"], "retrying")

        tracker.mark_items_skipped([7569])
        items = {item["message_id"]: item for item in tracker.snapshot().active_items}
        self.assertEqual(items[7569]["status"], "skipped")


if __name__ == "__main__":
    unittest.main()
