"""Resolve Vidoy embed URLs (tribunvideo.com, twgd.online, xapd.online, and mirrors) to direct MP4 links and headers."""

from __future__ import annotations

import html
import ipaddress
import re
import socket
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup


_VIDOY_EMBED_HOST = re.compile(r"^(?:www\.)?(?:tribunvideo\.com|twgd\.online|xapd\.online)$", re.I)
_DIRECT_FILE_EXTS = frozenset({
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv", ".ts", ".m3u8",
    ".mp3", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".aac",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso", ".bin", ".exe", ".apk", ".dmg",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".avif", ".pdf", ".epub",
})
_GENERIC_MAX_HTML_BYTES = 262_144
_MAX_FOLDER_HTML_BYTES = 512 * 1024
_MAX_FOLDER_PAGES = 50
_MAX_FOLDER_DEPTH = 4
_MAX_FOLDER_FILES = 500
_MAX_FOLDER_REQUESTS = 100
_LEADING_EMOJI = re.compile(r"^[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\s]+")
_EMBED_ID = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
_JS_UNICODE = re.compile(r"\\u([0-9a-fA-F]{4})")
_META_REFRESH_URL = re.compile(r'(?:^|;)\s*url\s*=\s*["\']?(https?://[^"\'\s;>]+)', re.I)
_LOCATION_REPLACE = re.compile(r'location\.replace\(\s*["\'](https?://[^"\']+)["\']\s*\)', re.I)
_SRC_VAR = re.compile(r'\bvar\s+SRC\s*=\s*["\']([^"\']+)["\']')
_PLAYER_PATH = re.compile(r'\bplayerPath\s*=\s*["\']([^"\']+)["\']')
_PREFETCH_LINK = re.compile(
    r'<link[^>]+rel=["\']prefetch["\'][^>]+href=["\']([^"\']+)["\']',
    re.I,
)


class VidoyEmbedError(ValueError):
    """Safe, displayable Vidoy embed resolution failure."""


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


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _is_public_host_lexical(host: str) -> bool:
    clean = str(host or "").strip().lower().rstrip(".")
    if not clean or clean == "localhost" or "." not in clean:
        return False
    if clean.endswith((".local", ".internal", ".localhost", ".invalid", ".arpa")):
        return False
    try:
        return _is_public_ip(ipaddress.ip_address(clean))
    except ValueError:
        return True


def _is_public_host(host: str) -> bool:
    clean = str(host or "").strip().lower().rstrip(".")
    if not _is_public_host_lexical(clean):
        return False
    try:
        ipaddress.ip_address(clean)
        return True
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(clean, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            if not _is_public_ip(ipaddress.ip_address(addr)):
                return False
        except ValueError:
            return False
    return True


def _require_embed_url(
    url: str,
    *,
    message: str,
    allowed_hosts: set[str] | None = None,
) -> str:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise VidoyEmbedError(message) from exc
    host_ok = bool(_VIDOY_EMBED_HOST.fullmatch(host)) or (
        allowed_hosts is not None and host in allowed_hosts
    )
    if (
        parsed.scheme.lower() != "https"
        or not host
        or not host_ok
        or "@" in parsed.netloc
        or parsed.username
        or parsed.password
        or port not in (None, 443)
    ):
        raise VidoyEmbedError(message)
    return url


class VidoyEmbedResolver:
    """Resolve Vidoy embed links (known domains and generic mirrors) to direct MP4 + Referer header."""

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
            VidoyEmbedResolver.normalize_source(value)
            return True
        except VidoyEmbedError:
            return False

    def is_generic_probe_candidate(self, value: object, *, check_dns: bool = True) -> bool:
        raw = str(value or "").strip()
        if not raw or len(raw) > 4096:
            return False
        try:
            parsed = urlsplit(raw)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError:
            return False
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not host
            or parsed.username
            or parsed.password
            or port not in (None, 80, 443)
        ):
            return False
        if self.is_supported_url(raw) or self.is_folder_url(raw):
            return False
        if not _is_public_host_lexical(host):
            return False
        suffix = Path(parsed.path or "").suffix.lower()
        if suffix in _DIRECT_FILE_EXTS:
            return False
        if check_dns and not self.public_host_checker(host):
            return False
        return True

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
        if len(parts) < 2 or parts[-2].lower() not in {"e", "d"} or not _EMBED_ID.fullmatch(parts[-1]):
            raise VidoyEmbedError("Format URL embed harus /e/<id> atau /d/<id>.")
        prefix = parts[-2].lower()
        return urlunsplit(("https", host, f"/{prefix}/{parts[-1]}", "", ""))

    @staticmethod
    def normalize_folder_source(value: object, *, allow_any_host: bool = False) -> str:
        raw = str(value or "").strip()
        if len(raw) > 4096:
            raise VidoyEmbedError("URL terlalu panjang.")
        try:
            parsed = urlsplit(raw)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError as exc:
            raise VidoyEmbedError("URL folder Vidoy tidak valid.") from exc
        host_ok = bool(_VIDOY_EMBED_HOST.fullmatch(host)) or (
            allow_any_host and _is_public_host_lexical(host)
        )
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not host
            or not host_ok
            or "@" in parsed.netloc
            or parsed.username
            or parsed.password
            or port not in (None, 80, 443)
        ):
            raise VidoyEmbedError("Host folder Vidoy tidak didukung.")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2 or parts[-2].lower() != "f" or not _EMBED_ID.fullmatch(parts[-1]):
            raise VidoyEmbedError("Format URL folder Vidoy harus /f/<id>.")
        return urlunsplit(("https", host, f"/f/{parts[-1]}", "", ""))

    @staticmethod
    def is_folder_url(value: object, *, allow_any_host: bool = False) -> bool:
        try:
            VidoyEmbedResolver.normalize_folder_source(value, allow_any_host=allow_any_host)
            return True
        except VidoyEmbedError:
            return False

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

    def _get_text(
        self,
        client: Any,
        url: str,
        *,
        referer: str = "",
        allowed_hosts: set[str] | None = None,
    ) -> tuple[str, str]:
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
                    allowed_hosts=allowed_hosts,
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
            if hasattr(client, "stream"):
                with client.stream("GET", direct_url, headers=probe_headers, timeout=10.0) as response:
                    return self._extract_size(response)
            response = client.get(direct_url, headers=probe_headers, timeout=10.0)
            return self._extract_size(response)
        except Exception:
            return None

    @staticmethod
    def _extract_size(response: Any) -> int | None:
        if response.status_code == 206:
            content_range = str(response.headers.get("content-range") or "")
            match = re.search(r"/(\d+)\s*$", content_range)
            if match:
                return int(match.group(1))
        if response.status_code == 200:
            raw_len = str(response.headers.get("content-length") or "").strip()
            if raw_len.isdigit():
                return int(raw_len)
        return None

    @staticmethod
    def _extract_html_redirect(html_text: str) -> str:
        loc_match = _LOCATION_REPLACE.search(html_text)
        if loc_match:
            return html.unescape(loc_match.group(1).strip())
        if "refresh" not in html_text.lower() or "<meta" not in html_text.lower():
            return ""
        soup = BeautifulSoup(html_text, "html.parser")
        for meta in soup.find_all("meta"):
            equiv = str(meta.get("http-equiv") or "").strip().lower()
            if equiv != "refresh":
                continue
            content = str(meta.get("content") or "").strip()
            match = _META_REFRESH_URL.search(content)
            if match:
                return html.unescape(match.group(1).strip())
        return ""

    def _resolve_from_embed_html(
        self,
        client: Any,
        *,
        clean_source: str,
        item_id: str,
        embed_url: str,
        embed_html: str,
        allowed_hosts: set[str] | None = None,
    ) -> ResolvedDirectFile:
        redirect_target = "" if _SRC_VAR.search(embed_html) else self._extract_html_redirect(embed_html)
        if redirect_target:
            candidate = urljoin(embed_url, redirect_target)
            try:
                next_url = _require_embed_url(
                    candidate,
                    message="Host redirect embed tidak didukung.",
                    allowed_hosts=allowed_hosts,
                )
            except VidoyEmbedError:
                next_url = ""
            if next_url:
                embed_url, embed_html = self._get_text(
                    client,
                    next_url,
                    referer=f"{self._origin(embed_url)}/",
                    allowed_hosts=allowed_hosts,
                )

        embed_origin = self._origin(embed_url)
        soup_embed = BeautifulSoup(embed_html, "html.parser")
        thumb_tag = soup_embed.select_one("img.thumbnail[src]")
        raw_thumb = str(thumb_tag.get("src") or "").strip() if thumb_tag else ""
        thumbnail_url = raw_thumb if raw_thumb.lower().startswith(("http://", "https://")) else ""

        src_match = _SRC_VAR.search(embed_html)
        if src_match:
            inter_url = _require_embed_url(
                urljoin(embed_url, self._unescape_js_url(src_match.group(1))),
                message="URL pemuat player tidak valid.",
                allowed_hosts=allowed_hosts,
            )
            inter_url, inter_html = self._get_text(
                client,
                inter_url,
                referer=embed_url,
                allowed_hosts=allowed_hosts,
            )

            player_match = _PLAYER_PATH.search(inter_html) or _PREFETCH_LINK.search(inter_html)
            if not player_match:
                raise VidoyEmbedError("Tidak menemukan URL stream player dari tautan embed.")
            stream_url = _require_embed_url(
                urljoin(inter_url, self._unescape_js_url(player_match.group(1))),
                message="URL stream player tidak valid.",
                allowed_hosts=allowed_hosts,
            )
            _, stream_html = self._get_text(
                client,
                stream_url,
                referer=f"{embed_origin}/",
                allowed_hosts=allowed_hosts,
            )
        else:
            stream_html = embed_html

        soup = BeautifulSoup(stream_html, "html.parser")
        source_tag = soup.select_one('video source[type*="mp4"][src]') or soup.select_one("source[src]")
        raw_direct = str(source_tag.get("src") or "").strip() if source_tag else ""
        if not raw_direct:
            raise VidoyEmbedError("Direct link MP4 tidak ditemukan pada halaman player.")
        direct_url = _validate_http_url(raw_direct)
        direct_host = (urlsplit(direct_url).hostname or "").lower().rstrip(".")
        if not _is_public_host_lexical(direct_host) or (
            allowed_hosts is not None and not self.public_host_checker(direct_host)
        ):
            raise VidoyEmbedError("Host direct link video tidak diizinkan.")

        title_text = soup.title.get_text(" ", strip=True) if soup.title else ""
        file_name = _safe_name(title_text, f"{item_id}.mp4")
        if "." not in Path(file_name).name:
            file_name = f"{file_name}.mp4"

        headers = {"Referer": f"{embed_origin}/"}
        size_bytes = self._probe_size(client, direct_url, headers)
        return ResolvedDirectFile(
            item_id=item_id,
            source_url=clean_source,
            file_name=file_name,
            direct_url=direct_url,
            headers=headers,
            size_bytes=size_bytes,
            thumbnail_url=thumbnail_url,
        )

    def resolve(self, source: object) -> ResolvedDirectFile:
        clean = self.normalize_source(source)
        item_id = [part for part in urlsplit(clean).path.split("/") if part][-1]
        with self._client() as client:
            embed_url, embed_html = self._get_text(client, clean)
            return self._resolve_from_embed_html(
                client,
                clean_source=clean,
                item_id=item_id,
                embed_url=embed_url,
                embed_html=embed_html,
            )

    def _allowed_hosts_for(self, host: str, *, check_dns: bool) -> set[str]:
        allowed = {host}
        alt_host = host[4:] if host.startswith("www.") else f"www.{host}"
        if _is_public_host_lexical(alt_host) and (not check_dns or self.public_host_checker(alt_host)):
            allowed.add(alt_host)
        return allowed

    def _require_public_https_url(
        self,
        url: str,
        *,
        message: str,
        check_dns: bool = True,
    ) -> str:
        if not url or len(url) > 4096:
            raise VidoyEmbedError(message)
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError as exc:
            raise VidoyEmbedError(message) from exc
        if (
            parsed.scheme.lower() != "https"
            or not host
            or "@" in parsed.netloc
            or parsed.username
            or parsed.password
            or port not in (None, 443)
        ):
            raise VidoyEmbedError(message)
        if not _is_public_host_lexical(host) or (check_dns and not self.public_host_checker(host)):
            raise VidoyEmbedError(message)
        return url

    @staticmethod
    def _has_vidoy_signature(html_text: str) -> bool:
        return (
            bool(_SRC_VAR.search(html_text))
            or "videq_iframe" in html_text
            or bool(_PLAYER_PATH.search(html_text))
        )

    def _fetch_generic_embed_page(
        self,
        client: Any,
        start_url: str,
        *,
        check_dns: bool,
        strict: bool,
    ) -> tuple[str, str] | None:
        """Follow up to 6 SSRF-checked HTTPS/HTML redirects (30x + meta/JS refresh)."""
        current = start_url
        req_headers: dict[str, str] = {}
        for _ in range(6):
            try:
                if hasattr(client, "stream"):
                    with client.stream("GET", current, headers=req_headers) as resp:
                        status = resp.status_code
                        location = str(resp.headers.get("location") or "").strip()
                        ctype = str(resp.headers.get("content-type") or "").lower()
                        html_text = ""
                        if status == 200 and ((not ctype and strict) or "text/html" in ctype):
                            chunks: list[bytes] = []
                            total = 0
                            for chunk in resp.iter_bytes():
                                chunks.append(chunk)
                                total += len(chunk)
                                if total >= _GENERIC_MAX_HTML_BYTES:
                                    break
                            html_text = b"".join(chunks)[:_GENERIC_MAX_HTML_BYTES].decode("utf-8", "replace")
                else:
                    resp = client.get(current, headers=req_headers)
                    status = resp.status_code
                    location = str(resp.headers.get("location") or "").strip()
                    ctype = str(resp.headers.get("content-type") or "").lower()
                    html_text = str(resp.text or "")[:_GENERIC_MAX_HTML_BYTES]
            except VidoyEmbedError:
                raise
            except Exception as exc:
                if strict:
                    raise VidoyEmbedError("Gagal menghubungi halaman Vidoy.") from exc
                return None

            if status in {301, 302, 303, 307, 308}:
                if not location:
                    if strict:
                        raise VidoyEmbedError("Redirect halaman Vidoy tidak valid.")
                    return None
                try:
                    next_url = self._require_public_https_url(
                        urljoin(current, location),
                        message="Redirect halaman Vidoy mengarah ke host tidak diizinkan.",
                        check_dns=check_dns,
                    )
                except VidoyEmbedError:
                    if strict:
                        raise
                    return None
                req_headers = {"Referer": f"{self._origin(current)}/"}
                current = next_url
                continue

            if status != 200:
                if strict:
                    raise VidoyEmbedError(f"Halaman Vidoy mengembalikan HTTP {status}.")
                return None

            if (strict and ctype and "text/html" not in ctype) or (not strict and "text/html" not in ctype):
                if strict:
                    raise VidoyEmbedError("URL bukan halaman HTML player Vidoy.")
                return None

            if not self._has_vidoy_signature(html_text):
                redirect_target = self._extract_html_redirect(html_text)
                if redirect_target:
                    candidate = urljoin(current, redirect_target)
                    try:
                        next_url = self._require_public_https_url(
                            candidate,
                            message="Redirect halaman Vidoy mengarah ke host tidak diizinkan.",
                            check_dns=check_dns,
                        )
                    except VidoyEmbedError:
                        if strict:
                            raise
                        return None
                    if next_url != current:
                        req_headers = {"Referer": f"{self._origin(current)}/"}
                        current = next_url
                        continue

            return current, html_text

        if strict:
            raise VidoyEmbedError("Terlalu banyak redirect pada halaman Vidoy.")
        return None

    def resolve_any(self, source: object, *, check_dns: bool = True) -> ResolvedDirectFile:
        """Explicitly resolve any public HTTP/HTTPS URL (including cross-host redirectors) as a Vidoy embed page.

        Raises VidoyEmbedError with a clear message if the host is disallowed or the
        page does not contain a Vidoy player.
        """
        if self.is_supported_url(source):
            return self.resolve(source)
        raw = str(source or "").strip()
        if not raw or len(raw) > 4096:
            raise VidoyEmbedError("URL Vidoy tidak valid atau terlalu panjang.")
        try:
            parsed = urlsplit(raw)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError as exc:
            raise VidoyEmbedError("URL Vidoy tidak valid.") from exc
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not host
            or parsed.username
            or parsed.password
            or port not in (None, 80, 443)
        ):
            raise VidoyEmbedError("URL Vidoy harus memakai HTTP atau HTTPS yang valid.")
        if not _is_public_host_lexical(host) or (check_dns and not self.public_host_checker(host)):
            raise VidoyEmbedError("Host URL Vidoy tidak diizinkan.")

        orig_parts = [part for part in parsed.path.split("/") if part]
        fallback_id = orig_parts[-1] if orig_parts and _EMBED_ID.fullmatch(orig_parts[-1]) else "video"
        clean_source = "" if (parsed.query or parsed.fragment) else urlunsplit(("https", host, parsed.path or "/", "", ""))
        start_url = urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))
        with self._client(timeout=15.0) as client:
            fetched = self._fetch_generic_embed_page(client, start_url, check_dns=check_dns, strict=True)
            if fetched is None:
                raise VidoyEmbedError("Gagal mengambil halaman Vidoy.")
            embed_url, embed_html = fetched
            final_parsed = urlsplit(embed_url)
            final_host = (final_parsed.hostname or "").lower().rstrip(".")
            final_parts = [part for part in final_parsed.path.split("/") if part]
            item_id = final_parts[-1] if final_parts and _EMBED_ID.fullmatch(final_parts[-1]) else fallback_id
            allowed_hosts = self._allowed_hosts_for(final_host, check_dns=check_dns)
            return self._resolve_from_embed_html(
                client,
                clean_source=clean_source,
                item_id=item_id,
                embed_url=embed_url,
                embed_html=embed_html,
                allowed_hosts=allowed_hosts,
            )

    def try_resolve_generic(self, source: object, *, check_dns: bool = True) -> ResolvedDirectFile | None:
        """Probe an unknown direct URL (including cross-host redirectors) and resolve if it leads to a Vidoy player.

        Returns None (never raises) when the URL is a real direct file, non-Vidoy HTML,
        non-public host, or unreachable so callers can cleanly fall back to direct download.
        """
        if not self.is_generic_probe_candidate(source, check_dns=check_dns):
            return None
        raw = str(source or "").strip()
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        orig_parts = [part for part in parsed.path.split("/") if part]
        fallback_id = orig_parts[-1] if orig_parts and _EMBED_ID.fullmatch(orig_parts[-1]) else "video"
        clean_source = "" if (parsed.query or parsed.fragment) else urlunsplit(("https", host, parsed.path or "/", "", ""))
        start_url = urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))
        try:
            with self._client(timeout=12.0) as client:
                fetched = self._fetch_generic_embed_page(client, start_url, check_dns=check_dns, strict=False)
                if fetched is None:
                    return None
                embed_url, embed_html = fetched
                if not self._has_vidoy_signature(embed_html):
                    return None
                final_parsed = urlsplit(embed_url)
                final_host = (final_parsed.hostname or "").lower().rstrip(".")
                final_parts = [part for part in final_parsed.path.split("/") if part]
                item_id = final_parts[-1] if final_parts and _EMBED_ID.fullmatch(final_parts[-1]) else fallback_id
                allowed_hosts = self._allowed_hosts_for(final_host, check_dns=check_dns)
                return self._resolve_from_embed_html(
                    client,
                    clean_source=clean_source,
                    item_id=item_id,
                    embed_url=embed_url,
                    embed_html=embed_html,
                    allowed_hosts=allowed_hosts,
                )
        except Exception:
            return None

    def _fetch_folder_page(
        self,
        client: Any,
        url: str,
        *,
        allowed_hosts: set[str] | None = None,
        referer: str = "",
    ) -> tuple[str, str]:
        current = url
        req_headers = {"Referer": referer} if referer else {}
        for _ in range(5):
            try:
                if hasattr(client, "stream"):
                    with client.stream("GET", current, headers=req_headers) as response:
                        status = int(response.status_code)
                        location = str(response.headers.get("location") or "").strip()
                        content_type = str(response.headers.get("content-type") or "").lower()
                        html_text = ""
                        if status < 400 and status not in {301, 302, 303, 307, 308}:
                            if content_type and "text/html" not in content_type and "application/xhtml" not in content_type:
                                raise VidoyEmbedError("URL bukan halaman folder HTML Vidoy.")
                            chunks: list[bytes] = []
                            total = 0
                            for chunk in response.iter_bytes():
                                chunks.append(chunk)
                                total += len(chunk)
                                if total >= _MAX_FOLDER_HTML_BYTES:
                                    break
                            html_text = b"".join(chunks)[:_MAX_FOLDER_HTML_BYTES].decode(
                                "utf-8", errors="replace"
                            )
                else:
                    response = client.get(current, headers=req_headers)
                    status = int(response.status_code)
                    location = str(response.headers.get("location") or "").strip()
                    content_type = str(response.headers.get("content-type") or "").lower()
                    if (
                        status < 400
                        and status not in {301, 302, 303, 307, 308}
                        and content_type
                        and "text/html" not in content_type
                        and "application/xhtml" not in content_type
                    ):
                        raise VidoyEmbedError("URL bukan halaman folder HTML Vidoy.")
                    html_text = str(response.text or "")[:_MAX_FOLDER_HTML_BYTES]
            except VidoyEmbedError:
                raise
            except Exception as exc:
                raise VidoyEmbedError("Gagal menghubungi halaman folder Vidoy.") from exc
            if status in {301, 302, 303, 307, 308}:
                if not location:
                    raise VidoyEmbedError("Redirect halaman folder Vidoy tidak valid.")
                next_url = _require_embed_url(
                    urljoin(current, location),
                    message="Redirect halaman folder Vidoy mengarah ke host tidak diizinkan.",
                    allowed_hosts=allowed_hosts,
                )
                req_headers = {"Referer": f"{self._origin(current)}/"}
                current = next_url
                continue
            if status >= 400:
                raise VidoyEmbedError(f"Halaman folder Vidoy mengembalikan HTTP {status}.")
            return current, html_text
        raise VidoyEmbedError("Terlalu banyak redirect pada halaman folder Vidoy.")

    @staticmethod
    def _extract_folder_thumbnail(page_url: str, raw_src: str) -> str:
        raw = str(raw_src or "").strip()
        if not raw:
            return ""
        candidate = urljoin(page_url, raw)
        if len(candidate) > 4096:
            return ""
        try:
            parsed = urlsplit(candidate)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError:
            return ""
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not host
            or "@" in parsed.netloc
            or parsed.username
            or parsed.password
            or port not in (None, 80, 443)
        ):
            return ""
        if not _is_public_host_lexical(host):
            return ""
        if parsed.path.lower().endswith("/blank.jpg"):
            return ""
        return candidate

    @staticmethod
    def _extract_folder_item_url(
        page_url: str,
        raw_href: str,
        *,
        allowed_hosts: set[str] | None,
    ) -> tuple[str, str] | None:
        href = str(raw_href or "").strip()
        if not href:
            return None
        candidate = urljoin(page_url, href)
        try:
            parsed = urlsplit(candidate)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError:
            return None
        host_ok = bool(_VIDOY_EMBED_HOST.fullmatch(host)) or (
            allowed_hosts is not None and host in allowed_hosts
        )
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not host
            or not host_ok
            or "@" in parsed.netloc
            or parsed.username
            or parsed.password
            or port not in (None, 80, 443)
        ):
            return None
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2 or parts[-2].lower() not in {"d", "e"} or not _EMBED_ID.fullmatch(parts[-1]):
            return None
        prefix = parts[-2].lower()
        item_id = parts[-1]
        clean_url = urlunsplit(("https", host, f"/{prefix}/{item_id}", "", ""))
        return item_id, clean_url

    def _parse_folder_page(
        self,
        page_url: str,
        html_text: str,
        *,
        folder_id: str,
        current_page: int,
        allow_any_host: bool,
        allowed_hosts: set[str] | None,
    ) -> tuple[str, list[dict[str, str]], list[tuple[str, str]], bool]:
        soup = BeautifulSoup(html_text, "html.parser")

        raw_title = ""
        h1 = soup.find("h1")
        if h1 is not None:
            raw_title = h1.get_text(" ", strip=True)
        if not raw_title and soup.title is not None:
            raw_title = _LEADING_EMOJI.sub("", soup.title.get_text(" ", strip=True)).strip()
        folder_title = _safe_name(raw_title, folder_id)

        subfolders: list[tuple[str, str]] = []
        seen_sub_ids: set[str] = set()
        for anchor in soup.select(".folder-row a[href]"):
            candidate = urljoin(page_url, str(anchor.get("href") or "").strip())
            try:
                sub_url = self.normalize_folder_source(candidate, allow_any_host=allow_any_host)
                _require_embed_url(
                    sub_url,
                    message="Host subfolder Vidoy tidak diizinkan.",
                    allowed_hosts=allowed_hosts,
                )
            except VidoyEmbedError:
                continue
            sub_id = [part for part in urlsplit(sub_url).path.split("/") if part][-1]
            if sub_id not in seen_sub_ids:
                seen_sub_ids.add(sub_id)
                subfolders.append((sub_url, sub_id))

        items: list[dict[str, str]] = []
        page_seen_ids: set[str] = set()
        cards = soup.select(".file-grid article.drive-file-card") or soup.select("article.drive-file-card")
        if cards:
            for card in cards:
                thumb_link = card.select_one("a.thumb-link[href]")
                name_link = card.select_one("a.file-name[href]")
                candidate_links = [
                    link
                    for link in (name_link, thumb_link, *card.find_all("a", href=True))
                    if link is not None
                ]
                extracted: tuple[str, str] | None = None
                for link in candidate_links:
                    extracted = self._extract_folder_item_url(
                        page_url,
                        str(link.get("href") or ""),
                        allowed_hosts=allowed_hosts,
                    )
                    if extracted is not None:
                        break
                if extracted is None:
                    continue
                item_id, item_source_url = extracted
                if item_id in page_seen_ids:
                    continue
                page_seen_ids.add(item_id)
                img = thumb_link.find("img") if thumb_link is not None else card.find("img")
                raw_name = ""
                if name_link is not None:
                    raw_name = str(name_link.get("title") or "").strip() or name_link.get_text(" ", strip=True)
                if not raw_name and thumb_link is not None:
                    raw_name = str(thumb_link.get("aria-label") or "").strip()
                if not raw_name and img is not None:
                    raw_name = str(img.get("alt") or "").strip()
                file_name = _safe_name(raw_name, f"{item_id}.mp4")
                raw_thumb = ""
                if img is not None:
                    raw_thumb = str(
                        img.get("src") or img.get("data-src") or img.get("data-original") or ""
                    ).strip()
                thumbnail_url = self._extract_folder_thumbnail(page_url, raw_thumb)
                items.append({
                    "item_id": item_id,
                    "source_url": item_source_url,
                    "file_name": file_name,
                    "thumbnail_url": thumbnail_url,
                })
        else:
            anchors = soup.select(".file-grid a[href]") or soup.find_all("a", href=True)
            for anchor in anchors:
                extracted = self._extract_folder_item_url(
                    page_url,
                    str(anchor.get("href") or ""),
                    allowed_hosts=allowed_hosts,
                )
                if extracted is None:
                    continue
                item_id, item_source_url = extracted
                if item_id in page_seen_ids:
                    continue
                page_seen_ids.add(item_id)
                img = anchor.find("img")
                raw_name = (
                    str(anchor.get("title") or "").strip()
                    or str(anchor.get("aria-label") or "").strip()
                    or anchor.get_text(" ", strip=True)
                    or (str(img.get("alt") or "").strip() if img is not None else "")
                )
                file_name = _safe_name(raw_name, f"{item_id}.mp4")
                raw_thumb = (
                    str(img.get("src") or img.get("data-src") or img.get("data-original") or "").strip()
                    if img is not None
                    else ""
                )
                thumbnail_url = self._extract_folder_thumbnail(page_url, raw_thumb)
                items.append({
                    "item_id": item_id,
                    "source_url": item_source_url,
                    "file_name": file_name,
                    "thumbnail_url": thumbnail_url,
                })

        next_page_str = str(current_page + 1)
        has_next_page = False
        pagination_links = soup.select("nav.drive-pagination a[href]") or soup.select("a.page-btn[href]")
        for link in pagination_links:
            candidate = urljoin(page_url, str(link.get("href") or "").strip())
            try:
                parsed_next = urlsplit(candidate)
            except ValueError:
                continue
            parts_next = [part for part in parsed_next.path.split("/") if part]
            if len(parts_next) >= 2 and parts_next[-2].lower() == "f" and parts_next[-1] == folder_id:
                params = parse_qs(parsed_next.query, keep_blank_values=False)
                if next_page_str in params.get("p", []):
                    has_next_page = True
                    break

        return folder_title, items, subfolders, has_next_page

    def preview_folder(self, source: object, *, allow_any_host: bool = False) -> dict[str, Any]:
        clean = self.normalize_folder_source(source, allow_any_host=allow_any_host)
        parsed = urlsplit(clean)
        host = (parsed.hostname or "").lower().rstrip(".")
        root_folder_id = [part for part in parsed.path.split("/") if part][-1]
        if allow_any_host and not _VIDOY_EMBED_HOST.fullmatch(host):
            if not self.public_host_checker(host):
                raise VidoyEmbedError("Host folder Vidoy tidak diizinkan.")
            allowed_hosts: set[str] | None = self._allowed_hosts_for(host, check_dns=True)
        else:
            allowed_hosts = None

        queue: deque[tuple[str, str, int]] = deque([(clean, root_folder_id, 0)])
        queued_folders: set[str] = {root_folder_id}
        visited_folders: set[str] = set()
        seen_items: dict[str, dict[str, str]] = {}
        root_title = ""
        fetched_requests = 0

        with self._client() as client:
            while queue and len(seen_items) < _MAX_FOLDER_FILES and fetched_requests < _MAX_FOLDER_REQUESTS:
                folder_url, folder_id, depth = queue.popleft()
                if folder_id in visited_folders:
                    continue
                visited_folders.add(folder_id)
                for page in range(1, _MAX_FOLDER_PAGES + 1):
                    if fetched_requests >= _MAX_FOLDER_REQUESTS:
                        break
                    fetched_requests += 1
                    page_url = f"{folder_url}?p={page}"
                    final_page_url, html_text = self._fetch_folder_page(
                        client,
                        page_url,
                        allowed_hosts=allowed_hosts,
                    )
                    page_title, page_items, page_subfolders, has_next_page = self._parse_folder_page(
                        final_page_url,
                        html_text,
                        folder_id=folder_id,
                        current_page=page,
                        allow_any_host=allow_any_host,
                        allowed_hosts=allowed_hosts,
                    )
                    if depth == 0 and page == 1 and not root_title:
                        root_title = page_title
                    added_on_page = 0
                    for item in page_items:
                        if item["item_id"] not in seen_items:
                            seen_items[item["item_id"]] = item
                            added_on_page += 1
                            if len(seen_items) >= _MAX_FOLDER_FILES:
                                break
                    if depth < _MAX_FOLDER_DEPTH:
                        for sub_url, sub_id in page_subfolders:
                            if sub_id not in visited_folders and sub_id not in queued_folders:
                                queued_folders.add(sub_id)
                                queue.append((sub_url, sub_id, depth + 1))
                    if (
                        len(seen_items) >= _MAX_FOLDER_FILES
                        or fetched_requests >= _MAX_FOLDER_REQUESTS
                        or not has_next_page
                        or (page > 1 and added_on_page == 0)
                    ):
                        break

        files = list(seen_items.values())
        if not files:
            raise VidoyEmbedError("Folder Vidoy tidak memiliki video yang dapat diunduh.")
        if len(files) == 1:
            only = files[0]
            try:
                resolved = (
                    self.resolve_any(only["source_url"])
                    if allow_any_host
                    else self.resolve(only["source_url"])
                )
            except VidoyEmbedError:
                resolved = self.resolve_folder_item(
                    clean,
                    only["item_id"],
                    allow_any_host=allow_any_host,
                )
            return {
                "kind": "resolved_direct",
                "title": resolved.file_name,
                "files": [{
                    "item_id": resolved.item_id,
                    "source_url": resolved.source_url,
                    "file_name": resolved.file_name,
                    "size_bytes": resolved.size_bytes,
                    "thumbnail_url": resolved.thumbnail_url or only["thumbnail_url"],
                    "direct_url": resolved.direct_url,
                    "headers": dict(resolved.headers),
                }],
            }
        return {
            "kind": "album",
            "title": root_title or _safe_name("", root_folder_id),
            "files": [
                {
                    "item_id": item["item_id"],
                    "source_url": item["source_url"],
                    "file_name": item["file_name"],
                    "size_bytes": None,
                    "thumbnail_url": item["thumbnail_url"],
                }
                for item in files
            ],
        }

    def resolve_folder_item(
        self,
        folder_source: object,
        item_id: str,
        *,
        allow_any_host: bool = False,
    ) -> ResolvedDirectFile:
        clean_folder = self.normalize_folder_source(folder_source, allow_any_host=allow_any_host)
        clean_item_id = str(item_id or "").strip()
        if not _EMBED_ID.fullmatch(clean_item_id):
            raise VidoyEmbedError("Identitas video Vidoy tidak valid.")
        host = (urlsplit(clean_folder).hostname or "").lower().rstrip(".")
        d_url = urlunsplit(("https", host, f"/d/{clean_item_id}", "", ""))
        e_url = urlunsplit(("https", host, f"/e/{clean_item_id}", "", ""))
        try:
            return self.resolve_any(d_url) if allow_any_host else self.resolve(d_url)
        except VidoyEmbedError:
            return self.resolve_any(e_url) if allow_any_host else self.resolve(e_url)
