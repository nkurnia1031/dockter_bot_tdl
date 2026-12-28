"""Resolve tribunvideo.com / twgd.online embed URLs to direct MP4 links and headers."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup


_VIDOY_EMBED_HOST = re.compile(r"^(?:www\.)?(?:tribunvideo\.com|twgd\.online)$", re.I)
_EMBED_ID = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
_JS_UNICODE = re.compile(r"\\u([0-9a-fA-F]{4})")
_META_REFRESH = re.compile(r'url\s*=\s*["\']?(https?://[^"\'\s>]+)', re.I)
_LOCATION_REPLACE = re.compile(r'location\.replace\(\s*["\'](https?://[^"\']+)["\']\s*\)', re.I)
_SRC_VAR = re.compile(r'\bvar\s+SRC\s*=\s*["\']([^"\']+)["\']')
_PLAYER_PATH = re.compile(r'\bplayerPath\s*=\s*["\']([^"\']+)["\']')
_PREFETCH_LINK = re.compile(
    r'<link[^>]+rel=["\']prefetch["\'][^>]+href=["\']([^"\']+)["\']',
    re.I,
)


class VidoyEmbedError(ValueError):
    """Safe, displayable tribunvideo / twgd embed resolution failure."""


@dataclass(frozen=True)
class ResolvedDirectFile:
    item_id: str
    source_url: str
    file_name: str
    direct_url: str
    headers: dict[str, str]
    size_bytes: int | None = None
    thumbnail_url: str = ""


def _safe_name(value: str, fallback: str) -> str:
    name = html.unescape(" ".join(str(value or "").split())).strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if name in {"", ".", ".."}:
        name = fallback
    return name[:240]


def _validate_http_url(value: object) -> str:
    raw = str(value or "").strip()
    if len(raw) > 8192:
        raise VidoyEmbedError("URL unduhan terlalu panjang.")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise VidoyEmbedError("URL unduhan tidak valid.") from exc
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise VidoyEmbedError("Direct link video harus memakai HTTP atau HTTPS.")
    return raw


def _require_embed_url(url: str, *, message: str) -> str:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise VidoyEmbedError(message) from exc
    if (
        parsed.scheme.lower() != "https"
        or not host
        or not _VIDOY_EMBED_HOST.fullmatch(host)
        or parsed.username
        or parsed.password
        or port not in (None, 443)
    ):
        raise VidoyEmbedError(message)
    return url


class VidoyEmbedResolver:
    """Resolve tribunvideo.com / twgd.online embed links to direct MP4 + Referer header."""

    def __init__(self, *, client_factory: Callable[..., Any] = httpx.Client):
        self.client_factory = client_factory

    @staticmethod
    def is_supported_url(value: object) -> bool:
        try:
            VidoyEmbedResolver.normalize_source(value)
            return True
        except VidoyEmbedError:
            return False

    @staticmethod
    def normalize_source(value: object) -> str:
        raw = str(value or "").strip()
        if len(raw) > 4096:
            raise VidoyEmbedError("URL terlalu panjang.")
        try:
            parsed = urlsplit(raw)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError as exc:
            raise VidoyEmbedError("URL embed tidak valid.") from exc
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not host
            or not _VIDOY_EMBED_HOST.fullmatch(host)
            or parsed.username
            or parsed.password
            or port not in (None, 80, 443)
        ):
            raise VidoyEmbedError("Host embed video tidak didukung.")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2 or parts[-2].lower() != "e" or not _EMBED_ID.fullmatch(parts[-1]):
            raise VidoyEmbedError("Format URL embed harus /e/<id>.")
        return urlunsplit(("https", host, f"/e/{parts[-1]}", "", ""))

    def _client(self, *, timeout: float = 20.0):
        return self.client_factory(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )

    @staticmethod
    def _origin(url: str) -> str:
        parsed = urlsplit(url)
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"

    @staticmethod
    def _unescape_js_url(raw: str) -> str:
        unescaped = _JS_UNICODE.sub(lambda m: chr(int(m.group(1), 16)), raw)
        return html.unescape(unescaped).replace("\\/", "/").strip()

    def _get_text(self, client: Any, url: str, *, referer: str = "") -> tuple[str, str]:
        current = url
        req_headers = {"Referer": referer} if referer else {}
        for _ in range(5):
            try:
                response = client.get(current, headers=req_headers)
            except Exception as exc:
                raise VidoyEmbedError("Gagal menghubungi halaman video embed.") from exc
            if response.status_code in {301, 302, 303, 307, 308}:
                location = str(response.headers.get("location") or "").strip()
                if not location:
                    raise VidoyEmbedError("Redirect halaman video embed tidak valid.")
                next_url = _require_embed_url(
                    urljoin(current, location),
                    message="Redirect halaman video embed mengarah ke host tidak diizinkan.",
                )
                req_headers = {"Referer": f"{self._origin(current)}/"}
                current = next_url
                continue
            if response.status_code >= 400:
                raise VidoyEmbedError(f"Halaman video embed mengembalikan HTTP {response.status_code}.")
            return current, str(response.text or "")
        raise VidoyEmbedError("Terlalu banyak redirect pada halaman video embed.")

    def _probe_size(self, client: Any, direct_url: str, headers: dict[str, str]) -> int | None:
        try:
            probe_headers = dict(headers)
            probe_headers["Range"] = "bytes=0-0"
            response = client.get(direct_url, headers=probe_headers, timeout=10.0)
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

    def resolve(self, source: object) -> ResolvedDirectFile:
        clean = self.normalize_source(source)
        item_id = [part for part in urlsplit(clean).path.split("/") if part][-1]
        with self._client() as client:
            embed_url, embed_html = self._get_text(client, clean)
            redirect_match = _LOCATION_REPLACE.search(embed_html) or _META_REFRESH.search(embed_html)
            if redirect_match and not _SRC_VAR.search(embed_html):
                candidate = urljoin(embed_url, html.unescape(redirect_match.group(1).strip()))
                try:
                    next_url = _require_embed_url(candidate, message="Host redirect embed tidak didukung.")
                except VidoyEmbedError:
                    next_url = ""
                if next_url:
                    embed_url, embed_html = self._get_text(
                        client, next_url, referer=f"{self._origin(embed_url)}/"
                    )

            embed_origin = self._origin(embed_url)
            soup_embed = BeautifulSoup(embed_html, "html.parser")
            thumb_tag = soup_embed.select_one("img.thumbnail[src]")
            thumbnail_url = str(thumb_tag.get("src") or "").strip() if thumb_tag else ""

            src_match = _SRC_VAR.search(embed_html)
            if src_match:
                inter_url = _require_embed_url(
                    urljoin(embed_url, self._unescape_js_url(src_match.group(1))),
                    message="URL pemuat player tidak valid.",
                )
                inter_url, inter_html = self._get_text(client, inter_url, referer=embed_url)

                player_match = _PLAYER_PATH.search(inter_html) or _PREFETCH_LINK.search(inter_html)
                if not player_match:
                    raise VidoyEmbedError("Tidak menemukan URL stream player dari tautan embed.")
                stream_url = _require_embed_url(
                    urljoin(inter_url, self._unescape_js_url(player_match.group(1))),
                    message="URL stream player tidak valid.",
                )
                _, stream_html = self._get_text(client, stream_url, referer=f"{embed_origin}/")
            else:
                stream_html = embed_html

            soup = BeautifulSoup(stream_html, "html.parser")
            source_tag = soup.select_one('video source[type*="mp4"][src]') or soup.select_one("source[src]")
            raw_direct = str(source_tag.get("src") or "").strip() if source_tag else ""
            if not raw_direct:
                raise VidoyEmbedError("Direct link MP4 tidak ditemukan pada halaman player.")
            direct_url = _validate_http_url(raw_direct)

            title_text = soup.title.get_text(" ", strip=True) if soup.title else ""
            file_name = _safe_name(title_text, f"{item_id}.mp4")
            if "." not in Path(file_name).name:
                file_name = f"{file_name}.mp4"

            headers = {"Referer": f"{embed_origin}/"}
            size_bytes = self._probe_size(client, direct_url, headers)
            return ResolvedDirectFile(
                item_id=item_id,
                source_url=clean,
                file_name=file_name,
                direct_url=direct_url,
                headers=headers,
                size_bytes=size_bytes,
                thumbnail_url=thumbnail_url,
            )
