#!/usr/bin/env python3
"""Run Python unittest suite in parallel subprocesses on a single CI runner.

Splits discovered test IDs deterministically round-robin across worker processes
so large contiguous modules (e.g. test_backend_api, test_utility_features) are
balanced evenly across available CPU cores without extra dependencies.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Iterator, NamedTuple


class WorkerProcess(NamedTuple):
    index: int
    test_count: int
    process: subprocess.Popen[str]
    stdout_path: Path
    stderr_path: Path


def _iter_test_ids(suite: unittest.TestSuite) -> Iterator[str]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_test_ids(item)
        else:
            yield item.id()


def _configure_sys_path(start_dir: str) -> Path:
    start_path = Path(start_dir).resolve()
    repo_root = Path.cwd().resolve()
    for path_entry in (str(start_path), str(repo_root)):
        if path_entry not in sys.path:
            sys.path.insert(0, path_entry)
    return start_path


def discover_test_ids(start_dir: str, pattern: str = "test*.py") -> list[str]:
    """Discover all unittest IDs and fail closed if any module errors on import."""
    start_path = _configure_sys_path(start_dir)
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(start_path), pattern=pattern)
    if loader.errors:
        joined = "\n".join(loader.errors)
        raise RuntimeError(f"Test discovery failed with import errors:\n{joined}")
    return sorted(_iter_test_ids(suite))


def partition_round_robin(items: list[str], workers: int) -> list[list[str]]:
    bucket_count = max(1, min(workers, len(items) or 1))
    buckets: list[list[str]] = [[] for _ in range(bucket_count)]
    for idx, item in enumerate(items):
        buckets[idx % bucket_count].append(item)
    return buckets


def _run_test_list(list_path: str, start_dir: str, verbosity: int) -> int:
    _configure_sys_path(start_dir)
    ids = [
        line.strip()
        for line in Path(list_path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromNames(ids)
    if loader.errors:
        for err in loader.errors:
            print(err, file=sys.stderr)
        return 1
    runner = unittest.TextTestRunner(verbosity=verbosity, stream=sys.stderr)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


def _spawn_workers(
    buckets: list[list[str]],
    tmpdir: Path,
    start_dir: str,
    verbose: bool,
) -> list[WorkerProcess]:
    handles: list[WorkerProcess] = []
    script = str(Path(__file__).resolve())
    for idx, bucket in enumerate(buckets):
        list_file = tmpdir / f"worker-{idx}.txt"
        stdout_path = tmpdir / f"worker-{idx}.out"
        stderr_path = tmpdir / f"worker-{idx}.err"
        list_file.write_text("\n".join(bucket) + "\n", encoding="utf-8")
        cmd = [sys.executable, script, "--start-dir", start_dir, "--run-list", str(list_file)]
        if verbose:
            cmd.append("-v")
        # Redirect worker output to temp files to avoid >64 KB pipe backpressure deadlocks.
        with stdout_path.open("w", encoding="utf-8") as out_fh, stderr_path.open(
            "w", encoding="utf-8"
        ) as err_fh:
            proc = subprocess.Popen(cmd, stdout=out_fh, stderr=err_fh, text=True)
        handles.append(WorkerProcess(idx, len(bucket), proc, stdout_path, stderr_path))
    return handles


def _report_workers(handles: list[WorkerProcess]) -> bool:
    failed = False
    for handle in handles:
        rc = handle.process.wait()
        stdout = handle.stdout_path.read_text(encoding="utf-8", errors="replace")
        stderr = handle.stderr_path.read_text(encoding="utf-8", errors="replace")
        status = "OK" if rc == 0 else f"FAILED (exit {rc})"
        print(f"[worker {handle.index}] {handle.test_count} tests -> {status}", flush=True)
        if rc != 0:
            failed = True
            if stdout:
                print(stdout, end="", flush=True)
            if stderr:
                print(stderr, end="", flush=True)
        elif stderr:
            summary_lines = [
                line
                for line in stderr.splitlines()
                if line.startswith("Ran ") or line.startswith("OK")
            ]
            for line in summary_lines[-2:]:
                print(f"  {line}", flush=True)
    return failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run unittest discovery in parallel.")
    parser.add_argument("--start-dir", default="tests", help="Directory to discover tests from.")
    parser.add_argument("--pattern", default="test*.py", help="Filename pattern for discovery.")
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, min(os.cpu_count() or 2, 4)),
        help="Number of parallel worker subprocesses.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose unittest output.")
    parser.add_argument("--run-list", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    verbosity = 2 if args.verbose else 1
    if args.run_list:
        return _run_test_list(args.run_list, args.start_dir, verbosity)

    started = time.monotonic()
    test_ids = discover_test_ids(args.start_dir, args.pattern)
    if not test_ids:
        print("No tests discovered.", file=sys.stderr)
        return 1

    buckets = partition_round_robin(test_ids, args.workers)
    print(f"Discovered {len(test_ids)} tests across {len(buckets)} parallel workers.", flush=True)

    with tempfile.TemporaryDirectory(prefix="unittest-parallel-") as tmpdir:
        handles = _spawn_workers(buckets, Path(tmpdir), args.start_dir, args.verbose)
        failed = _report_workers(handles)

    elapsed = time.monotonic() - started
    print(f"Total: {len(test_ids)} tests in {elapsed:.2f}s", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
