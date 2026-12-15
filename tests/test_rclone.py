import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tme3bot.rclone import RcloneError, RcloneRunner
from tme3bot.tdl import TDLCommandError


class FakeSubprocessRunner:
    def __init__(self):
        self.commands = []

    def run(self, command, **kwargs):
        self.commands.append((command, kwargs))
        return SimpleNamespace(returncode=0)

    def interrupt_current(self):
        return False


class _StderrResultRunner(FakeSubprocessRunner):
    def __init__(self, stderr):
        super().__init__()
        self.stderr = stderr

    def run(self, command, **kwargs):
        self.commands.append((command, kwargs))
        return SimpleNamespace(returncode=1, stdout="", stderr=self.stderr)


class _StderrRaisingRunner(FakeSubprocessRunner):
    def __init__(self, stderr):
        super().__init__()
        self.stderr = stderr

    def run(self, command, **kwargs):
        del kwargs
        raise TDLCommandError(command, 1, "", self.stderr)


class RcloneRunnerTests(unittest.TestCase):
    def test_backend_type_is_read_from_rclone_redacted_encrypted_config_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = Path(temp_dir) / "rclone.conf"
            config.write_text("RCLONE_ENCRYPT_V0:opaque", encoding="utf-8")
            with patch("tme3bot.rclone.subprocess.run") as run:
                run.return_value = SimpleNamespace(
                    returncode=0,
                    stdout="[remote]\ntype = drive\nclient_secret = XXX\n",
                )
                backend = RcloneRunner._remote_backend_type("remote:backup", config)

        self.assertEqual(backend, "drive")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1:4], ["config", "redacted", "remote"])
        self.assertNotIn("secret", backend)

    def test_browser_reports_safe_trash_and_permanent_delete_capabilities(self):
        class EmptyListingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            fake = EmptyListingRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                capabilities = []
                for backend in ("drive", "pikpak", "s3", "sftp"):
                    config = root / f"{backend}.conf"
                    config.write_text(f"[remote]\ntype = {backend}\n", encoding="utf-8")
                    response = RcloneRunner(fake).list_directory(
                        "remote:bucket", "", config, config_root=root,
                    )
                    capabilities.append((
                        response["trash_supported"],
                        response["permanent_delete_supported"],
                    ))

        self.assertEqual(capabilities, [
            (True, True),
            (False, True),
            (False, False),
            (False, True),
        ])

    def test_create_folder_and_rename_stay_below_configured_root(self):
        class ListingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson":
                    listing_count = sum(
                        1 for recorded, _ in self.commands if recorded[1] == "lsjson"
                    )
                    name = "reports-old" if listing_count == 3 else "reports"
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"Name": name, "IsDir": False},
                    ]), stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            fake = ListingRunner()
            runner = RcloneRunner(fake)
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                created = runner.create_directory(
                    "remote:backup", "docs", "2026", config, config_root=root,
                )
                renamed = runner.rename_path(
                    "remote:backup", "docs/reports", "reports-old",
                    config, config_root=root,
                )

        self.assertEqual(created["path"], "docs/2026")
        self.assertEqual(renamed["path"], "docs/reports-old")
        commands = [command for command, _ in fake.commands]
        self.assertEqual(commands[0][1:3], ["lsjson", "remote:backup/docs"])
        self.assertEqual(commands[1][1:3], ["mkdir", "remote:backup/docs/2026"])
        self.assertEqual(commands[2][1:3], ["lsjson", "remote:backup/docs"])
        self.assertEqual(
            commands[3][1:4],
            ["moveto", "remote:backup/docs/reports", "remote:backup/docs/reports-old"],
        )
        self.assertIn("--ignore-existing", commands[3])
        self.assertEqual(commands[4][1:3], ["lsjson", "remote:backup/docs"])

    def test_rclone_folder_creation_rejects_parent_traversal_before_running(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            fake = FakeSubprocessRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(fake).create_directory(
                        "remote:backup", "../outside", "new",
                        config, config_root=root,
                    )

        self.assertEqual(raised.exception.code, "RCLONE_BROWSER_PATH_INVALID")
        self.assertEqual(fake.commands, [])

    def test_rclone_rename_rejects_existing_destination_without_moving(self):
        class ExistingTargetRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=json.dumps([
                    {"Name": "current.txt", "IsDir": False},
                    {"Name": "taken.txt", "IsDir": False},
                ]), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            fake = ExistingTargetRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(fake).rename_path(
                        "remote:backup", "current.txt", "taken.txt",
                        config, config_root=root,
                    )

        self.assertEqual(raised.exception.code, "RCLONE_TARGET_EXISTS")
        self.assertEqual(len(fake.commands), 1)

    def test_rclone_rename_requires_the_new_name_to_be_visible_after_success(self):
        class MissingTargetRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                listing_count = sum(1 for recorded, _ in self.commands if recorded[1] == "lsjson")
                entries = [{"Name":"old.txt","IsDir":False}] if listing_count == 1 else []
                return SimpleNamespace(returncode=0, stdout=json.dumps(entries), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\ntype = local\n", encoding="utf-8")
            fake = MissingTargetRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(fake).rename_path(
                        "remote:backup", "old.txt", "new.txt", config, config_root=root,
                    )

        self.assertEqual(raised.exception.code, "RCLONE_OPERATION_AMBIGUOUS")
        self.assertEqual(fake.commands[-1][0][1], "lsjson")

    def test_trash_listing_is_scoped_to_drive_root_and_reports_capability(self):
        class TrashRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=json.dumps([
                    {"Path":"Archive/old.zip","Name":"old.zip","ID":"file-1","IsDir":False,"Size":17,"ModTime":"now"},
                ]), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            fake = TrashRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(fake).list_trash(
                    "drive:backup", config, config_root=root, limit=25, offset=0,
                )

        self.assertTrue(result["supported"])
        self.assertEqual(result["items"], [{
            "id":"file-1","name":"old.zip","path":"Archive/old.zip","is_dir":False,
            "size":17,"updated_at":"now","ambiguous":False,
        }])
        command = fake.commands[0][0]
        self.assertEqual(command[1:3], ["lsjson", "drive:backup"])
        self.assertIn("--drive-trashed-only", command)

    def test_trash_is_not_assumed_for_unknown_backend(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\ntype = s3\n", encoding="utf-8")
            fake = FakeSubprocessRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(fake).list_trash(
                    "remote:bucket", config, config_root=root,
                )

        self.assertFalse(result["supported"])
        self.assertEqual(fake.commands, [])

    def test_permanent_delete_uses_provider_hard_delete_flag(self):
        class ActiveListingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps([{"Name": "old.zip", "IsDir": False}])
                    if command[1] == "lsjson"
                    else "",
                    stderr="",
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\ntype = pikpak\n", encoding="utf-8")
            fake = ActiveListingRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(fake).manage_storage_item(
                    "remote:bucket", action="purge", path="old.zip", is_dir=False,
                    config_path=config, config_root=root,
                )

        self.assertEqual(result["status"], "succeeded")
        purge_command = fake.commands[-1][0]
        self.assertEqual(purge_command[1:3], ["deletefile", "remote:bucket/old.zip"])
        self.assertIn("--pikpak-use-trash=false", purge_command)
        self.assertNotIn("--drive-use-trash=false", purge_command)

    def test_permanent_delete_fails_closed_for_backend_with_unknown_semantics(self):
        class ActiveListingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps([{"Name": "old.zip", "IsDir": False}])
                    if command[1] == "lsjson"
                    else "",
                    stderr="",
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\ntype = s3\n", encoding="utf-8")
            fake = ActiveListingRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(fake).manage_storage_item(
                        "remote:bucket", action="purge", path="old.zip", is_dir=False,
                        config_path=config, config_root=root,
                    )

        self.assertEqual(raised.exception.code, "RCLONE_PERMANENT_DELETE_UNSUPPORTED")
        self.assertFalse(any(command[0][1] == "deletefile" for command in fake.commands))

    def test_rclone_copy_stages_then_commits_without_overwriting_conflicts(self):
        class ManageRunner(FakeSubprocessRunner):
            target_listing_count = 0

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson":
                    target_listing = command[2] == "remote:backup/archive"
                    if target_listing:
                        self.target_listing_count += 1
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([
                            {"Name":"report.zip","IsDir":False,"ID":"source-id","Size":42,"ModTime":"before"},
                        ] if not target_listing else ([
                            {"Name":"report.zip","IsDir":False,"ID":"target-id","Size":42,"ModTime":"now"},
                        ] if self.target_listing_count > 1 else [])),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\ntype = drive\n", encoding="utf-8")
            fake = ManageRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(fake).manage_storage_item(
                    "remote:backup", action="copy", path="docs/report.zip", is_dir=False,
                    destination_path="archive", config_path=config, config_root=root,
                )

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["target_path"], "archive/report.zip")
        commands = [command for command, _ in fake.commands]
        self.assertEqual(commands[0][2], "remote:backup/archive")
        self.assertEqual(commands[1][2], "remote:backup/docs")
        self.assertEqual(commands[2][1:3], ["copyto", "remote:backup/docs/report.zip"])
        self.assertIn(".tme3bot-stage-", commands[2][3])
        self.assertEqual(commands[3][1], "moveto")
        self.assertIn("--ignore-existing", commands[3])
        self.assertEqual(len(commands), 5)

    def test_rclone_copy_refuses_target_conflict_before_writing(self):
        class ExistingTargetRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=json.dumps([
                    {"Name":"report.zip","IsDir":False},
                ]), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\ntype = drive\n", encoding="utf-8")
            fake = ExistingTargetRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(fake).manage_storage_item(
                        "remote:backup", action="copy", path="docs/report.zip", is_dir=False,
                        destination_path="archive", config_path=config, config_root=root,
                    )

        self.assertEqual(raised.exception.code, "RCLONE_TARGET_EXISTS")
        self.assertEqual(len(fake.commands), 1)

    def test_same_remote_move_uses_direct_moveto_without_copy_or_delete(self):
        class DirectMoveRunner(FakeSubprocessRunner):
            def __init__(self) -> None:
                super().__init__()
                self.docs_entries = [
                    {"Name": "report.zip", "ID": "f1", "IsDir": False, "Size": 42},
                    {"Name": "album", "ID": "d1", "IsDir": True},
                ]
                self.archive_entries: list[dict[str, object]] = []

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson":
                    if command[2] == "remote:backup/docs":
                        return SimpleNamespace(returncode=0, stdout=json.dumps(self.docs_entries), stderr="")
                    if command[2] == "remote:backup/archive":
                        return SimpleNamespace(returncode=0, stdout=json.dumps(self.archive_entries), stderr="")
                    return SimpleNamespace(returncode=0, stdout="[]", stderr="")
                if command[1] == "moveto":
                    leaf = command[2].rsplit("/", 1)[-1]
                    moved = [e for e in self.docs_entries if e["Name"] == leaf]
                    self.docs_entries = [e for e in self.docs_entries if e["Name"] != leaf]
                    self.archive_entries.extend(moved)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\ntype = drive\n", encoding="utf-8")
            fake = DirectMoveRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                file_result = RcloneRunner(fake).manage_storage_item(
                    "remote:backup", action="move", path="docs/report.zip", is_dir=False,
                    destination_path="archive", config_path=config, config_root=root,
                )
                dir_result = RcloneRunner(fake).manage_storage_item(
                    "remote:backup", action="move", path="docs/album", is_dir=True,
                    destination_path="archive", config_path=config, config_root=root,
                )

        self.assertEqual(file_result["status"], "succeeded")
        self.assertEqual(file_result["target_path"], "archive/report.zip")
        self.assertEqual(dir_result["status"], "succeeded")
        self.assertEqual(dir_result["target_path"], "archive/album")
        commands = [command for command, _ in fake.commands]
        movetos = [cmd for cmd in commands if cmd[1] == "moveto"]
        self.assertEqual(len(movetos), 2)
        self.assertEqual(movetos[0][2:4], ["remote:backup/docs/report.zip", "remote:backup/archive/report.zip"])
        self.assertIn("--ignore-existing", movetos[0])
        self.assertEqual(movetos[1][2:4], ["remote:backup/docs/album", "remote:backup/archive/album"])
        self.assertIn("--ignore-existing", movetos[1])
        self.assertFalse(any(cmd[1] in {"copy", "copyto", "deletefile", "purge"} for cmd in commands))
        self.assertFalse(any("-R" in cmd for cmd in commands))

    def test_same_remote_move_validates_self_target_source_and_concurrent_race(self):
        class RunnerByScenario(FakeSubprocessRunner):
            def __init__(self, mode: str) -> None:
                super().__init__()
                self.mode = mode

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson":
                    if command[2] == "remote:backup/archive":
                        if self.mode == "race" and any(c[1] == "moveto" for c, _ in self.commands):
                            return SimpleNamespace(
                                returncode=0,
                                stdout=json.dumps([{"Name": "report.zip", "IsDir": False}]),
                                stderr="",
                            )
                        return SimpleNamespace(returncode=0, stdout="[]", stderr="")
                    if command[2] == "remote:backup/docs":
                        if self.mode == "missing":
                            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
                        if self.mode == "ambiguous":
                            return SimpleNamespace(
                                returncode=0,
                                stdout=json.dumps([
                                    {"Name": "report.zip", "ID": "1", "IsDir": False},
                                    {"Name": "report.zip", "ID": "2", "IsDir": False},
                                ]),
                                stderr="",
                            )
                        return SimpleNamespace(
                            returncode=0,
                            stdout=json.dumps([{"Name": "report.zip", "ID": "1", "IsDir": False}]),
                            stderr="",
                        )
                    return SimpleNamespace(returncode=0, stdout="[]", stderr="")
                if self.mode == "oserror":
                    raise OSError("spawn failed")
                if self.mode == "nonzero":
                    return SimpleNamespace(returncode=1, stdout="", stderr="backend move error")
                # "race" simulates --ignore-existing skipping the move because another writer created target
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\ntype = drive\n", encoding="utf-8")
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                # File self-move -> RCLONE_TARGET_INVALID
                with self.assertRaises(RcloneError) as self_err:
                    RcloneRunner(RunnerByScenario("nonzero")).manage_storage_item(
                        "remote:backup", action="move", path="docs/report.zip", is_dir=False,
                        destination_path="docs", config_path=config, config_root=root,
                    )
                self.assertEqual(self_err.exception.code, "RCLONE_TARGET_INVALID")

                expected_codes = {
                    "missing": "RCLONE_SOURCE_NOT_FOUND",
                    "ambiguous": "RCLONE_SOURCE_AMBIGUOUS",
                    "nonzero": "RCLONE_OPERATION_FAILED",
                    "oserror": "RCLONE_OPERATION_FAILED",
                    "race": "RCLONE_TARGET_EXISTS",
                }
                for mode, expected_code in expected_codes.items():
                    with self.subTest(mode=mode):
                        with self.assertRaises(RcloneError) as err:
                            RcloneRunner(RunnerByScenario(mode)).manage_storage_item(
                                "remote:backup", action="move", path="docs/report.zip", is_dir=False,
                                destination_path="archive", config_path=config, config_root=root,
                            )
                        self.assertEqual(err.exception.code, expected_code)

    def test_commit_race_keeps_existing_destination_and_cleans_only_unique_stage(self):
        class RacingTargetRunner(FakeSubprocessRunner):
            target_listing_count = 0
            stage_path = ""

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson" and command[2] == "remote:backup/archive":
                    self.target_listing_count += 1
                    entries = []
                    if self.target_listing_count > 1:
                        stage_name = self.stage_path.rsplit("/", 1)[-1]
                        entries = [
                            {"Name":"report.zip","ID":"other-writer","IsDir":False},
                            {"Name":stage_name,"ID":"our-stage","IsDir":False},
                        ]
                    return SimpleNamespace(returncode=0, stdout=json.dumps(entries), stderr="")
                if command[1] == "copyto":
                    self.stage_path = command[3].removesuffix("/report.zip") if command[3].endswith("/report.zip") else command[3]
                if command[1] == "lsjson" and command[2] == "remote:backup/docs":
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"Name":"report.zip","ID":"source-id","IsDir":False,"Size":42,"ModTime":"before"},
                    ]), stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\ntype = drive\n", encoding="utf-8")
            fake = RacingTargetRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(fake).manage_storage_item(
                        "remote:backup", action="copy", path="docs/report.zip", is_dir=False,
                        destination_path="archive", config_path=config, config_root=root,
                    )

        self.assertEqual(raised.exception.code, "RCLONE_TARGET_EXISTS")
        self.assertTrue(any(command[1] == "deletefile" and ".tme3bot-stage-" in command[2]
                            for command, _ in fake.commands))
        self.assertFalse(any(command[1] == "deletefile" and command[2] == "remote:backup/docs/report.zip"
                             for command, _ in fake.commands))

    def test_restore_single_file_is_scoped_to_its_trash_parent(self):
        class RestoreRunner(FakeSubprocessRunner):
            restored = False

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson" and "--drive-trashed-only" in command:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"Path":"Archive/old.zip","Name":"old.zip","ID":"file-1","IsDir":False,"Size":17},
                    ]), stderr="")
                if command[1] == "lsjson" and command[2] == "drive:backup/Archive":
                    entries = [] if not self.restored else [
                        {"Name":"old.zip","ID":"file-1","IsDir":False,"Size":17},
                    ]
                    return SimpleNamespace(returncode=0, stdout=json.dumps(entries), stderr="")
                if command[1:3] == ["backend", "untrash"]:
                    self.restored = True
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            fake = RestoreRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(fake).manage_storage_item(
                    "drive:backup", action="restore", path="Archive/old.zip", is_dir=False,
                    trashed=True, item_id="file-1", config_path=config, config_root=root,
                )

        self.assertEqual(result["status"], "succeeded")
        restore_command = next(command for command, _ in fake.commands if command[1:3] == ["backend", "untrash"])
        self.assertEqual(restore_command[3], "drive:backup/Archive")

    def test_restore_refuses_unrelated_trash_in_the_same_parent(self):
        class SiblingTrashRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=json.dumps([
                    {"Path":"Archive/old.zip","Name":"old.zip","ID":"file-1","IsDir":False},
                    {"Path":"Archive/other.zip","Name":"other.zip","ID":"file-2","IsDir":False},
                ]), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            fake = SiblingTrashRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(fake).manage_storage_item(
                        "drive:backup", action="restore", path="Archive/old.zip", is_dir=False,
                        trashed=True, item_id="file-1", config_path=config, config_root=root,
                    )

        self.assertEqual(raised.exception.code, "RCLONE_RESTORE_SCOPE_AMBIGUOUS")
        self.assertIn("Pilih semua item Trash pada folder induk itu dalam satu batch", str(raised.exception))
        self.assertFalse(any(command[1:3] == ["backend", "untrash"] for command, _ in fake.commands))

    def test_restore_batch_rejects_later_sibling_collision_before_untrash(self):
        class BatchRestoreCollisionRunner(FakeSubprocessRunner):
            def __init__(self):
                super().__init__()
                self.untrash_count = 0

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson" and "--drive-trashed-only" in command:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"Path":"Archive/one.zip","Name":"one.zip","ID":"file-1","IsDir":False},
                        {"Path":"Archive/two.zip","Name":"two.zip","ID":"file-2","IsDir":False},
                    ]), stderr="")
                if command[1] == "lsjson" and command[2] == "drive:backup/Archive":
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"Name":"two.zip","ID":"active-two","IsDir":False},
                    ]), stderr="")
                if command[1:3] == ["backend", "untrash"]:
                    self.untrash_count += 1
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            fake = BatchRestoreCollisionRunner()
            selected = [
                {"path":"Archive/one.zip","is_dir":False,"id":"file-1"},
                {"path":"Archive/two.zip","is_dir":False,"id":"file-2"},
            ]
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                failures = []
                for source in selected:
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(fake).manage_storage_item(
                            "drive:backup", action="restore", path=str(source["path"]), is_dir=False,
                            trashed=True, item_id=str(source["id"]), selected_restore_sources=selected,
                            config_path=config, config_root=root,
                        )
                    failures.append(raised.exception)

        self.assertEqual([failure.code for failure in failures], ["RCLONE_TARGET_EXISTS"] * 2)
        self.assertTrue(all("Seluruh grup restore pada folder induk ini dibatalkan" in str(failure) for failure in failures))
        self.assertEqual(fake.untrash_count, 0)

    def test_restore_collision_cancels_only_its_parent_group(self):
        class IndependentRestoreGroupsRunner(FakeSubprocessRunner):
            def __init__(self):
                super().__init__()
                self.untrashed = []

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson" and "--drive-trashed-only" in command:
                    return SimpleNamespace(returncode=0, stdout=json.dumps([
                        {"Path":"Archive/one.zip","Name":"one.zip","ID":"file-1","IsDir":False},
                        {"Path":"Archive/two.zip","Name":"two.zip","ID":"file-2","IsDir":False},
                        {"Path":"Other/three.zip","Name":"three.zip","ID":"file-3","IsDir":False},
                    ]), stderr="")
                if command[1] == "lsjson" and command[2] in {
                    "drive:backup/Archive", "drive:backup/Other",
                }:
                    parent = command[2].rsplit("/", 1)[-1]
                    if parent == "Archive":
                        entries = [{"Name":"two.zip","ID":"active-two","IsDir":False}]
                    elif "drive:backup/Other" in self.untrashed:
                        entries = [{"Name":"three.zip","ID":"file-3","IsDir":False}]
                    else:
                        entries = []
                    return SimpleNamespace(returncode=0, stdout=json.dumps(entries), stderr="")
                if command[1:3] == ["backend", "untrash"]:
                    self.untrashed.append(command[3])
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            fake = IndependentRestoreGroupsRunner()
            selected = [
                {"path":"Archive/one.zip","is_dir":False,"id":"file-1"},
                {"path":"Archive/two.zip","is_dir":False,"id":"file-2"},
                {"path":"Other/three.zip","is_dir":False,"id":"file-3"},
            ]
            results = []
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"), \
                    patch("tme3bot.rclone.subprocess.run", return_value=SimpleNamespace(
                        returncode=0, stdout="[drive]\ntype = drive\n", stderr="")):
                runner = RcloneRunner(fake)
                for source in selected:
                    try:
                        results.append(runner.manage_storage_item(
                            "drive:backup", action="restore", path=str(source["path"]),
                            is_dir=False, trashed=True, item_id=str(source["id"]),
                            selected_restore_sources=selected, config_path=config, config_root=root,
                        ))
                    except RcloneError as exc:
                        results.append(exc)

        self.assertEqual([result.code for result in results[:2]], ["RCLONE_TARGET_EXISTS"] * 2)
        self.assertEqual(results[2]["status"], "succeeded")
        self.assertEqual(fake.untrashed, ["drive:backup/Other"])

    def test_restore_batch_untrashes_selected_siblings_once(self):
        class BatchRestoreRunner(FakeSubprocessRunner):
            def __init__(self):
                super().__init__()
                self.trashed = [
                    {"Path":"Archive/one.zip","Name":"one.zip","ID":"file-1","IsDir":False,"Size":17},
                    {"Path":"Archive/two.zip","Name":"two.zip","ID":"file-2","IsDir":False,"Size":23},
                ]
                self.untrash_count = 0

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson" and "--drive-trashed-only" in command:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(self.trashed), stderr="")
                if command[1] == "lsjson" and command[2] == "drive:backup/Archive":
                    entries = []
                    if self.untrash_count:
                        entries = [
                            {"Name":"one.zip","ID":"file-1","IsDir":False,"Size":17},
                            {"Name":"two.zip","ID":"file-2","IsDir":False,"Size":23},
                        ]
                    return SimpleNamespace(returncode=0, stdout=json.dumps(entries), stderr="")
                if command[1:3] == ["backend", "untrash"]:
                    self.untrash_count += 1
                    self.trashed = []
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            fake = BatchRestoreRunner()
            runner = RcloneRunner(fake)
            selected = [
                {"path":"Archive/one.zip","is_dir":False,"id":"file-1"},
                {"path":"Archive/two.zip","is_dir":False,"id":"file-2"},
            ]
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                first = runner.manage_storage_item(
                    "drive:backup", action="restore", path="Archive/one.zip", is_dir=False,
                    trashed=True, item_id="file-1", selected_restore_sources=selected,
                    config_path=config, config_root=root,
                )
                second = runner.manage_storage_item(
                    "drive:backup", action="restore", path="Archive/two.zip", is_dir=False,
                    trashed=True, item_id="file-2", selected_restore_sources=selected,
                    config_path=config, config_root=root,
                )

        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(fake.untrash_count, 1)

    def test_recursive_folder_summary_aggregates_metadata_in_one_listing(self):
        class RecursiveListingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=json.dumps([
                    {"Path": "Projects/readme.txt", "Name": "readme.txt", "IsDir": False, "Size": 10},
                    {"Path": "Projects/2026", "Name": "2026", "IsDir": True},
                    {"Path": "Projects/2026/plan.pdf", "Name": "plan.pdf", "IsDir": False, "Size": 5},
                    {"Path": "Projects/unknown.bin", "Name": "unknown.bin", "IsDir": False},
                    {"Path": r"Folder:part\name/child.bin", "Name": "child.bin", "IsDir": False, "Size": 7},
                    {"Path": "Empty", "Name": "Empty", "IsDir": True},
                    {"Path": "loose.txt", "Name": "loose.txt", "IsDir": False, "Size": 99},
                ]), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            fake = RecursiveListingRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(fake).list_directory_summaries(
                    "remote:backup", "", config, config_root=root,
                )

        self.assertEqual(result["path"], "")
        self.assertEqual(result["summaries"], [
            {"path": "Empty", "file_count": 0, "folder_count": 0, "size_bytes": 0, "size_complete": True},
            {"path": r"Folder:part\name", "file_count": 1, "folder_count": 0, "size_bytes": 7, "size_complete": True},
            {"path": "Projects", "file_count": 3, "folder_count": 1, "size_bytes": 15, "size_complete": False},
        ])
        self.assertEqual(len(fake.commands), 1)
        command = fake.commands[0][0]
        self.assertEqual(command[1:3], ["lsjson", "remote:backup"])
        self.assertIn("--recursive", command)
        self.assertIn("--no-modtime", command)
        self.assertIn("--no-mimetype", command)
        self.assertFalse(any("hash" in value.casefold() for value in command))

    def test_rclone_upload_progress_parses_structured_stats_without_logging_raw_stats(self):
        progress = []
        log_lines = []

        class StatsRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                line = json.dumps({
                    "level": "notice", "msg": "transfer details", "stats": {
                        "bytes": 42, "totalBytes": 100, "speed": 21.5, "eta": 3,
                        "transferring": [{
                            "name": "nested/archive.zip", "bytes": 42, "size": 100,
                            "percentage": 42, "speed": 21.5, "speedAvg": 20.0, "eta": 3,
                        }],
                    },
                })
                kwargs["output_callback"](line)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            source = root / "archive.zip"
            source.write_bytes(b"x" * 100)
            fake = StatsRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                RcloneRunner(fake, transfer_callback=progress.append, log_callback=log_lines.append).copy_files(
                    [source], "remote:backup", config,
                    workspace_root=root, config_root=root,
                    remote_names=["nested/archive.zip"],
                )

        self.assertEqual(progress, [{
            "name": "nested/archive.zip", "bytes_current": 42,
            "bytes_total": 100, "speed_bps": 21, "eta_seconds": 3,
            "percent": 42.0, "batch_bytes_current": 42,
            "batch_speed_bps": 21, "batch_eta_seconds": 3,
            "batch_transfers_complete": 0,
            "index": 1, "total": 1,
        }])
        self.assertEqual(log_lines, [])
        command, kwargs = fake.commands[0]
        self.assertIn("--stats", command)
        self.assertIn("--use-json-log", command)
        self.assertEqual(command[command.index("--stats-log-level") + 1], "NOTICE")
        self.assertEqual(command[command.index("--log-level") + 1], "NOTICE")
        self.assertFalse(kwargs["output_filter"](json.dumps({"stats": {"bytes": 1}})))
        self.assertTrue(kwargs["output_filter"](json.dumps({"level": "notice", "msg": "normal"})))

    def test_storage_folder_upload_parses_human_rclone_progress_without_logging_it(self):
        progress = []
        log_lines = []
        progress_lines = [
            "Transferred: 20.284 GiB / 21.809 GiB, 93%, 25.354 MiB/s, ETA 1m1s",
            json.dumps({"level": "notice", "msg": "Transferred: 2 / 4, 50%"}),
            "* RealGirls/group_8.7z.001: 67% / 1.947 GiB, 11.100 MiB/s, 57s",
        ]
        error_line = json.dumps({"level": "error", "msg": "HTTP 429: rate limit"})

        class HumanProgressRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                for line in [*progress_lines, error_line]:
                    kwargs["output_callback"](line)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            active_file = source / "RealGirls" / "group_8.7z.001"
            active_file.parent.mkdir(parents=True)
            active_file.write_bytes(b"payload")
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            files_from0 = root / "files-from0.bin"
            files_from0.write_bytes(b"RealGirls/group_8.7z.001\0")
            fake = HumanProgressRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                RcloneRunner(
                    fake, transfer_callback=progress.append, log_callback=log_lines.append
                ).copy_folder(
                    source,
                    "remote:backup",
                    config,
                    workspace_root=root,
                    config_root=root,
                    files_from0=files_from0,
                    expected_paths=["RealGirls/group_8.7z.001"],
                )

        self.assertEqual(len(progress), 3)
        self.assertEqual(progress[0]["batch_bytes_current"], round(20.284 * 1024**3))
        self.assertEqual(progress[0]["batch_bytes_total"], round(21.809 * 1024**3))
        self.assertEqual(progress[0]["batch_speed_bps"], round(25.354 * 1024**2))
        self.assertEqual(progress[0]["batch_eta_seconds"], 61)
        self.assertEqual(progress[1]["batch_transfers_complete"], 2)
        self.assertEqual(progress[1]["batch_transfers_total"], 4)
        self.assertEqual(progress[2]["name"], "RealGirls/group_8.7z.001")
        self.assertEqual(progress[2]["percent"], 67.0)
        self.assertEqual(progress[2]["bytes_total"], round(1.947 * 1024**3))
        self.assertEqual(progress[2]["bytes_current"], round(0.67 * 1.947 * 1024**3))
        self.assertEqual(progress[2]["speed_bps"], round(11.1 * 1024**2))
        self.assertEqual(progress[2]["eta_seconds"], 57)
        self.assertEqual(progress[2]["batch_bytes_current"], round(20.284 * 1024**3))
        self.assertEqual(progress[2]["batch_transfers_complete"], 2)
        self.assertEqual(log_lines, [error_line])
        output_filter = fake.commands[0][1]["output_filter"]
        self.assertTrue(all(not output_filter(line) for line in progress_lines))
        self.assertTrue(output_filter(error_line))

    def test_storage_folder_upload_parses_pty_concatenated_rclone_progress_lines(self):
        progress = []
        log_lines = []
        glued_lines = [
            "* yTMecbjI.7z.001: 93% / 5 GiB, 4.432 MiB/s, 1m12sTransferred: 4.688 GiB / 23.473 GiB, 20%, 4.155 MiB/s, ETA 1h17m9s",
            "Elapsed time: 18m18.5sTransferred: 1 / 6, 17%",
        ]

        class GluedProgressRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                for line in glued_lines:
                    kwargs["output_callback"](line)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "yTMecbjI.7z.001").write_bytes(b"payload")
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            files_from0 = root / "files-from0.bin"
            files_from0.write_bytes(b"yTMecbjI.7z.001\0")
            fake = GluedProgressRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                RcloneRunner(
                    fake, transfer_callback=progress.append, log_callback=log_lines.append
                ).copy_folder(
                    source,
                    "remote:backup",
                    config,
                    workspace_root=root,
                    config_root=root,
                    files_from0=files_from0,
                    expected_paths=["yTMecbjI.7z.001"],
                )

        self.assertEqual(len(progress), 2)
        self.assertEqual(progress[0]["name"], "yTMecbjI.7z.001")
        self.assertEqual(progress[0]["percent"], 93.0)
        self.assertEqual(progress[0]["bytes_total"], round(5 * 1024**3))
        self.assertEqual(progress[0]["bytes_current"], round(0.93 * 5 * 1024**3))
        self.assertEqual(progress[0]["speed_bps"], round(4.432 * 1024**2))
        self.assertEqual(progress[0]["eta_seconds"], 72)
        self.assertEqual(progress[0]["batch_bytes_current"], round(4.688 * 1024**3))
        self.assertEqual(progress[0]["batch_bytes_total"], round(23.473 * 1024**3))
        self.assertEqual(progress[0]["batch_percent"], 20.0)
        self.assertEqual(progress[0]["batch_speed_bps"], round(4.155 * 1024**2))
        self.assertEqual(progress[0]["batch_eta_seconds"], 4629)
        self.assertEqual(progress[1]["batch_transfers_complete"], 1)
        self.assertEqual(progress[1]["batch_transfers_total"], 6)
        self.assertEqual(log_lines, [])
        output_filter = fake.commands[0][1]["output_filter"]
        self.assertTrue(all(not output_filter(line) for line in glued_lines))

    def test_invalid_human_progress_does_not_interrupt_storage_upload(self):
        progress = []
        log_lines = []
        invalid_progress = (
            f"Transferred: {'9' * 1000} GiB / 1 GiB, 93%, 25 MiB/s, ETA 1m1s"
        )

        class InvalidProgressRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                kwargs["output_callback"](invalid_progress)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            files_from0 = root / "files-from0.bin"
            files_from0.write_bytes(b"file.bin\0")
            fake = InvalidProgressRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                copied = RcloneRunner(
                    fake, transfer_callback=progress.append, log_callback=log_lines.append
                ).copy_folder(
                    source,
                    "remote:backup",
                    config,
                    workspace_root=root,
                    config_root=root,
                    files_from0=files_from0,
                    expected_paths=["file.bin"],
                )

        self.assertEqual(copied, set())
        self.assertEqual(progress, [])
        self.assertEqual(log_lines, [invalid_progress])

    def test_rclone_download_reports_structured_file_progress(self):
        progress = []

        class StatsRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                kwargs["output_callback"](json.dumps({
                    "stats": {"bytes": 8, "totalBytes": 16, "speed": 4, "eta": 2,
                              "transferring": [{"name": "file.bin", "bytes": 8, "size": 16,
                                                "percentage": 50, "speed": 4, "eta": 2}]}
                }))
                return SimpleNamespace(returncode=0)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            fake = StatsRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                RcloneRunner(fake, transfer_callback=progress.append).download_file(
                    "remote:backup/file.bin", root / "file.bin", config,
                    config_root=root, file_name="file.bin", total_bytes=16,
                )

        self.assertEqual(progress[0]["bytes_current"], 8)
        self.assertEqual(progress[0]["bytes_total"], 16)
        self.assertEqual(progress[0]["speed_bps"], 4)
        self.assertEqual(progress[0]["eta_seconds"], 2)
        self.assertEqual(progress[0]["percent"], 50.0)

    def test_quickmode_folder_creation_rejects_existing_name_and_reuses_owned_folder(self):
        class ListingRunner(FakeSubprocessRunner):
            entries = []

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=json.dumps(self.entries), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            ListingRunner.entries = [{"Name": "batch", "IsDir": True}]
            collision_runner = ListingRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(collision_runner).ensure_directory(
                        "remote:backup", "archive/batch", config,
                        config_root=root, create_new=True,
                    )
                self.assertEqual(raised.exception.code, "RCLONE_TARGET_EXISTS")
                self.assertEqual(len(collision_runner.commands), 1)

                ListingRunner.entries = []
                create_runner = ListingRunner()
                actual = RcloneRunner(create_runner).ensure_directory(
                    "remote:backup", "archive/batch", config,
                    config_root=root, create_new=True,
                )
                recovery_runner = ListingRunner()
                recovered = RcloneRunner(recovery_runner).ensure_directory(
                    "remote:backup", "archive/batch", config,
                    config_root=root, create_new=True, created_by_job=True,
                )

        self.assertEqual(actual, "remote:backup/archive/batch")
        self.assertEqual(recovered, actual)
        self.assertEqual(len(create_runner.commands), 2)
        self.assertEqual(create_runner.commands[0][0][1], "lsjson")
        self.assertEqual(create_runner.commands[1][0][1], "mkdir")
        self.assertEqual(len(recovery_runner.commands), 1)
        self.assertEqual(recovery_runner.commands[0][0][1], "mkdir")

    def test_folder_download_expansion_keeps_structure_for_overlapping_file_selections(self):
        class RecursiveListingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps([
                        {"Path": "sub/part.bin", "Name": "part.bin", "IsDir": False, "Size": 7},
                    ]),
                    stderr="",
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            expected = [{
                "remote_path": "remote:backup/archive/sub/part.bin",
                "relative_path": "archive/sub/part.bin",
                "name": "part.bin",
                "size": 7,
            }]
            for selections in (
                [
                    {"path": "archive", "is_dir": True},
                    {"path": "archive/sub/part.bin", "is_dir": False},
                ],
                [
                    {"path": "archive/sub/part.bin", "is_dir": False},
                    {"path": "archive", "is_dir": True},
                ],
            ):
                fake = RecursiveListingRunner()
                with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                    result = RcloneRunner(fake).list_download_files(
                        "remote:backup", selections, config, config_root=root,
                    )
                self.assertEqual(result, expected)
                self.assertEqual(len(fake.commands), 1)
                self.assertIn("--recursive", fake.commands[0][0])

    def test_download_file_uses_copyto_for_one_exact_remote_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            target = root / "download.part"

            class DownloadRunner(FakeSubprocessRunner):
                def run(self, command, **kwargs):
                    self.commands.append((command, kwargs))
                    Path(command[3]).write_bytes(b"downloaded")
                    return SimpleNamespace(returncode=0)

            fake = DownloadRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                RcloneRunner(fake).download_file(
                    "remote:backup/a.bin", target, config, config_root=root,
                )

            self.assertEqual(target.read_bytes(), b"downloaded")
            self.assertEqual(fake.commands[0][0][1:4], ["copyto", "remote:backup/a.bin", str(target)])

    def test_list_directory_is_read_only_searchable_sorted_and_paginated(self):
        class ListingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=json.dumps([
                    {"Name": "zeta.txt", "IsDir": False, "Size": 8},
                    {"Name": "Folder", "IsDir": True, "Size": -1},
                    {"Name": "alpha.txt", "IsDir": False, "Size": 3},
                ]), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            fake = ListingRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(fake).list_directory(
                    "remote:backup", "team", config, config_root=root,
                    query="txt", sort="name", order="asc", limit=1, offset=1,
                )
            self.assertEqual(result["path"], "team")
            self.assertEqual(result["total"], 2)
            self.assertEqual([item["name"] for item in result["items"]], ["zeta.txt"])
            command = fake.commands[0][0]
            self.assertEqual(command[1:4], ["lsjson", "remote:backup/team", "--max-depth"])
            self.assertFalse(any(part in {"copy", "copyto", "mkdir", "move", "delete"} for part in command))

    def test_list_directory_preserves_colon_and_backslash_in_remote_names(self):
        class ListingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout=json.dumps([
                    {"Name": r"colon:name\part.bin", "IsDir": False, "Size": 8},
                ]), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            fake = ListingRunner()
            with (
                patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"),
                patch.object(RcloneRunner, "_remote_backend_type", return_value="drive"),
            ):
                result = RcloneRunner(fake).list_directory(
                    "remote:backup", "", config, config_root=root,
                )

        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["name"], r"colon:name\part.bin")
        self.assertEqual(result["items"][0]["path"], r"colon:name\part.bin")

    def test_list_directory_rejects_traversal_before_remote_access(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            fake = FakeSubprocessRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError):
                    RcloneRunner(fake).list_directory(
                        "remote:backup", "../outside", config, config_root=root,
                    )
            self.assertEqual(fake.commands, [])

    def test_upload_rejects_absolute_remote_name_before_remote_access(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            source = root / "source.bin"
            source.write_bytes(b"payload")
            fake = FakeSubprocessRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError):
                    RcloneRunner(fake).copy_files(
                        [source], "remote:backup", config,
                        workspace_root=root, config_root=root,
                        remote_names=["/outside/source.bin"], ignore_existing=True,
                    )
            self.assertEqual(fake.commands, [])

    def test_remote_path_preserves_colon_and_backslash_and_rejects_traversal(self):
        remote, relative = RcloneRunner._remote_path(
            "remote:backup", "folder:name\\part",
        )
        self.assertEqual(
            (remote, relative),
            ("remote:backup/folder:name\\part", "folder:name\\part"),
        )
        with self.assertRaises(RcloneError):
            RcloneRunner._remote_path("remote:backup", "../outside.bin")
        self.assertEqual(RcloneRunner._remote_entry_name(r"colon:name\part"), r"colon:name\part")

    def test_storage_copy_records_only_rclone_confirmed_new_objects(self):
        class CopyLogRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                output = kwargs["output_callback"]
                output(json.dumps({
                    "level": "info", "msg": "Copied (new) to: file.bin",
                    "object": "file.bin",
                }))
                output(json.dumps({
                    "level": "info", "msg": "Copied (new) to: concurrent.bin",
                    "object": "concurrent.bin",
                }))
                output(json.dumps({
                    "level": "info", "msg": "Copied (new) to: colon:name\\part.bin",
                    "object": r"colon:name\part.bin",
                }))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "file.bin").write_bytes(b"payload")
            (source / r"colon:name\part.bin").write_bytes(b"special-name")
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            files_from0 = root / "files-from0.bin"
            files_from0.write_bytes(b"file.bin\0colon:name\\part.bin\0")
            fake = CopyLogRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                copied = RcloneRunner(fake).copy_folder(
                    source,
                    "remote:backup",
                    config,
                    workspace_root=root,
                    config_root=root,
                    files_from0=files_from0,
                    expected_paths=["file.bin", r"colon:name\part.bin"],
                )

        self.assertEqual(copied, {"file.bin", r"colon:name\part.bin"})
        command = fake.commands[0][0]
        self.assertEqual(command[1:4], ["copy", str(source), "remote:backup"])
        self.assertIn("--ignore-existing", command)
        self.assertIn("--files-from0", command)
        self.assertEqual(command[command.index("--log-level") + 1], "INFO")

    def test_storage_verification_uses_one_name_size_check_for_exact_file_list(self):
        class FileListRunner(FakeSubprocessRunner):
            def __init__(self):
                super().__init__()
                self.file_lists = []

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                list_path = Path(command[command.index("--files-from0") + 1])
                self.file_lists.append((list_path, list_path.read_bytes()))
                Path(command[command.index("--combined") + 1]).write_text(
                    "= nested/Latin.7z.001\n"
                    "= nested/YouKnoWhat?.7z.001\n"
                    "= nested/colon:name\\part.bin\n",
                    encoding="utf-8",
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[remote]\n", encoding="utf-8")
            source_dir = root / "source"
            source_dir.mkdir()
            (source_dir / "nested").mkdir()
            source_one = source_dir / "nested" / "Latin.7z.001"
            source_two = source_dir / "nested" / "YouKnoWhat?.7z.001"
            source_three = source_dir / "nested" / "colon:name\\part.bin"
            source_one.write_bytes(b"first")
            source_two.write_bytes(b"second")
            source_three.write_bytes(b"third")
            file_list = root / "files-from0.bin"
            file_list.write_bytes(
                b"nested/Latin.7z.001\0"
                b"nested/YouKnoWhat?.7z.001\0"
                b"nested/colon:name\\part.bin\0"
            )
            fake = FileListRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(fake).verify_folder_files(
                    source_dir, "remote:backup", config,
                    workspace_root=root, config_root=root,
                    files_from0=file_list,
                    expected_paths=[
                        "nested/Latin.7z.001",
                        "nested/YouKnoWhat?.7z.001",
                        "nested/colon:name\\part.bin",
                    ],
                )
            self.assertTrue(result["complete"])
            self.assertEqual(len(fake.commands), 1)
            command = fake.commands[0][0]
            self.assertEqual(command[:4], ["rclone", "check", str(source_dir), "remote:backup"])
            self.assertIn("--one-way", command)
            self.assertIn("--size-only", command)
            self.assertNotIn("--download", command)
            self.assertEqual(fake.file_lists[0][1], file_list.read_bytes())
            self.assertEqual(result["verified"], [
                "nested/Latin.7z.001",
                "nested/YouKnoWhat?.7z.001",
                "nested/colon:name\\part.bin",
            ])

    def test_probe_access_reads_config_and_remote_without_mutating_or_exposing_secrets(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text(
                "[googledrive]\ntoken = private-test-token\n", encoding="utf-8"
            )
            binary = workspace / "bin" / "rclone"
            binary.parent.mkdir()
            binary.write_bytes(b"fake-rclone-binary")
            subprocess_runner = FakeSubprocessRunner()

            with patch("tme3bot.rclone.shutil.which", return_value=str(binary)):
                result = RcloneRunner(subprocess_runner).probe_access(
                    "googledrive:backup",
                    config,
                    config_root=workspace,
                )

            self.assertTrue(result["ready"])
            self.assertEqual(result["reason_code"], "")
            self.assertRegex(result["fingerprint"], r"^[a-f0-9]{64}$")
            self.assertEqual(
                result["destination_fingerprint"],
                hashlib.sha256(b"googledrive:backup").hexdigest(),
            )
            self.assertNotIn("private-test-token", repr(result))
            self.assertEqual(len(subprocess_runner.commands), 1)
            command = subprocess_runner.commands[0][0]
            self.assertEqual(command[:3], ["rclone", "lsf", "googledrive:backup"])
            self.assertEqual(command[command.index("--max-depth") + 1], "1")
            self.assertEqual(
                command[command.index("--config") + 1], str(config.resolve())
            )
            self.assertFalse(
                any(
                    value in {"copy", "copyto", "mkdir", "move", "delete"}
                    for value in command
                )
            )

    def test_probe_access_reports_remote_failure_without_returning_command_output(self):
        class AccessDeniedRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="403 Forbidden token=private-test-token",
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\n", encoding="utf-8")
            binary = workspace / "bin" / "rclone"
            binary.parent.mkdir()
            binary.write_bytes(b"fake-rclone-binary")

            with patch("tme3bot.rclone.shutil.which", return_value=str(binary)):
                result = RcloneRunner(AccessDeniedRunner()).probe_access(
                    "googledrive:backup", config, config_root=workspace
                )

            self.assertFalse(result["ready"])
            self.assertEqual(result["reason_code"], "RCLONE_ACCESS_FAILED")
            self.assertEqual(result["fingerprint"], "")
            self.assertNotIn("private-test-token", repr(result))

    def test_upload_remote_access_failure_has_stable_runtime_code(self):
        class AccessDeniedRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                del kwargs
                raise TDLCommandError(
                    command, 1, "", "Failed to copy: 403 Forbidden: access denied"
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\n", encoding="utf-8")
            archive = workspace / "result.7z.001"
            archive.write_bytes(b"archive")

            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(AccessDeniedRunner()).copy_files(
                        [archive],
                        "googledrive:backup",
                        config,
                        workspace_root=workspace,
                    )

            self.assertEqual(raised.exception.code, "RCLONE_ACCESS_FAILED")

    def test_nonzero_rclone_result_classifies_remote_access_but_not_input_permission(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\n", encoding="utf-8")
            archive = workspace / "result.7z.001"
            archive.write_bytes(b"archive")

            for detail, expected_code in (
                ("googleapi: Error 403: Forbidden", "RCLONE_ACCESS_FAILED"),
                ("permission denied while opening local source", ""),
            ):
                with self.subTest(detail=detail), patch(
                    "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                ):
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(_StderrResultRunner(detail)).copy_files(
                            [archive],
                            "googledrive:backup",
                            config,
                            workspace_root=workspace,
                        )
                    self.assertEqual(raised.exception.code, expected_code)

    def test_upload_http_429_and_rate_limit_errors_classify_as_rclone_rate_limited(self):
        samples = (
            'Failed to copyto: googleapi: got HTTP response code 429 with body: <html><title>Sorry...</title>automated queries</html>',
            'googleapi: Error 403: User rate limit exceeded., userRateLimitExceeded',
            'googleapi: Error 429: Rate Limit Exceeded, rateLimitExceeded',
            'HTTP 429: Too Many Requests',
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            archive = source / "part.7z.001"
            archive.write_bytes(b"archive")
            files_from0 = root / "files-from0.bin"
            files_from0.write_bytes(b"part.7z.001\0")
            config = root / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\ntype = drive\n", encoding="utf-8")

            for detail in samples:
                for label, runner_cls in (("nonzero", _StderrResultRunner), ("exception", _StderrRaisingRunner)):
                    with self.subTest(method="copy_files", mode=label, detail=detail[:40]), patch(
                        "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                    ):
                        with self.assertRaises(RcloneError) as raised:
                            RcloneRunner(runner_cls(detail)).copy_files(
                                [archive], "googledrive:backup", config,
                                workspace_root=root, config_root=root,
                            )
                        self.assertEqual(raised.exception.code, "RCLONE_RATE_LIMITED")

                    with self.subTest(method="copy_folder", mode=label, detail=detail[:40]), patch(
                        "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                    ):
                        with self.assertRaises(RcloneError) as raised:
                            RcloneRunner(runner_cls(detail)).copy_folder(
                                source, "googledrive:backup", config,
                                workspace_root=root, config_root=root,
                                files_from0=files_from0, expected_paths=["part.7z.001"],
                            )
                        self.assertEqual(raised.exception.code, "RCLONE_RATE_LIMITED")

            mixed_auth_after_429 = (
                "Attempt 1/2: googleapi: Error 429: rateLimitExceeded\n"
                "Attempt 2/2: googleapi: Error 401: invalid_grant, token expired"
            )
            for label, runner_cls in (("nonzero", _StderrResultRunner), ("exception", _StderrRaisingRunner)):
                with self.subTest(method="copy_files_auth_precedence", mode=label), patch(
                    "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                ):
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(runner_cls(mixed_auth_after_429)).copy_files(
                            [archive], "googledrive:backup", config,
                            workspace_root=root, config_root=root,
                        )
                    self.assertEqual(raised.exception.code, "RCLONE_ACCESS_FAILED")

                with self.subTest(method="copy_folder_auth_precedence", mode=label), patch(
                    "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                ):
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(runner_cls(mixed_auth_after_429)).copy_folder(
                            source, "googledrive:backup", config,
                            workspace_root=root, config_root=root,
                            files_from0=files_from0, expected_paths=["part.7z.001"],
                        )
                    self.assertEqual(raised.exception.code, "RCLONE_ACCESS_FAILED")

    def test_missing_rclone_binary_has_stable_runtime_code(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\n", encoding="utf-8")
            archive = workspace / "result.7z.001"
            archive.write_bytes(b"archive")

            with patch("tme3bot.rclone.shutil.which", return_value=None):
                with self.assertRaises(RcloneError) as raised:
                    RcloneRunner(FakeSubprocessRunner()).copy_files(
                        [archive],
                        "googledrive:backup",
                        config,
                        workspace_root=workspace,
                    )

            self.assertEqual(raised.exception.code, "RCLONE_RUNTIME_UNAVAILABLE")

    def test_uploads_only_the_given_workspace_files_with_explicit_config(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\n", encoding="utf-8")
            archive = workspace / "result.7z.001"
            thumbnail = workspace / "result.png"
            archive.write_bytes(b"archive")
            thumbnail.write_bytes(b"thumbnail")
            subprocess_runner = FakeSubprocessRunner()

            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(subprocess_runner).copy_files(
                    [archive],
                    "googledrive:backup",
                    config,
                    workspace_root=workspace,
                    ignore_existing=True,
                )

            self.assertEqual(result["files"], ["result.7z.001"])
            self.assertEqual(len(subprocess_runner.commands), 1)
            command = subprocess_runner.commands[0][0]
            self.assertEqual(command[:4], ["rclone", "copyto", str(archive), "googledrive:backup/result.7z.001"])
            self.assertIn("--ignore-existing", command)
            self.assertEqual(command[command.index("--config") + 1], str(config.resolve()))
            self.assertNotIn(str(thumbnail), command)

    def test_drive_uploads_apply_conservative_rate_and_chunk_flags_only_for_drive_backend(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            archive = source / "part.7z.001"
            archive.write_bytes(b"archive")
            files_from0 = root / "files-from0.bin"
            files_from0.write_bytes(b"part.7z.001\0")
            config = root / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text(
                "[googledrive]\ntype = drive\n\n[utama]\ntype = ftp\n",
                encoding="utf-8",
            )

            expected_drive_pairs = [
                ("--transfers", "1"),
                ("--checkers", "2"),
                ("--drive-chunk-size", "64M"),
                ("--drive-upload-cutoff", "1000T"),
                ("--tpslimit", "2"),
                ("--tpslimit-burst", "2"),
                ("--drive-pacer-min-sleep", "100ms"),
                ("--retries", "2"),
                ("--retries-sleep", "30s"),
                ("--low-level-retries", "5"),
            ]

            drive_folder_runner = FakeSubprocessRunner()
            ftp_folder_runner = FakeSubprocessRunner()
            drive_files_runner = FakeSubprocessRunner()
            ftp_files_runner = FakeSubprocessRunner()
            drive_download_runner = FakeSubprocessRunner()

            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                RcloneRunner(drive_folder_runner).copy_folder(
                    source, "googledrive:backup", config,
                    workspace_root=root, config_root=root,
                    files_from0=files_from0, expected_paths=["part.7z.001"],
                )
                RcloneRunner(ftp_folder_runner).copy_folder(
                    source, "utama:backup", config,
                    workspace_root=root, config_root=root,
                    files_from0=files_from0, expected_paths=["part.7z.001"],
                )
                RcloneRunner(drive_files_runner).copy_files(
                    [archive], "googledrive:backup", config,
                    workspace_root=root, config_root=root,
                )
                RcloneRunner(ftp_files_runner).copy_files(
                    [archive], "utama:backup", config,
                    workspace_root=root, config_root=root,
                )
                RcloneRunner(drive_download_runner).download_file(
                    "googledrive:backup/part.7z.001", root / "dl.bin", config,
                    config_root=root,
                )

            all_drive_flags = [flag for flag, _ in expected_drive_pairs] + ["--no-update-dir-modtime"]

            for label, cmd in (
                ("drive copy_folder", drive_folder_runner.commands[0][0]),
                ("drive copy_files", drive_files_runner.commands[0][0]),
            ):
                with self.subTest(label=label):
                    for flag, value in expected_drive_pairs:
                        self.assertIn(flag, cmd)
                        self.assertEqual(cmd[cmd.index(flag) + 1], value)
                    self.assertIn("--no-update-dir-modtime", cmd)

            for label, cmd in (
                ("ftp copy_folder", ftp_folder_runner.commands[0][0]),
                ("ftp copy_files", ftp_files_runner.commands[0][0]),
                ("drive download_file", drive_download_runner.commands[0][0]),
            ):
                with self.subTest(label=label):
                    for flag in all_drive_flags:
                        self.assertNotIn(flag, cmd)

    def test_drive_upload_flags_honor_valid_env_overrides_and_reject_invalid_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "part.7z.001"
            archive.write_bytes(b"archive")
            config = root / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\ntype = drive\n", encoding="utf-8")

            valid_env = {
                "RCLONE_DRIVE_TRANSFERS": "2",
                "RCLONE_DRIVE_CHECKERS": "4",
                "RCLONE_DRIVE_CHUNK_SIZE": "128M",
                "RCLONE_DRIVE_UPLOAD_CUTOFF": "500G",
                "RCLONE_DRIVE_TPSLIMIT": "3.5",
                "RCLONE_DRIVE_TPSLIMIT_BURST": "4",
                "RCLONE_DRIVE_PACER_MIN_SLEEP": "250ms",
                "RCLONE_DRIVE_RETRIES": "3",
                "RCLONE_DRIVE_RETRIES_SLEEP": "45s",
                "RCLONE_DRIVE_LOW_LEVEL_RETRIES": "8",
            }
            valid_runner = FakeSubprocessRunner()
            with patch.dict("os.environ", valid_env, clear=False), patch(
                "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
            ):
                RcloneRunner(valid_runner).copy_files(
                    [archive], "googledrive:backup", config,
                    workspace_root=root, config_root=root,
                )
            cmd = valid_runner.commands[0][0]
            for flag, expected in (
                ("--transfers", "2"),
                ("--checkers", "4"),
                ("--drive-chunk-size", "128M"),
                ("--drive-upload-cutoff", "500G"),
                ("--tpslimit", "3.5"),
                ("--tpslimit-burst", "4"),
                ("--drive-pacer-min-sleep", "250ms"),
                ("--retries", "3"),
                ("--retries-sleep", "45s"),
                ("--low-level-retries", "8"),
            ):
                self.assertEqual(cmd[cmd.index(flag) + 1], expected)

            edge_valid_env = {
                "RCLONE_DRIVE_CHUNK_SIZE": "32m",
                "RCLONE_DRIVE_UPLOAD_CUTOFF": "1000Ti",
                "RCLONE_DRIVE_TPSLIMIT": "0.05",
                "RCLONE_DRIVE_PACER_MIN_SLEEP": "1.5s",
                "RCLONE_DRIVE_RETRIES_SLEEP": "1m30s",
            }
            edge_runner = FakeSubprocessRunner()
            with patch.dict("os.environ", edge_valid_env, clear=False), patch(
                "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
            ):
                RcloneRunner(edge_runner).copy_files(
                    [archive], "googledrive:backup", config,
                    workspace_root=root, config_root=root,
                )
            edge_cmd = edge_runner.commands[0][0]
            self.assertEqual(edge_cmd[edge_cmd.index("--drive-chunk-size") + 1], "32m")
            self.assertEqual(edge_cmd[edge_cmd.index("--drive-upload-cutoff") + 1], "1000Ti")
            self.assertEqual(edge_cmd[edge_cmd.index("--tpslimit") + 1], "0.05")
            self.assertEqual(edge_cmd[edge_cmd.index("--drive-pacer-min-sleep") + 1], "1.5s")
            self.assertEqual(edge_cmd[edge_cmd.index("--retries-sleep") + 1], "1m30s")

            min_chunk_env = {
                "RCLONE_DRIVE_CHUNK_SIZE": "256K",
                "RCLONE_DRIVE_UPLOAD_CUTOFF": "8M",
            }
            min_chunk_runner = FakeSubprocessRunner()
            with patch.dict("os.environ", min_chunk_env, clear=False), patch(
                "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
            ):
                RcloneRunner(min_chunk_runner).copy_files(
                    [archive], "googledrive:backup", config,
                    workspace_root=root, config_root=root,
                )
            min_cmd = min_chunk_runner.commands[0][0]
            self.assertEqual(min_cmd[min_cmd.index("--drive-chunk-size") + 1], "256K")
            self.assertEqual(min_cmd[min_cmd.index("--drive-upload-cutoff") + 1], "8M")

            invalid_env = {
                "RCLONE_DRIVE_TRANSFERS": "0",
                "RCLONE_DRIVE_CHUNK_SIZE": "64M --evil",
                "RCLONE_DRIVE_UPLOAD_CUTOFF": "1000T --evil",
                "RCLONE_DRIVE_TPSLIMIT": "-1",
                "RCLONE_DRIVE_PACER_MIN_SLEEP": "invalid",
                "RCLONE_DRIVE_RETRIES_SLEEP": ";rm -rf /",
            }
            fallback_runner = FakeSubprocessRunner()
            with patch.dict("os.environ", invalid_env, clear=False), patch(
                "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
            ):
                RcloneRunner(fallback_runner).copy_files(
                    [archive], "googledrive:backup", config,
                    workspace_root=root, config_root=root,
                )
            fallback_cmd = fallback_runner.commands[0][0]
            self.assertEqual(fallback_cmd[fallback_cmd.index("--transfers") + 1], "1")
            self.assertEqual(fallback_cmd[fallback_cmd.index("--drive-chunk-size") + 1], "64M")
            self.assertEqual(fallback_cmd[fallback_cmd.index("--drive-upload-cutoff") + 1], "1000T")
            self.assertEqual(fallback_cmd[fallback_cmd.index("--tpslimit") + 1], "2")
            self.assertEqual(fallback_cmd[fallback_cmd.index("--drive-pacer-min-sleep") + 1], "100ms")
            self.assertEqual(fallback_cmd[fallback_cmd.index("--retries-sleep") + 1], "30s")

            for bad_cutoff in ("0", "128K", "invalid", "1000T --evil"):
                bad_cutoff_runner = FakeSubprocessRunner()
                with self.subTest(bad_cutoff=bad_cutoff), patch.dict(
                    "os.environ", {"RCLONE_DRIVE_UPLOAD_CUTOFF": bad_cutoff}, clear=False
                ), patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                    RcloneRunner(bad_cutoff_runner).copy_files(
                        [archive], "googledrive:backup", config,
                        workspace_root=root, config_root=root,
                    )
                bad_cutoff_cmd = bad_cutoff_runner.commands[0][0]
                self.assertEqual(bad_cutoff_cmd[bad_cutoff_cmd.index("--drive-upload-cutoff") + 1], "1000T")

            for bad_chunk in ("100M", "3M", "128K", "2048G"):
                bad_chunk_runner = FakeSubprocessRunner()
                with self.subTest(bad_chunk=bad_chunk), patch.dict(
                    "os.environ", {"RCLONE_DRIVE_CHUNK_SIZE": bad_chunk}, clear=False
                ), patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                    RcloneRunner(bad_chunk_runner).copy_files(
                        [archive], "googledrive:backup", config,
                        workspace_root=root, config_root=root,
                    )
                bad_cmd = bad_chunk_runner.commands[0][0]
                self.assertEqual(bad_cmd[bad_cmd.index("--drive-chunk-size") + 1], "64M")

    def test_rejects_sources_and_config_outside_workspace(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "workspace"
            workspace.mkdir()
            outside = Path(temp_dir) / "outside.7z"
            outside.write_bytes(b"archive")
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[remote]\n", encoding="utf-8")

            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaises(RuntimeError):
                    RcloneRunner(FakeSubprocessRunner()).copy_files(
                        [outside],
                        "googledrive:backup",
                        config,
                        workspace_root=workspace,
                    )

    def test_verifies_exact_workspace_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\n", encoding="utf-8")
            archive = workspace / "result.7z.001"
            archive.write_bytes(b"archive")
            subprocess_runner = FakeSubprocessRunner()

            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(subprocess_runner).verify_files(
                    [archive],
                    "googledrive:backup",
                    config,
                    workspace_root=workspace,
                )

            self.assertEqual(result["expected"], 1)
            self.assertEqual(result["found"], 1)
            self.assertEqual(result["files"], ["result.7z.001"])
            self.assertEqual(subprocess_runner.commands[0][0][:2], ["rclone", "lsf"])
            command = subprocess_runner.commands[1][0]
            self.assertEqual(
                command[:4], ["rclone", "check", str(workspace), "googledrive:backup"]
            )
            self.assertIn("--size-only", command)
            self.assertIn("--files-from-raw", command)

    def test_verify_reports_remote_configuration_failure(self):
        class FailedPreflightRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsf":
                    return SimpleNamespace(
                        returncode=1,
                        stdout="",
                        stderr="invalid_grant: token expired",
                    )
                return SimpleNamespace(returncode=0)

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\n", encoding="utf-8")
            archive = workspace / "result.7z.001"
            archive.write_bytes(b"archive")

            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                with self.assertRaisesRegex(RcloneError, "Periksa file konfigurasi"):
                    RcloneRunner(FailedPreflightRunner()).verify_files(
                        [archive],
                        "googledrive:backup",
                        config,
                        workspace_root=workspace,
                    )

    def test_verify_recovers_matching_duplicate_from_remote_inventory(self):
        class DuplicateRemoteRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "check":
                    return SimpleNamespace(returncode=1, stdout="", stderr="")
                if command[1] == "lsjson":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([
                            {"Path": "result.7z.001", "Size": 7},
                            {"Path": "result.7z.001", "Size": 8},
                        ]),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config = workspace / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[googledrive]\n", encoding="utf-8")
            archive = workspace / "result.7z.001"
            archive.write_bytes(b"1234567")
            runner = DuplicateRemoteRunner()

            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(runner).verify_files(
                    [archive],
                    "googledrive:backup",
                    config,
                    workspace_root=workspace,
                )

            self.assertEqual(result["found"], 1)
            self.assertEqual(result["missing"], [])
            self.assertTrue(any(command[0][1] == "lsjson" for command in runner.commands))

    def test_list_rclone_remotes_returns_only_names_and_types_without_secrets(self):
        from tme3bot.rclone import list_rclone_remotes

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text(
                "[googledrive]\n"
                "type = drive\n"
                "token = {\"access_token\":\"super-secret\"}\n\n"
                "[pikpak]\n"
                "type = webdav\n"
                "pass = top-secret-pass\n\n"
                "[aapanel.naufix.space]\n"
                "type = ftp\n"
                "host = 1.2.3.4\n",
                encoding="utf-8",
            )
            remotes = list_rclone_remotes(config, config_root=root)

        self.assertEqual(
            remotes,
            [
                {"name": "googledrive", "type": "drive"},
                {"name": "pikpak", "type": "webdav"},
                {"name": "aapanel.naufix.space", "type": "ftp"},
            ],
        )
        serialized = json.dumps(remotes)
        self.assertNotIn("super-secret", serialized)
        self.assertNotIn("top-secret-pass", serialized)
        self.assertNotIn("1.2.3.4", serialized)

    def test_remote_path_handles_bare_remote_root_without_extra_slash(self):
        self.assertEqual(RcloneRunner._remote_path("googledrive:", ""), ("googledrive:", ""))
        self.assertEqual(
            RcloneRunner._remote_path("googledrive:", "photos/2026"),
            ("googledrive:photos/2026", "photos/2026"),
        )
        self.assertEqual(
            RcloneRunner._remote_path("googledrive:backup", "photos/2026"),
            ("googledrive:backup/photos/2026", "photos/2026"),
        )

    def test_drive_upload_tor_fallback_succeeds_after_429_without_leaking_credentials(self):
        from urllib.parse import quote

        token = "tok/en+secret=123"
        encoded_token = quote(token, safe="")
        err_429 = (
            'Failed to copy: googleapi: got HTTP response code 429 with body: '
            '<html><title>Sorry...</title>automated queries</html>'
        )

        class FallbackRunner:
            def __init__(self):
                self.commands = []
                self.calls = 0

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                self.calls += 1
                cb = kwargs.get("output_callback")
                if self.calls == 1:
                    if cb:
                        cb(err_429)
                    return SimpleNamespace(returncode=1, stdout="", stderr=err_429)
                if cb:
                    cb(f"using proxy http://aria2:{encoded_token}@tts-1:8118 raw={token}")
                    cb(json.dumps({"level": "info", "msg": "Copied (new)", "object": "part.7z.001"}))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            archive = source / "part.7z.001"
            archive.write_bytes(b"archive")
            files_from0 = root / "files-from0.bin"
            files_from0.write_bytes(b"part.7z.001\0")
            config = root / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            token_file = root / "proxy.token"
            token_file.write_text(token + "\n", encoding="utf-8")

            env_patch = {
                "ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file),
                "TTS_TOR_CONTROL_HOSTS": "tts-1,tts-2,tts-3",
            }
            for label, mode in (("copy_folder", "folder"), ("copy_files", "files")):
                logs = []
                runner = FallbackRunner()
                rclone_runner = RcloneRunner(runner, log_callback=logs.append)
                with self.subTest(mode=label), patch.dict(
                    "os.environ", env_patch, clear=False
                ), patch(
                    "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                ), patch.object(
                    RcloneRunner, "_probe_tor_proxy_ready", return_value=True
                ), patch.object(
                    RcloneRunner, "_request_tor_newnym", return_value=True
                ) as newnym:
                    if mode == "folder":
                        copied = rclone_runner.copy_folder(
                            source, "drive:backup", config,
                            workspace_root=root, config_root=root,
                            files_from0=files_from0, expected_paths=["part.7z.001"],
                        )
                        self.assertEqual(copied, {"part.7z.001"})
                    else:
                        uploaded = rclone_runner.copy_files(
                            [archive], "drive:backup", config,
                            workspace_root=root, config_root=root,
                        )
                        self.assertEqual(uploaded["succeeded"], 1)

                newnym.assert_not_called()
                self.assertEqual(len(runner.commands), 2)
                direct_cmd, direct_kwargs = runner.commands[0]
                tor_cmd, tor_kwargs = runner.commands[1]
                self.assertNotIn("env", direct_kwargs)
                self.assertNotIn(token, " ".join(direct_cmd))
                self.assertNotIn(token, " ".join(tor_cmd))
                self.assertNotIn(encoded_token, " ".join(tor_cmd))
                expected_proxy = f"http://aria2:{encoded_token}@tts-1:8118"
                for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                    self.assertEqual(tor_kwargs["env"][key], expected_proxy)
                for excluded in ("127.0.0.1", "localhost", "backend", "aria2", "tts-1", "tts-2", "tts-3"):
                    self.assertIn(excluded, tor_kwargs["env"]["NO_PROXY"].split(","))
                combined_logs = "\n".join(logs)
                self.assertNotIn(token, combined_logs)
                self.assertNotIn(encoded_token, combined_logs)
                self.assertIn("Tor TTS tts-1:8118", combined_logs)

    def test_drive_upload_tor_fallback_rotates_hosts_calls_newnym_and_preserves_copied_paths(self):
        err_429 = 'googleapi: got HTTP response code 429: automated queries'

        class RotatingRunner:
            def __init__(self):
                self.commands = []
                self.attempt = 0

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                self.attempt += 1
                cb = kwargs.get("output_callback")
                if self.attempt == 1:
                    if cb:
                        cb(json.dumps({"level": "info", "msg": "Copied (new)", "object": "a.bin"}))
                    return SimpleNamespace(returncode=1, stdout="", stderr=err_429)
                if self.attempt == 2:
                    return SimpleNamespace(returncode=1, stdout="", stderr=err_429)
                if cb:
                    cb(json.dumps({"level": "info", "msg": "Copied (new)", "object": "b.bin"}))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            source.mkdir()
            (source / "a.bin").write_bytes(b"a")
            (source / "b.bin").write_bytes(b"b")
            files_from0 = root / "files-from0.bin"
            files_from0.write_bytes(b"a.bin\0b.bin\0")
            config = root / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            token_file = root / "proxy.token"
            token_file.write_text("proxy-secret\n", encoding="utf-8")

            runner = RotatingRunner()
            with patch.dict(
                "os.environ",
                {
                    "ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file),
                    "TTS_TOR_CONTROL_HOSTS": "tts-1,tts-2,tts-3",
                },
                clear=False,
            ), patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"), patch.object(
                RcloneRunner, "_probe_tor_proxy_ready", side_effect=lambda host, port: host in {"tts-1", "tts-3"}
            ), patch.object(RcloneRunner, "_request_tor_newnym", return_value=True) as newnym:
                copied = RcloneRunner(runner).copy_folder(
                    source, "drive:backup", config,
                    workspace_root=root, config_root=root,
                    files_from0=files_from0, expected_paths=["a.bin", "b.bin"],
                )

        self.assertEqual(copied, {"a.bin", "b.bin"})
        self.assertEqual(len(runner.commands), 3)
        self.assertEqual(runner.commands[1][1]["env"]["HTTPS_PROXY"], "http://aria2:proxy-secret@tts-1:8118")
        self.assertEqual(runner.commands[2][1]["env"]["HTTPS_PROXY"], "http://aria2:proxy-secret@tts-3:8118")
        newnym.assert_called_once_with("tts-1", 8090)

    def test_drive_upload_tor_fallback_skips_non_drive_auth_disabled_cancelled_and_missing_proxy(self):
        err_429 = "googleapi: got HTTP response code 429: automated queries"

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "part.7z.001"
            archive.write_bytes(b"archive")
            config = root / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[drive]\ntype = drive\n\n[ftp]\ntype = ftp\n", encoding="utf-8")
            token_file = root / "proxy.token"
            token_file.write_text("secret\n", encoding="utf-8")
            symlink_token = root / "symlink.token"
            symlink_token.symlink_to(token_file)

            with self.subTest("non_drive_remote"):
                runner = _StderrResultRunner(err_429)
                with patch.dict("os.environ", {"ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file)}, clear=False), patch(
                    "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                ), patch.object(RcloneRunner, "_probe_tor_proxy_ready", return_value=True) as probe:
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(runner).copy_files([archive], "ftp:backup", config, workspace_root=root, config_root=root)
                    self.assertEqual(raised.exception.code, "RCLONE_RATE_LIMITED")
                    probe.assert_not_called()
                    self.assertEqual(len(runner.commands), 1)

            with self.subTest("auth_error_skips_tor"):
                runner = _StderrResultRunner("401 invalid_grant token expired")
                with patch.dict("os.environ", {"ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file)}, clear=False), patch(
                    "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                ), patch.object(RcloneRunner, "_probe_tor_proxy_ready", return_value=True) as probe:
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(runner).copy_files([archive], "drive:backup", config, workspace_root=root, config_root=root)
                    self.assertEqual(raised.exception.code, "RCLONE_ACCESS_FAILED")
                    probe.assert_not_called()
                    self.assertEqual(len(runner.commands), 1)

            with self.subTest("disabled_via_env"):
                runner = _StderrResultRunner(err_429)
                with patch.dict(
                    "os.environ",
                    {"ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file), "RCLONE_DRIVE_TOR_FALLBACK": "false"},
                    clear=False,
                ), patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"), patch.object(
                    RcloneRunner, "_probe_tor_proxy_ready", return_value=True
                ) as probe:
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(runner).copy_files([archive], "drive:backup", config, workspace_root=root, config_root=root)
                    self.assertEqual(raised.exception.code, "RCLONE_RATE_LIMITED")
                    probe.assert_not_called()
                    self.assertEqual(len(runner.commands), 1)

            with self.subTest("cancelled_before_fallback"):
                runner = _StderrResultRunner(err_429)
                calls = 0

                def cancel_after_direct() -> bool:
                    nonlocal calls
                    calls += 1
                    return calls >= 1

                with patch.dict("os.environ", {"ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file)}, clear=False), patch(
                    "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                ), patch.object(RcloneRunner, "_probe_tor_proxy_ready", return_value=True) as probe:
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(runner, cancel_check=cancel_after_direct).copy_files(
                            [archive], "drive:backup", config, workspace_root=root, config_root=root
                        )
                    self.assertIn("dibatalkan", str(raised.exception).lower())
                    self.assertEqual(raised.exception.code, "")
                    probe.assert_not_called()

            with self.subTest("cancelled_mid_tor_attempt"):
                class CancelDuringTorRunner:
                    def __init__(self):
                        self.commands = []

                    def run(self, command, **kwargs):
                        self.commands.append((command, kwargs))
                        return SimpleNamespace(returncode=1, stdout="", stderr=err_429)

                runner = CancelDuringTorRunner()
                cancelled = False

                def cancel_after_tor_run() -> bool:
                    return cancelled

                orig_run = runner.run

                def run_and_cancel(command, **kwargs):
                    nonlocal cancelled
                    res = orig_run(command, **kwargs)
                    if len(runner.commands) >= 2:
                        cancelled = True
                    return res

                runner.run = run_and_cancel
                with patch.dict(
                    "os.environ",
                    {
                        "ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file),
                        "RCLONE_DRIVE_TOR_FALLBACK_MAX_ATTEMPTS": "1",
                    },
                    clear=False,
                ), patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"), patch.object(
                    RcloneRunner, "_probe_tor_proxy_ready", return_value=True
                ), patch.object(RcloneRunner, "_request_tor_newnym", return_value=True) as newnym:
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(runner, cancel_check=cancel_after_tor_run).copy_files(
                            [archive], "drive:backup", config, workspace_root=root, config_root=root
                        )
                    self.assertIn("dibatalkan", str(raised.exception).lower())
                    self.assertEqual(raised.exception.code, "")
                    newnym.assert_not_called()

            with self.subTest("symlink_token_or_unready_hosts"):
                for token_env, ready in ((str(symlink_token), True), (str(token_file), False)):
                    runner = _StderrResultRunner(err_429)
                    with patch.dict("os.environ", {"ARIA2_TOR_PROXY_TOKEN_FILE": token_env}, clear=False), patch(
                        "tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"
                    ), patch.object(RcloneRunner, "_probe_tor_proxy_ready", return_value=ready):
                        with self.assertRaises(RcloneError) as raised:
                            RcloneRunner(runner).copy_files([archive], "drive:backup", config, workspace_root=root, config_root=root)
                        self.assertEqual(raised.exception.code, "RCLONE_RATE_LIMITED")
                        self.assertEqual(len(runner.commands), 1)

    def test_drive_upload_tor_fallback_exhaustion_and_immediate_auth_abort(self):
        err_429 = "googleapi: got HTTP response code 429: automated queries"

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "part.7z.001"
            archive.write_bytes(b"archive")
            config = root / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            token_file = root / "proxy.token"
            token_file.write_text("secret\n", encoding="utf-8")

            with self.subTest("all_tor_attempts_exhausted_keeps_rate_limited"):
                class ExhaustedRunner:
                    def __init__(self):
                        self.commands = []

                    def run(self, command, **kwargs):
                        self.commands.append((command, kwargs))
                        err = err_429 if len(self.commands) == 1 else "dial tcp: i/o timeout"
                        return SimpleNamespace(returncode=1, stdout="", stderr=err)

                runner = ExhaustedRunner()
                with patch.dict(
                    "os.environ",
                    {
                        "ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file),
                        "TTS_TOR_CONTROL_HOSTS": "tts-1,tts-2",
                        "RCLONE_DRIVE_TOR_FALLBACK_MAX_ATTEMPTS": "2",
                    },
                    clear=False,
                ), patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"), patch.object(
                    RcloneRunner, "_probe_tor_proxy_ready", return_value=True
                ), patch.object(RcloneRunner, "_request_tor_newnym", return_value=True) as newnym:
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(runner).copy_files([archive], "drive:backup", config, workspace_root=root, config_root=root)
                self.assertEqual(raised.exception.code, "RCLONE_RATE_LIMITED")
                self.assertEqual(len(runner.commands), 3)
                self.assertEqual(newnym.call_count, 2)

            with self.subTest("tor_auth_error_aborts_immediately"):
                for auth_msg in (
                    "googleapi: 401 unauthorized invalid_grant",
                    "googleapi: Error 401: Invalid Credentials, authError",
                    "googleapi: Error 403: The user does not have sufficient permissions for this file., insufficientFilePermissions",
                ):
                    class TorAuthRunner:
                        def __init__(self, msg):
                            self.commands = []
                            self.msg = msg

                        def run(self, command, **kwargs):
                            self.commands.append((command, kwargs))
                            err = err_429 if len(self.commands) == 1 else self.msg
                            return SimpleNamespace(returncode=1, stdout="", stderr=err)

                    runner = TorAuthRunner(auth_msg)
                    with patch.dict(
                        "os.environ",
                        {
                            "ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file),
                            "TTS_TOR_CONTROL_HOSTS": "tts-1,tts-2,tts-3",
                        },
                        clear=False,
                    ), patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"), patch.object(
                        RcloneRunner, "_probe_tor_proxy_ready", return_value=True
                    ), patch.object(RcloneRunner, "_request_tor_newnym", return_value=True) as newnym:
                        with self.assertRaises(RcloneError) as raised:
                            RcloneRunner(runner).copy_files([archive], "drive:backup", config, workspace_root=root, config_root=root)
                    self.assertEqual(raised.exception.code, "RCLONE_ACCESS_FAILED")
                    self.assertEqual(len(runner.commands), 2)
                    newnym.assert_not_called()

            with self.subTest("tor_non_retryable_error_aborts_without_newnym"):
                class QuotaRunner:
                    def __init__(self):
                        self.commands = []

                    def run(self, command, **kwargs):
                        self.commands.append((command, kwargs))
                        err = err_429 if len(self.commands) == 1 else "googleapi: Error 403: storageQuotaExceeded"
                        return SimpleNamespace(returncode=1, stdout="", stderr=err)

                runner = QuotaRunner()
                with patch.dict(
                    "os.environ",
                    {
                        "ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file),
                        "TTS_TOR_CONTROL_HOSTS": "tts-1,tts-2,tts-3",
                    },
                    clear=False,
                ), patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"), patch.object(
                    RcloneRunner, "_probe_tor_proxy_ready", return_value=True
                ), patch.object(RcloneRunner, "_request_tor_newnym", return_value=True) as newnym:
                    with self.assertRaises(RcloneError) as raised:
                        RcloneRunner(runner).copy_files([archive], "drive:backup", config, workspace_root=root, config_root=root)
                self.assertEqual(raised.exception.code, "")
                self.assertEqual(len(runner.commands), 2)
                newnym.assert_not_called()

    def test_drive_tor_proxy_token_rejects_symlink_parents_and_uses_database_paths(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            db_root = root / "db"
            proxy_dir = db_root / "aria2-proxy"
            proxy_dir.mkdir(parents=True)
            (proxy_dir / "token").write_text("db-proxy-token\n", encoding="utf-8")

            with patch.dict(
                "os.environ",
                {
                    "DATABASE_ROOT": str(db_root),
                    "RCLONE_TOR_PROXY_TOKEN_FILE": "",
                    "ARIA2_TOR_PROXY_TOKEN_FILE": "",
                },
                clear=False,
            ):
                self.assertEqual(RcloneRunner._drive_tor_proxy_token(), "db-proxy-token")

            real_dir = root / "real"
            real_dir.mkdir()
            (real_dir / "token").write_text("sym-token\n", encoding="utf-8")
            linked_dir = root / "linked"
            linked_dir.symlink_to(real_dir)
            with patch.dict(
                "os.environ",
                {"ARIA2_TOR_PROXY_TOKEN_FILE": str(linked_dir / "token")},
                clear=False,
            ):
                self.assertEqual(RcloneRunner._drive_tor_proxy_token(), "")

    def test_drive_upload_tor_fallback_single_host_waits_for_newnym_rebuild(self):
        err_429 = "googleapi: got HTTP response code 429: automated queries"

        class SingleHostRunner:
            def __init__(self):
                self.commands = []

            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if len(self.commands) <= 2:
                    return SimpleNamespace(returncode=1, stdout="", stderr=err_429)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive = root / "part.7z.001"
            archive.write_bytes(b"archive")
            config = root / ".config" / "rclone.conf"
            config.parent.mkdir()
            config.write_text("[drive]\ntype = drive\n", encoding="utf-8")
            token_file = root / "proxy.token"
            token_file.write_text("secret\n", encoding="utf-8")

            runner = SingleHostRunner()
            with patch.dict(
                "os.environ",
                {
                    "ARIA2_TOR_PROXY_TOKEN_FILE": str(token_file),
                    "TTS_TOR_CONTROL_HOSTS": "tts-1",
                    "RCLONE_DRIVE_TOR_FALLBACK_MAX_ATTEMPTS": "2",
                },
                clear=False,
            ), patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"), patch.object(
                RcloneRunner, "_probe_tor_proxy_ready", return_value=True
            ), patch.object(
                RcloneRunner, "_request_tor_newnym", return_value=True
            ) as newnym, patch("tme3bot.rclone.time.sleep") as sleep_mock:
                result = RcloneRunner(runner).copy_files(
                    [archive], "drive:backup", config, workspace_root=root, config_root=root
                )

        self.assertEqual(result["succeeded"], 1)
        newnym.assert_called_once_with("tts-1", 8090)
        self.assertAlmostEqual(sum(call.args[0] for call in sleep_mock.call_args_list), 2.0)

    def test_subprocess_runner_drain_output_redacts_live_logs(self):
        import sys
        from tme3bot.tdl import SubprocessRunner

        script = (
            "import sys; tok = 'secret' + '-tok'; "
            "print(f'ERR http://aria2:{tok}@tts-1:8118 failed', file=sys.stderr)"
        )
        with self.assertLogs("tme3bot.tdl", level="INFO") as captured:
            result = SubprocessRunner().run(
                [sys.executable, "-c", script],
                log_prefix="rclone-upload-tor",
            )
        self.assertEqual(result.returncode, 0)
        joined = "\n".join(captured.output)
        self.assertIn("http://aria2:[redacted]@tts-1:8118", joined)
        self.assertNotIn("secret-tok", joined)

    def test_command_audit_sanitize_text_redacts_url_proxy_credentials(self):
        from tme3bot.command_audit import sanitize_text

        self.assertEqual(
            sanitize_text("proxy http://aria2:secret-token@tts-1:8118/path"),
            "proxy http://aria2:[redacted]@tts-1:8118/path",
        )
        self.assertEqual(
            sanitize_text("header Cookie: ndus=abcSecretValue123 failed"),
            "header Cookie: [redacted] failed",
        )
        self.assertEqual(
            sanitize_text("ndus=abcSecretValue123 failed"),
            "ndus=[redacted] failed",
        )

    def test_terabox_browser_reports_backend_type_and_permanent_delete_support(self):
        class EmptyListingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[terabox]\ntype = terabox\ncookie = dummy\n", encoding="utf-8")
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                response = RcloneRunner(EmptyListingRunner()).list_directory(
                    "terabox:", "", config, config_root=root,
                )

        self.assertEqual(response["backend_type"], "terabox")
        self.assertFalse(response["trash_supported"])
        self.assertTrue(response["permanent_delete_supported"])

    def test_terabox_upload_uses_conservative_flags_and_rejects_zero_byte_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[terabox]\ntype = terabox\ncookie = dummy\n", encoding="utf-8")
            valid_file = root / "video.mp4"
            valid_file.write_bytes(b"video-bytes")
            empty_file = root / "empty.txt"
            empty_file.write_bytes(b"")

            fake = FakeSubprocessRunner()
            runner = RcloneRunner(fake)
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = runner.copy_files(
                    [valid_file], "terabox:uploads", config, workspace_root=root, config_root=root
                )
                with self.assertRaises(RcloneError) as ctx:
                    runner.copy_files(
                        [empty_file], "terabox:uploads", config, workspace_root=root, config_root=root
                    )

        self.assertEqual(result["succeeded"], 1)
        cmd = fake.commands[0][0]
        self.assertIn("--transfers", cmd)
        self.assertEqual(cmd[cmd.index("--transfers") + 1], "1")
        self.assertEqual(cmd[cmd.index("--multi-thread-streams") + 1], "1")
        self.assertEqual(cmd[cmd.index("--checkers") + 1], "2")
        self.assertEqual(ctx.exception.code, "RCLONE_EMPTY_FILE_UNSUPPORTED")
        self.assertEqual(len(fake.commands), 1)

    def test_terabox_permanent_delete_passes_delete_permanently_flag_and_classifies_cookie_errors(self):
        class PurgingRunner(FakeSubprocessRunner):
            def run(self, command, **kwargs):
                self.commands.append((command, kwargs))
                if command[1] == "lsjson":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([{"Name": "clip.mp4", "IsDir": False}]),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "rclone.conf"
            config.write_text("[terabox]\ntype = terabox\ncookie = dummy\n", encoding="utf-8")
            fake = PurgingRunner()
            with patch("tme3bot.rclone.shutil.which", return_value="/usr/bin/rclone"):
                result = RcloneRunner(fake).manage_storage_item(
                    "terabox:",
                    action="purge",
                    path="clip.mp4",
                    is_dir=False,
                    config_path=config,
                    config_root=root,
                )

        self.assertEqual(result["status"], "succeeded")
        delete_cmd = fake.commands[-1][0]
        self.assertEqual(delete_cmd[1], "deletefile")
        self.assertIn("--terabox-delete-permanently", delete_cmd)

        self.assertEqual(
            RcloneRunner._access_error_code(SimpleNamespace(stderr="Invalid cookie (errno 104)")),
            "RCLONE_ACCESS_FAILED",
        )
        self.assertEqual(
            RcloneRunner._access_error_code(SimpleNamespace(stderr="need verify (jsToken expired)")),
            "RCLONE_ACCESS_FAILED",
        )
        self.assertEqual(
            RcloneRunner._rate_limit_error_code(
                SimpleNamespace(stderr="The frequency of operation is too soon, please try again later")
            ),
            "RCLONE_RATE_LIMITED",
        )


if __name__ == "__main__":
    unittest.main()
