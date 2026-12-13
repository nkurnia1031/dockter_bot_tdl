from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_UNIX_TIME = 9_223_372_036_854_775_807


def parse_date_range_to_unix(
    date_from: str | None,
    date_to: str | None,
) -> tuple[int, int]:
    """Convert optional YYYY-MM-DD bounds into inclusive UTC unix timestamps."""
    start_ts = 0
    end_ts = _MAX_UNIX_TIME
    start_dt: datetime | None = None
    end_dt: datetime | None = None

    raw_from = str(date_from or "").strip()
    if raw_from:
        if not _DATE_RE.fullmatch(raw_from):
            raise ValueError("Format tanggal mulai harus YYYY-MM-DD.")
        try:
            start_dt = datetime.strptime(raw_from, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError as exc:
            raise ValueError("Tanggal mulai tidak valid.") from exc
        start_ts = int(start_dt.timestamp())

    raw_to = str(date_to or "").strip()
    if raw_to:
        if not _DATE_RE.fullmatch(raw_to):
            raise ValueError("Format tanggal akhir harus YYYY-MM-DD.")
        try:
            end_dt = datetime.strptime(raw_to, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=timezone.utc
            )
        except ValueError as exc:
            raise ValueError("Tanggal akhir tidak valid.") from exc
        end_ts = int(end_dt.timestamp())

    if start_dt is not None and end_dt is not None and start_ts > end_ts:
        raise ValueError("Tanggal mulai tidak boleh lebih besar dari tanggal akhir.")

    return start_ts, end_ts


def sanitize_label_prefix(label: str, fallback: str = "Export") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(label or "").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")
    return (cleaned[:48] or fallback)


def sanitize_caption_slug(text: str, max_len: int = 48) -> str:
    """Turn the first non-empty line of a caption into a safe filename slug."""
    first_line = ""
    for line in str(text or "").splitlines():
        candidate = line.strip()
        if candidate:
            first_line = candidate
            break
    if not first_line:
        return ""
    # Strip URLs and unsafe filename characters
    no_urls = re.sub(r"https?://\S+", "", first_line, flags=re.IGNORECASE)
    slug = re.sub(r"[^A-Za-z0-9]+", "_", no_urls).strip("_")
    slug = re.sub(r"_+", "_", slug)
    return slug[:max_len].strip("_")


def build_post_artifact_filename(
    label: str,
    post_id: int,
    caption: str,
    *,
    suffix: str = "",
    fallback_label: str = "Channel",
) -> str:
    explicit_prefix = sanitize_label_prefix(label, fallback="")
    slug = sanitize_caption_slug(caption)
    clean_suffix = re.sub(r"[^A-Za-z0-9_-]+", "", str(suffix or ""))
    if explicit_prefix:
        parts = [explicit_prefix, str(int(post_id))]
        if slug:
            parts.append(slug)
    elif slug:
        parts = [slug, str(int(post_id))]
    else:
        parts = [sanitize_label_prefix(fallback_label, fallback="Channel"), str(int(post_id))]
    stem = "_".join(parts) + clean_suffix
    return f"{stem}.json"


def build_date_artifact_filename(label: str, date_str: str) -> str:
    prefix = sanitize_label_prefix(label, fallback="Export")
    return f"{prefix}_{date_str}.json"


def _extract_raw_media_size(raw_obj: Any) -> int | None:
    if not isinstance(raw_obj, dict):
        return None
    media = raw_obj.get("Media")
    if not isinstance(media, dict):
        return None
    doc = media.get("Document")
    if isinstance(doc, dict):
        size = doc.get("Size")
        if isinstance(size, int) and size > 0:
            return size
    photo = media.get("Photo")
    if isinstance(photo, dict):
        sizes = photo.get("Sizes")
        if isinstance(sizes, list):
            best = 0
            for item in sizes:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("Size"), int) and item["Size"] > best:
                    best = item["Size"]
                elif isinstance(item.get("Sizes"), list):
                    for s in item["Sizes"]:
                        if isinstance(s, int) and s > best:
                            best = s
            if best > 0:
                return best
    return None


def extract_exact_media_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Preserve exact media size and timestamp from raw MTProto payload and strip 'raw'."""
    raw_obj = msg.get("raw")
    cleaned = {k: v for k, v in msg.items() if k != "raw"}
    if not cleaned.get("size"):
        exact = _extract_raw_media_size(raw_obj)
        if exact is not None:
            cleaned["size"] = exact
    existing_date = cleaned.get("date")
    has_valid_date = (
        isinstance(existing_date, (int, float))
        and not isinstance(existing_date, bool)
        and existing_date > 0
    )
    if not has_valid_date and isinstance(raw_obj, dict):
        raw_date = raw_obj.get("Date")
        if (
            isinstance(raw_date, (int, float))
            and not isinstance(raw_date, bool)
            and raw_date > 0
        ):
            cleaned["date"] = int(raw_date)
    return cleaned


def is_media_message(msg: dict[str, Any]) -> bool:
    if not isinstance(msg, dict):
        return False
    return bool(msg.get("file") or msg.get("media") or (isinstance(msg.get("size"), int) and msg["size"] > 0))


def split_messages_by_date(
    messages: list[dict[str, Any]],
    *,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Group media messages by UTC date YYYY-MM-DD, skipping empty dates."""
    start_ts, end_ts = parse_date_range_to_unix(date_from, date_to)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for raw_msg in messages:
        if not isinstance(raw_msg, dict):
            continue
        cleaned = extract_exact_media_message(raw_msg)
        if not is_media_message(cleaned):
            continue
        ts = cleaned.get("date")
        if (
            not isinstance(ts, (int, float))
            or isinstance(ts, bool)
            or ts < start_ts
            or ts > end_ts
        ):
            continue
        date_str = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
        grouped.setdefault(date_str, []).append(cleaned)
    return {
        day: sorted(items, key=lambda item: int(item.get("id") or 0))
        for day, items in sorted(grouped.items())
        if items
    }


def write_tdl_export_json(
    path: Path,
    chat_id: int,
    messages: list[dict[str, Any]],
    *,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Atomically write a tdl-compatible export JSON file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"id": int(chat_id), "messages": messages}
    if extra:
        payload.update(extra)
    fd, tmp_name = tempfile.mkstemp(prefix=".adv-export.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target
