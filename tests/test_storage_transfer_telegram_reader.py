from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from tme3bot.worker.telegram_transfer_reader import (
    LiveTelegramTransferReader,
    TelegramTransferReaderAdapter,
)
from tme3bot.application.storage_transfer import plan_storage_transfer
from tme3bot.worker.storage_transfer_executor import StorageTransferExecutor


def _storage_message(message_id: int, name: str, folder: str = "") -> dict:
    return {
        "id": message_id,
        "type": "document",
        "file": name,
        "text": (
            f"📁 Folder: {folder or '-'}\n"
            f"📄 Name: {name}\n"
            "🔑 Keywords: -\n#storage"
        ),
        "raw": {
            "media": {
                "document": {
                    "_": "document",
                    "file_name": name,
                    "size": 7,
                    "mime_type": "application/pdf",
                }
            }
        },
    }


class _FakeTdlClient:
    def __init__(
        self,
        messages: list[dict],
        *,
        history_stable: bool = True,
        pagination_verified: bool = True,
    ) -> None:
        self.messages = messages
        latest = max((item["id"] for item in messages), default=0)
        self.coverage = {
            "latest_before_id": latest,
            "latest_after_id": latest if history_stable else latest + 1,
            "range_max_id": latest,
            "export_succeeded": True,
            "iterator_completed": True,
            "high_water_matches": history_stable,
            "pagination_verified": pagination_verified,
            "complete": pagination_verified and history_stable,
        }
        self.history_complete = pagination_verified and history_stable
        self.downloaded = False

    def export_storage_history(self, chat_ref, export_path, *, expected_channel_id, **_kwargs):
        del chat_ref, export_path
        return SimpleNamespace(
            channel_id=expected_channel_id,
            peer_id=12345,
            messages=list(self.messages),
            coverage=dict(self.coverage),
            history_complete=self.history_complete,
        )

    def export_messages(self, chat_ref, message_id, export_path, **_kwargs):
        del chat_ref
        export_path.parent.mkdir(parents=True, exist_ok=True)
        export_path.write_text("{}", encoding="utf-8")
        messages = [item for item in self.messages if item["id"] == message_id]
        return SimpleNamespace(peer_id=12345, messages=messages)

    def download(self, export_path, download_dir):
        del export_path
        download_dir.mkdir(parents=True, exist_ok=True)
        (download_dir / "71_report.pdf").write_bytes(b"1234567")
        self.downloaded = True


class LiveTelegramTransferReaderTests(unittest.TestCase):
    def _reader(self, client: _FakeTdlClient) -> LiveTelegramTransferReader:
        runtime = SimpleNamespace(
            config=SimpleNamespace(storage_channel_id=-10012345),
            upload_tdl_client=client,
            download_tdl_client=client,
            upload_operation_lock=threading.RLock(),
            download_operation_lock=threading.RLock(),
        )
        return LiveTelegramTransferReader(
            runtimes={"default": runtime},
            profiles=["default"],
            target_chat="-10012345",
            expected_channel_id=-10012345,
        )

    def test_reads_current_telegram_inventory_and_downloads_exact_source_message(self):
        client = _FakeTdlClient([_storage_message(71, "report.pdf", "docs")])
        reader = self._reader(client)

        items = reader.list_folder_items(folder_path="docs", recursive=False)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["message_id"], 71)
        self.assertEqual(items[0]["display_name"], "report.pdf")

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.pdf"
            reader.download_item(
                {
                    **items[0],
                    "message_id": 71,
                    "folder_path": "docs",
                    "display_name": "report.pdf",
                },
                target,
            )
            self.assertEqual(target.read_bytes(), b"1234567")
        self.assertTrue(client.downloaded)

    def test_download_rejects_source_that_moved_from_root_to_a_folder(self):
        client = _FakeTdlClient([_storage_message(71, "report.pdf", "docs")])
        reader = self._reader(client)

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.pdf"
            with self.assertRaisesRegex(RuntimeError, "STORAGE_SOURCE_CHANGED"):
                reader.download_item(
                    {
                        "message_id": 71,
                        "folder_path": "",
                        "display_name": "report.pdf",
                        "size": 7,
                    },
                    target,
                )
        self.assertFalse(client.downloaded)

    def test_copy_resolves_unknown_catalog_size_from_live_telegram_message(self):
        client = _FakeTdlClient([_storage_message(71, "report.pdf", "docs")])
        reader = self._reader(client)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "output"
            output.mkdir()
            (output / "report.pdf").write_bytes(b"")
            plan = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {"kind": "telegram", "folder_path": "docs"},
                    "items": [{
                        "item_id": 7,
                        "message_id": 71,
                        "name": "report.pdf",
                        "folder_path": "docs",
                        "is_dir": False,
                        "size": 0,
                        "size_known": False,
                    }],
                    "destinations": [{
                        "kind": "workspace",
                        "worker": "bot.utama.naufix.space",
                        "path": "/workspace/output",
                    }],
                },
                remote_types={},
                available_workers=["bot.utama.naufix.space"],
                default_worker="bot.utama.naufix.space",
            )

            result = StorageTransferExecutor(
                workspace_root=root,
                telegram=TelegramTransferReaderAdapter(reader),
                min_free_bytes=0,
            ).execute("unknown-source-size", plan)

            self.assertEqual(result["legs"][0]["status"], "succeeded")
            self.assertEqual(result["legs"][0]["size"], 7)
            self.assertEqual((output / "report.pdf").read_bytes(), b"")
            copied_files = [path for path in output.glob("report*.pdf") if path.name != "report.pdf"]
            self.assertEqual(len(copied_files), 1)
            self.assertEqual(copied_files[0].read_bytes(), b"1234567")

    def test_incomplete_live_inventory_never_reports_unknown_target_as_absent(self):
        client = _FakeTdlClient(
            [_storage_message(71, "report.pdf", "docs")], history_stable=False
        )
        reader = self._reader(client)

        self.assertIsNotNone(
            reader.find_existing_item(folder_path="docs", display_name="report.pdf")
        )
        with self.assertRaisesRegex(RuntimeError, "tidak lengkap"):
            reader.find_existing_item(folder_path="docs", display_name="missing.pdf")
        with self.assertRaisesRegex(RuntimeError, "tidak lengkap"):
            reader.list_folder_items(folder_path="docs", recursive=True)

    def test_non_empty_channel_with_stable_high_water_passes_transfer_preflight(self):
        # Mirrors tme3bot/tdl.py export_storage_history() output on any non-empty channel:
        # latest_before == latest_after == range_max > 0, high_water_matches=True,
        # while pagination_verified=False and history_complete=False (reserved for storage_sync deletes).
        client = _FakeTdlClient(
            [_storage_message(71, "report.pdf", "docs")],
            history_stable=True,
            pagination_verified=False,
        )
        reader = self._reader(client)

        self.assertIsNotNone(
            reader.find_existing_item(folder_path="docs", display_name="report.pdf")
        )
        self.assertIsNone(
            reader.find_existing_item(folder_path="docs", display_name="missing.pdf")
        )
        items = reader.list_folder_items(folder_path="docs", recursive=True)
        self.assertEqual([item["display_name"] for item in items], ["report.pdf"])

        class _UploadAdapter(TelegramTransferReaderAdapter):
            def __init__(self, inner: LiveTelegramTransferReader) -> None:
                super().__init__(inner)
                self.uploaded: list[str] = []

            def upload_item(self, local_path, *, folder_id, folder_path, display_name, keywords=""):
                del local_path, folder_id, folder_path, keywords
                self.uploaded.append(display_name)
                return {"channel_message_id": 72, "display_name": display_name}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "report.pdf").write_bytes(b"1234567")
            (root / "new.pdf").write_bytes(b"new-content")
            plan = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {
                        "kind": "workspace",
                        "worker": "bot.utama.naufix.space",
                        "path": "/workspace",
                    },
                    "items": [
                        {"path": "/workspace/report.pdf", "name": "report.pdf", "is_dir": False, "size": 7},
                        {"path": "/workspace/new.pdf", "name": "new.pdf", "is_dir": False, "size": 11},
                    ],
                    "destinations": [{
                        "kind": "telegram",
                        "folder_id": 80,
                        "folder_path": "docs",
                        "label": "Telegram docs",
                    }],
                },
                remote_types={},
                available_workers=["bot.utama.naufix.space"],
                default_worker="bot.utama.naufix.space",
            )
            adapter = _UploadAdapter(reader)
            result = StorageTransferExecutor(
                workspace_root=root,
                telegram=adapter,
                min_free_bytes=0,
            ).execute("non-empty-channel-transfer", plan)

        statuses = {leg["source_name"]: leg["status"] for leg in result["legs"]}
        self.assertEqual(statuses["report.pdf"], "skipped_duplicate")
        self.assertEqual(statuses["new.pdf"], "succeeded")
        self.assertEqual(adapter.uploaded, ["new.pdf"])

    def test_incomplete_live_inventory_fails_destination_preflight_before_upload(self):
        client = _FakeTdlClient(
            [_storage_message(71, "report.pdf", "docs")], history_stable=False
        )
        reader = self._reader(client)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "new.pdf").write_bytes(b"new")
            plan = plan_storage_transfer(
                {
                    "mode": "copy",
                    "source": {
                        "kind": "workspace",
                        "worker": "bot.utama.naufix.space",
                        "path": "/workspace",
                    },
                    "items": [{
                        "path": "/workspace/new.pdf",
                        "name": "new.pdf",
                        "is_dir": False,
                        "size": 3,
                    }],
                    "destinations": [{
                        "kind": "telegram",
                        "folder_id": None,
                        "folder_path": "",
                        "label": "Telegram Storage",
                    }],
                },
                remote_types={},
                available_workers=["bot.utama.naufix.space"],
                default_worker="bot.utama.naufix.space",
            )

            result = StorageTransferExecutor(
                workspace_root=root,
                telegram=reader,
                min_free_bytes=0,
            ).execute("incomplete-inventory", plan)

        self.assertEqual(result["legs"][0]["status"], "failed")
        self.assertEqual(result["legs"][0]["error_code"], "PREFLIGHT_TARGET_UNVERIFIED")
        error_text = result["legs"][0]["error"]
        self.assertIn("Inventori Telegram tidak lengkap", error_text)
        self.assertIn("export_succeeded=True", error_text)
        self.assertIn("iterator_completed=True", error_text)
        self.assertIn("latest_before_id=71", error_text)
        self.assertIn("latest_after_id=72", error_text)
        self.assertIn("range_max_id=71", error_text)
        self.assertIn("high_water_matches=False", error_text)
        self.assertIn("pagination_verified=True", error_text)
        self.assertIn("history_complete=False", error_text)


if __name__ == "__main__":
    unittest.main()
