"""Storage cross-endpoint transfer planner, route preview, and retry builder.

Supports Copy and Move across three Storage endpoint kinds:
- ``rclone``: configured rclone/bclone cloud remote paths (secrets never exposed)
- ``workspace``: worker-local ``/workspace/...`` folders pinned to owning worker
- ``telegram``: Telegram Storage catalog folders backed by TDL
"""

from __future__ import annotations

import posixpath
import re
from pathlib import Path, PurePosixPath
from typing import Any

from tme3bot.domain.models import DomainError

TRANSFER_STAGING_DIRNAME = ".tme3bot_transfer_staging"
_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def validate_telegram_transfer_source(plan: dict[str, Any]) -> None:
    """Restrict Telegram source operations to exact-file copies."""
    source = plan.get("source")
    if not isinstance(source, dict) or str(source.get("kind") or "").lower() != "telegram":
        return
    mode = str(plan.get("mode") or "copy").lower()
    if mode in {"move", "sync"}:
        raise DomainError(
            "TELEGRAM_SOURCE_MODE_UNSUPPORTED",
            "Telegram sebagai sumber hanya mendukung Copy; Move dan Sync memerlukan penghapusan yang tidak aman atau inventori sumber lengkap.",
            status_code=422,
        )
    items = plan.get("items")
    if isinstance(items, list) and any(
        isinstance(item, dict) and item.get("is_dir") for item in items
    ):
        raise DomainError(
            "TELEGRAM_SOURCE_FOLDER_UNSUPPORTED",
            "Transfer folder sumber Telegram belum dapat memastikan seluruh pesan terbaca. Pilih file saja.",
            status_code=422,
        )

# Backends known to support server-side copy within the same remote.
SERVER_SIDE_COPY_BACKENDS = frozenset(
    {
        "azureblob",
        "azurefiles",
        "b2",
        "box",
        "drive",
        "dropbox",
        "gcs",
        "gofile",
        "jottacloud",
        "kdrive",
        "koofr",
        "mailru",
        "onedrive",
        "pcloud",
        "pikpak",
        "s3",
        "seafile",
        "sftp",
        "storj",
        "swift",
        "terabox",
        "webdav",
        "yandex",
    }
)

# Backends that can attempt --server-side-across-configs between two distinct
# remotes of the same backend type. Note: terabox (bclone) only supports
# server-side copy within the exact same remote (src.Fs().Name() == f.Name()).
SERVER_SIDE_ACROSS_CONFIGS_BACKENDS = frozenset(
    {
        "azureblob",
        "b2",
        "box",
        "drive",
        "dropbox",
        "gcs",
        "onedrive",
        "pcloud",
        "pikpak",
        "s3",
        "swift",
    }
)


def normalize_relative_path(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text == "/":
        return ""
    parts = [part for part in text.split("/") if part and part != "."]
    if any(part == ".." for part in parts):
        raise DomainError(
            "STORAGE_TRANSFER_PATH_INVALID",
            "Path tidak boleh mengandung '..'.",
            status_code=422,
        )
    return "/".join(parts)


def normalize_workspace_path(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return "/workspace"
    if not text.startswith("/"):
        text = "/workspace/" + text
    normalized = posixpath.normpath(text)
    if normalized != "/workspace" and not normalized.startswith("/workspace/"):
        raise DomainError(
            "STORAGE_TRANSFER_PATH_INVALID",
            "Path Workspace harus berada di dalam /workspace.",
            status_code=422,
        )
    parts = [part for part in normalized.split("/") if part]
    if len(parts) >= 2 and parts[1] in {"tme3bot", TRANSFER_STAGING_DIRNAME}:
        raise DomainError(
            "STORAGE_TRANSFER_PATH_INVALID",
            "Folder sistem Workspace tidak dapat dipilih untuk transfer.",
            status_code=422,
        )
    return normalized


def _normalize_remote_name(raw: str | None) -> str:
    name = str(raw or "").strip().rstrip(":")
    if not _REMOTE_NAME_RE.fullmatch(name):
        raise DomainError(
            "STORAGE_TRANSFER_ENDPOINT_INVALID",
            "Nama remote rclone tidak valid.",
            status_code=422,
        )
    return name


def _normalize_endpoint(
    raw: dict[str, Any] | None,
    *,
    role: str,
    remote_types: dict[str, str],
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise DomainError(
            "STORAGE_TRANSFER_ENDPOINT_INVALID",
            f"Endpoint {role} wajib diisi.",
            status_code=422,
        )
    kind = str(raw.get("kind") or "").strip().lower()
    if kind == "rclone":
        remote = _normalize_remote_name(raw.get("remote"))
        if remote not in remote_types:
            raise DomainError(
                "STORAGE_TRANSFER_REMOTE_NOT_FOUND",
                f"Remote rclone '{remote}' tidak ditemukan.",
                status_code=422,
            )
        provider = str(remote_types.get(remote) or raw.get("provider") or "").strip().lower()
        path = normalize_relative_path(raw.get("path"))
        return {
            "kind": "rclone",
            "remote": remote,
            "provider": provider,
            "path": path,
            "label": f"{remote}:/{path}" if path else f"{remote}:/",
        }
    if kind == "workspace":
        worker = str(raw.get("worker") or "").strip()
        if not worker:
            raise DomainError(
                "STORAGE_TRANSFER_WORKER_REQUIRED",
                f"Endpoint Workspace ({role}) wajib menyertakan nama worker pemilik.",
                status_code=422,
            )
        path = normalize_workspace_path(raw.get("path"))
        return {
            "kind": "workspace",
            "worker": worker,
            "path": path,
            "label": f"{worker}:{path}",
        }
    if kind == "telegram":
        folder_id = raw.get("folder_id")
        if folder_id in ("", None):
            clean_folder_id: int | None = None
        else:
            try:
                clean_folder_id = int(folder_id)
            except (TypeError, ValueError) as exc:
                raise DomainError(
                    "STORAGE_TRANSFER_ENDPOINT_INVALID",
                    "folder_id Telegram Storage harus berupa angka.",
                    status_code=422,
                ) from exc
        folder_path = normalize_relative_path(raw.get("folder_path") or raw.get("path"))
        return {
            "kind": "telegram",
            "folder_id": clean_folder_id,
            "folder_path": folder_path,
            "label": f"Telegram:/{folder_path}" if folder_path else "Telegram:/",
        }
    raise DomainError(
        "STORAGE_TRANSFER_ENDPOINT_INVALID",
        f"Jenis endpoint {role} tidak didukung: {kind or '(kosong)'}.",
        status_code=422,
    )


def _normalize_source_items(
    raw_items: Any,
    source_endpoint: dict[str, Any],
) -> list[dict[str, Any]]:
    if not isinstance(raw_items, list) or not raw_items:
        raise DomainError(
            "STORAGE_TRANSFER_ITEMS_REQUIRED",
            "Pilih minimal satu file atau folder sumber.",
            status_code=422,
        )
    normalized: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise DomainError(
                "STORAGE_TRANSFER_ITEMS_INVALID",
                f"Item sumber #{index + 1} tidak valid.",
                status_code=422,
            )
        is_dir = bool(raw.get("is_dir"))
        size_val = raw.get("size")
        size = int(size_val) if isinstance(size_val, (int, float)) and size_val >= 0 else 0
        if source_endpoint["kind"] == "workspace":
            item_path = normalize_workspace_path(raw.get("path"))
            name = str(raw.get("name") or PurePosixPath(item_path).name).strip()
            if not name or item_path == "/workspace":
                raise DomainError(
                    "STORAGE_TRANSFER_PATH_INVALID",
                    "Root /workspace tidak dapat dipilih langsung sebagai item sumber.",
                    status_code=422,
                )
            key = f"ws:{item_path}"
            entry: dict[str, Any] = {
                "path": item_path,
                "name": name,
                "is_dir": is_dir,
                "size": size,
            }
        elif source_endpoint["kind"] == "rclone":
            item_path = normalize_relative_path(raw.get("path"))
            if not item_path:
                raise DomainError(
                    "STORAGE_TRANSFER_PATH_INVALID",
                    "Root remote tidak dapat dipilih langsung sebagai item sumber.",
                    status_code=422,
                )
            name = str(raw.get("name") or PurePosixPath(item_path).name).strip()
            key = f"rc:{item_path}"
            entry = {
                "path": item_path,
                "name": name,
                "is_dir": is_dir,
                "size": size,
            }
            if raw.get("id"):
                entry["id"] = str(raw["id"])
        else:
            # Telegram Storage source item (catalog item or folder)
            item_id = raw.get("item_id")
            folder_id = raw.get("folder_id")
            folder_path = normalize_relative_path(raw.get("folder_path"))
            name = str(raw.get("display_name") or raw.get("name") or "").strip()
            if not is_dir and item_id is None:
                raise DomainError(
                    "STORAGE_TRANSFER_ITEMS_INVALID",
                    "Item file Telegram Storage wajib menyertakan item_id.",
                    status_code=422,
                )
            if is_dir and folder_id is None and not folder_path:
                raise DomainError(
                    "STORAGE_TRANSFER_ITEMS_INVALID",
                    "Folder Telegram Storage wajib menyertakan folder_id atau folder_path.",
                    status_code=422,
                )
            if not name:
                name = PurePosixPath(folder_path).name if folder_path else f"item-{item_id or folder_id}"
            rel_path = f"{folder_path}/{name}" if folder_path and not is_dir else (folder_path or name)
            key = f"tg:{'dir' if is_dir else 'file'}:{folder_id if is_dir else item_id}:{rel_path}"
            try:
                clean_item_id = int(item_id) if item_id is not None else None
                clean_folder_id = int(folder_id) if folder_id is not None else None
                clean_msg_id = int(raw["message_id"]) if raw.get("message_id") is not None else None
            except (TypeError, ValueError) as exc:
                raise DomainError(
                    "STORAGE_TRANSFER_ITEMS_INVALID",
                    "ID item/folder/pesan Telegram Storage harus berupa angka.",
                    status_code=422,
                ) from exc
            entry = {
                "path": rel_path,
                "name": name,
                "display_name": name,
                "is_dir": is_dir,
                "size": size,
                "size_known": (
                    raw.get("size_known")
                    if isinstance(raw.get("size_known"), bool)
                    else isinstance(size_val, (int, float))
                    and not isinstance(size_val, bool)
                    and size_val > 0
                ),
                "item_id": clean_item_id,
                "folder_id": clean_folder_id,
                "folder_path": folder_path,
                "keywords": str(raw.get("keywords") or "").strip(),
            }
            if clean_msg_id is not None:
                entry["message_id"] = clean_msg_id
            if raw.get("chat_id") is not None:
                entry["chat_id"] = str(raw["chat_id"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        normalized.append(entry)
    return normalized


def _paths_overlap_same_endpoint(
    source_endpoint: dict[str, Any],
    source_items: list[dict[str, Any]],
    dest_endpoint: dict[str, Any],
) -> str | None:
    """Return an Indonesian error message if source & destination overlap on the same endpoint."""
    if source_endpoint["kind"] != dest_endpoint["kind"]:
        return None
    kind = source_endpoint["kind"]
    if kind == "rclone":
        if source_endpoint["remote"] != dest_endpoint["remote"]:
            return None
        dst_path = dest_endpoint["path"]
        for item in source_items:
            src_path = item["path"]
            if item["is_dir"]:
                if dst_path == src_path or dst_path.startswith(src_path + "/"):
                    return (
                        f"Tujuan '{dst_path or '/'}' tumpang tindih atau berada di dalam "
                        f"folder sumber '{src_path}' pada remote yang sama."
                    )
                src_parent = posixpath.dirname(src_path)
                if src_parent == ".":
                    src_parent = ""
                if dst_path == src_parent:
                    return (
                        f"Tujuan '{dst_path or '/'}' sama dengan folder induk sumber '{src_path}' "
                        f"pada remote yang sama."
                    )
            else:
                src_parent = posixpath.dirname(src_path)
                if src_parent == ".":
                    src_parent = ""
                if dst_path == src_parent:
                    return (
                        f"Tujuan '{dst_path or '/'}' identik dengan lokasi asal file '{src_path}' "
                        f"pada remote yang sama."
                    )
        return None

    if kind == "workspace":
        if source_endpoint["worker"] != dest_endpoint["worker"]:
            return None
        dst_path = dest_endpoint["path"]
        for item in source_items:
            src_path = item["path"]
            if item["is_dir"]:
                if dst_path == src_path or dst_path.startswith(src_path + "/"):
                    return (
                        f"Tujuan '{dst_path}' tumpang tindih atau berada di dalam "
                        f"folder sumber '{src_path}' pada worker yang sama."
                    )
                src_parent = posixpath.dirname(src_path)
                if dst_path == src_parent:
                    return (
                        f"Tujuan '{dst_path}' sama dengan folder induk sumber '{src_path}' "
                        f"pada worker yang sama."
                    )
            else:
                src_parent = posixpath.dirname(src_path)
                if dst_path == src_parent:
                    return (
                        f"Tujuan '{dst_path}' identik dengan lokasi asal file '{src_path}' "
                        f"pada worker yang sama."
                    )
        return None

    if kind == "telegram":
        dst_folder_path = dest_endpoint["folder_path"]
        dst_folder_id = dest_endpoint.get("folder_id")
        for item in source_items:
            src_folder_path = item.get("folder_path") or ""
            if item["is_dir"]:
                if dst_folder_id is not None and item.get("folder_id") == dst_folder_id:
                    return "Folder tujuan Telegram Storage sama dengan folder sumber."
                if src_folder_path and (
                    dst_folder_path == src_folder_path
                    or dst_folder_path.startswith(src_folder_path + "/")
                ):
                    return (
                        f"Folder tujuan Telegram '/{dst_folder_path}' tumpang tindih dengan "
                        f"folder sumber '/{src_folder_path}'."
                    )
            else:
                if dst_folder_id is not None and item.get("folder_id") == dst_folder_id:
                    return f"Folder tujuan Telegram identik dengan lokasi file '{item['name']}'."
                if dst_folder_path == src_folder_path and dst_folder_id is None and item.get("folder_id") is None:
                    return f"Folder tujuan Telegram identik dengan lokasi file '{item['name']}'."
        return None
    return None


def _plan_destination_route(
    source_endpoint: dict[str, Any],
    dest_endpoint: dict[str, Any],
    *,
    relay_worker: str,
    mode: str,
) -> dict[str, Any]:
    src_kind = source_endpoint["kind"]
    dst_kind = dest_endpoint["kind"]

    if src_kind == "rclone" and dst_kind == "rclone":
        src_remote = source_endpoint["remote"]
        dst_remote = dest_endpoint["remote"]
        src_provider = source_endpoint.get("provider") or ""
        dst_provider = dest_endpoint.get("provider") or ""
        if src_remote == dst_remote and src_provider in SERVER_SIDE_COPY_BACKENDS:
            if mode == "move":
                note = "Salin langsung di server provider; untuk Move, sumber hanya dihapus setelah semua tujuan selesai."
            elif mode == "sync":
                note = "Sinkronisasi langsung di server provider; file beda ukuran ditimpa dan file ekstra di folder tujuan dihapus hanya setelah seluruh salinan sukses."
            else:
                note = "Salin langsung di server provider tanpa melewati jaringan worker."
            return {
                "method": "provider_side",
                "server_side_across_configs": False,
                "relay_worker": relay_worker,
                "label": f"Langsung di provider ({src_provider or src_remote})",
                "note": note,
            }
        if (
            src_remote != dst_remote
            and src_provider
            and src_provider == dst_provider
            and src_provider in SERVER_SIDE_ACROSS_CONFIGS_BACKENDS
        ):
            note = (
                f"Mencoba salin langsung antar-konfigurasi {src_provider}; "
                f"jika ditolak tanpa menyalin, fallback ke relay {relay_worker}."
            )
            return {
                "method": "provider_side",
                "server_side_across_configs": True,
                "relay_worker": relay_worker,
                "label": f"Langsung di provider ({src_provider}, lintas config)",
                "note": note,
            }
        return {
            "method": "worker_relay",
            "server_side_across_configs": False,
            "relay_worker": relay_worker,
            "label": f"Relay via {relay_worker}",
            "note": (
                f"Provider berbeda ({src_provider or src_remote} → {dst_provider or dst_remote}) "
                f"atau tidak mendukung salin lintas konfigurasi; data mengalir lewat {relay_worker}."
            ),
        }

    if src_kind == "workspace" or dst_kind == "workspace":
        return {
            "method": "worker_relay",
            "server_side_across_configs": False,
            "relay_worker": relay_worker,
            "label": f"Worker pemilik ({relay_worker})",
            "note": f"Dieksekusi langsung di worker pemilik Workspace ({relay_worker}) tanpa staging antar-worker.",
        }

    # Telegram <-> Cloud or Telegram <-> Telegram
    return {
        "method": "worker_relay",
        "server_side_across_configs": False,
        "relay_worker": relay_worker,
        "label": f"Relay TDL via {relay_worker}",
        "note": f"Menggunakan TDL dan staging privat per-job pada Workspace {relay_worker}.",
    }


def plan_storage_transfer(
    raw_request: dict[str, Any],
    *,
    remote_types: dict[str, str],
    available_workers: list[str],
    default_worker: str,
) -> dict[str, Any]:
    """Validate a transfer request and produce a route plan + canonical job payload."""
    if not isinstance(raw_request, dict):
        raise DomainError(
            "STORAGE_TRANSFER_REQUEST_INVALID",
            "Payload permintaan transfer tidak valid.",
            status_code=422,
        )
    mode = str(raw_request.get("mode") or "copy").strip().lower()
    if mode not in {"copy", "move", "sync"}:
        raise DomainError(
            "STORAGE_TRANSFER_MODE_INVALID",
            "Mode transfer harus 'copy', 'move', atau 'sync'.",
            status_code=422,
        )

    source_endpoint = _normalize_endpoint(
        raw_request.get("source"),
        role="sumber",
        remote_types=remote_types,
    )
    source_items = _normalize_source_items(raw_request.get("items"), source_endpoint)

    raw_destinations = raw_request.get("destinations")
    if not isinstance(raw_destinations, list) or not raw_destinations:
        if isinstance(raw_request.get("destination"), dict):
            raw_destinations = [raw_request["destination"]]
        else:
            raise DomainError(
                "STORAGE_TRANSFER_DESTINATIONS_REQUIRED",
                "Pilih minimal satu folder tujuan.",
                status_code=422,
            )

    destinations: list[dict[str, Any]] = []
    seen_dest_keys: set[str] = set()
    for idx, raw_dest in enumerate(raw_destinations):
        dest = _normalize_endpoint(raw_dest, role=f"tujuan #{idx + 1}", remote_types=remote_types)
        dest_key = (
            f"rclone:{dest['remote']}:{dest['path']}"
            if dest["kind"] == "rclone"
            else f"workspace:{dest['worker']}:{dest['path']}"
            if dest["kind"] == "workspace"
            else f"telegram:{dest.get('folder_id')}:{dest['folder_path']}"
        )
        if dest_key in seen_dest_keys:
            continue
        seen_dest_keys.add(dest_key)
        overlap_err = _paths_overlap_same_endpoint(source_endpoint, source_items, dest)
        if overlap_err:
            raise DomainError("STORAGE_TRANSFER_OVERLAP", overlap_err, status_code=422)
        dest["destination_id"] = f"dest-{len(destinations) + 1}"
        destinations.append(dest)

    # Enforce Workspace worker pinning (no worker-to-worker staging)
    workspace_workers: list[str] = []
    if source_endpoint["kind"] == "workspace":
        workspace_workers.append(source_endpoint["worker"])
    for dest in destinations:
        if dest["kind"] == "workspace":
            workspace_workers.append(dest["worker"])
    unique_ws_workers = list(dict.fromkeys(workspace_workers))
    if len(unique_ws_workers) > 1:
        raise DomainError(
            "STORAGE_TRANSFER_MULTI_WORKSPACE_WORKER",
            "Transfer tidak mendukung dua Workspace dari worker berbeda dalam satu job "
            f"({', '.join(unique_ws_workers)}).",
            status_code=422,
        )

    requested_worker = str(raw_request.get("worker") or "").strip()
    worker_pinned = bool(unique_ws_workers)
    if worker_pinned:
        pinned_worker = unique_ws_workers[0]
        if requested_worker and requested_worker != pinned_worker:
            raise DomainError(
                "STORAGE_TRANSFER_WORKER_PINNED",
                f"Endpoint Workspace mengunci eksekusi ke worker pemilik '{pinned_worker}', "
                f"tidak dapat dialihkan ke '{requested_worker}'.",
                status_code=422,
            )
        resolved_worker = pinned_worker
    else:
        resolved_worker = requested_worker or default_worker
        if not resolved_worker and available_workers:
            resolved_worker = available_workers[0]
        if not resolved_worker:
            raise DomainError(
                "STORAGE_TRANSFER_WORKER_UNAVAILABLE",
                "Tidak ada worker aktif yang tersedia untuk menjalankan transfer.",
                status_code=409,
            )

    if available_workers and resolved_worker not in available_workers:
        raise DomainError(
            "STORAGE_TRANSFER_WORKER_UNAVAILABLE",
            f"Worker '{resolved_worker}' tidak terdaftar atau sedang nonaktif.",
            status_code=409,
        )

    routes: list[dict[str, Any]] = []
    for dest in destinations:
        route_info = _plan_destination_route(
            source_endpoint,
            dest,
            relay_worker=resolved_worker,
            mode=mode,
        )
        routes.append(
            {
                "destination_id": dest["destination_id"],
                "destination": dest,
                **route_info,
            }
        )

    return {
        "mode": mode,
        "worker": resolved_worker,
        "worker_pinned": worker_pinned,
        "source": source_endpoint,
        "items": source_items,
        "destinations": destinations,
        "routes": routes,
    }


def build_storage_transfer_retry_payload(
    prior_job_id: str,
    prior_payload: dict[str, Any],
    prior_result: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build an idempotent retry payload targeting only unfinished legs or failed cleanups."""
    result = prior_result.get("value") if isinstance(prior_result, dict) and isinstance(prior_result.get("value"), dict) else prior_result
    if not isinstance(result, dict):
        raise DomainError(
            "STORAGE_TRANSFER_NOT_RETRYABLE",
            "Job transfer belum memiliki ringkasan hasil untuk diulang.",
            status_code=409,
        )
    legs = result.get("legs") or []
    cleanups = result.get("source_cleanup") or []
    if not isinstance(legs, list):
        legs = []
    if not isinstance(cleanups, list):
        cleanups = []

    completed_leg_keys: list[str] = []
    unfinished_legs: list[dict[str, Any]] = []
    ambiguous_legs: list[dict[str, Any]] = []
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        status = str(leg.get("status") or "").lower()
        leg_key = str(leg.get("leg_key") or "")
        if status in {"succeeded", "skipped_duplicate"}:
            if leg_key:
                completed_leg_keys.append(leg_key)
        elif status == "ambiguous":
            ambiguous_legs.append(leg)
        else:
            unfinished_legs.append(leg)

    if ambiguous_legs:
        raise DomainError(
            "STORAGE_TRANSFER_AMBIGUOUS_RECONCILE_REQUIRED",
            "Sebagian tujuan masih berstatus ambigu dan harus direkonsiliasi terlebih dahulu sebelum retry.",
            status_code=409,
        )

    completed_cleanup_keys = [
        str(item.get("source_key") or "")
        for item in cleanups
        if isinstance(item, dict) and str(item.get("status") or "").lower() == "deleted" and str(item.get("source_key") or "")
    ]
    failed_cleanups = [
        item for item in cleanups
        if isinstance(item, dict)
        and str(item.get("status") or "").lower() in {"failed", "pending"}
        and "SOURCE_CHANGED" not in str(item.get("error") or "")
    ]
    expected_ws_identities = {
        str(item["source_key"]): dict(item["workspace_identity"])
        for item in cleanups
        if isinstance(item, dict)
        and str(item.get("source_key") or "")
        and isinstance(item.get("workspace_identity"), dict)
    }
    sync_pruned = list(result.get("sync_pruned") or [])
    failed_sync_prunes = [
        item for item in sync_pruned
        if isinstance(item, dict)
        and str(item.get("status") or "").lower() == "failed"
    ]
    if not unfinished_legs and not failed_cleanups and not failed_sync_prunes:
        raise DomainError(
            "STORAGE_TRANSFER_NOTHING_TO_RETRY",
            "Semua leg tujuan dan pembersihan sumber sudah selesai atau memerlukan peninjauan manual.",
            status_code=409,
        )

    retry_payload = dict(prior_payload)
    retry_payload["retry_of_job_id"] = prior_job_id
    retry_payload["completed_leg_keys"] = sorted(set(completed_leg_keys))
    retry_payload["completed_cleanup_keys"] = sorted(set(completed_cleanup_keys))
    if expected_ws_identities:
        retry_payload["expected_workspace_identities"] = expected_ws_identities
    retry_payload["cleanup_only_files"] = [
        str(item.get("source_key") or "")
        for item in failed_cleanups
        if str(item.get("source_key") or "")
    ]
    return retry_payload


def collision_free_filename(
    filename: str,
    existing_names: set[str],
) -> str:
    """Return a unique filename with a numeric suffix preserving extension."""
    if filename not in existing_names:
        return filename
    path_obj = Path(filename)
    # Preserve common double extensions like .tar.gz
    lower = filename.lower()
    if lower.endswith((".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")):
        suffix = "".join(path_obj.suffixes[-2:])
        stem = filename[: -len(suffix)]
    else:
        suffix = path_obj.suffix
        stem = filename[: -len(suffix)] if suffix else filename
    counter = 1
    while True:
        candidate = f"{stem} ({counter}){suffix}"
        if candidate not in existing_names:
            return candidate
        counter += 1
