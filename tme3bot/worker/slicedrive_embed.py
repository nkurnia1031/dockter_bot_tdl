"""Resolve slicedrive.my.id hash-fragment player links via videos.json."""

from __future__ import annotations

import html
import ipaddress
import json
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx

from tme3bot.worker.vidoy_embed import ResolvedDirectFile, _is_public_host, _is_public_host_lexical


_SLICEDRIVE_HOST = re.compile(r"^(?:[a-z0-9-]+\.)*slicedrive\.my\.id$", re.I)
_MAX_JSON_BYTES = 10 * 1024 * 1024


class SliceDriveError(ValueError):
    """Safe, displayable SliceDrive resolution failure."""


def _safe_name(value: str, fallback: str) -> str:
    name = html.unescape(" ".join(str(value or "").split())).strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if name in {"", ".", ".."}:
        name = fallback
    return name[:240]


def _validate_http_url(value: object) -> str:
    raw = str(value or "").strip()
    if len(raw) > 8192:
        raise SliceDriveError("URL unduhan terlalu panjang.")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise SliceDriveError("URL unduhan tidak valid.") from exc
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise SliceDriveError("Direct link video harus memakai HTTP atau HTTPS.")
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or "." not in host:
        raise SliceDriveError("Host direct link tidak diizinkan.")
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            raise SliceDriveError("Host direct link tidak diizinkan.")
    except ValueError:
        pass
    return raw


class SliceDriveResolver:
    """Resolve https://cdn.slicedrive.my.id/#/<id> using its public videos.json index."""

    def __init__(
        self,
        *,
        client_factory: Callable[..., Any] = httpx.Client,
        public_host_checker: Callable[[str], bool] = _is_public_host,
    ):
        self.client_factory = client_factory
        self.public_host_checker = public_host_checker

    @staticmethod
    def is_supported_url(value: object) -> bool:
        try:
            SliceDriveResolver.normalize_source(value)
            return True
        except SliceDriveError:
            return False

    @staticmethod
    def normalize_source(value: object, *, allow_any_host: bool = False) -> str:
        raw = str(value or "").strip()
        if len(raw) > 4096:
            raise SliceDriveError("URL terlalu panjang.")
        try:
            parsed = urlsplit(raw)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError as exc:
            raise SliceDriveError("URL SliceDrive tidak valid.") from exc
        host_ok = bool(_SLICEDRIVE_HOST.fullmatch(host)) or (allow_any_host and _is_public_host_lexical(host))
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not host
            or not host_ok
            or parsed.username
            or parsed.password
            or port not in (None, 80, 443)
        ):
            raise SliceDriveError("Host SliceDrive tidak didukung.")
        video_id = unquote(parsed.fragment.lstrip("/")).strip()
        if not video_id or len(video_id) > 256 or "/" in video_id or "\\" in video_id or ".." in video_id:
            raise SliceDriveError("ID video SliceDrive tidak valid (gunakan format #/<id>).")
        if any(ord(ch) < 32 for ch in video_id):
            raise SliceDriveError("ID video SliceDrive tidak valid.")
        return urlunsplit(("https", host, "/", "", f"/{quote(video_id, safe='._-')}"))

    def _client(self, *, timeout: float = 20.0):
        return self.client_factory(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128 Safari/537.36",
                "Accept": "application/json,text/plain,*/*",
            },
        )

    def _probe_size(self, client: Any, direct_url: str) -> int | None:
        try:
            with client.stream("GET", direct_url, headers={"Range": "bytes=0-0"}, timeout=10.0) as response:
                if response.status_code == 206:
                    content_range = str(response.headers.get("content-range") or "")
                    match = re.search(r"/(\d+)\s*$", content_range)
                    if match:
                        return int(match.group(1))
                if response.status_code == 200:
                    raw_len = str(response.headers.get("content-length") or "").strip()
                    if raw_len.isdigit():
                        return int(raw_len)
        except Exception:
            pass
        return None

    def resolve(self, source: object, *, allow_any_host: bool = False) -> ResolvedDirectFile:
        clean = self.normalize_source(source, allow_any_host=allow_any_host)
        parsed = urlsplit(clean)
        host = (parsed.hostname or "").lower()
        if allow_any_host and not _SLICEDRIVE_HOST.fullmatch(host) and not self.public_host_checker(host):
            raise SliceDriveError("Host SliceDrive tidak diizinkan.")
        video_id = unquote(parsed.fragment.lstrip("/"))
        index_url = urlunsplit(("https", host, "/videos.json", "", ""))

        with self._client() as client:
            try:
                with client.stream("GET", index_url) as response:
                    if response.status_code != 200:
                        raise SliceDriveError(f"Index SliceDrive mengembalikan HTTP {response.status_code}.")
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > _MAX_JSON_BYTES:
                            raise SliceDriveError("Ukuran index SliceDrive terlalu besar.")
                        chunks.append(chunk)
            except SliceDriveError:
                raise
            except Exception as exc:
                raise SliceDriveError("Gagal mengambil daftar video SliceDrive.") from exc
            try:
                payload = json.loads(b"".join(chunks).decode("utf-8"))
            except Exception as exc:
                raise SliceDriveError("Format videos.json SliceDrive tidak valid.") from exc
            videos = payload.get("videos") if isinstance(payload, dict) else None
            if not isinstance(videos, list):
                raise SliceDriveError("Daftar video pada SliceDrive tidak ditemukan.")

            match = next(
                (
                    entry
                    for entry in videos
                    if isinstance(entry, dict)
                    and (str(entry.get("id") or "") == video_id or str(entry.get("name") or "") == video_id)
                ),
                None,
            )
            if match is None:
                raise SliceDriveError("Video tidak ditemukan pada SliceDrive.")

            direct_url = _validate_http_url(match.get("cdn"))
            direct_host = (urlsplit(direct_url).hostname or "").lower().rstrip(".")
            if not _is_public_host_lexical(direct_host) or (
                allow_any_host and not _SLICEDRIVE_HOST.fullmatch(host) and not self.public_host_checker(direct_host)
            ):
                raise SliceDriveError("Host direct link tidak diizinkan.")
            raw_name = str(match.get("name") or match.get("id") or video_id)
            file_name = _safe_name(raw_name, f"{video_id}.mp4")
            if "." not in Path(file_name).name:
                file_name = f"{file_name}.mp4"

            size_bytes = self._probe_size(client, direct_url)
            return ResolvedDirectFile(
                item_id=video_id,
                source_url=clean,
                file_name=file_name,
                direct_url=direct_url,
                headers={},
                size_bytes=size_bytes,
                thumbnail_url="",
            )
