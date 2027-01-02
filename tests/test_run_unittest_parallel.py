"""Tests for scripts/run_unittest_parallel.py and CI path filters."""

from __future__ import annotations

import importlib.util
import io
import re
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "run_unittest_parallel.py"
CI_WORKFLOW_PATH = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci-validation.yml"


def _load_module():
    spec = importlib.util.spec_from_file_location("run_unittest_parallel", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["run_unittest_parallel"] = mod
    spec.loader.exec_module(mod)
    return mod


class ParallelRunnerTests(unittest.TestCase):
    def test_partition_round_robin_interleaves_contiguous_ids(self) -> None:
        mod = _load_module()
        ids = [f"test_backend_api.Suite.test_{i}" for i in range(8)]
        buckets = mod.partition_round_robin(ids, 4)
        self.assertEqual(buckets[0], [ids[0], ids[4]])
        self.assertEqual(buckets[1], [ids[1], ids[5]])
        self.assertEqual(buckets[2], [ids[2], ids[6]])
        self.assertEqual(buckets[3], [ids[3], ids[7]])

    def test_main_runs_in_parallel_propagates_failures_and_rejects_empty_or_broken_imports(self) -> None:
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Empty directory fails closed
            self.assertEqual(mod.main(["--start-dir", str(tdir), "--workers", "2"]), 1)

            (tdir / "test_alpha.py").write_text(
                textwrap.dedent(
                    """
                    import unittest
                    class Alpha(unittest.TestCase):
                        def test_1(self): self.assertEqual(1, 1)
                        @unittest.skip("demo skip")
                        def test_2(self): pass
                    """
                ),
                encoding="utf-8",
            )
            (tdir / "test_beta.py").write_text(
                textwrap.dedent(
                    """
                    import unittest
                    class Beta(unittest.TestCase):
                        def test_1(self): self.assertEqual(3, 3)
                    """
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_ok = mod.main(["--start-dir", str(tdir), "--workers", "2"])
            self.assertEqual(rc_ok, 0)
            self.assertIn("skipped=1", buf.getvalue())

            # Failing worker propagates exit code 1 and prints failure detail
            (tdir / "test_fail.py").write_text(
                textwrap.dedent(
                    """
                    import unittest
                    class FailSuite(unittest.TestCase):
                        def test_boom(self): self.assertEqual(1, 2)
                    """
                ),
                encoding="utf-8",
            )
            fail_buf = io.StringIO()
            with redirect_stdout(fail_buf):
                rc_fail = mod.main(["--start-dir", str(tdir), "--workers", "2"])
            self.assertEqual(rc_fail, 1)
            self.assertIn("test_boom", fail_buf.getvalue())

            # Invalid test list returns exit code 1
            bad_list = tdir / "bad_list.txt"
            bad_list.write_text("nonexistent_mod_xyz.Missing.test_none\n", encoding="utf-8")
            self.assertEqual(mod._run_test_list(str(bad_list), str(tdir), 1), 1)

            # Broken module fails discovery instead of silently skipping
            (tdir / "test_broken.py").write_text(
                "import nonexistent_pkg_xyz_12345\n", encoding="utf-8"
            )
            with self.assertRaises(RuntimeError):
                mod.discover_test_ids(str(tdir))

    def test_ci_validation_path_filters_cover_critical_inputs(self) -> None:
        text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        patterns = dict(re.findall(r"match_flag\s+(\w+)\s+'([^']+)'", text))
        self.assertIn("browser_e2e_win", patterns)
        self.assertIsNotNone(re.search(patterns["utility_e2e"], "tests/fixtures/utility_extract/sample.7z"))
        self.assertIsNotNone(re.search(patterns["aria2_tor_e2e"], "tme3bot/worker/fileu.py"))
        self.assertIsNotNone(re.search(patterns["browser_e2e"], "tools/trusted_device_check.py"))
        self.assertIsNotNone(re.search(patterns["browser_e2e_win"], "tools/trusted_device_check.py"))
        self.assertIsNone(re.search(patterns["browser_e2e_win"], "web/src/lib/components/OciCostPanel.svelte"))
        self.assertIsNotNone(re.search(patterns["browser_e2e"], "web/src/lib/components/OciCostPanel.svelte"))
