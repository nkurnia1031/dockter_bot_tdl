import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tme3bot.config import AppConfig
from tme3bot.progress import DownloadProgressTracker
from tme3bot.service import (
    BatchDownloadService,
    ExportService,
    build_telegram_message_url,
)
from tme3bot.state import StateStore
from tme3bot.tdl import ExportResult, parse_tdl_progress_line
from tme3bot.url_parser import slugify_label


class FakeExportTDLClient:
    def __init__(self, result: ExportResult) -> None:
        self.result = result
        self.export_calls: list[tuple[str, int, Path]] = []
        self.export_ranges: list[tuple[int, int | None]] = []

    def export_messages(
        self,
        chat_ref: str,
        start_id: int,
        export_path: Path,
        *,
        end_id: int | None = None,
    ) -> ExportResult:
        self.export_calls.append((chat_ref, start_id, export_path))
        self.export_ranges.append((start_id, end_id))
        export_path.parent.mkdir(parents=True, exist_ok=True)
        export_path.write_text('{"messages": []}', encoding="utf-8")
        return ExportResult(
            export_path=export_path,
            messages=self.result.messages,
            exported_count=self.result.exported_count,
            max_message_id=self.result.max_message_id,
            has_media=self.result.has_media,
        )


class FakeDownloadTDLClient:
    def __init__(self, fail: bool = False, chat_invalid_once: bool = False) -> None:
        self.fail = fail
        self.chat_invalid_once = chat_invalid_once
        self.download_calls: list[tuple[Path, Path]] = []
        self.download_url_calls: list[tuple[str, Path]] = []

    def download(self, export_path: Path, download_dir: Path) -> None:
        self.download_calls.append((export_path, download_dir))
        if self.chat_invalid_once:
            self.chat_invalid_once = False
            from tme3bot.tdl import TDLCommandError

            raise TDLCommandError(
                ["tdl", "dl"],
                1,
                "",
                "failed to get result from 7256426551: CHAT_ID_INVALID",
            )
        if self.fail:
            from tme3bot.tdl import TDLCommandError

            raise TDLCommandError(["tdl", "dl"], 1, "", "download failed")

    def download_url(self, url: str, download_dir: Path) -> None:
        self.download_url_calls.append((url, download_dir))
        download_dir.mkdir(parents=True, exist_ok=True)
        (download_dir / "warmup.tmp").write_text("warmup", encoding="utf-8")


class ServiceTests(unittest.TestCase):
    def make_config(self, root: Path) -> AppConfig:
        return AppConfig(
            bot_token="token",
            profile_root=str(root),
            profiles_root=root / "profiles",
            default_profile="default",
            tme3_host="t.me3",
            download_root=root / "download",
            export_pending_dir=root / "exports" / "pending",
            export_processing_dir=root / "exports" / "processing",
            export_done_dir=root / "exports" / "done",
            export_failed_dir=root / "exports" / "failed",
            state_file=root / "state.json",
            legacy_max_json=root / "max.json",
            database_root=root / "database",
            tdl_export_home=root / "user1",
            tdl_download_home=root / "root",
            tdl_export_storage=root / "database/tdl/default/export/.tdl",
            tdl_download_storage=root / "database/tdl/default/download/.tdl",
            tdl_export_namespace="default",
            tdl_download_namespace="default",
            tdl_export_stall_timeout_seconds=300,
            tdl_download_stall_timeout_seconds=1800,
            temp_root=root / "tmp",
            log_level="INFO",
        )

    def test_input_creates_label_timestamp_chat_export_json(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            client = FakeExportTDLClient(
                ExportResult(
                    export_path=root / "ignored.json",
                    messages=[
                        {"id": 9, "type": "document", "file_name": "a.txt"},
                        {
                            "id": 8,
                            "type": "document",
                            "file_name": "cover.jpg",
                            "mime_type": "image/jpeg",
                        },
                    ],
                    exported_count=2,
                    max_message_id=9,
                    has_media=True,
                )
            )
            service = ExportService(config, store, client)

            result = service.export_from_url("https://t.me3/c/@testbot/3/1langs")

            self.assertEqual(result.status, "exported")
            self.assertEqual(client.export_calls[0][0:2], ("@testbot", 3))
            self.assertTrue(result.export_path.exists())
            self.assertEqual(result.export_path.parent, config.export_pending_dir)
            self.assertRegex(
                result.export_path.name, r"^1langs_\d{8}T\d{6}Z_testbot\.json$"
            )
            self.assertEqual(store.get_source("@testbot").last_id, 9)
            self.assertEqual(store.get_source("@testbot").label, "1langs")
            self.assertFalse(store.get_source("@testbot").warmup_done)
            self.assertEqual(store.get_source("@testbot").warmup_url, "https://t.me/testbot/8")

    def test_shared_cursor_export_skips_worker_state_reads_and_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            client = FakeExportTDLClient(
                ExportResult(
                    export_path=root / "ignored.json",
                    messages=[],
                    exported_count=0,
                    max_message_id=None,
                    has_media=False,
                )
            )
            service = ExportService(config, store, client)
            with patch.object(store, "get_source", wraps=store.get_source) as get_source:
                result = service.export_from_url(
                    "https://t.me3/c/@channel/1",
                    save_source=False,
                    export_start_id=44,
                    read_source=False,
                    source_last_id=43,
                    source_exists=True,
                )

            self.assertEqual(get_source.call_count, 0)
            self.assertEqual(client.export_calls[0][1], 44)
            self.assertEqual(result.latest_id, 43)
            self.assertEqual(store.list_sources(), [])

    def test_builds_correct_warmup_url_for_private_numeric_chat(self) -> None:
        self.assertEqual(
            build_telegram_message_url("3954783687", 10315),
            "https://t.me/c/3954783687/10315",
        )
        self.assertEqual(
            build_telegram_message_url("-1003954783687", 10315),
            "https://t.me/c/3954783687/10315",
        )
        self.assertEqual(build_telegram_message_url("@tdl", 1), "https://t.me/tdl/1")
        self.assertEqual(build_telegram_message_url("+1 123456789", 1), "")

    def test_input_without_label_uses_timestamp_chat_filename_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            client = FakeExportTDLClient(
                ExportResult(
                    export_path=root / "ignored.json",
                    messages=[{"id": 5}],
                    exported_count=1,
                    max_message_id=5,
                    has_media=False,
                )
            )
            service = ExportService(config, store, client)

            result = service.export_from_url("https://t.me3/c/@testbot/3")

            self.assertRegex(result.export_path.name, r"^\d{8}T\d{6}Z_testbot\.json$")
            self.assertIsNone(store.get_source("@testbot").label)
            self.assertTrue(store.get_source("@testbot").warmup_done)
            self.assertIsNone(store.get_source("@testbot").warmup_url)

    def test_known_chat_uses_global_last_id_but_accepts_new_label(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            store.load()
            store.upsert_source("@testbot", "saved-label", 20)
            client = FakeExportTDLClient(
                ExportResult(
                    export_path=root / "ignored.json",
                    messages=[{"id": 24}],
                    exported_count=1,
                    max_message_id=24,
                    has_media=False,
                )
            )
            service = ExportService(config, store, client)

            result = service.export_from_url("https://t.me3/c/@testbot/3/new-label")

            self.assertEqual(client.export_calls[0][0:2], ("@testbot", 21))
            self.assertIsNone(result.warning)
            self.assertRegex(
                result.export_path.name, r"^new-label_\d{8}T\d{6}Z_testbot\.json$"
            )
            self.assertEqual(store.get_source("@testbot").label, "new-label")
            self.assertEqual(store.get_source("@testbot").last_id, 24)

    def test_direct_url_can_override_start_id_without_moving_state_backward(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            store.upsert_source("4429689667", None, 20)
            client = FakeExportTDLClient(
                ExportResult(
                    export_path=root / "ignored.json",
                    messages=[{"id": 11}],
                    exported_count=1,
                    max_message_id=11,
                    has_media=False,
                )
            )
            service = ExportService(config, store, client)

            result = service.export_from_url(
                "https://t.me/c/4429689667/11", use_url_message_id=True
            )

            self.assertEqual(result.start_id, 11)
            self.assertEqual(result.latest_id, 20)
            self.assertEqual(client.export_calls[0][0:2], ("4429689667", 11))
            self.assertEqual(store.get_source("4429689667").last_id, 20)

    def test_export_retry_range_is_forwarded_to_tdl(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            client = FakeExportTDLClient(
                ExportResult(
                    export_path=root / "ignored.json",
                    messages=[{"id": 500}],
                    exported_count=1,
                    max_message_id=500,
                    has_media=False,
                )
            )

            result = ExportService(config, store, client).export_from_url(
                "https://t.me/c/1234567890/100",
                export_start_id=100,
                export_end_id=500,
            )

            self.assertEqual(result.start_id, 100)
            self.assertEqual(result.end_id, 500)
            self.assertEqual(client.export_ranges, [(100, 500)])

    def test_new_numeric_source_is_not_saved_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            client = FakeExportTDLClient(
                ExportResult(
                    export_path=root / "ignored.json",
                    messages=[{"id": 12}],
                    exported_count=1,
                    max_message_id=12,
                    has_media=False,
                )
            )

            result = ExportService(config, store, client).export_from_url(
                "https://t.me/c/100123/11"
            )

            self.assertEqual(result.latest_id, 12)
            self.assertIsNone(store.get_source("100123"))

    def test_numeric_source_can_be_saved_explicitly(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            client = FakeExportTDLClient(
                ExportResult(
                    export_path=root / "ignored.json",
                    messages=[{"id": 12}],
                    exported_count=1,
                    max_message_id=12,
                    has_media=False,
                )
            )

            result = ExportService(config, store, client).export_from_url(
                "https://t.me/c/100123/11",
                save_source=True,
            )

            self.assertEqual(result.latest_id, 12)
            self.assertEqual(store.get_source("100123").last_id, 12)

    def test_download_warmups_new_chat_before_batch_json(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            export_client = FakeExportTDLClient(
                ExportResult(
                    export_path=root / "ignored.json",
                    messages=[{"id": 9, "type": "document"}],
                    exported_count=1,
                    max_message_id=9,
                    has_media=True,
                )
            )
            ExportService(config, store, export_client).export_from_url(
                "https://t.me3/c/@testbot/3/1langs"
            )
            download_client = FakeDownloadTDLClient()
            service = BatchDownloadService(config, store, download_client)

            result = service.download_pending_exports()

            self.assertEqual(result.success_count, 1)
            self.assertEqual(
                download_client.download_url_calls[0][0], "https://t.me/testbot/9"
            )
            self.assertEqual(
                download_client.download_calls[0][1],
                config.download_root
                / "berlabel"
                / slugify_label(download_client.download_calls[0][0].stem),
            )
            self.assertEqual(list(config.download_root.glob("**/__warmup")), [])
            self.assertTrue(store.get_source("@testbot").warmup_done)

    def test_download_chat_id_invalid_forces_warmup_then_retries_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            store.upsert_source("7256426551", "1langs", 9)
            store.mark_warmup_done("7256426551")
            config.export_pending_dir.mkdir(parents=True, exist_ok=True)
            export_json = config.export_pending_dir / "batch.json"
            export_json.write_text(
                '{"messages":[{"id":9,"type":"document","file":"x"}],'
                '"tme3bot":{"label":"1langs"}}',
                encoding="utf-8",
            )
            client = FakeDownloadTDLClient(chat_invalid_once=True)

            result = BatchDownloadService(config, store, client).download_pending_exports()

            self.assertEqual(result.success_count, 1)
            self.assertEqual(result.failed_count, 0)
            self.assertEqual(len(client.download_calls), 2)
            self.assertEqual(client.download_url_calls[0][0], "https://t.me/c/7256426551/9")
            self.assertEqual(list(config.download_root.glob("**/__warmup")), [])

    def test_quick_download_uses_custom_directory_and_deletes_json(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            config.export_pending_dir.mkdir(parents=True, exist_ok=True)
            export_json = config.export_pending_dir / "quick.json"
            export_json.write_text(
                '{"messages":[{"id":9,"type":"photo"}],"tme3bot":{"chat_ref":"@bot"}}',
                encoding="utf-8",
            )

            class MediaDownloadClient(FakeDownloadTDLClient):
                def download(self, export_path: Path, download_dir: Path) -> None:
                    super().download(export_path, download_dir)
                    download_dir.mkdir(parents=True, exist_ok=True)
                    (download_dir / "photo.jpg").write_bytes(b"image")

            result = BatchDownloadService(
                config, store, MediaDownloadClient()
            ).download_export_to(export_json, root / "staging" / "folder")

            self.assertEqual(result.status, "success_deleted")
            self.assertFalse(export_json.exists())
            self.assertTrue((root / "staging" / "folder" / "photo.jpg").exists())
            self.assertEqual(list(config.export_done_dir.glob("*.json")), [])

    def test_quick_download_moves_json_to_failed_on_tdl_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            config.export_pending_dir.mkdir(parents=True, exist_ok=True)
            export_json = config.export_pending_dir / "quick.json"
            export_json.write_text(
                '{"messages":[{"id":9,"type":"photo"}],"tme3bot":{"chat_ref":"@bot"}}',
                encoding="utf-8",
            )

            result = BatchDownloadService(
                config, store, FakeDownloadTDLClient(fail=True)
            ).download_export_to(export_json, root / "staging" / "folder")

            self.assertEqual(result.status, "failed")
            self.assertFalse(export_json.exists())
            self.assertTrue((config.export_failed_dir / "quick.json").exists())

    def test_quick_download_accepts_json_from_workspace_without_processing_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            staging = root / "workspace" / "quickmode" / "job-1" / ".quick-processing"
            staging.mkdir(parents=True)
            export_json = staging / "quick.json"
            export_json.write_text(
                '{"messages":[{"id":9,"type":"photo"}],"tme3bot":{"chat_ref":"@bot"}}',
                encoding="utf-8",
            )

            client = FakeDownloadTDLClient()
            result = BatchDownloadService(config, store, client).download_export_to(
                export_json,
                root / "workspace" / "quickmode" / "job-1" / "folder",
                workspace_root=root / "workspace",
            )

            self.assertEqual(result.status, "success_deleted")
            self.assertFalse(export_json.exists())
            self.assertEqual(client.download_calls[0][0], export_json)
            self.assertEqual(list(config.export_processing_dir.glob("*.json")), [])
            self.assertEqual(list(config.export_failed_dir.glob("*.json")), [])

    def test_progress_tracker_maps_descending_tdl_message_id_to_forward_media_position(
        self,
    ) -> None:
        tracker = DownloadProgressTracker()
        tracker.start_batch("download", 1)
        tracker.start_json(1, 1, "batch.json", [15562, 15566])

        tracker.update_tdl_progress(
            parse_tdl_progress_line(
                "Up Talent / Alter(3714353316):15566 -> ... done! [48.34 MB in 19.313s, 2.50 MB/s]",
                "stdout",
            )
        )
        self.assertEqual(tracker.snapshot().tdl_fraction_current, 1)
        self.assertEqual(tracker.snapshot().tdl_fraction_total, 2)

        tracker.update_tdl_progress(
            parse_tdl_progress_line(
                "Up Talent / Alter(3714353316):15562 -> ... done! [54.32 MB in 18.005s, 3.02 MB/s]",
                "stdout",
            )
        )
        self.assertEqual(tracker.snapshot().tdl_fraction_current, 2)
        self.assertEqual(tracker.snapshot().tdl_fraction_total, 2)

    def test_progress_tracker_emits_json_and_batch_milestones(self) -> None:
        tracker = DownloadProgressTracker()
        events: list[tuple[str, object]] = []
        tracker.set_event_callback(
            lambda event, snapshot: events.append((event, snapshot))
        )

        tracker.start_batch("selected", 1)
        tracker.start_json(1, 1, "batch.json", [10])
        tracker.update_tdl_progress(
            parse_tdl_progress_line(
                "Channel:10 -> video.mp4 ... 50% [5 MB in 2s; ~ETA: 2s; 2.5 MB/s]",
                "stdout",
            )
        )
        tracker.finish_json(True)
        tracker.finish_batch()

        self.assertEqual(
            [event for event, _ in events],
            [
                "batch_started",
                "json_started",
                "progress",
                "json_completed",
                "batch_completed",
            ],
        )
        progress_snapshot = events[2][1]
        self.assertEqual(progress_snapshot.current_json_name, "batch.json")
        self.assertEqual(progress_snapshot.tdl_file_name, "video.mp4")
        self.assertEqual(progress_snapshot.tdl_percent, 50)

    def test_download_moves_pending_to_done_and_downloads_each_json(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            config.export_pending_dir.mkdir(parents=True)
            first = config.export_pending_dir / "first.json"
            second = config.export_pending_dir / "second.json"
            first.write_text("{}", encoding="utf-8")
            second.write_text("{}", encoding="utf-8")
            store = StateStore(config.state_file, config.legacy_max_json)
            client = FakeDownloadTDLClient()
            service = BatchDownloadService(config, store, client)

            result = service.download_pending_exports()

            self.assertEqual(result.moved_count, 2)
            self.assertEqual(result.success_count, 2)
            self.assertEqual(result.failed_count, 0)
            self.assertFalse(first.exists())
            self.assertFalse((config.export_processing_dir / "first.json").exists())
            self.assertTrue((config.export_done_dir / "first.json").exists())
            self.assertEqual(
                client.download_calls[0][1], config.download_root / "biasa" / "first"
            )

    def test_retry_failed_reprocesses_failed_json_and_clear_fail_removes_remaining(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            config.export_failed_dir.mkdir(parents=True)
            failed = config.export_failed_dir / "failed.json"
            failed.write_text("{}", encoding="utf-8")
            store = StateStore(config.state_file, config.legacy_max_json)
            client = FakeDownloadTDLClient()
            service = BatchDownloadService(config, store, client)

            result = service.retry_failed_exports()

            self.assertEqual(result.success_count, 1)
            self.assertFalse(failed.exists())
            self.assertEqual(service.clear_failed_exports(), 0)

    def test_export_requests_raw_extracts_exact_media_sizes_and_strips_raw_payload(
        self,
    ) -> None:
        import json
        from tme3bot.export_catalog import inspect_export_json

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            raw_messages = [
                {
                    "id": 10,
                    "type": "message",
                    "file": "clip.mp4",
                    "raw": {"Media": {"Document": {"Size": 7_272_007}}},
                },
                {
                    "id": 11,
                    "type": "message",
                    "file": "photo.jpg",
                    "raw": {
                        "Media": {
                            "Photo": {
                                "Sizes": [
                                    {"Size": 12_000},
                                    {"Sizes": [45_000, 185_000]},
                                ]
                            }
                        }
                    },
                },
            ]

            class RawCapableExportClient:
                def __init__(self) -> None:
                    self.last_raw: bool | None = None

                def export_messages(
                    self,
                    chat_ref: str,
                    start_id: int,
                    export_path: Path,
                    *,
                    end_id: int | None = None,
                    raw: bool = False,
                ) -> ExportResult:
                    self.last_raw = raw
                    export_path.parent.mkdir(parents=True, exist_ok=True)
                    export_path.write_text(
                        json.dumps({"id": 1934574266, "messages": raw_messages}),
                        encoding="utf-8",
                    )
                    return ExportResult(
                        export_path=export_path,
                        messages=raw_messages,
                        exported_count=2,
                        max_message_id=11,
                        has_media=True,
                    )

            client = RawCapableExportClient()
            result = ExportService(config, store, client).export_from_url(
                "https://t.me3/c/1934574266/1"
            )

            self.assertTrue(client.last_raw)
            saved = json.loads(result.export_path.read_text(encoding="utf-8"))
            self.assertTrue(all("raw" not in msg for msg in saved["messages"]))
            self.assertEqual(saved["messages"][0]["size"], 7_272_007)
            self.assertEqual(saved["messages"][1]["size"], 185_000)
            stats = inspect_export_json(result.export_path)
            self.assertEqual(stats["expected_media_bytes"], 7_272_007 + 185_000)

    def test_download_discussion_chat_id_invalid_warms_up_parent_and_discussion_in_download_lane(self) -> None:
        from tme3bot.tdl import TDLCommandError

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            config.export_pending_dir.mkdir(parents=True, exist_ok=True)
            export_json = config.export_pending_dir / "Disc_3552.json"
            export_json.write_text(
                '{"id": 3251564415, "messages":[{"id":5001,"type":"document","file":"clip.mp4"}],'
                '"discussion_source":{"chat_ref":"3286739983","post_id":3552}}',
                encoding="utf-8",
            )

            class DiscussionWarmupDownloadClient:
                def __init__(self) -> None:
                    self.calls: list[tuple[str, Any]] = []
                    self.download_fail_once = True
                    self.reply_fail_once = True

                def download(self, export_path: Path, download_dir: Path) -> None:
                    self.calls.append(("download", export_path.name))
                    if self.download_fail_once:
                        self.download_fail_once = False
                        raise TDLCommandError(["tdl", "dl"], 1, "", "CHAT_ID_INVALID")

                def export_reply_messages(self, chat_ref: str, post_id: int, path: Path) -> None:
                    self.calls.append(("export_reply", (chat_ref, post_id)))
                    if self.reply_fail_once:
                        self.reply_fail_once = False
                        raise TDLCommandError(["tdl", "chat", "export"], 1, "", "CHAT_ID_INVALID")

                def download_url(self, url: str, download_dir: Path) -> None:
                    self.calls.append(("download_url", url))
                    download_dir.mkdir(parents=True, exist_ok=True)

            client = DiscussionWarmupDownloadClient()
            export_client = FakeDownloadTDLClient()
            result = BatchDownloadService(
                config, store, client, export_tdl_client=export_client
            ).download_pending_exports()

            self.assertEqual(result.success_count, 1)
            self.assertEqual(result.failed_count, 0)
            self.assertEqual(
                client.calls,
                [
                    ("download", "Disc_3552.json"),
                    ("export_reply", ("3286739983", 3552)),
                    ("download_url", "https://t.me/c/3286739983/3552"),
                    ("export_reply", ("3286739983", 3552)),
                    ("download", "Disc_3552.json"),
                ],
            )
            self.assertEqual(export_client.download_calls, [])
            self.assertEqual(list(config.download_root.glob("**/__warmup")), [])

    def test_download_discussion_persistent_chat_id_invalid_uses_export_client_under_lock(self) -> None:
        import subprocess
        import threading
        from tme3bot.tdl import TDLClient, TDLCommandError

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            config.export_pending_dir.mkdir(parents=True, exist_ok=True)
            export_json = config.export_pending_dir / "Disc_3552.json"
            export_json.write_text(
                '{"id": 3251564415, "messages":[{"id":5001,"type":"document","file":"clip.mp4"}],'
                '"discussion_source":{"chat_ref":"3286739983","post_id":3552}}',
                encoding="utf-8",
            )

            export_lock = threading.RLock()
            lock_events: list[str] = []

            class Runner:
                def __init__(self) -> None:
                    self.commands: list[tuple[list[str], Path | None, bool]] = []

                def run(self, command, *, env=None, **kwargs):
                    held = bool(export_lock._is_owned()) if hasattr(export_lock, "_is_owned") else False
                    self.commands.append((list(command), Path(env["HOME"]) if env and "HOME" in env else None, held))
                    if "--storage" in command:
                        s_idx = command.index("--storage")
                        storage_path = command[s_idx + 1]
                    else:
                        storage_path = ""
                    if ("download" in command or "dl" in command) and "-u" not in command:
                        lock_events.append(f"{storage_path}:lock={held}")
                        if str(config.tdl_download_storage / "data") in storage_path:
                            raise TDLCommandError(command, 1, "", "CHAT_ID_INVALID")
                    if "export" in command:
                        raise TDLCommandError(command, 1, "", "CHAT_ID_INVALID")
                    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            dl_runner = Runner()
            exp_runner = Runner()
            download_client = TDLClient(
                storage_root=config.tdl_download_storage,
                namespace="dl-ns",
                runner=dl_runner,
                home=config.tdl_download_home,
                log_prefix="dl",
                stall_timeout_seconds=120,
            )
            export_client = TDLClient(
                storage_root=config.tdl_export_storage,
                namespace="exp-ns",
                runner=exp_runner,
                home=config.tdl_export_home,
                log_prefix="exp",
                stall_timeout_seconds=300,
            )

            service = BatchDownloadService(
                config,
                store,
                download_client,
                cooldown_sleep=lambda _: None,
                export_tdl_client=export_client,
                export_operation_lock=export_lock,
            )
            result = service.download_pending_exports()

            self.assertEqual(result.success_count, 1)
            self.assertEqual(result.failed_count, 0)
            # Export fallback client MUST use export namespace, home, and storage_root while holding export_lock
            self.assertEqual(len(exp_runner.commands), 1)
            cmd, cmd_home, held_during_cmd = exp_runner.commands[0]
            self.assertTrue(held_during_cmd)
            self.assertEqual(cmd_home, config.tdl_export_home)
            self.assertEqual(cmd[cmd.index("-n") + 1], "exp-ns")
            self.assertEqual(
                cmd[cmd.index("--storage") + 1],
                f"type=bolt,path={config.tdl_export_storage / 'data'}",
            )
            self.assertIn(
                f"type=bolt,path={config.tdl_export_storage / 'data'}:lock=True",
                lock_events,
            )
            # Lock must be released cleanly afterward
            self.assertFalse(export_lock._is_owned())

            # When export_operation_lock is already held by another thread, fail cleanly without deadlocking
            export_json2 = config.export_pending_dir / "Disc_3553.json"
            export_json2.write_text(
                '{"id": 3251564415, "messages":[{"id":5002,"type":"document","file":"clip2.mp4"}],'
                '"discussion_source":{"chat_ref":"3286739983","post_id":3553}}',
                encoding="utf-8",
            )
            exp_runner.commands.clear()
            entered = threading.Event()
            release_holder = threading.Event()

            def hold_lock() -> None:
                with export_lock:
                    entered.set()
                    release_holder.wait(timeout=5)

            holder = threading.Thread(target=hold_lock, daemon=True)
            holder.start()
            self.assertTrue(entered.wait(timeout=2))
            try:
                blocked_result = service.download_pending_exports()
            finally:
                release_holder.set()
                holder.join(timeout=2)

            self.assertEqual(blocked_result.success_count, 0)
            self.assertEqual(blocked_result.failed_count, 1)
            self.assertEqual(exp_runner.commands, [])

    def test_download_non_discussion_chat_id_invalid_never_uses_export_client(self) -> None:
        from tme3bot.tdl import TDLClient, TDLCommandError
        import subprocess
        import threading

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = self.make_config(root)
            store = StateStore(config.state_file, config.legacy_max_json)
            config.export_pending_dir.mkdir(parents=True, exist_ok=True)
            export_json = config.export_pending_dir / "Regular.json"
            export_json.write_text(
                '{"messages":[{"id":9,"type":"document","file":"x"}],'
                '"tme3bot":{"chat_ref":"7256426551","label":"1langs"}}',
                encoding="utf-8",
            )

            class AlwaysInvalidRunner:
                def __init__(self) -> None:
                    self.calls: list[list[str]] = []

                def run(self, command, **kwargs):
                    self.calls.append(list(command))
                    if "-u" not in command:
                        raise TDLCommandError(command, 1, "", "CHAT_ID_INVALID")
                    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            dl_runner = AlwaysInvalidRunner()
            exp_runner = AlwaysInvalidRunner()
            download_client = TDLClient(
                storage_root=config.tdl_download_storage,
                namespace="dl-ns",
                runner=dl_runner,
                home=config.tdl_download_home,
            )
            export_client = TDLClient(
                storage_root=config.tdl_export_storage,
                namespace="exp-ns",
                runner=exp_runner,
                home=config.tdl_export_home,
            )

            result = BatchDownloadService(
                config,
                store,
                download_client,
                cooldown_sleep=lambda _: None,
                export_tdl_client=export_client,
                export_operation_lock=threading.RLock(),
            ).download_pending_exports()

            self.assertEqual(result.success_count, 0)
            self.assertEqual(result.failed_count, 1)
            self.assertEqual(exp_runner.calls, [])


if __name__ == "__main__":
    unittest.main()
