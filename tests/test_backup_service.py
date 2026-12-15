import json
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tme3bot.backup_service import BackupService
from tme3bot.config import AppConfig
from tme3bot.storage_catalog import StorageCatalog
from tme3bot.infrastructure.source_store import SqliteSourceRepository


def make_config(root: Path) -> AppConfig:
    return AppConfig(
        bot_token="bot-secret", profile_root=str(root), profiles_root=root / "profiles",
        default_profile="default", tme3_host="t.me3", download_root=root / "download",
        export_pending_dir=root / "exports/pending", export_processing_dir=root / "exports/processing",
        export_done_dir=root / "exports/done", export_failed_dir=root / "exports/failed",
        state_file=root / "state.json", legacy_max_json=root / "max.json",
        database_root=root / "database",
        tdl_export_home=root / "user1", tdl_download_home=root / "root",
        tdl_export_storage=root / "database/tdl/default/export/.tdl",
        tdl_download_storage=root / "database/tdl/default/download/.tdl",
        tdl_export_namespace="default", tdl_download_namespace="default",
        tdl_export_stall_timeout_seconds=300, tdl_download_stall_timeout_seconds=1800,
        temp_root=root / "tmp", log_level="INFO", utility_settings_file=root / "utility_settings.json",
        storage_db_file=root / "database/gateway/storage.db", backup_volume_size="45m",
    )


class BackupServiceTests(unittest.TestCase):
    def test_runtime_snapshot_does_not_include_removed_tdl_user_settings(self):
        from tme3bot.backup_service import RUNTIME_ENV_KEYS

        self.assertNotIn("TDL_EXPORT_USER", RUNTIME_ENV_KEYS)
        self.assertNotIn("TDL_DOWNLOAD_USER", RUNTIME_ENV_KEYS)

    def test_worker_backup_omits_legacy_business_state_and_snapshots_command_journal(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = make_config(root)
            config.state_file.write_text('{"last_id": 999}', encoding="utf-8")
            config.legacy_max_json.write_text('{"last_id": 999}', encoding="utf-8")
            (root / "identity.json").write_text('{"telegram_user_id": 42}', encoding="utf-8")
            profile_root = config.profiles_root / "novel"
            profile_root.mkdir(parents=True)
            (profile_root / "state.json").write_text('{"last_id": 888}', encoding="utf-8")
            (profile_root / "identity.json").write_text('{"telegram_user_id": 43}', encoding="utf-8")
            journal = root / "database/worker-command-journal.sqlite3"
            journal.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(journal)
            try:
                db.execute("CREATE TABLE journal_marker (value TEXT)")
                db.execute("INSERT INTO journal_marker VALUES ('checkpoint')")
                db.commit()
            finally:
                db.close()
            public_links = root / "database/public-download-links.sqlite3"
            with sqlite3.connect(public_links) as db:
                db.execute("CREATE TABLE links_marker (value TEXT)")
                db.execute("INSERT INTO links_marker VALUES ('active-link')")
            for profile_name in ("default", "novel"):
                for lane in ("download", "export", "upload"):
                    session = (
                        root / "database" / "tdl" / profile_name / lane
                        / ".tdl" / "data" / "default"
                    )
                    session.parent.mkdir(parents=True, exist_ok=True)
                    session.write_text(f"{profile_name}-{lane}", encoding="utf-8")
            service = BackupService(config)
            staging = root / "worker-staging"

            service._build_worker_staging(staging)

            self.assertFalse((staging / "data/state.json").exists())
            self.assertFalse((staging / "data/max.json").exists())
            self.assertFalse((staging / "data/profiles/novel/state.json").exists())
            self.assertTrue((staging / "data/identity.json").exists())
            snapshot = staging / "database/worker-command-journal.sqlite3"
            self.assertTrue(snapshot.is_file())
            db = sqlite3.connect(snapshot)
            try:
                self.assertEqual(
                    db.execute("SELECT value FROM journal_marker").fetchone()[0],
                    "checkpoint",
                )
            finally:
                db.close()
            links_snapshot = staging / "database/public-download-links.sqlite3"
            self.assertTrue(links_snapshot.is_file())
            with sqlite3.connect(links_snapshot) as db:
                self.assertEqual(
                    db.execute("SELECT value FROM links_marker").fetchone()[0],
                    "active-link",
                )
            for profile_name in ("default", "novel"):
                for lane in ("download", "export", "upload"):
                    self.assertTrue(
                        (
                            staging / "database" / "tdl" / profile_name / lane
                            / ".tdl" / "data" / "default"
                        ).is_file()
                    )
            self.assertFalse((staging / "data/root/.tdl").exists())

    def test_runtime_staging_includes_json_and_excludes_workspace_media(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = make_config(root)
            config.export_pending_dir.mkdir(parents=True)
            config.export_pending_dir.joinpath("one.json").write_text("{}", encoding="utf-8")
            config.download_root.mkdir(parents=True)
            config.download_root.joinpath("large.bin").write_bytes(b"media")
            config.state_file.write_text("{}", encoding="utf-8")
            vault_key = root / "profile-vault" / "vault.key"
            vault_key.parent.mkdir(parents=True)
            vault_key.write_bytes(b"encrypted-session-vault-test-key")
            pikpak_key = root / "pikpak" / "pikpak.key"
            pikpak_key.parent.mkdir(parents=True)
            pikpak_key.write_bytes(b"pikpak-test-key-0123456789abcdef!")
            terabox_key = root / "terabox" / "terabox.key"
            terabox_key.parent.mkdir(parents=True)
            terabox_key.write_bytes(b"terabox-test-key-0123456789abcdef")
            (root / "utility_settings.json").write_text(json.dumps({"compress_password": "secret"}), encoding="utf-8")
            catalog = StorageCatalog(config.storage_db_file)
            source_repository = SqliteSourceRepository(config.storage_db_file)
            source_repository.apply_migration_plan(
                migration_id="backup-test-migration", plan_sha256="a" * 64,
                backup_sha256="b" * 64,
                rows=[{
                    "profile": "default", "chat_ref": "channel", "decision": "cursor=keep_backend",
                    "status": "approved", "cursor_before": None, "cursor_after": 42,
                    "expected_revision": 0, "input_sha256": "c" * 64,
                    "label": "channel", "updated_at": "2026-10-05T00:00:00+00:00",
                    "warmup_url": None, "warmup_done": True, "warmup_done_at": None,
                }],
            )
            service = BackupService(config, catalog)
            staging = root / "staging"
            with patch.dict("os.environ", {"BOT_TOKEN": "bot-secret"}, clear=False):
                service._build_gateway_staging(staging)
                service._write_runtime_env(staging)
                service._write_manifest(staging, "run", "gateway", "now")
            self.assertTrue((staging / "data/storage.db").exists())
            source_state_backup = json.loads((staging / "data/source-state-backup.json").read_text(encoding="utf-8"))
            self.assertEqual(source_state_backup["sources"][0]["last_id"], 42)
            self.assertEqual(source_state_backup["ledger"][0]["migration_id"], "backup-test-migration")
            self.assertEqual(
                (staging / "data/profile-vault/vault.key").read_bytes(),
                b"encrypted-session-vault-test-key",
            )
            self.assertEqual(
                (staging / "data/pikpak/pikpak.key").read_bytes(),
                b"pikpak-test-key-0123456789abcdef!",
            )
            self.assertEqual(
                (staging / "data/terabox/terabox.key").read_bytes(),
                b"terabox-test-key-0123456789abcdef",
            )
            self.assertTrue((staging / "data/exports/pending/one.json").exists())
            self.assertFalse((staging / "data/download/large.bin").exists())
            self.assertIn("BOT_TOKEN=bot-secret", (staging / "runtime.env").read_text(encoding="utf-8"))

    def test_archive_command_encrypts_headers_and_does_not_log_password(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            staging = root / "staging"
            staging.mkdir()
            staging.joinpath("data.txt").write_text("x", encoding="utf-8")
            output = root / "backup.7z"
            process = type(
                "Process",
                (),
                {
                    "stdout": io.StringIO(" 50%\r 100%\r"),
                    "wait": lambda self: 0,
                    "poll": lambda self: 0,
                },
            )()
            service = BackupService(make_config(root))
            with patch("tme3bot.backup_service.subprocess.Popen", return_value=process) as popen:
                service._make_7z(staging, output, "secret", "45m")
            command = popen.call_args.args[0]
            self.assertIn("-mhe=on", command)
            self.assertIn("-psecret", command)
            self.assertEqual(popen.call_args.kwargs["stderr"], __import__("subprocess").STDOUT)

    def test_backup_archive_process_is_cancelled_only_by_its_owner(self):
        from tme3bot.backup_service import BackupService

        service = BackupService(make_config(Path("/var/tmp")))

        class Process:
            def poll(self):
                return None

        process = Process()
        service._current_process = process
        service._current_owner = "backup-job"
        with patch("tme3bot.backup_service.SubprocessRunner._interrupt_process") as interrupt:
            self.assertFalse(service.cancel_current("another-job"))
            interrupt.assert_not_called()
            self.assertTrue(service.cancel_current("backup-job"))
            interrupt.assert_called_once_with(process)

    def test_backup_staging_copy_checks_cancel_and_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source.bin"
            source.write_bytes(b"x" * (4 * 1024 * 1024))
            destination = root / "staging" / "source.bin"

            class CancelDuringCopy:
                def __init__(self):
                    self.calls = 0

                def preflight(self):
                    self.calls += 1
                    if self.calls == 4:
                        raise RuntimeError("cancel requested")

            callback = CancelDuringCopy()
            service = BackupService(make_config(root), command_callback=callback)

            with self.assertRaisesRegex(RuntimeError, "cancel requested"):
                service._copy_file(source, destination)

            self.assertEqual(callback.calls, 4)
            self.assertFalse(destination.exists())

    def test_backup_cancel_during_staging_never_starts_compression(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = make_config(root)
            (root / "identity.json").write_text("{}", encoding="utf-8")

            class CancelDuringStaging:
                def __init__(self):
                    self.calls = 0

                def preflight(self):
                    self.calls += 1
                    if self.calls == 4:
                        raise RuntimeError("cancel requested")

            callback = CancelDuringStaging()
            service = BackupService(config, command_callback=callback)
            with patch.object(service, "_make_7z") as make_archive:
                with self.assertRaisesRegex(RuntimeError, "cancel requested"):
                    service.create_archive("run-1", "worker", password="secret")

            make_archive.assert_not_called()

    def test_failed_compression_removes_only_outputs_created_for_run(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service = BackupService(make_config(root))
            created = []

            def fail_after_partial_output(_staging, archive_path, *_args):
                archive_path.write_bytes(b"partial")
                part = archive_path.with_name(archive_path.name + ".001")
                part.write_bytes(b"partial-volume")
                created.extend([archive_path, part])
                raise RuntimeError("7z cancelled")

            with patch.object(service, "_make_7z", side_effect=fail_after_partial_output):
                with self.assertRaisesRegex(RuntimeError, "7z cancelled"):
                    service.create_archive("run-cleanup", "worker", password="secret")

            self.assertTrue(created)
            self.assertTrue(all(not path.exists() for path in created))


if __name__ == "__main__":
    unittest.main()
