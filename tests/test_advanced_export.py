from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any


class AdvancedExportTests(unittest.TestCase):
    def test_parse_date_range_to_unix_validates_and_converts_utc_bounds(self) -> None:
        from tme3bot.worker.advanced_export import parse_date_range_to_unix

        start_ts, end_ts = parse_date_range_to_unix("2023-08-08", "2023-08-08")
        self.assertEqual(start_ts, 1691452800)
        self.assertEqual(end_ts, 1691539199)

        with self.assertRaises(ValueError):
            parse_date_range_to_unix("2024-05-10", "2024-05-01")

        with self.assertRaises(ValueError):
            parse_date_range_to_unix("invalid-date", None)

    def test_build_post_artifact_filename_uses_label_post_id_and_sanitized_caption(self) -> None:
        from tme3bot.worker.advanced_export import build_post_artifact_filename

        self.assertEqual(
            build_post_artifact_filename("Premium", 3552, "Dina Omek\nBK2240"),
            "Premium_3552_Dina_Omek.json",
        )
        self.assertEqual(
            build_post_artifact_filename("Premium", 3552, "  /bad:*?chars\\  \nline2"),
            "Premium_3552_bad_chars.json",
        )
        self.assertEqual(
            build_post_artifact_filename("Premium", 3552, ""),
            "Premium_3552.json",
        )
        self.assertEqual(
            build_post_artifact_filename("Premium", 3552, "Dina Omek", suffix="_post"),
            "Premium_3552_Dina_Omek_post.json",
        )
        self.assertEqual(
            build_post_artifact_filename("", 3552, "Dina Omek\nBK2240"),
            "Dina_Omek_3552.json",
        )
        self.assertEqual(
            build_post_artifact_filename("", 3552, "Dina Omek\nBK2240", suffix="_post"),
            "Dina_Omek_3552_post.json",
        )
        self.assertEqual(
            build_post_artifact_filename("", 3552, "", fallback_label="3286739983"),
            "3286739983_3552.json",
        )

    def test_extract_exact_media_message_preserves_size_and_strips_raw(self) -> None:
        from tme3bot.worker.advanced_export import extract_exact_media_message

        raw_msg = {
            "id": 112523,
            "type": "message",
            "file": "clip.mp4",
            "date": 1700000000,
            "raw": {
                "Media": {
                    "Document": {"Size": 12345678},
                }
            },
        }
        cleaned = extract_exact_media_message(raw_msg)
        self.assertNotIn("raw", cleaned)
        self.assertEqual(cleaned["size"], 12345678)
        self.assertEqual(cleaned["file"], "clip.mp4")

    def test_split_messages_by_date_groups_media_and_skips_empty_dates(self) -> None:
        from tme3bot.worker.advanced_export import split_messages_by_date

        messages = [
            {"id": 1, "date": 1691452810, "file": "a.jpg", "size": 100},  # 2023-08-08
            {"id": 2, "date": 1691452900, "text": "no media"},           # 2023-08-08 (no media)
            {"id": 3, "date": 1691539210, "text": "only text"},          # 2023-08-09 (no media -> skip)
            {"id": 4, "date": 1691625610, "file": "b.mp4", "size": 500}, # 2023-08-10
        ]
        grouped = split_messages_by_date(messages, date_from="2023-08-08", date_to="2023-08-10")
        self.assertEqual(list(grouped.keys()), ["2023-08-08", "2023-08-10"])
        self.assertEqual(len(grouped["2023-08-08"]), 1)
        self.assertEqual(grouped["2023-08-08"][0]["id"], 1)
        self.assertEqual(len(grouped["2023-08-10"]), 1)

    def test_write_tdl_export_json_writes_valid_structure(self) -> None:
        from tme3bot.worker.advanced_export import write_tdl_export_json

        with tempfile.TemporaryDirectory() as temp_dir:
            out = Path(temp_dir) / "Premium_3552_Dina_Omek.json"
            write_tdl_export_json(out, 3251564415, [{"id": 112519, "file": "a.jpg", "size": 42}])
            parsed = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(parsed["id"], 3251564415)
            self.assertEqual(len(parsed["messages"]), 1)

    def test_split_messages_by_date_reads_raw_date_when_top_level_missing(self) -> None:
        from tme3bot.worker.advanced_export import extract_exact_media_message, split_messages_by_date

        # tdl chat export --raw (without --with-content) puts timestamp in raw.Date only
        msgs = [
            {
                "id": 10114,
                "type": "message",
                "file": "video.mp4",
                "raw": {"Date": 1796618545, "Media": {"Document": {"Size": 7272007}}},
            },
            {
                "id": 10115,
                "type": "message",
                "file": "zero_date.mp4",
                "date": 0,
                "raw": {"Date": 1796618600, "Media": {"Document": {"Size": 1024}}},
            },
            {
                "id": 10116,
                "type": "message",
                "file": "bool_date.mp4",
                "date": False,
                "raw": {"Date": 1796618700, "Media": {"Document": {"Size": 2048}}},
            },
        ]
        # Bool raw.Date must also be rejected while top-level date: 0/False falls back to raw.Date
        self.assertNotIn("date", extract_exact_media_message({"id": 1, "raw": {"Date": True}}))

        grouped = split_messages_by_date(msgs, date_from="2026-12-07", date_to="2026-12-07")
        self.assertEqual(list(grouped.keys()), ["2026-12-07"])
        self.assertEqual([m["id"] for m in grouped["2026-12-07"]], [10114, 10115, 10116])
        self.assertEqual(grouped["2026-12-07"][0]["size"], 7272007)
        self.assertEqual(grouped["2026-12-07"][0]["date"], 1796618545)
        self.assertEqual(grouped["2026-12-07"][1]["date"], 1796618600)
        self.assertEqual(grouped["2026-12-07"][2]["date"], 1796618700)

    def test_executor_run_advanced_export_by_date_and_single_post_discussion(self) -> None:
        from contextlib import nullcontext
        from types import SimpleNamespace
        from tme3bot.tdl import ExportResult, TDLCommandError
        from tme3bot.worker.executor import WorkerJobExecutor

        export_lock = threading.RLock()
        lock_states: list[tuple[str, bool]] = []

        class _FakeTdlClient:
            def __init__(self) -> None:
                self.calls: list[tuple[str, Any]] = []
                self.fail_by_id = False
                self.empty_reply = False

            def export_messages_by_time_raw(
                self, chat_ref: str, start_ts: int, end_ts: int, export_path: Path, **kwargs: Any
            ) -> Any:
                lock_states.append(("by_time_raw", bool(export_lock._is_owned())))
                self.calls.append(("by_time_raw", (chat_ref, start_ts, end_ts, kwargs)))
                export_path.write_text(
                    json.dumps(
                        {
                            "messages": [
                                {"id": 10, "date": 1691452810, "file": "a.jpg", "size": 100},
                                {"id": 11, "date": 1691625610, "file": "b.mp4", "size": 500},
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                return ExportResult(
                    export_path=export_path,
                    messages=[],
                    exported_count=2,
                    max_message_id=11,
                    has_media=True,
                    peer_id=999001,
                )

            def export_messages(
                self, chat_ref: str, start_id: int, export_path: Path, **kwargs: Any
            ) -> Any:
                lock_states.append(("by_id", bool(export_lock._is_owned())))
                self.calls.append(("by_id", (chat_ref, start_id, kwargs)))
                if self.fail_by_id:
                    raise TDLCommandError(["tdl", "chat", "export"], 1, "", "CHANNEL_PRIVATE")
                export_path.write_text(
                    json.dumps(
                        {
                            "id": 3286739983,
                            "messages": [
                                {
                                    "id": start_id,
                                    "text": "Dina Omek\nDetail baris 2",
                                    "file": "cover.jpg",
                                    "size": 250,
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                return ExportResult(
                    export_path=export_path,
                    messages=[],
                    exported_count=1,
                    max_message_id=start_id,
                    has_media=True,
                    peer_id=3286739983,
                )

            def export_reply_messages(self, chat_ref: str, post_id: int, export_path: Path) -> Any:
                lock_states.append(("reply", bool(export_lock._is_owned())))
                self.calls.append(("reply", (chat_ref, post_id)))
                if self.empty_reply:
                    raise TDLCommandError(["tdl", "chat", "export"], 1, "", "CHAT_ID_INVALID")
                export_path.write_text(
                    json.dumps(
                        {
                            "id": 3251564415,
                            "messages": [
                                {"id": 5001, "file": "video.mp4", "size": 9000},
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                return ExportResult(
                    export_path=export_path,
                    messages=[],
                    exported_count=1,
                    max_message_id=5001,
                    has_media=True,
                    peer_id=3251564415,
                )

        class _FakeReporter:
            def report(self, **kwargs: Any) -> dict[str, Any]:
                return kwargs

            def milestone(self, *args: Any, **kwargs: Any) -> None:
                return None

        with tempfile.TemporaryDirectory() as temp_dir:
            pending_dir = Path(temp_dir) / "pending"
            tdl = _FakeTdlClient()
            runtime = SimpleNamespace(
                name="default",
                config=SimpleNamespace(export_pending_dir=pending_dir),
                export_service=SimpleNamespace(tdl_client=tdl),
                export_operation_lock=export_lock,
            )
            executor = object.__new__(WorkerJobExecutor)
            executor.config = SimpleNamespace(backup_node_name="worker-1")
            executor._lock = threading.RLock()
            executor._cancel_requested = set()
            executor._finalizing = set()
            executor._cancel_observed = set()
            executor._capture_tdl_output = lambda *a, **k: nullcontext()
            executor._command_callback = lambda **k: None

            # 1) by_date with url-only payload should normalize via tme3bot.chat_refs and hold export_operation_lock
            date_result = executor._run_advanced_export(
                {
                    "job_id": "job-date-1",
                    "profile": "default",
                    "worker": "worker-1",
                    "payload": {
                        "url": "https://t.me/c/999001/12",
                        "label": "Harian",
                        "export_mode": "by_date",
                        "date_from": "2023-08-08",
                        "date_to": "2023-08-10",
                    },
                },
                runtime,
                _FakeReporter(),
            )
            self.assertEqual(date_result["artifacts_created"], 2)
            self.assertEqual(
                sorted(date_result["filenames"]),
                ["Harian_2023-08-08.json", "Harian_2023-08-10.json"],
            )
            self.assertEqual(tdl.calls[0][1][0], "999001")
            self.assertFalse(export_lock._is_owned())

            # 2) channel_discussion with post_id & empty label uses caption as label
            tdl.calls.clear()
            post_result = executor._run_advanced_export(
                {
                    "job_id": "job-post-1",
                    "profile": "default",
                    "worker": "worker-1",
                    "payload": {
                        "chat_ref": "3286739983",
                        "label": "",
                        "export_mode": "channel_discussion",
                        "post_id": 3552,
                        "include_channel_media": True,
                    },
                },
                runtime,
                _FakeReporter(),
            )
            self.assertEqual(post_result["artifacts_created"], 2)
            self.assertEqual(
                sorted(post_result["filenames"]),
                ["Dina_Omek_3552.json", "Dina_Omek_3552_post.json"],
            )
            call_kinds = [kind for kind, _ in tdl.calls]
            self.assertEqual(call_kinds, ["by_id", "reply"])
            self.assertTrue(all(held for _, held in lock_states))
            self.assertFalse(export_lock._is_owned())

            # 3) target_post_id succeeds if discussion reply still yields media even when post lookup fails
            tdl.fail_by_id = True
            tdl.empty_reply = False
            fallback_result = executor._run_advanced_export(
                {
                    "job_id": "job-post-2",
                    "profile": "default",
                    "worker": "worker-1",
                    "payload": {
                        "chat_ref": "3286739983",
                        "label": "Cadangan",
                        "export_mode": "channel_discussion",
                        "post_id": 3553,
                    },
                },
                runtime,
                _FakeReporter(),
            )
            self.assertEqual(fallback_result["artifacts_created"], 1)
            self.assertEqual(fallback_result["filenames"], ["Cadangan_3553.json"])

            # 4) target_post_id re-raises post_fetch_error when post lookup fails AND 0 discussion artifacts created
            tdl.fail_by_id = True
            tdl.empty_reply = True
            with self.assertRaises(TDLCommandError):
                executor._run_advanced_export(
                    {
                        "job_id": "job-post-3",
                        "profile": "default",
                        "worker": "worker-1",
                        "payload": {
                            "chat_ref": "3286739983",
                            "label": "Gagal",
                            "export_mode": "channel_discussion",
                            "post_id": 3554,
                        },
                    },
                    runtime,
                    _FakeReporter(),
                )
            self.assertFalse(export_lock._is_owned())


if __name__ == "__main__":
    unittest.main()
