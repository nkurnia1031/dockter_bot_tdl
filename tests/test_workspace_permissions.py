"""Unit tests for shared workspace permission normalization."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from tme3bot.workspace_permissions import (
    WORKSPACE_DIR_MODE,
    WORKSPACE_FILE_MODE,
    ensure_workspace_permissions,
)


@unittest.skipIf(os.name != "posix", "POSIX permission bits required")
class WorkspacePermissionsTests(unittest.TestCase):
    def test_normalizes_nested_dirs_and_files_under_strict_umask(self) -> None:
        previous = os.umask(0o077)
        try:
            with tempfile.TemporaryDirectory() as raw_root:
                workspace = Path(raw_root) / "workspace"
                workspace.mkdir()
                workspace.chmod(0o755)
                nested_dir = workspace / "berlabel" / "pack_1" / "sub"
                nested_dir.mkdir(parents=True)
                nested_file = nested_dir / "video.mp4"
                nested_file.write_bytes(b"ok")

                # Under 0o077 umask, newly created dirs/files are 0o700/0o600.
                self.assertEqual(stat.S_IMODE(nested_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(nested_file.stat().st_mode), 0o600)

                updated = ensure_workspace_permissions(
                    workspace / "berlabel" / "pack_1",
                    workspace_root=workspace,
                )
                self.assertGreaterEqual(updated, 4)
                # Workspace root itself is untouched.
                self.assertEqual(stat.S_IMODE(workspace.stat().st_mode), 0o755)
                # Intermediate parent and nested dirs/files are unrestricted.
                self.assertEqual(
                    stat.S_IMODE((workspace / "berlabel").stat().st_mode),
                    WORKSPACE_DIR_MODE,
                )
                self.assertEqual(
                    stat.S_IMODE((workspace / "berlabel" / "pack_1").stat().st_mode),
                    WORKSPACE_DIR_MODE,
                )
                self.assertEqual(
                    stat.S_IMODE(nested_dir.stat().st_mode),
                    WORKSPACE_DIR_MODE,
                )
                self.assertEqual(
                    stat.S_IMODE(nested_file.stat().st_mode),
                    WORKSPACE_FILE_MODE,
                )
        finally:
            os.umask(previous)

    def test_skips_protected_tme3bot_dir_outside_paths_and_symlinks(self) -> None:
        previous = os.umask(0o077)
        try:
            with tempfile.TemporaryDirectory() as raw_root:
                root = Path(raw_root)
                workspace = root / "workspace"
                workspace.mkdir(mode=0o755)
                outside = root / "private_secret.key"
                outside.write_text("secret", encoding="utf-8")
                outside.chmod(0o600)
                outside_dir = root / "private_dir"
                outside_dir.mkdir(mode=0o700)
                outside_dir_file = outside_dir / "nested.key"
                outside_dir_file.write_text("secret", encoding="utf-8")
                outside_dir_file.chmod(0o600)

                protected_dir = workspace / "tme3bot"
                protected_dir.mkdir(mode=0o700)
                protected_file = protected_dir / "state.db"
                protected_file.write_text("db", encoding="utf-8")
                protected_file.chmod(0o600)

                data_dir = workspace / "aria2"
                data_dir.mkdir(mode=0o700)
                link = data_dir / "escape.key"
                link.symlink_to(outside)
                dir_link = data_dir / "escape_dir"
                dir_link.symlink_to(outside_dir)

                self.assertEqual(
                    ensure_workspace_permissions(protected_dir, workspace_root=workspace),
                    0,
                )
                self.assertEqual(
                    ensure_workspace_permissions(outside, workspace_root=workspace),
                    0,
                )
                ensure_workspace_permissions(data_dir, workspace_root=workspace)

                self.assertEqual(stat.S_IMODE(protected_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(protected_file.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(outside_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(outside_dir_file.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), WORKSPACE_DIR_MODE)
        finally:
            os.umask(previous)


    def test_idempotent_when_permissions_already_normalized_preserves_ctime(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            workspace = Path(raw_root) / "workspace"
            workspace.mkdir(mode=0o755)
            folder = workspace / "biasa"
            folder.mkdir()
            sample = folder / "clip.mp4"
            sample.write_bytes(b"video")

            ensure_workspace_permissions(folder, workspace_root=workspace)
            ctime_before = sample.lstat().st_ctime_ns

            updated_second = ensure_workspace_permissions(folder, workspace_root=workspace)
            self.assertEqual(updated_second, 0)
            self.assertEqual(sample.lstat().st_ctime_ns, ctime_before)


if __name__ == "__main__":
    unittest.main()
