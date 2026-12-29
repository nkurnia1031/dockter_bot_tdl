"""Resolve Vidoy embed URLs (tribunvideo.com, twgd.online, xapd.online, and mirrors) to direct MP4 links and headers."""

from __future__ import annotations

import html
import ipaddress
import re
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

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
        if self.is_supported_url(raw):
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
        redirect_match = _LOCATION_REPLACE.search(embed_html) or _META_REFRESH.search(embed_html)
        if redirect_match and not _SRC_VAR.search(embed_html):
            candidate = urljoin(embed_url, html.unescape(redirect_match.group(1).strip()))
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

    def resolve_any(self, source: object, *, check_dns: bool = True) -> ResolvedDirectFile:
        """Explicitly resolve any public HTTP/HTTPS URL as a Vidoy embed page.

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

        allowed_hosts = self._allowed_hosts_for(host, check_dns=check_dns)
        parts = [part for part in parsed.path.split("/") if part]
        item_id = parts[-1] if parts and _EMBED_ID.fullmatch(parts[-1]) else "video"
        clean_source = "" if (parsed.query or parsed.fragment) else urlunsplit(("https", host, parsed.path or "/", "", ""))
        with self._client(timeout=15.0) as client:
            embed_url = urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))
            embed_html = ""
            for _ in range(4):
                try:
                    if hasattr(client, "stream"):
                        with client.stream("GET", embed_url) as resp:
                            if resp.status_code in {301, 302, 303, 307, 308}:
                                loc = str(resp.headers.get("location") or "").strip()
                                if not loc:
                                    raise VidoyEmbedError("Redirect halaman Vidoy tidak valid.")
                                embed_url = _require_embed_url(
                                    urljoin(embed_url, loc),
                                    message="Redirect halaman Vidoy mengarah ke host tidak diizinkan.",
                                    allowed_hosts=allowed_hosts,
                                )
                                continue
                            if resp.status_code >= 400:
                                raise VidoyEmbedError(f"Halaman Vidoy mengembalikan HTTP {resp.status_code}.")
                            ctype = str(resp.headers.get("content-type") or "").lower()
                            if ctype and "text/html" not in ctype:
                                raise VidoyEmbedError("URL bukan halaman HTML player Vidoy.")
                            chunks: list[bytes] = []
                            total = 0
                            for chunk in resp.iter_bytes():
                                chunks.append(chunk)
                                total += len(chunk)
                                if total >= _GENERIC_MAX_HTML_BYTES:
                                    break
                            embed_html = b"".join(chunks)[:_GENERIC_MAX_HTML_BYTES].decode("utf-8", "replace")
                            break
                    else:
                        resp = client.get(embed_url)
                        if resp.status_code in {301, 302, 303, 307, 308}:
                            loc = str(resp.headers.get("location") or "").strip()
                            if not loc:
                                raise VidoyEmbedError("Redirect halaman Vidoy tidak valid.")
                            embed_url = _require_embed_url(
                                urljoin(embed_url, loc),
                                message="Redirect halaman Vidoy mengarah ke host tidak diizinkan.",
                                allowed_hosts=allowed_hosts,
                            )
                            continue
                        if resp.status_code >= 400:
                            raise VidoyEmbedError(f"Halaman Vidoy mengembalikan HTTP {resp.status_code}.")
                        ctype = str(resp.headers.get("content-type") or "").lower()
                        if ctype and "text/html" not in ctype:
                            raise VidoyEmbedError("URL bukan halaman HTML player Vidoy.")
                        embed_html = str(resp.text or "")[:_GENERIC_MAX_HTML_BYTES]
                        break
                except VidoyEmbedError:
                    raise
                except Exception as exc:
                    raise VidoyEmbedError("Gagal menghubungi halaman Vidoy.") from exc
            else:
                raise VidoyEmbedError("Terlalu banyak redirect pada halaman Vidoy.")

            return self._resolve_from_embed_html(
                client,
                clean_source=clean_source,
                item_id=item_id,
                embed_url=embed_url,
                embed_html=embed_html,
                allowed_hosts=allowed_hosts,
            )

    def try_resolve_generic(self, source: object, *, check_dns: bool = True) -> ResolvedDirectFile | None:
        """Probe an unknown direct URL and resolve it if it serves a Vidoy-style HTML player.

        Returns None (never raises) when the URL is a real direct file, non-Vidoy HTML,
        non-public host, or unreachable so callers can cleanly fall back to direct download.
        """
        if not self.is_generic_probe_candidate(source, check_dns=check_dns):
            return None
        raw = str(source or "").strip()
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        allowed_hosts = self._allowed_hosts_for(host, check_dns=check_dns)
        parts = [part for part in parsed.path.split("/") if part]
        item_id = parts[-1] if parts and _EMBED_ID.fullmatch(parts[-1]) else "video"
        clean_source = "" if (parsed.query or parsed.fragment) else urlunsplit(("https", host, parsed.path or "/", "", ""))
        try:
            with self._client(timeout=12.0) as client:
                embed_url = urlunsplit(("https", host, parsed.path or "/", parsed.query, ""))
                embed_html = ""
                for _ in range(4):
                    if hasattr(client, "stream"):
                        with client.stream("GET", embed_url) as resp:
                            if resp.status_code in {301, 302, 303, 307, 308}:
                                loc = str(resp.headers.get("location") or "").strip()
                                if not loc:
                                    return None
                                embed_url = _require_embed_url(
                                    urljoin(embed_url, loc),
                                    message="Redirect embed tidak diizinkan.",
                                    allowed_hosts=allowed_hosts,
                                )
                                continue
                            if resp.status_code != 200:
                                return None
                            ctype = str(resp.headers.get("content-type") or "").lower()
                            if "text/html" not in ctype:
                                return None
                            chunks: list[bytes] = []
                            total = 0
                            for chunk in resp.iter_bytes():
                                chunks.append(chunk)
                                total += len(chunk)
                                if total >= _GENERIC_MAX_HTML_BYTES:
                                    break
                            embed_html = b"".join(chunks)[:_GENERIC_MAX_HTML_BYTES].decode("utf-8", "replace")
                            break
                    else:
                        resp = client.get(embed_url)
                        if resp.status_code in {301, 302, 303, 307, 308}:
                            loc = str(resp.headers.get("location") or "").strip()
                            if not loc:
                                return None
                            embed_url = _require_embed_url(
                                urljoin(embed_url, loc),
                                message="Redirect embed tidak diizinkan.",
                                allowed_hosts=allowed_hosts,
                            )
                            continue
                        if resp.status_code != 200:
                            return None
                        ctype = str(resp.headers.get("content-type") or "").lower()
                        if "text/html" not in ctype:
                            return None
                        embed_html = str(resp.text or "")[:_GENERIC_MAX_HTML_BYTES]
                        break
                else:
                    return None

                has_vidoy_sig = (
                    bool(_SRC_VAR.search(embed_html))
                    or "videq_iframe" in embed_html
                    or bool(_PLAYER_PATH.search(embed_html))
                )
                if not has_vidoy_sig:
                    return None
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
