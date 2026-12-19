from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tme3bot.storage_preflight import (
    InventoryItem,
    InventorySnapshot,
    exact_workspace_target_check,
    plan_inventory_preflight,
    scan_workspace_inventory,
)


class StoragePreflightPlannerTests(unittest.TestCase):
    def test_skips_matching_relpath_and_size_merges_dirs_and_renames_size_conflict(self) -> None:
        sources = [
            InventoryItem(rel_path="nested", name="nested", kind="dir"),
            InventoryItem(rel_path="nested/same.mp4", name="same.mp4", kind="file", size=1200),
            InventoryItem(rel_path="nested/diff.mp4", name="diff.mp4", kind="file", size=1500),
            InventoryItem(rel_path="other/same.mp4", name="same.mp4", kind="file", size=1200),
        ]
        target = InventorySnapshot(
            items=[
                InventoryItem(rel_path="nested", name="nested", kind="dir"),
                InventoryItem(rel_path="nested/same.mp4", name="same.mp4", kind="file", size=1200),
                InventoryItem(rel_path="nested/diff.mp4", name="diff.mp4", kind="file", size=900),
            ],
            complete=True,
        )

        plan = plan_inventory_preflight(sources, target, mode="copy")

        by_path = {d.source.rel_path: d for d in plan.decisions}
        self.assertEqual(by_path["nested"].action, "merge")
        self.assertEqual(by_path["nested/same.mp4"].action, "skip")
        self.assertTrue(by_path["nested/same.mp4"].size_verified)
        self.assertEqual(by_path["nested/diff.mp4"].action, "rename")
        self.assertEqual(by_path["nested/diff.mp4"].target_rel_path, "nested/diff (1).mp4")
        # Same filename in a different subfolder is NOT treated as duplicate
        self.assertEqual(by_path["other/same.mp4"].action, "transfer")
        self.assertEqual(by_path["other/same.mp4"].target_rel_path, "other/same.mp4")

    def test_partial_inventory_preserves_proven_skips_rechecks_exact_path_and_fails_only_unverified(self) -> None:
        sources = [
            InventoryItem(rel_path="known-dup.bin", name="known-dup.bin", kind="file", size=100),
            InventoryItem(rel_path="checked-new.bin", name="checked-new.bin", kind="file", size=200),
            InventoryItem(rel_path="checked-dup.bin", name="checked-dup.bin", kind="file", size=300),
            InventoryItem(rel_path="unverified.bin", name="unverified.bin", kind="file", size=400),
        ]
        partial_target = InventorySnapshot(
            items=[InventoryItem(rel_path="known-dup.bin", name="known-dup.bin", kind="file", size=100)],
            complete=False,
            error="timeout on page 2",
        )

        def exact_check(rel_path: str) -> InventoryItem | None:
            if rel_path == "checked-new.bin":
                return None
            if rel_path == "checked-dup.bin":
                return InventoryItem(rel_path=rel_path, name="checked-dup.bin", kind="file", size=300)
            raise TimeoutError("exact check timed out")

        plan = plan_inventory_preflight(
            sources,
            partial_target,
            mode="copy",
            exact_target_check=exact_check,
        )

        by_path = {d.source.rel_path: d for d in plan.decisions}
        self.assertEqual(by_path["known-dup.bin"].action, "skip")
        self.assertEqual(by_path["checked-dup.bin"].action, "skip")
        self.assertEqual(by_path["checked-new.bin"].action, "transfer")
        self.assertEqual(by_path["unverified.bin"].action, "preflight_failed")
        self.assertEqual(by_path["unverified.bin"].reason_code, "PREFLIGHT_TARGET_UNVERIFIED")

    def test_sync_mode_overwrites_diff_size_and_only_prunes_when_both_inventories_complete(self) -> None:
        sources = [
            InventoryItem(rel_path="a.txt", name="a.txt", kind="file", size=10),
            InventoryItem(rel_path="b.txt", name="b.txt", kind="file", size=25),
        ]
        target = InventorySnapshot(
            items=[
                InventoryItem(rel_path="a.txt", name="a.txt", kind="file", size=10),
                InventoryItem(rel_path="b.txt", name="b.txt", kind="file", size=20),
                InventoryItem(rel_path="extra.txt", name="extra.txt", kind="file", size=99),
            ],
            complete=True,
        )

        full_plan = plan_inventory_preflight(sources, target, mode="sync", source_complete=True)
        by_path = {d.source.rel_path: d for d in full_plan.decisions}
        self.assertEqual(by_path["a.txt"].action, "skip")
        self.assertEqual(by_path["b.txt"].action, "overwrite")
        self.assertEqual(full_plan.extra_target_paths, ["extra.txt"])

        partial_src_plan = plan_inventory_preflight(sources, target, mode="sync", source_complete=False)
        self.assertEqual(partial_src_plan.extra_target_paths, [])

    def test_workspace_scanner_and_exact_check_reject_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            (root / "sub" / "hello.txt").write_bytes(b"12345")
            outside = root / "outside.txt"
            outside.write_bytes(b"secret")
            (root / "sub" / "link.txt").symlink_to(outside)

            snap = scan_workspace_inventory(root)
            self.assertFalse(snap.complete)
            by_path = snap.by_path()
            self.assertIn("sub/hello.txt", by_path)
            self.assertEqual(by_path["sub/hello.txt"].size, 5)
            self.assertNotIn("sub/link.txt", by_path)

            checked = exact_workspace_target_check(root, "sub/hello.txt")
            self.assertIsNotNone(checked)
            self.assertEqual(checked.size, 5)
            self.assertIsNone(exact_workspace_target_check(root, "sub/missing.txt"))
            with self.assertRaises(OSError):
                exact_workspace_target_check(root, "sub/link.txt")


if __name__ == "__main__":
    unittest.main()
