"""Native decoder for unencrypted FileCentipede ``fileu:0`` URIs.

The FileCentipede browser extension emits ``fileu:0<base64(json)>`` strings
wrapping task metadata (``uri``/``url``, ``file_name``, ``user_agent``,
CRLF-separated ``headers``, and optional ``cookies``).  Decoding happens
entirely inside tme3bot so tasks route directly to local Aria2 without
forwarding to an external FileCentipede daemon.

Security invariant: raw ``fileu:0`` payloads, signed query strings, and
cookies must never appear in logs, error messages, preview responses, or
persisted SQLite rows.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


MAX_FILEU_RAW_BYTES = 64 * 1024
MAX_FILEU_JSON_BYTES = 48 * 1024
MAX_COOKIE_HEADER_BYTES = 16 * 1024
MAX_HEADER_VALUE_BYTES = 2048

_ALLOWED_HEADER_MAP = {
    "referer": "Referer",
    "user-agent": "User-Agent",
    "origin": "Origin",
    "accept": "Accept",
}
_ALLOWED_SCHEMES = frozenset({"http", "https", "ftp", "sftp"})
_FILEU_PREFIX_RE = re.compile(r"^fileu:", re.I)


class FileuLinkError(ValueError):
    """Safe, displayable ``fileu:`` decoding error (never includes secrets)."""


@dataclass(frozen=True)
class ParsedFileuTask:
    uri: str
    file_name: str
    headers: dict[str, str] = field(default_factory=dict)
    cookies: str = ""
    task_type: str = "task_add"


def is_fileu_uri(value: object) -> bool:
    return bool(_FILEU_PREFIX_RE.match(str(value or "").strip()))


def _clean_header_value(raw: object, *, max_len: int = MAX_HEADER_VALUE_BYTES) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    if not val or len(val) > max_len or any(ch in val for ch in ("\r", "\n", "\x00")):
        return ""
    return val


def _validate_origin_or_referer(raw: object) -> str:
    val = _clean_header_value(raw)
    if not val:
        return ""
    try:
        parsed = urlsplit(val)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    return val


def _validate_target_uri(value: object) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > 8192:
        raise FileuLinkError("URL tujuan di dalam fileu:0 tidak valid.")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise FileuLinkError("URL tujuan di dalam fileu:0 tidak valid.") from exc
    if (
        parsed.scheme.lower() not in _ALLOWED_SCHEMES
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise FileuLinkError("URL tujuan fileu:0 harus memakai HTTP, HTTPS, FTP, atau SFTP.")
    return raw


def _safe_file_name(raw_name: object, uri: str) -> str:
    candidate = ""
    if isinstance(raw_name, str) and raw_name.strip():
        candidate = unquote(raw_name.strip())
    if candidate:
        candidate = candidate.replace("\\", "/").rsplit("/", 1)[-1]
    if not candidate or candidate in {".", ".."}:
        candidate = unquote(Path(urlsplit(uri).path).name or "")
    candidate = " ".join(candidate.split())
    candidate = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", candidate).strip(" .")
    if candidate in {"", ".", ".."}:
        candidate = "download"
    return candidate[:240]


def _extract_headers_and_cookie(payload: dict[str, Any]) -> tuple[dict[str, str], str]:
    headers: dict[str, str] = {}
    header_cookie = ""

    raw_sources: list[Any] = []
    if "header" in payload and payload.get("header") is not None:
        raw_sources.append(payload.get("header"))
    if "headers" in payload and payload.get("headers") is not None:
        raw_sources.append(payload.get("headers"))

    def record_pair(raw_key: object, raw_val: object) -> None:
        nonlocal header_cookie
        key_lower = str(raw_key or "").strip().lower()
        if not key_lower:
            return
        if key_lower == "cookie":
            cleaned = _clean_header_value(raw_val, max_len=MAX_COOKIE_HEADER_BYTES)
            if cleaned:
                header_cookie = cleaned
            return
        canonical = _ALLOWED_HEADER_MAP.get(key_lower)
        if not canonical:
            # Extension captures extra browser headers (e.g. sec-ch-ua); ignore safely.
            return
        if canonical in {"Referer", "Origin"}:
            cleaned = _validate_origin_or_referer(raw_val)
        else:
            cleaned = _clean_header_value(raw_val)
        if cleaned:
            headers[canonical] = cleaned

    for source in raw_sources:
        if isinstance(source, dict):
            for k, v in source.items():
                record_pair(k, v)
        elif isinstance(source, str):
            for line in re.split(r"\r?\n", source):
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                record_pair(k, v)

    top_ua = _clean_header_value(payload.get("user_agent"))
    if top_ua and "User-Agent" not in headers:
        headers["User-Agent"] = top_ua

    top_referer = _validate_origin_or_referer(payload.get("referer") or payload.get("referrer"))
    if top_referer and "Referer" not in headers:
        headers["Referer"] = top_referer

    top_origin = _validate_origin_or_referer(payload.get("origin"))
    if top_origin and "Origin" not in headers:
        headers["Origin"] = top_origin

    top_cookie = _clean_header_value(payload.get("cookies") or payload.get("cookie"), max_len=MAX_COOKIE_HEADER_BYTES)
    cookies = top_cookie or header_cookie
    return headers, cookies


def _decode_base64_payload(encoded: str) -> bytes:
    cleaned = "".join(encoded.split())
    if not cleaned:
        raise FileuLinkError("Payload fileu:0 kosong.")
    # Support both standard (+/) and URL-safe (-_) Base64 variants.
    normalized = cleaned.replace("-", "+").replace("_", "/")
    pad = (-len(normalized)) % 4
    if pad == 1:
        raise FileuLinkError("Encoding Base64 fileu:0 tidak valid.")
    normalized += "=" * pad
    try:
        return base64.b64decode(normalized, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise FileuLinkError("Encoding Base64 fileu:0 tidak valid.") from exc


def parse_fileu_uri(value: object) -> ParsedFileuTask:
    """Decode an unencrypted FileCentipede ``fileu:0<base64(json)>`` URI."""
    raw = str(value or "").strip()
    if not is_fileu_uri(raw):
        raise FileuLinkError("Bukan tautan fileu: yang valid.")
    if len(raw.encode("utf-8")) > MAX_FILEU_RAW_BYTES:
        raise FileuLinkError("Tautan fileu:0 terlalu besar.")

    body = raw[len("fileu:") :]
    if not body.startswith("0"):
        raise FileuLinkError(
            "Tautan fileu: terenkripsi tidak didukung. Gunakan tautan fileu:0 dari ekstensi browser."
        )

    decoded = _decode_base64_payload(body[1:])
    if len(decoded) > MAX_FILEU_JSON_BYTES:
        raise FileuLinkError("Payload JSON fileu:0 terlalu besar.")
    try:
        payload = json.loads(decoded.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FileuLinkError("Payload JSON fileu:0 tidak valid.") from exc
    if not isinstance(payload, dict):
        raise FileuLinkError("Payload fileu:0 harus berupa objek JSON.")

    task_type = str(payload.get("@") or "task_add").strip().lower()
    if task_type == "task_add_stream":
        raise FileuLinkError(
            "Tautan stream HLS/DASH (task_add_stream) belum didukung di Aria2 Links. Gunakan Web Recorder."
        )
    if task_type not in {"task_add"}:
        raise FileuLinkError("Jenis task fileu:0 tidak didukung.")

    target_uri = _validate_target_uri(payload.get("uri") or payload.get("url"))
    file_name = _safe_file_name(payload.get("file_name"), target_uri)
    headers, cookies = _extract_headers_and_cookie(payload)
    return ParsedFileuTask(
        uri=target_uri,
        file_name=file_name,
        headers=headers,
        cookies=cookies,
        task_type=task_type,
    )
