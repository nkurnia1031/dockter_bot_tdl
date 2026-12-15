from __future__ import annotations

import json
import sqlite3
from typing import Any

from tme3bot.domain.models import JobStatus
from tme3bot.tdl_output import is_utility_progress_marker_line

TERMINAL_SUCCEEDED_HISTORY_LIMIT = 1000
TERMINAL_ERROR_HISTORY_LIMIT = 20
TERMINAL_CANCELLED_HISTORY_LIMIT = 10
FAILED_JOB_LOG_MAX_LINES = 300
FAILED_JOB_LOG_MAX_CHARS = 131_072

_COMMAND_OUTPUT_TAIL_LINES = 40

_PERSISTENT_FAILURE_EVENT_TYPES = frozenset(
    {
        "artifact.missing",
        "backend_cancel_requested_unresponsive",
        "backend_stalled",
        "cancelled_after_stop",
        "dispatch_failed",
        "storage.batch_interrupted",
        "storage.sync_apply_failed",
        "tdl_access.profile_denied",
    }
)
_PRESERVED_LIFECYCLE_EVENTS = frozenset({"dispatched", "retry_started", "started"})
_STORAGE_PROBLEM_CLEANUP_STATUSES = frozenset(
    {
        "cleanup_failed",
        "cleanup_skipped_source_changed",
        "retained_ambiguous",
        "retained_unsafe_path",
        "retained_unverified",
        "retained_upload_failed",
        "skipped_source_changed",
    }
)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _load_dict(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def strip_progress_noise_lines(lines: list[Any] | tuple[Any, ...]) -> list[str]:
    """Filter empty lines and internal TME3_PROGRESS JSON telemetry markers."""
    cleaned: list[str] = []
    for raw in lines or ():
        text = str(raw).rstrip()
        if not text or is_utility_progress_marker_line(text):
            continue
        cleaned.append(text)
    return cleaned


def compact_log_snapshot(
    log_obj: dict[str, Any] | None,
    *,
    max_lines: int = FAILED_JOB_LOG_MAX_LINES,
    max_characters: int = FAILED_JOB_LOG_MAX_CHARS,
) -> dict[str, Any]:
    """Normalize a log snapshot to newest_first, stripped of progress noise and bounded."""
    if not isinstance(log_obj, dict):
        return {
            "lines": [],
            "line_count": 0,
            "truncated": False,
            "order": "newest_first",
        }
    raw_lines = log_obj.get("lines")
    raw_list = list(raw_lines) if isinstance(raw_lines, (list, tuple)) else []
    cleaned = strip_progress_noise_lines(raw_list)
    order = str(log_obj.get("order") or "").strip().lower()
    newest_first = cleaned if order == "newest_first" else list(reversed(cleaned))

    limit_lines = max(1, int(max_lines))
    limit_chars = max(1, int(max_characters))
    kept: list[str] = []
    total_chars = 0
    truncated = bool(log_obj.get("truncated"))

    for line in newest_first:
        if len(kept) >= limit_lines:
            truncated = True
            break
        line_size = len(line) + 1
        if total_chars + line_size > limit_chars:
            if not kept:
                clipped = line[-max(1, limit_chars - 1) :]
                kept.append(clipped)
            truncated = True
            break
        kept.append(line)
        total_chars += line_size

    return {
        "lines": kept,
        "line_count": len(kept),
        "truncated": truncated,
        "order": "newest_first",
    }


def compact_command_result(result: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip TME3_PROGRESS markers and excess tail lines from command.completed."""
    if not isinstance(result, dict):
        return result
    updated = dict(result)
    tail = updated.get("output_tail")
    if isinstance(tail, list):
        cleaned = strip_progress_noise_lines(tail)
        if len(cleaned) > _COMMAND_OUTPUT_TAIL_LINES:
            cleaned = cleaned[-_COMMAND_OUTPUT_TAIL_LINES:]
            updated["output_truncated"] = True
        updated["output_tail"] = cleaned
    return updated


def compact_job_result(
    kind: str,
    status: JobStatus | str,
    payload: dict[str, Any] | None,
    result: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Compact terminal job results by keeping counts/functional outputs and failure details."""
    if result is None or not isinstance(result, dict):
        return result
    status_val = (
        status.value
        if isinstance(status, JobStatus)
        else str(status or "").strip().lower()
    )
    if status_val not in {"succeeded", "failed", "cancelled"}:
        return result

    is_succeeded = status_val == "succeeded"
    payload_dict = payload if isinstance(payload, dict) else {}
    wrapped = isinstance(result.get("value"), dict)
    inner = dict(result["value"]) if wrapped else dict(result)

    compacted_inner = _compact_inner_result(
        kind=str(kind or ""),
        is_succeeded=is_succeeded,
        payload=payload_dict,
        value=inner,
    )

    if wrapped:
        outer = {
            k: v
            for k, v in result.items()
            if k != "value" and not (is_succeeded and k == "late_worker_events")
        }
        outer["value"] = compacted_inner
        return outer

    if is_succeeded:
        compacted_inner.pop("late_worker_events", None)
    return compacted_inner


def _compact_inner_result(
    *,
    kind: str,
    is_succeeded: bool,
    payload: dict[str, Any],
    value: dict[str, Any],
) -> dict[str, Any]:
    out = dict(value)

    if kind == "utility":
        return _compact_utility_result(out, is_succeeded=is_succeeded, payload=payload)

    if kind == "storage_upload":
        return _compact_storage_upload_result(out, is_succeeded=is_succeeded)

    if kind == "storage_reconcile":
        return out

    if kind == "storage_download":
        items = out.get("items")
        if isinstance(items, list):
            filtered = [
                dict(item)
                for item in items
                if isinstance(item, dict)
                and (
                    bool(item.get("public_url"))
                    or item.get("link_status") == "failed"
                    or (
                        not is_succeeded
                        and item.get("download_status") != "succeeded"
                    )
                )
            ]
            if filtered:
                out["items"] = filtered
            else:
                out.pop("items", None)
        return out

    if kind in {"storage_rclone_manage", "chat_send"}:
        items = out.get("items")
        if is_succeeded:
            out.pop("items", None)
        elif isinstance(items, list):
            out["items"] = [
                dict(item)
                for item in items
                if isinstance(item, dict)
                and (
                    item.get("status") not in {"succeeded", "skipped"}
                    or item.get("cleanup_status") in _STORAGE_PROBLEM_CLEANUP_STATUSES
                )
            ]
        return out

    if kind == "download":
        results = out.get("results")
        if is_succeeded:
            out.pop("results", None)
        elif isinstance(results, list):
            out["results"] = [
                dict(item)
                for item in results
                if isinstance(item, dict)
                and (
                    item.get("status") not in {"succeeded", "success", "success_deleted", "skipped"}
                    or bool(item.get("error"))
                )
            ]
        return out

    if kind == "artifact_delete":
        for list_key, count_key in (
            ("deleted", "deleted_count"),
            ("missing", "missing_count"),
        ):
            raw_list = out.get(list_key)
            if isinstance(raw_list, list):
                out.setdefault(count_key, len(raw_list))
                out.pop(list_key, None)
        raw_failed = out.get("failed")
        if isinstance(raw_failed, list):
            out.setdefault("failed_count", len(raw_failed))
            if is_succeeded:
                out.pop("failed", None)
        return out

    if kind == "leave":
        raw_succeeded = out.get("succeeded")
        if isinstance(raw_succeeded, list):
            out.setdefault("succeeded_count", len(raw_succeeded))
            out.pop("succeeded", None)
        if is_succeeded:
            out.pop("failed", None)
        return out

    if kind == "tdl_access_verify":
        profiles = out.get("profiles")
        if is_succeeded:
            out.pop("profiles", None)
        elif isinstance(profiles, list):
            out["profiles"] = [
                dict(item)
                for item in profiles
                if isinstance(item, dict) and not item.get("ready")
            ]
        return out

    if kind == "export":
        for noisy in ("items", "details", "archive_results", "uploaded_items", "skipped_items"):
            out.pop(noisy, None)
        return out

    return out


def _compact_utility_result(
    out: dict[str, Any],
    *,
    is_succeeded: bool,
    payload: dict[str, Any],
) -> dict[str, Any]:
    utility_name = str(out.get("utility") or payload.get("utility") or "")
    flatten_action = str(payload.get("flatten_action") or "")

    summary = out.get("summary")
    if isinstance(summary, dict):
        clean_summary = dict(summary)
        extracted_failed_archives = clean_summary.pop("failed_archives", None)
        clean_summary.pop("archives", None)
        out["summary"] = clean_summary
    else:
        extracted_failed_archives = None

    out.pop("succeeded", None)

    if utility_name == "extract":
        problem_archives: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        top_archives = out.get("archive_results")
        if isinstance(top_archives, list):
            candidates.extend(item for item in top_archives if isinstance(item, dict))
        details = out.get("details")
        if isinstance(details, list):
            for detail in details:
                if not isinstance(detail, dict):
                    continue
                nested = detail.get("archive_results")
                if isinstance(nested, list):
                    candidates.extend(
                        {"folder": detail.get("folder"), **item}
                        if "folder" not in item and detail.get("folder")
                        else item
                        for item in nested
                        if isinstance(item, dict)
                    )
        if isinstance(extracted_failed_archives, list):
            candidates.extend(
                item for item in extracted_failed_archives if isinstance(item, dict)
            )
        deduped_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        ordered_keys: list[tuple[str, str]] = []
        for idx, item in enumerate(candidates):
            cleanup_failed = item.get("cleanup_status") in {"failed", "cleanup_failed"}
            if is_succeeded:
                is_problem = bool(item.get("partial")) or cleanup_failed
            else:
                is_problem = (
                    item.get("status") != "succeeded"
                    or bool(item.get("partial"))
                    or cleanup_failed
                )
            if not is_problem:
                continue
            path_val = str(item.get("path") or "")
            name_val = str(item.get("name") or "")
            dedupe_key = (
                (path_val, name_val)
                if (path_val or name_val)
                else ("__anon__", str(idx))
            )
            existing = deduped_by_key.get(dedupe_key)
            if existing is None:
                deduped_by_key[dedupe_key] = dict(item)
                ordered_keys.append(dedupe_key)
            else:
                merged = dict(existing)
                if item.get("folder") and not merged.get("folder"):
                    merged["folder"] = item["folder"]
                for key, value in item.items():
                    if value not in (None, "", [], {}) and merged.get(key) in (None, "", [], {}):
                        merged[key] = value
                deduped_by_key[dedupe_key] = merged
        problem_archives.extend(deduped_by_key[key] for key in ordered_keys)
        out.pop("details", None)
        if problem_archives:
            out["archive_results"] = problem_archives
        else:
            out.pop("archive_results", None)
        if is_succeeded or not out.get("failed"):
            out.pop("failed", None)
        return out

    if utility_name in {"video_convert", "image_compress", "media_pipeline"}:
        out.pop("archive_results", None)
        if is_succeeded:
            out.pop("details", None)
            out.pop("failed", None)
            return out
        details = out.get("details")
        if isinstance(details, list):
            failed_details = [
                dict(item)
                for item in details
                if isinstance(item, dict)
                and item.get("status") not in {"succeeded", "skipped"}
            ]
            if failed_details:
                out["details"] = failed_details
            else:
                out.pop("details", None)
        if not out.get("failed"):
            out.pop("failed", None)
        return out

    if utility_name == "flatten" and flatten_action == "preview":
        details = out.get("details")
        if isinstance(details, list):
            kept_previews = [
                {
                    "folder": item.get("folder"),
                    "flatten_preview": item.get("flatten_preview"),
                }
                for item in details
                if isinstance(item, dict) and item.get("flatten_preview") is not None
            ]
            if kept_previews:
                out["details"] = kept_previews
            else:
                out.pop("details", None)
        if is_succeeded or not out.get("failed"):
            out.pop("failed", None)
        return out

    out.pop("archive_results", None)
    if is_succeeded:
        out.pop("details", None)
        out.pop("failed", None)
        return out

    details = out.get("details")
    if isinstance(details, list):
        failed_details = [
            dict(item)
            for item in details
            if isinstance(item, dict)
            and (bool(item.get("error")) or item.get("status") == "failed")
        ]
        if failed_details:
            out["details"] = failed_details
        else:
            out.pop("details", None)
    if not out.get("failed"):
        out.pop("failed", None)
    return out


def _compact_storage_upload_result(
    out: dict[str, Any],
    *,
    is_succeeded: bool,
) -> dict[str, Any]:
    out.pop("uploaded_items", None)
    out.pop("skipped_items", None)

    items = out.get("items")
    if isinstance(items, list):
        deleted_count = sum(
            isinstance(item, dict) and item.get("cleanup_status") == "deleted"
            for item in items
        )
        if deleted_count > 0:
            out["cleanup_deleted"] = max(int(out.get("cleanup_deleted") or 0), deleted_count)

        if is_succeeded:
            cleanup_failed_items = [
                dict(item)
                for item in items
                if isinstance(item, dict)
                and (
                    item.get("cleanup_status") in _STORAGE_PROBLEM_CLEANUP_STATUSES
                    or item.get("status") == "cleanup_failed"
                )
            ]
            if cleanup_failed_items:
                out["items"] = cleanup_failed_items
            else:
                out.pop("items", None)
            out["failed"] = []
        else:
            collapsed_items: list[Any] = []
            for item in items:
                if not isinstance(item, dict):
                    collapsed_items.append(item)
                    continue
                status = item.get("status")
                cleanup_status = item.get("cleanup_status")
                if status in {"succeeded", "skipped"} and cleanup_status not in _STORAGE_PROBLEM_CLEANUP_STATUSES:
                    collapsed_items.append({"status": status, "retryable": False})
                else:
                    cleaned_item = dict(item)
                    cleaned_item.pop("source_identity", None)
                    collapsed_items.append(cleaned_item)
            out["items"] = collapsed_items
    elif is_succeeded:
        out["failed"] = []

    if not is_succeeded:
        raw_failed = out.get("failed")
        if isinstance(raw_failed, int) and not isinstance(raw_failed, bool):
            out.setdefault("failed_count", raw_failed)
        elif isinstance(raw_failed, list):
            out.setdefault("failed_count", len(raw_failed))
        elif isinstance(items, list):
            out.setdefault(
                "failed_count",
                sum(
                    1
                    for item in items
                    if isinstance(item, dict)
                    and item.get("status") in {"failed", "cleanup_failed"}
                ),
            )
        out.pop("failed", None)

    return out


def compact_terminal_job_events_in_transaction(
    db: sqlite3.Connection,
    job_id: str,
    *,
    kind: str,
    status: JobStatus | str,
    error: dict[str, Any] | None,
    terminal_sequence: int | None = None,
) -> None:
    """Prune and compact persisted job_events for a terminal job inside an open DB transaction."""
    status_val = (
        status.value
        if isinstance(status, JobStatus)
        else str(status or "").strip().lower()
    )
    if status_val not in {"succeeded", "failed", "cancelled"}:
        return

    rows = db.execute(
        """
        SELECT sequence, status, event_type, result, error
        FROM job_events
        WHERE job_id = ?
        ORDER BY sequence ASC
        """,
        (job_id,),
    ).fetchall()
    if not rows:
        db.execute("DELETE FROM late_worker_events WHERE job_id = ?", (job_id,))
        return

    target_terminal_seq = (
        int(terminal_sequence)
        if terminal_sequence is not None
        else max(int(row["sequence"]) for row in rows)
    )

    if status_val == "succeeded":
        allowed = set(_PRESERVED_LIFECYCLE_EVENTS)
        if kind == "export":
            allowed.add("export.json_ready")
        delete_seqs: list[int] = []
        clear_result_seqs: list[int] = []
        for row in rows:
            seq = int(row["sequence"])
            ev_type = str(row["event_type"] or "")
            is_terminal_row = seq == target_terminal_seq or ev_type == "storage.reconciliation_applied"
            if not is_terminal_row and ev_type not in allowed:
                delete_seqs.append(seq)
            elif is_terminal_row and row["result"] is not None:
                clear_result_seqs.append(seq)
        if delete_seqs:
            placeholders = ",".join("?" for _ in delete_seqs)
            db.execute(
                f"DELETE FROM job_events WHERE job_id = ? AND sequence IN ({placeholders})",
                [job_id, *delete_seqs],
            )
        if clear_result_seqs:
            placeholders = ",".join("?" for _ in clear_result_seqs)
            db.execute(
                f"UPDATE job_events SET result = NULL WHERE job_id = ? AND sequence IN ({placeholders})",
                [job_id, *clear_result_seqs],
            )
        db.execute("DELETE FROM late_worker_events WHERE job_id = ?", (job_id,))
        return

    error_code = str((error or {}).get("code") or "").strip().upper()
    keep_sync_batches = kind == "storage_sync" and error_code in {
        "JOB_STALLED",
        "WORKER_UNRESPONSIVE",
    }

    latest_log_seq: int | None = None
    latest_log_result: dict[str, Any] | None = None
    failed_cmd_seqs: list[int] = []
    latest_cmd_seq: int | None = None
    cmd_results: dict[int, dict[str, Any]] = {}

    for row in rows:
        seq = int(row["sequence"])
        ev_type = str(row["event_type"] or "")
        if ev_type == "log.snapshot":
            parsed = _load_dict(row["result"])
            if parsed is not None and isinstance(parsed.get("log"), dict):
                latest_log_seq = seq
                latest_log_result = parsed
        elif ev_type == "command.completed":
            parsed = _load_dict(row["result"])
            if parsed is not None:
                latest_cmd_seq = seq
                cmd_results[seq] = parsed
                try:
                    rc = parsed.get("returncode")
                    if rc is not None and int(rc) != 0:
                        failed_cmd_seqs.append(seq)
                except (TypeError, ValueError):
                    pass

    kept_cmd_seqs = (
        set(failed_cmd_seqs)
        if failed_cmd_seqs
        else ({latest_cmd_seq} if latest_cmd_seq is not None else set())
    )

    delete_seqs = []
    for row in rows:
        seq = int(row["sequence"])
        ev_type = str(row["event_type"] or "")
        has_error = bool(row["error"])
        is_failure_type = (
            ev_type in _PERSISTENT_FAILURE_EVENT_TYPES
            or ev_type.endswith(".failed")
            or ev_type.endswith("_failed")
            or ev_type.endswith(".error")
        )
        if seq == target_terminal_seq:
            if row["result"] is not None:
                db.execute(
                    "UPDATE job_events SET result = NULL WHERE job_id = ? AND sequence = ?",
                    (job_id, seq),
                )
            continue
        if ev_type in _PRESERVED_LIFECYCLE_EVENTS:
            continue
        if ev_type == "log.snapshot":
            if seq == latest_log_seq and latest_log_result is not None:
                compacted_log = compact_log_snapshot(latest_log_result["log"])
                updated_res = {**latest_log_result, "log": compacted_log}
                db.execute(
                    "UPDATE job_events SET result = ? WHERE job_id = ? AND sequence = ?",
                    (_dump(updated_res), job_id, seq),
                )
            else:
                delete_seqs.append(seq)
            continue
        if ev_type == "command.completed":
            if seq in kept_cmd_seqs and seq in cmd_results:
                compacted_cmd = compact_command_result(cmd_results[seq])
                db.execute(
                    "UPDATE job_events SET result = ? WHERE job_id = ? AND sequence = ?",
                    (_dump(compacted_cmd), job_id, seq),
                )
            else:
                delete_seqs.append(seq)
            continue
        if ev_type == "storage.sync_batch" and keep_sync_batches:
            continue
        if has_error or is_failure_type:
            continue
        delete_seqs.append(seq)

    if delete_seqs:
        placeholders = ",".join("?" for _ in delete_seqs)
        db.execute(
            f"DELETE FROM job_events WHERE job_id = ? AND sequence IN ({placeholders})",
            [job_id, *delete_seqs],
        )
