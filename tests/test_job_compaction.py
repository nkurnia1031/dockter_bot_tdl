from __future__ import annotations

import unittest

from tme3bot.domain.models import JobStatus
from tme3bot.infrastructure.job_compaction import (
    FAILED_JOB_LOG_MAX_CHARS,
    FAILED_JOB_LOG_MAX_LINES,
    TERMINAL_ERROR_HISTORY_LIMIT,
    TERMINAL_SUCCEEDED_HISTORY_LIMIT,
    compact_command_result,
    compact_job_result,
    compact_log_snapshot,
    strip_progress_noise_lines,
)


class JobCompactionTests(unittest.TestCase):
    def test_limits_match_agreed_retention_and_log_caps(self) -> None:
        self.assertEqual(TERMINAL_SUCCEEDED_HISTORY_LIMIT, 1000)
        self.assertEqual(TERMINAL_ERROR_HISTORY_LIMIT, 20)
        self.assertEqual(FAILED_JOB_LOG_MAX_LINES, 300)
        self.assertEqual(FAILED_JOB_LOG_MAX_CHARS, 131_072)

    def test_strip_progress_noise_lines_and_compact_log_snapshot(self) -> None:
        raw_lines = [
            'TME3_PROGRESS {"phase":"extract","percent":50}',
            "  TME3_PROGRESS {\"phase\":\"extract\",\"percent\":75}  ",
            "",
            *[f"line-{index:03d}" for index in range(340)],
        ]
        cleaned = strip_progress_noise_lines(raw_lines)
        self.assertEqual(len(cleaned), 340)
        self.assertTrue(all("TME3_PROGRESS" not in line for line in cleaned))

        compacted = compact_log_snapshot(
            {
                "lines": raw_lines,
                "line_count": len(raw_lines),
                "truncated": False,
                "order": "oldest_first",
            }
        )
        self.assertEqual(compacted["order"], "newest_first")
        self.assertTrue(compacted["truncated"])
        self.assertEqual(compacted["line_count"], 300)
        self.assertEqual(compacted["lines"][0], "line-339")
        self.assertEqual(compacted["lines"][-1], "line-040")
        self.assertTrue(all("TME3_PROGRESS" not in line for line in compacted["lines"]))

        char_capped = compact_log_snapshot(
            {
                "lines": ["newest-" + ("a" * 80), "mid-" + ("b" * 80), "oldest-" + ("c" * 80)],
                "order": "newest_first",
                "truncated": False,
            },
            max_lines=300,
            max_characters=180,
        )
        self.assertTrue(char_capped["truncated"])
        self.assertEqual(char_capped["line_count"], 2)
        self.assertTrue(char_capped["lines"][0].startswith("newest-"))

    def test_compact_command_result_strips_tme3_progress_noise(self) -> None:
        compacted = compact_command_result(
            {
                "command": ["python3", "extract.py"],
                "returncode": 1,
                "duration_seconds": 4.2,
                "output_tail": [
                    'TME3_PROGRESS {"phase":"archive"}',
                    "ERROR: wrong password for broken.7z",
                ],
                "output_truncated": False,
            }
        )
        assert compacted is not None
        self.assertEqual(compacted["output_tail"], ["ERROR: wrong password for broken.7z"])
        self.assertEqual(compacted["returncode"], 1)

    def test_compact_utility_extract_removes_duplication_and_keeps_only_failures(self) -> None:
        ok_archive = {"name": "ok.7z", "folder": "/workspace/a", "status": "succeeded", "files_extracted": 10}
        partial_archive = {
            "name": "partial.7z", "folder": "/workspace/a", "status": "succeeded",
            "partial": True, "warning": "1 file skipped",
        }
        bad_archive = {
            "name": "bad.7z", "folder": "/workspace/a", "status": "failed",
            "error": "Wrong password", "failed_files": 1,
        }
        raw = {
            "value": {
                "utility": "extract",
                "outcome": "partial_failure",
                "succeeded": ["/workspace/a"],
                "failed": {"/workspace/a": "1 arsip gagal setelah retry."},
                "details": [{"folder": "/workspace/a", "archive_results": [ok_archive, partial_archive, bad_archive]}],
                "summary": {
                    "archives_processed": 3,
                    "archives_succeeded": 2,
                    "archives_partial": 1,
                    "archives_failed": 1,
                    "failed_archives": [bad_archive],
                },
                "archive_results": [ok_archive, partial_archive, bad_archive],
            }
        }

        clean_succeeded_raw = {
            "value": {
                "utility": "extract",
                "outcome": "succeeded",
                "succeeded": ["/workspace/a"],
                "details": [{"folder": "/workspace/a", "archive_results": [ok_archive]}],
                "summary": {"archives_processed": 1, "archives_succeeded": 1, "archives_partial": 0, "archives_failed": 0},
                "archive_results": [ok_archive],
            }
        }
        succeeded_compact = compact_job_result("utility", JobStatus.SUCCEEDED, {"utility": "extract"}, clean_succeeded_raw)
        assert succeeded_compact is not None
        s_val = succeeded_compact["value"]
        self.assertEqual(s_val["summary"]["archives_succeeded"], 1)
        self.assertNotIn("failed_archives", s_val["summary"])
        self.assertNotIn("archive_results", s_val)
        self.assertNotIn("details", s_val)
        self.assertNotIn("succeeded", s_val)
        self.assertNotIn("failed", s_val)

        failed_compact = compact_job_result("utility", JobStatus.FAILED, {"utility": "extract"}, raw)
        assert failed_compact is not None
        f_val = failed_compact["value"]
        self.assertNotIn("succeeded", f_val)
        self.assertNotIn("details", f_val)
        self.assertNotIn("failed_archives", f_val["summary"])
        self.assertEqual([item["name"] for item in f_val["archive_results"]], ["partial.7z", "bad.7z"])
        self.assertEqual(compact_job_result("utility", JobStatus.FAILED, {"utility": "extract"}, failed_compact), failed_compact)

    def test_compact_utility_media_and_flatten_preserve_required_functional_fields(self) -> None:
        media_raw = {
            "value": {
                "utility": "media_pipeline",
                "outcome": "partial_failure",
                "succeeded": ["/workspace/v/ok.mp4"],
                "failed": {"/workspace/v/bad.mp4": "ffmpeg error"},
                "summary": {
                    "files_total": 3,
                    "files_succeeded": 1,
                    "files_failed": 1,
                    "files_skipped": 1,
                    "archives": ["/workspace/v/images.zip"],
                    "media": {"scan_complete": True, "video": {"total": 2}},
                },
                "archive_results": ["/workspace/v/images.zip"],
                "details": [
                    {"file": "/workspace/v/ok.mp4", "status": "succeeded"},
                    {"file": "/workspace/v/skip.mp4", "status": "skipped", "reason": "below threshold"},
                    {"file": "/workspace/v/bad.mp4", "status": "failed", "error": "ffmpeg error"},
                ],
            }
        }
        media_succeeded = compact_job_result("utility", JobStatus.SUCCEEDED, {"utility": "media_pipeline"}, media_raw)
        assert media_succeeded is not None
        ms = media_succeeded["value"]
        self.assertNotIn("details", ms)
        self.assertNotIn("archive_results", ms)
        self.assertNotIn("archives", ms["summary"])
        self.assertEqual(ms["summary"]["media"]["video"]["total"], 2)

        media_failed = compact_job_result("utility", JobStatus.FAILED, {"utility": "media_pipeline"}, media_raw)
        assert media_failed is not None
        mf = media_failed["value"]
        self.assertEqual([item["file"] for item in mf["details"]], ["/workspace/v/bad.mp4"])
        self.assertNotIn("succeeded", mf)
        self.assertNotIn("archive_results", mf)

        flatten_preview_raw = {
            "value": {
                "utility": "flatten",
                "outcome": "succeeded",
                "succeeded": ["/workspace/flat"],
                "details": [{
                    "folder": "/workspace/flat",
                    "flatten_preview": {"fingerprint": "abc123", "passes": [{"index": 1, "actions": []}]},
                }],
                "summary": {"moves": 2, "replaced": 0, "suffixed": 0, "deleted": 1, "skipped": 0},
            }
        }
        preview_compact = compact_job_result(
            "utility", JobStatus.SUCCEEDED, {"utility": "flatten", "flatten_action": "preview"}, flatten_preview_raw
        )
        assert preview_compact is not None
        self.assertEqual(
            preview_compact["value"]["details"][0]["flatten_preview"]["fingerprint"],
            "abc123",
        )

    def test_compact_storage_upload_preserves_item_indexes_on_failure_and_compacts_succeeded(self) -> None:
        raw = {
            "value": {
                "outcome": "partial_failure",
                "provider": "telegram",
                "transfer_mode": "move",
                "total": 3,
                "succeeded": 1,
                "skipped": 1,
                "ambiguous": 1,
                "retryable": False,
                "uploaded_items": [{"id": "cat-1", "filename": "ok.mkv"}],
                "skipped_items": [{"path": "skip.mkv", "status": "skipped"}],
                "failed": [{"path": "ambig.mkv", "status": "needs_reconciliation"}],
                "items": [
                    {"name": "ok.mkv", "path": "ok.mkv", "status": "succeeded", "cleanup_status": "deleted", "attempt": 1},
                    {"name": "skip.mkv", "path": "skip.mkv", "status": "skipped"},
                    {"name": "ambig.mkv", "path": "ambig.mkv", "status": "needs_reconciliation", "profile": "default", "attempt": 1},
                ],
            }
        }
        failed_compact = compact_job_result("storage_upload", JobStatus.FAILED, {}, raw)
        assert failed_compact is not None
        fv = failed_compact["value"]
        self.assertNotIn("uploaded_items", fv)
        self.assertNotIn("skipped_items", fv)
        self.assertEqual(len(fv["items"]), 3)
        self.assertEqual(fv["items"][0], {"status": "succeeded", "retryable": False})
        self.assertEqual(fv["items"][1], {"status": "skipped", "retryable": False})
        self.assertEqual(fv["items"][2]["path"], "ambig.mkv")
        self.assertEqual(fv["cleanup_deleted"], 1)

        succeeded_raw = {
            "value": {
                **raw["value"],
                "outcome": "succeeded",
                "succeeded": 2,
                "skipped": 1,
                "ambiguous": 0,
                "failed": [],
                "items": [
                    {"name": "ok.mkv", "status": "succeeded", "cleanup_status": "deleted"},
                    {"name": "skip.mkv", "status": "skipped"},
                    {"name": "ambig.mkv", "status": "succeeded", "cleanup_status": "deleted"},
                ],
            }
        }
        ok_compact = compact_job_result("storage_upload", JobStatus.SUCCEEDED, {}, succeeded_raw)
        assert ok_compact is not None
        ov = ok_compact["value"]
        self.assertNotIn("items", ov)
        self.assertNotIn("uploaded_items", ov)
        self.assertEqual(ov["failed"], [])
        self.assertEqual(ov["cleanup_deleted"], 2)

    def test_compact_utility_extract_dedupes_archive_results_preferring_folder(self) -> None:
        raw = {
            "value": {
                "utility": "extract",
                "outcome": "failed",
                "archive_results": [
                    {"name": "bad.rar", "path": "/workspace/a/bad.rar", "status": "failed", "error": "Wrong password"},
                ],
                "details": [
                    {
                        "folder": "/workspace/a",
                        "archive_results": [
                            {"name": "bad.rar", "path": "/workspace/a/bad.rar", "status": "failed"},
                            {"name": "ok.rar", "path": "/workspace/a/ok.rar", "status": "succeeded"},
                        ],
                    }
                ],
                "failed": [{"name": "bad.rar", "path": "/workspace/a/bad.rar", "status": "failed"}],
            }
        }
        compact = compact_job_result("utility", JobStatus.FAILED, {"utility": "extract"}, raw)
        assert compact is not None
        archives = compact["value"]["archive_results"]
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0]["folder"], "/workspace/a")
        self.assertEqual(archives[0]["error"], "Wrong password")

    def test_compact_storage_download_and_special_functional_kinds(self) -> None:
        dl_raw = {
            "value": {
                "outcome": "succeeded",
                "total": 2,
                "succeeded": 2,
                "failed": 0,
                "items": [
                    {"name": "a.bin", "download_status": "succeeded", "link_status": "not_requested"},
                    {"name": "b.bin", "download_status": "succeeded", "link_status": "succeeded", "public_url": "https://w/public/download/xyz"},
                ],
            }
        }
        dl_compact = compact_job_result("storage_download", JobStatus.SUCCEEDED, {}, dl_raw)
        assert dl_compact is not None
        self.assertEqual(
            [item["name"] for item in dl_compact["value"]["items"]],
            ["b.bin"],
        )

        bv_raw = {"value": {"report": {"status": "verified", "worker": "w1", "profile": "p1", "run_id": "r1"}}}
        self.assertEqual(compact_job_result("backup_verify", JobStatus.SUCCEEDED, {}, bv_raw), bv_raw)

        sf_raw = {"value": {"destination_url": "https://example.test/final"}}
        self.assertEqual(compact_job_result("safelink_resolve", JobStatus.SUCCEEDED, {}, sf_raw), sf_raw)

        reconcile_raw = {
            "value": {
                "items": [
                    {"index": 0, "name": "found.zip", "status": "succeeded", "match_count": 1},
                    {"index": 1, "name": "missing.zip", "status": "failed", "match_count": 0},
                ]
            }
        }
        reconcile_compact = compact_job_result("storage_reconcile", JobStatus.SUCCEEDED, {}, reconcile_raw)
        assert reconcile_compact is not None
        self.assertEqual(
            [item["name"] for item in reconcile_compact["value"]["items"]],
            ["found.zip", "missing.zip"],
        )

    def test_compact_storage_upload_retains_skipped_source_changed_items(self) -> None:
        raw_failed = {
            "value": {
                "outcome": "partial_failure",
                "items": [
                    {"name": "clean.bin", "status": "succeeded", "cleanup_status": "deleted"},
                    {"name": "changed.bin", "status": "succeeded", "cleanup_status": "skipped_source_changed"},
                    {"name": "bad.bin", "status": "failed", "retryable": True},
                ],
            }
        }
        failed_compact = compact_job_result("storage_upload", JobStatus.FAILED, {}, raw_failed)
        assert failed_compact is not None
        items = failed_compact["value"]["items"]
        self.assertEqual(items[0], {"status": "succeeded", "retryable": False})
        self.assertEqual(items[1]["name"], "changed.bin")
        self.assertEqual(items[1]["cleanup_status"], "skipped_source_changed")
        self.assertEqual(items[2]["name"], "bad.bin")

        raw_succeeded = {
            "value": {
                "outcome": "succeeded",
                "items": [
                    {"name": "clean.bin", "status": "succeeded", "cleanup_status": "deleted"},
                    {"name": "changed.bin", "status": "succeeded", "cleanup_status": "skipped_source_changed"},
                ],
            }
        }
        ok_compact = compact_job_result("storage_upload", JobStatus.SUCCEEDED, {}, raw_succeeded)
        assert ok_compact is not None
        self.assertEqual([item["name"] for item in ok_compact["value"]["items"]], ["changed.bin"])

    def test_compact_download_filters_success_and_success_deleted_and_keeps_succeeded_problem_items(self) -> None:
        dl_raw = {
            "value": {
                "results": [
                    {"json_path": "one.json", "status": "success"},
                    {"json_path": "two.json", "status": "success_deleted"},
                    {"json_path": "three.json", "status": "failed", "error": "Flood wait"},
                ]
            }
        }
        dl_compact = compact_job_result("download", JobStatus.FAILED, {}, dl_raw)
        assert dl_compact is not None
        self.assertEqual([item["json_path"] for item in dl_compact["value"]["results"]], ["three.json"])

        sd_raw = {
            "value": {
                "outcome": "succeeded",
                "public_links_failed": 1,
                "items": [
                    {"name": "ok.bin", "download_status": "succeeded", "link_status": "not_requested"},
                    {"name": "link-bad.bin", "download_status": "succeeded", "link_status": "failed", "error": "Link error"},
                ],
            }
        }
        sd_compact = compact_job_result("storage_download", JobStatus.SUCCEEDED, {}, sd_raw)
        assert sd_compact is not None
        self.assertEqual([item["name"] for item in sd_compact["value"]["items"]], ["link-bad.bin"])

        ext_raw = {
            "value": {
                "utility": "extract",
                "outcome": "succeeded",
                "archive_results": [
                    {"name": "clean.7z", "path": "/workspace/a/clean.7z", "status": "succeeded"},
                    {"name": "partial.7z", "path": "/workspace/a/partial.7z", "status": "succeeded", "partial": True},
                    {"name": "unclean.7z", "path": "/workspace/a/unclean.7z", "status": "succeeded", "cleanup_status": "failed"},
                ],
            }
        }
        ext_compact = compact_job_result("utility", JobStatus.SUCCEEDED, {"utility": "extract"}, ext_raw)
        assert ext_compact is not None
        self.assertEqual([item["name"] for item in ext_compact["value"]["archive_results"]], ["partial.7z", "unclean.7z"])

        su_failed = {
            "value": {
                "outcome": "partial_failure",
                "total": 2,
                "succeeded": 1,
                "failed": [{"name": "bad.bin"}],
                "items": [
                    {"name": "ok.bin", "status": "succeeded", "cleanup_status": "deleted"},
                    {"name": "bad.bin", "status": "failed", "retryable": True},
                ],
            }
        }
        su_compact = compact_job_result("storage_upload", JobStatus.FAILED, {}, su_failed)
        assert su_compact is not None
        self.assertEqual(su_compact["value"]["failed_count"], 1)


if __name__ == "__main__":
    unittest.main()
