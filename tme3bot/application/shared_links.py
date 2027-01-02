"""Application helpers for Shared Link >6 GiB detection, manifest sync, and queue tracking."""

from __future__ import annotations

import logging
import re
import time
from collections import Counter, deque
from typing import Any, Callable
from urllib.parse import urlsplit

from tme3bot.infrastructure.shared_links_store import (
    ARIA2_FOLDER_PROVIDERS,
    CLOUD_PROVIDERS,
    SHARED_LINK_THRESHOLD_BYTES,
    SqliteSharedLinkStore,
    redact_share_url,
    sanitize_error_message,
)

LOGGER = logging.getLogger(__name__)

MAX_SCAN_FOLDERS = 40
MAX_SCAN_FILES = 2000
MAX_SCAN_DEPTH = 5
MAX_SCAN_SECONDS = 12.0
_BUNKR_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)*bunkr\.[a-z]{2,12}$", re.IGNORECASE)
_UCDRIVE_HOST_RE = re.compile(
    r"^(?:[a-z0-9-]+\.)*(?:ucdrive|uc-share\.com|drive\.ucweb\.com|drive\.uc\.cn|quark\.cn)[a-z0-9.-]*$",
    re.IGNORECASE,
)
_VIDOY_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)*(?:vidoy|vidy|videy|dood|voe|mixdrop|streamtape)[a-z0-9.-]*$", re.IGNORECASE)


def detect_aria2_folder_provider(url: str, resolver_hint: str = "auto") -> str | None:
    """Best-effort provider mapping for multi-file Aria2 folder/album previews."""
    hint = str(resolver_hint or "auto").strip().lower()
    if hint in ARIA2_FOLDER_PROVIDERS:
        return hint
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return None
    if _BUNKR_HOST_RE.fullmatch(host):
        return "bunkr"
    if _UCDRIVE_HOST_RE.fullmatch(host):
        return "ucdrive"
    if _VIDOY_HOST_RE.fullmatch(host):
        return "vidoy"
    return None


def item_size(item: dict[str, Any]) -> int | None:
    raw = (
        item.get("size")
        if "size" in item
        else (item.get("size_bytes") if "size_bytes" in item else item.get("total_size"))
    )
    if raw is None:
        return None
    try:
        val = int(raw)
        return val if val >= 0 else None
    except (TypeError, ValueError):
        return None


def item_count(item: dict[str, Any]) -> int:
    raw = item.get("total_count") if "total_count" in item else item.get("item_count")
    if raw is None:
        return 0
    try:
        val = int(raw)
        return val if val >= 0 else 0
    except (TypeError, ValueError):
        return 0


def is_folder_item(item: dict[str, Any]) -> bool:
    return str(item.get("kind") or "").lower() == "drive#folder"


_item_size = item_size
_item_count = item_count
_is_folder = is_folder_item


def scan_share_manifest(
    *,
    initial_items: list[dict[str, Any]],
    fetch_folder: Callable[[str], dict[str, Any]],
    use_path_as_parent_id: bool = False,
    max_folders: int = MAX_SCAN_FOLDERS,
    max_files: int = MAX_SCAN_FILES,
    max_depth: int = MAX_SCAN_DEPTH,
    max_seconds: float = MAX_SCAN_SECONDS,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Walk a share tree with strict safety caps; preserves unscanned folders for lazy browsing."""
    deadline = time.monotonic() + max_seconds
    queue: deque[tuple[str, str, str, int]] = deque()
    visited: set[str] = set()
    files: list[dict[str, Any]] = []
    folders_by_key: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    size_complete = True
    folders_scanned = 0

    def enqueue_items(items: list[dict[str, Any]], prefix: str, depth: int) -> None:
        nonlocal total_bytes, size_complete
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or item.get("item_id") or "").strip()
            name = str(item.get("name") or item.get("file_name") or item_id).strip()
            if not name:
                continue
            # Prefer upstream `path` when present so TeraBox/Yandex retry and browse pass the exact path.
            upstream_path = str(item.get("path") or "").strip()
            rel_path = upstream_path or (f"{prefix}/{name}" if prefix else name)
            if _is_folder(item):
                folder_key = item_id or rel_path
                folder_size = _item_size(item)
                folder_count = _item_count(item)
                if folder_key not in folders_by_key:
                    folders_by_key[folder_key] = {
                        "file_key": folder_key,
                        "file_name": name,
                        "relative_path": rel_path,
                        "kind": "folder",
                        "size_bytes": folder_size,
                        "item_count": folder_count,
                        "status": "pending",
                        "task_ref": "",
                    }
                fetch_id = (upstream_path or rel_path) if use_path_as_parent_id else item_id
                if depth >= max_depth or not fetch_id or fetch_id in visited:
                    if depth >= max_depth:
                        size_complete = False
                    continue
                visited.add(fetch_id)
                queue.append((folder_key, fetch_id, rel_path, depth + 1))
            else:
                if len(files) >= max_files:
                    size_complete = False
                    continue
                item_bytes = _item_size(item)
                if item_bytes is not None:
                    total_bytes += item_bytes
                else:
                    size_complete = False
                files.append(
                    {
                        "file_key": item_id or rel_path,
                        "file_name": name,
                        "relative_path": rel_path,
                        "kind": "file",
                        "size_bytes": item_bytes,
                        "status": "pending",
                    }
                )

    enqueue_items(initial_items, "", 0)

    while queue:
        if folders_scanned >= max_folders or time.monotonic() >= deadline:
            size_complete = False
            break
        folder_key, fetch_id, prefix, depth = queue.popleft()
        folders_scanned += 1
        try:
            res = fetch_folder(fetch_id)
        except Exception:
            size_complete = False
            continue
        if folder_key in folders_by_key:
            folders_by_key[folder_key]["task_ref"] = "scanned"
        sub_items = res.get("items") if isinstance(res, dict) else None
        if isinstance(sub_items, list):
            enqueue_items(sub_items, prefix, depth)

    # Include upstream-reported total_size for unscanned folders so >6 GiB total is accurate without scanning every folder
    for folder_entry in folders_by_key.values():
        if folder_entry.get("task_ref") != "scanned":
            folder_size = folder_entry.get("size_bytes")
            if isinstance(folder_size, int) and folder_size > 0:
                total_bytes += folder_size

    return [*files, *folders_by_key.values()], total_bytes, size_complete


def evaluate_and_maybe_save_share(
    store: SqliteSharedLinkStore | None,
    *,
    provider: str,
    url: str,
    inspect_result: dict[str, Any],
    fetch_folder: Callable[[str], dict[str, Any]] | None = None,
    pass_code: str = "",
    pass_code_token: str = "",
    job_store: Any = None,
) -> dict[str, Any]:
    """Estimate total share size recursively and auto-save if > 6 GiB."""
    items = inspect_result.get("items") or []
    share_id = str(inspect_result.get("share_id") or "").strip()
    title = str(inspect_result.get("title") or share_id or redact_share_url(url)).strip()
    effective_token = str(inspect_result.get("pass_code_token") or pass_code_token or "").strip()

    if fetch_folder is not None and any(_is_folder(i) for i in items if isinstance(i, dict)):
        files, total_bytes, size_complete = scan_share_manifest(
            initial_items=items,
            fetch_folder=fetch_folder,
            use_path_as_parent_id=provider in {"terabox", "yandex"},
        )
    else:
        files = []
        total_bytes = 0
        size_complete = True
        for item in items:
            if not isinstance(item, dict) or _is_folder(item):
                if isinstance(item, dict) and _is_folder(item):
                    size_complete = False
                continue
            item_id = str(item.get("id") or item.get("item_id") or "").strip()
            name = str(item.get("name") or item.get("file_name") or item_id).strip()
            if not name:
                continue
            item_bytes = _item_size(item)
            if item_bytes is not None:
                total_bytes += item_bytes
            else:
                size_complete = False
            files.append(
                {
                    "file_key": item_id or name,
                    "file_name": name,
                    "relative_path": str(item.get("path") or name).strip(),
                    "kind": "file",
                    "size_bytes": item_bytes,
                    "status": "pending",
                }
            )

    file_count = sum(1 for entry in files if entry.get("kind") != "folder")
    exceeds_6gb = total_bytes > SHARED_LINK_THRESHOLD_BYTES
    saved_link_id = ""
    if store is not None and exceeds_6gb:
        saved = store.upsert_link(
            provider=provider,
            url=url,
            share_id=share_id,
            title=title,
            pass_code=pass_code,
            pass_code_token=effective_token,
            total_bytes=total_bytes,
            total_files=file_count,
            size_complete=size_complete,
            estimated_exceeds_6gb=True,
            saved_reason="auto_over_6gb",
            files=files,
        )
        saved_link_id = saved["link_id"]
    elif store is not None:
        existing_id = store.find_link_id(provider=provider, share_id=share_id, url=url)
        if existing_id:
            saved = store.upsert_link(
                provider=provider,
                url=url,
                share_id=share_id,
                title=title,
                pass_code=pass_code,
                pass_code_token=effective_token,
                total_bytes=total_bytes,
                total_files=file_count,
                size_complete=size_complete,
                files=files,
            )
            saved_link_id = saved["link_id"]

    if store is not None and saved_link_id and job_store is not None:
        seed_shared_link_statuses_from_history(store, job_store, saved_link_id)

    return {
        "saved": bool(saved_link_id),
        "link_id": saved_link_id,
        "exceeds_6gb": exceeds_6gb,
        "total_bytes": total_bytes,
        "total_files": file_count,
        "size_complete": size_complete,
        "threshold_bytes": SHARED_LINK_THRESHOLD_BYTES,
    }


def seed_shared_link_statuses_from_history(
    store: SqliteSharedLinkStore,
    job_store: Any,
    link_id: str,
) -> dict[str, Any] | None:
    """Seed pending manifest file statuses and target defaults from Gateway job history."""
    detail = store.get_link(link_id)
    if detail is None or job_store is None:
        return detail
    provider = str(detail.get("provider") or "").strip().lower()
    share_id = str(detail.get("share_id") or "").strip()
    if provider not in CLOUD_PROVIDERS or not share_id:
        return detail
    history_fn = getattr(job_store, "share_download_history", None)
    if not callable(history_fn):
        return detail
    try:
        records = history_fn(provider, share_id)
    except Exception:
        return detail
    if not records:
        return detail

    files = detail.get("files") or []
    pending_files = [
        f
        for f in files
        if f.get("status") == "pending"
        or (f.get("kind") == "folder" and f.get("status") in {"queued", "running"})
    ]
    if not pending_files and detail.get("last_worker") and detail.get("last_directory"):
        return detail

    # Seed missing target metadata from newest history record
    newest = records[0]
    if not detail.get("last_worker") or not detail.get("last_directory") or not detail.get("last_batch_id"):
        store.update_link_target(
            link_id,
            last_worker="" if detail.get("last_worker") else str(newest.get("worker") or ""),
            last_directory="" if detail.get("last_directory") else str(newest.get("directory") or ""),
            last_batch_id="" if detail.get("last_batch_id") else str(newest.get("batch_id") or ""),
            account_id="" if detail.get("account_id") else str(newest.get("account_id") or ""),
        )

    if not pending_files:
        return store.get_link(link_id)

    manifest_name_counts = Counter(
        str(f.get("file_name") or "").strip() for f in files if str(f.get("file_name") or "").strip()
    )
    matched_keys: set[str] = set()
    updates: list[dict[str, Any]] = []
    # Records are newest-first: first matching job wins for each currently-pending file.
    for rec in records:
        mapped_status = map_worker_task_status(str(rec.get("status") or ""))
        if mapped_status == "pending":
            continue
        rec_ids: set[str] = set()
        rec_names: set[str] = set()
        rec_paths: set[str] = set()
        raw_ids = rec.get("file_ids")
        if isinstance(raw_ids, list):
            rec_ids.update(str(x).strip() for x in raw_ids if str(x).strip())
        raw_names = rec.get("selected_names")
        if isinstance(raw_names, list):
            rec_names.update(str(x).strip() for x in raw_names if str(x).strip())
        raw_sels = rec.get("selections")
        if isinstance(raw_sels, list):
            for sel in raw_sels:
                if not isinstance(sel, dict):
                    continue
                sid = str(sel.get("id") or "").strip()
                sname = str(sel.get("name") or "").strip()
                spath = str(sel.get("path") or "").strip().strip("/")
                if sid:
                    rec_ids.add(sid)
                if sname:
                    rec_names.add(sname)
                if spath:
                    rec_paths.add(spath)

        allow_name_fallback = not rec_ids and not rec_paths
        for file_row in pending_files:
            fkey = file_row["file_key"]
            if fkey in matched_keys:
                continue
            fname = str(file_row.get("file_name") or "").strip()
            rel = str(file_row.get("relative_path") or "").strip().strip("/")
            rel_parts = [p for p in rel.split("/") if p]
            path_hit = any(rel == p or rel.startswith(f"{p}/") for p in rec_paths)
            folder_name_hit = any(seg in rec_names for seg in rel_parts[:-1])
            unique_file_name_hit = (
                allow_name_fallback and manifest_name_counts[fname] == 1 and fname in rec_names
            )
            if fkey in rec_ids or path_hit or folder_name_hit or unique_file_name_hit:
                matched_keys.add(fkey)
                updates.append(
                    {
                        "file_key": fkey,
                        "status": mapped_status,
                        "worker": str(rec.get("worker") or ""),
                        "batch_id": str(rec.get("batch_id") or ""),
                        "error_message": sanitize_error_message(rec.get("error_message"))
                        if mapped_status == "failed"
                        else "",
                    }
                )
        if len(matched_keys) == len(pending_files):
            break

    if updates:
        store.update_file_statuses(link_id, updates)
    return store.get_link(link_id)


def evaluate_aria2_album_preview(
    store: SqliteSharedLinkStore | None,
    *,
    worker: str,
    sources: list[Any],
    items: list[Any],
    resolver_hint: str = "auto",
) -> None:
    """Attach `shared_link` metadata and auto-save > 6 GiB (or refresh saved) Aria2 albums."""
    if store is None or not isinstance(items, list):
        return
    try:
        for item in items:
            if not isinstance(item, dict) or item.get("kind") != "album":
                continue
            idx = item.get("source_index")
            if not isinstance(idx, int) or idx < 0 or idx >= len(sources):
                continue
            src = str(sources[idx] or "").strip()
            raw_prov = str(item.get("provider") or "").strip().lower()
            provider = (
                raw_prov
                if raw_prov in ARIA2_FOLDER_PROVIDERS
                else detect_aria2_folder_provider(src, resolver_hint)
            )
            if not provider:
                continue
            files_raw = item.get("files") if isinstance(item.get("files"), list) else []
            manifest_files: list[dict[str, Any]] = []
            total_bytes = 0
            size_complete = True
            for entry in files_raw:
                if not isinstance(entry, dict):
                    continue
                fname = str(entry.get("file_name") or entry.get("name") or "").strip()
                if not fname:
                    continue
                item_bytes = _item_size(entry)
                if item_bytes is not None:
                    total_bytes += item_bytes
                else:
                    size_complete = False
                manifest_files.append(
                    {
                        "file_key": str(entry.get("item_id") or fname).strip(),
                        "file_name": fname,
                        "relative_path": fname,
                        "size_bytes": item_bytes,
                        "status": "pending",
                    }
                )
            exceeds_6gb = total_bytes > SHARED_LINK_THRESHOLD_BYTES
            existing_id = store.find_link_id(provider=provider, url=src)
            saved_link_id = ""
            if exceeds_6gb or existing_id:
                saved = store.upsert_link(
                    provider=provider,
                    url=src,
                    title=str(item.get("title") or ""),
                    total_bytes=total_bytes,
                    total_files=len(manifest_files),
                    size_complete=size_complete,
                    estimated_exceeds_6gb=exceeds_6gb,
                    saved_reason="auto_over_6gb" if exceeds_6gb else "manual",
                    last_worker=worker,
                    files=manifest_files,
                )
                saved_link_id = saved["link_id"]
            item["shared_link"] = {
                "saved": bool(saved_link_id),
                "link_id": saved_link_id,
                "provider": provider,
                "exceeds_6gb": exceeds_6gb,
                "total_bytes": total_bytes,
                "total_files": len(manifest_files),
                "size_complete": size_complete,
                "threshold_bytes": SHARED_LINK_THRESHOLD_BYTES,
            }
    except Exception as exc:
        LOGGER.warning("Aria2 preview shared link tracking skipped (error=%s)", type(exc).__name__)


def track_cloud_share_queued(
    store: SqliteSharedLinkStore | None,
    *,
    provider: str,
    share_id: str,
    url: str,
    pass_code: str = "",
    pass_code_token: str = "",
    worker_name: str,
    directory: str,
    batch_id: str,
    account_id: str = "",
    file_keys: list[str],
    selections: list[dict[str, Any]] | None = None,
) -> None:
    """Update saved cloud share target/statuses when queued, or auto-save if selection alone > 6 GiB."""
    if store is None:
        return
    try:
        link_id = store.find_link_id(provider=provider, share_id=share_id, url=url)
        if not link_id and url and selections:
            total_bytes = sum(max(0, int(s.get("size") or 0)) for s in selections)
            if total_bytes > SHARED_LINK_THRESHOLD_BYTES:
                saved = store.upsert_link(
                    provider=provider,
                    url=url,
                    share_id=share_id,
                    title=share_id,
                    pass_code=pass_code,
                    pass_code_token=pass_code_token,
                    total_bytes=total_bytes,
                    total_files=len(selections),
                    size_complete=False,
                    estimated_exceeds_6gb=True,
                    saved_reason="auto_over_6gb",
                    last_worker=worker_name,
                    last_directory=directory,
                    last_batch_id=batch_id,
                    account_id=account_id,
                    files=[
                        {
                            "file_key": str(s.get("id") or s.get("name") or ""),
                            "file_name": str(s.get("name") or s.get("id") or ""),
                            "relative_path": str(s.get("path") or s.get("name") or ""),
                            "size_bytes": int(s.get("size") or 0),
                            "status": "queued",
                            "worker": worker_name,
                            "batch_id": batch_id,
                        }
                        for s in selections
                        if s.get("name") or s.get("id")
                    ],
                )
                link_id = saved["link_id"]
        if not link_id:
            return
        store.update_link_target(
            link_id,
            last_worker=worker_name,
            last_directory=directory,
            last_batch_id=batch_id,
            account_id=account_id,
        )
        if file_keys:
            store.update_file_statuses(
                link_id,
                [
                    {
                        "file_key": str(k),
                        "status": "queued",
                        "worker": worker_name,
                        "batch_id": batch_id,
                        "error_message": "",
                    }
                    for k in file_keys
                    if str(k).strip()
                ],
            )
    except Exception as exc:
        LOGGER.warning(
            "Shared link queue tracking skipped (provider=%s, error=%s)",
            provider,
            type(exc).__name__,
        )


def track_aria2_enqueue(
    store: SqliteSharedLinkStore | None,
    *,
    worker: str,
    body: dict[str, Any],
    result_items: list[Any],
) -> None:
    """Update saved Aria2 folder target/statuses for single- and multi-source enqueues."""
    if store is None or not isinstance(result_items, list):
        return
    sources = body.get("sources") if isinstance(body.get("sources"), list) else []
    if not sources:
        return
    try:
        resolver_hint = str(body.get("resolver") or "auto")
        directory = str(body.get("directory") or "").strip()
        route = str(body.get("route") or "non").strip().lower()

        grouped: dict[int, list[dict[str, Any]]] = {}
        for item in result_items:
            if not isinstance(item, dict):
                continue
            idx = item.get("source_index")
            if isinstance(idx, int) and 0 <= idx < len(sources):
                grouped.setdefault(idx, []).append(item)
            elif len(sources) == 1:
                grouped.setdefault(0, []).append(item)

        for idx, items in grouped.items():
            src = str(sources[idx] or "").strip()
            provider = detect_aria2_folder_provider(src, resolver_hint)
            link_id = store.find_link_id(provider=provider, url=src) if provider else None
            if not link_id:
                continue
            store.update_link_target(link_id, last_worker=worker, last_directory=directory, last_route=route)
            detail = store.get_link(link_id) or {}
            files = detail.get("files") or []
            unique_names = {
                name: count for name, count in Counter(f["file_name"] for f in files).items() if count == 1
            }
            key_by_unique_name = {
                f["file_name"]: f["file_key"] for f in files if f["file_name"] in unique_names
            }
            key_set = {f["file_key"] for f in files}
            updates: list[dict[str, Any]] = []
            for item in items:
                item_id = str(item.get("item_id") or "").strip()
                fname = str(item.get("file_name") or "").strip()
                fkey = item_id if item_id in key_set else key_by_unique_name.get(fname)
                if not fkey:
                    continue
                status_raw = str(item.get("status") or "").lower()
                failed = status_raw in {"failed", "skipped"}
                updates.append(
                    {
                        "file_key": fkey,
                        "status": "failed" if failed else "queued",
                        "worker": worker,
                        "task_ref": str(item.get("gid") or ""),
                        "error_message": sanitize_error_message(item.get("reason_code")) if failed else "",
                    }
                )
            if updates:
                store.update_file_statuses(link_id, updates)
    except Exception as exc:
        LOGGER.warning("Aria2 enqueue shared link tracking skipped (error=%s)", type(exc).__name__)


def map_worker_task_status(raw_status: str) -> str:
    st = str(raw_status or "").strip().lower()
    if st in {"complete", "completed", "succeeded"}:
        return "complete"
    if st in {"error", "failed", "conflict", "removed"}:
        return "failed"
    if st in {"cancelled", "canceled"}:
        return "cancelled"
    if st in {"active", "running", "downloading", "dispatched"}:
        return "running"
    if st in {"waiting", "queued", "paused", "held", "resolving", "refreshing"}:
        return "queued"
    return "pending"


def _unique_by_name(rows: list[dict[str, Any]], key: str = "file_name") -> dict[str, dict[str, Any]]:
    counts = Counter(str(r.get(key) or "").strip() for r in rows if str(r.get(key) or "").strip())
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = str(row.get(key) or "").strip()
        if name and counts[name] == 1:
            out[name] = row
    return out


def sync_shared_link_statuses(
    store: SqliteSharedLinkStore,
    link_id: str,
    *,
    fetch_pikpak_tasks: Callable[[str, str | None], dict[str, Any]] | None = None,
    fetch_aria2_tasks: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Refresh per-file statuses in shared_link_files from live worker task lists."""
    detail = store.get_link(link_id)
    if detail is None:
        return None
    files = [f for f in (detail.get("files") or []) if f.get("kind") != "folder"]
    if not files:
        return detail
    manifest_name_counts = Counter(
        str(f.get("file_name") or "").strip() for f in files if str(f.get("file_name") or "").strip()
    )

    provider = str(detail["provider"])
    workers: set[str] = set()
    if detail.get("last_worker"):
        workers.add(str(detail["last_worker"]))
    for f in files:
        if f.get("worker"):
            workers.add(str(f["worker"]))
    if not workers:
        return detail

    updates: list[dict[str, Any]] = []
    if provider in CLOUD_PROVIDERS and fetch_pikpak_tasks is not None:
        for worker in workers:
            batch_ids: list[str] = []
            seen_batches: set[str] = set()
            last_bid = str(detail.get("last_batch_id") or "").strip()
            if last_bid:
                batch_ids.append(last_bid)
                seen_batches.add(last_bid)
            for f in files:
                if f.get("status") in {"queued", "running"}:
                    bid = str(f.get("batch_id") or "").strip()
                    if bid and bid not in seen_batches:
                        batch_ids.append(bid)
                        seen_batches.add(bid)
            queries: list[str | None] = batch_ids if batch_ids else [None]

            all_tasks: list[dict[str, Any]] = []
            by_batch_file: dict[tuple[str, str], dict[str, Any]] = {}
            by_file_id: dict[str, dict[str, Any]] = {}
            for bid in queries:
                try:
                    res = fetch_pikpak_tasks(worker, bid)
                except Exception:
                    continue
                tasks = res.get("items") if isinstance(res, dict) else []
                for task in tasks or []:
                    if not isinstance(task, dict):
                        continue
                    all_tasks.append(task)
                    t_bid = str(task.get("batch_id") or bid or "").strip()
                    fid = str(task.get("file_id") or "").strip()
                    if t_bid and fid:
                        by_batch_file[(t_bid, fid)] = task
                    if fid and fid not in by_file_id:
                        by_file_id[fid] = task
            by_unique_name = _unique_by_name(all_tasks, "file_name")
            for f in files:
                f_bid = str(f.get("batch_id") or "").strip()
                match = (
                    (by_batch_file.get((f_bid, f["file_key"])) if f_bid else None)
                    or by_file_id.get(f["file_key"])
                    or (
                        by_unique_name.get(f["file_name"])
                        if manifest_name_counts[f["file_name"]] == 1
                        else None
                    )
                )
                if not match:
                    continue
                raw_sz = match.get("total_length") or match.get("expected_size")
                updates.append(
                    {
                        "file_key": f["file_key"],
                        "status": map_worker_task_status(str(match.get("status") or "")),
                        "worker": worker,
                        "batch_id": str(match.get("batch_id") or f.get("batch_id") or ""),
                        "task_ref": str(match.get("task_key") or f.get("task_ref") or ""),
                        "size_bytes": raw_sz,
                        "error_message": sanitize_error_message(
                            match.get("reason_message") or match.get("reason_code") or ""
                        ),
                    }
                )
    elif provider in ARIA2_FOLDER_PROVIDERS and fetch_aria2_tasks is not None:
        for worker in workers:
            try:
                res = fetch_aria2_tasks(worker)
            except Exception:
                continue
            tasks = [t for t in (res.get("items") if isinstance(res, dict) else []) if isinstance(t, dict)]
            by_gid: dict[str, dict[str, Any]] = {}
            by_item: dict[str, dict[str, Any]] = {}
            for task in tasks:
                gid = str(task.get("gid") or "").strip()
                iid = str(task.get("item_id") or "").strip()
                if gid:
                    by_gid[gid] = task
                if iid:
                    by_item[iid] = task
            by_unique_name = _unique_by_name(tasks, "file_name")
            for f in files:
                match = (
                    (by_gid.get(f["task_ref"]) if f.get("task_ref") else None)
                    or by_item.get(f["file_key"])
                    or (
                        by_unique_name.get(f["file_name"])
                        if manifest_name_counts[f["file_name"]] == 1
                        else None
                    )
                )
                if not match:
                    continue
                raw_sz = match.get("expected_size") or match.get("total_length")
                updates.append(
                    {
                        "file_key": f["file_key"],
                        "status": map_worker_task_status(str(match.get("status") or "")),
                        "worker": worker,
                        "task_ref": str(match.get("gid") or f.get("task_ref") or ""),
                        "size_bytes": raw_sz,
                        "error_message": sanitize_error_message(
                            match.get("reason_message") or match.get("reason_code") or ""
                        ),
                    }
                )

    if updates:
        store.update_file_statuses(link_id, updates)
    return store.get_link(link_id)
