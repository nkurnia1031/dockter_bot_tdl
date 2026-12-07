from __future__ import annotations

import base64
import binascii
import configparser
import hashlib
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tme3bot.version import is_valid_build_sha

_MAX_RCLONE_CONF_BYTES = 256 * 1024
_UPGRADE_REQUEST_FILE = ".worker-upgrade-request.json"
_UPGRADE_STATUS_FILE = ".worker-upgrade-status.json"
_UPGRADE_INSTALLED_MARKER = ".worker-updater-installed"


def _resolve_within(path: Path, root: Path) -> Path:
    resolved = Path(path).resolve()
    allowed = Path(root).resolve()
    try:
        resolved.relative_to(allowed)
    except ValueError as exc:
        raise ValueError("Path berada di luar direktori yang diizinkan.") from exc
    return resolved


def rclone_config_sha256(config_path: Path, *, config_root: Path) -> str:
    try:
        resolved = _resolve_within(config_path, config_root)
    except ValueError:
        return ""
    if not resolved.is_file():
        return ""
    try:
        return hashlib.sha256(resolved.read_bytes()).hexdigest()
    except OSError:
        return ""


def write_rclone_config(
    config_path: Path,
    *,
    config_root: Path,
    content_b64: str,
    expected_sha256: str,
) -> dict[str, Any]:
    resolved = _resolve_within(config_path, config_root)
    normalized_sha = str(expected_sha256 or "").strip().lower()
    if len(normalized_sha) != 64 or any(ch not in "0123456789abcdef" for ch in normalized_sha):
        raise ValueError("Checksum SHA256 rclone.conf tidak valid.")
    try:
        raw = base64.b64decode(str(content_b64 or "").encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise ValueError("Payload base64 rclone.conf tidak valid.") from exc
    if not raw or len(raw) > _MAX_RCLONE_CONF_BYTES:
        raise ValueError("Ukuran rclone.conf tidak valid.")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != normalized_sha:
        raise ValueError("Checksum SHA256 rclone.conf tidak cocok.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("rclone.conf harus berupa UTF-8.") from exc
    parser = configparser.RawConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        raise ValueError("Format INI rclone.conf tidak valid.") from exc

    resolved.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rclone.conf.", dir=str(resolved.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, resolved)
        os.chmod(resolved, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return {
        "ok": True,
        "sha256": actual_sha,
        "remotes_count": len(parser.sections()),
    }


def read_upgrade_agent_status(profile_root: Path) -> dict[str, Any]:
    root = Path(profile_root).resolve()
    installed = (root / _UPGRADE_INSTALLED_MARKER).is_file()
    pending_target_tag = ""
    req_path = root / _UPGRADE_REQUEST_FILE
    if req_path.is_file():
        try:
            req_data = json.loads(req_path.read_text(encoding="utf-8"))
            if isinstance(req_data, dict):
                pending_target_tag = str(req_data.get("target_tag") or "").strip().lower()
        except (OSError, ValueError):
            pass

    last_status = ""
    last_target_tag = ""
    updated_at = ""
    message = ""
    status_path = root / _UPGRADE_STATUS_FILE
    if status_path.is_file():
        try:
            status_data = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(status_data, dict):
                last_status = str(status_data.get("status") or "").strip()
                last_target_tag = str(status_data.get("target_tag") or "").strip().lower()
                updated_at = str(status_data.get("updated_at") or "").strip()
                message = str(status_data.get("message") or "").strip()[:300]
        except (OSError, ValueError):
            pass

    return {
        "installed": installed,
        "pending_target_tag": pending_target_tag,
        "last_status": last_status,
        "last_target_tag": last_target_tag,
        "updated_at": updated_at,
        "message": message,
    }


def queue_upgrade_request(
    profile_root: Path,
    *,
    target_tag: str,
    current_sha: str,
    active_jobs_count: int,
    force: bool = False,
) -> dict[str, Any]:
    normalized_tag = str(target_tag or "").strip().lower()
    if not is_valid_build_sha(normalized_tag):
        raise ValueError("Target tag upgrade harus berupa 12 karakter hex commit SHA.")
    if active_jobs_count > 0 and not force:
        raise RuntimeError(f"Worker sedang menjalankan {active_jobs_count} job aktif.")

    root = Path(profile_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "request_id": str(uuid.uuid4()),
        "target_tag": normalized_tag,
        "current_build_sha": str(current_sha or "").strip().lower(),
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }
    req_path = root / _UPGRADE_REQUEST_FILE
    fd, tmp_name = tempfile.mkstemp(prefix=".upgrade-req.", dir=str(root))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, req_path)
        os.chmod(req_path, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return payload
