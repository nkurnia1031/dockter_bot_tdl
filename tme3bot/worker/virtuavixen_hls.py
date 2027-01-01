"""VirtuaVixen (virtuavixen.com) model/video resolver and serial HLS ffmpeg runner."""

from __future__ import annotations

import html
import ipaddress
import json
import logging
import os
import queue
import re
import select
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from tme3bot.workspace_permissions import ensure_workspace_permissions


logger = logging.getLogger(__name__)

_VIRTUAVIXEN_HOSTS = frozenset({"virtuavixen.com", "www.virtuavixen.com"})
_CANONICAL_HOST = "virtuavixen.com"
_DEFAULT_REFERER = "https://virtuavixen.com/"
_DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
_SYSTEM_PREFIXES = (
    "/wp-admin",
    "/wp-json",
    "/wp-content",
    "/wp-includes",
    "/wp-login.php",
    "/feed",
    "/ai-porn-studio",
    "/submit-video",
)
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_BANDWIDTH_RE = re.compile(r"(?<![A-Z0-9-])BANDWIDTH=(\d+)\b", re.I)
_EXT_X_KEY_URI_RE = re.compile(r'#EXT-X-KEY:[^\r\n]*URI="([^"]+)"', re.I)
_TITLE_SUFFIX_RE = re.compile(r"\s+[–—\-|]\s+VirtuaVixen.*$", re.I)

_MAX_URL_LENGTH = 4096
_MAX_HTML_BYTES = 512 * 1024
_MAX_PLAYLIST_BYTES = 256 * 1024
_MAX_KEY_PROBE_BYTES = 64 * 1024
_MAX_REDIRECTS = 5
_MAX_MODEL_PAGES = 50
_MAX_MODEL_FILES = 500
_MAX_MODEL_REQUESTS = 60

_KEY_DENIED_MESSAGE = (
    "VirtuaVixen menolak akses kunci video (HTTP 403 / login required). "
    "Masukkan Cookie akun VirtuaVixen atau gunakan rute Tor."
)
_KEY_DECOY_MESSAGE = (
    "VirtuaVixen mengembalikan kunci dekripsi palsu (anti-bot / rate-limit sesi, login required). "
    "Refresh login VirtuaVixen di browser lalu perbarui Cookie atau coba rute Tor."
)


def _append_cache_buster(url: str) -> str:
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}_={int(time.time())}"


def _is_decoy_key(key_url: str, key_bytes: bytes) -> bool:
    if len(key_bytes) != 16:
        return False
    params = parse_qs(urlsplit(key_url).query)
    raw_optim = (params.get("stream_optim") or [""])[0]
    if not raw_optim:
        return False
    decoded = raw_optim.encode("utf-8", errors="ignore")[:16]
    if len(decoded) < 16:
        return False
    expected_decoy = bytes(b ^ 0xFF for b in decoded)
    return key_bytes == expected_decoy


def _rewrite_playlist_for_local_key(media_text: str, base_url: str, key_path: Path) -> str:
    """Rewrite #EXT-X-KEY URI to local key_path and absolutize any relative segment URIs."""
    lines: list[str] = []
    for raw_line in media_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            lines.append(raw_line)
        elif stripped.startswith("#EXT-X-KEY:"):
            lines.append(
                _EXT_X_KEY_URI_RE.sub(
                    lambda m: m.group(0).replace(m.group(1), str(key_path)),
                    raw_line,
                )
            )
        elif stripped.startswith("#"):
            lines.append(raw_line)
        else:
            lines.append(urljoin(base_url, stripped))
    return "\n".join(lines) + "\n"


class VirtuaVixenError(ValueError):
    """Safe, displayable VirtuaVixen resolution failure."""


def _strip_crlf(value: object) -> str:
    return str(value or "").replace("\r", "").replace("\n", "").replace("\x00", "").strip()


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


def _validate_virtuavixen_url(value: object, *, allow_system_paths: bool = False) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > _MAX_URL_LENGTH:
        raise VirtuaVixenError("URL VirtuaVixen tidak valid.")
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise VirtuaVixenError("URL VirtuaVixen tidak valid.")
    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise VirtuaVixenError("URL VirtuaVixen tidak valid.") from exc
    if (
        parsed.scheme.lower() != "https"
        or host not in _VIRTUAVIXEN_HOSTS
        or "@" in parsed.netloc
        or parsed.username
        or parsed.password
        or port not in (None, 443)
    ):
        raise VirtuaVixenError("Gunakan URL HTTPS virtuavixen.com yang valid.")
    raw_path = parsed.path or "/"
    decoded_path = unquote(raw_path)
    if "\\" in raw_path or "\\" in decoded_path:
        raise VirtuaVixenError("Path URL VirtuaVixen tidak valid.")
    raw_segments = [seg for seg in raw_path.split("/") if seg]
    decoded_segments = [seg for seg in decoded_path.split("/") if seg]
    if any(seg in {".", ".."} for seg in raw_segments) or any(
        seg in {".", ".."} for seg in decoded_segments
    ):
        raise VirtuaVixenError("Path URL VirtuaVixen tidak valid.")
    if not allow_system_paths:
        lower_path = decoded_path.lower()
        for prefix in _SYSTEM_PREFIXES:
            if lower_path == prefix or lower_path.startswith(prefix + "/"):
                raise VirtuaVixenError("URL sistem VirtuaVixen tidak didukung.")
    return raw


def _parse_page_url(value: object) -> tuple[str, str, int | None]:
    """Parse a VirtuaVixen page URL into (kind, slug, page_number)."""
    raw = _validate_virtuavixen_url(value, allow_system_paths=False)
    parsed = urlsplit(raw)
    parts = [part for part in parsed.path.split("/") if part]
    if not parts:
        raise VirtuaVixenError("URL harus mengarah ke halaman video atau model VirtuaVixen.")
    first = parts[0].lower()
    if first == "model":
        if len(parts) == 2 and _SLUG_RE.fullmatch(parts[1]):
            return "model", parts[1], None
        if (
            len(parts) == 4
            and _SLUG_RE.fullmatch(parts[1])
            and parts[2].lower() == "page"
            and parts[3].isdigit()
            and int(parts[3]) >= 1
        ):
            return "model", parts[1], int(parts[3])
        raise VirtuaVixenError("URL halaman model VirtuaVixen tidak valid.")
    if len(parts) == 1 and first not in {"page", "tag", "category", "author", "search"}:
        if _SLUG_RE.fullmatch(parts[0]):
            return "video", parts[0], None
    raise VirtuaVixenError("URL harus mengarah ke halaman video atau model VirtuaVixen.")


def _sanitize_thumbnail_url(page_url: str, raw_src: object) -> str:
    raw = str(raw_src or "").strip()
    if not raw or raw.lower().startswith("data:"):
        return ""
    candidate = urljoin(page_url, raw)
    if len(candidate) > _MAX_URL_LENGTH:
        return ""
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() != "https"
        or not host
        or "@" in parsed.netloc
        or parsed.username
        or parsed.password
        or port not in (None, 443)
    ):
        return ""
    if not _is_public_host_lexical(host):
        return ""
    return candidate


def _clean_title_text(raw: object) -> str:
    text = html.unescape(" ".join(str(raw or "").split())).strip()
    text = _TITLE_SUFFIX_RE.sub("", text).strip()
    return text


def _safe_name(value: object, fallback: str) -> str:
    name = _clean_title_text(value)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if name in {"", ".", ".."}:
        name = fallback
    return name[:240]


def _safe_mp4_filename(value: object, fallback_slug: str) -> str:
    base = _safe_name(value, fallback_slug or "video")
    if base.lower().endswith(".mp4"):
        stem = base[:-4].strip(" .") or fallback_slug or "video"
        return f"{stem[:236]}.mp4"
    return f"{base[:236]}.mp4"


def hls_output_mp4_path(destination: Path) -> Path:
    """Ensure VirtuaVixen HLS output always ends with .mp4."""
    dest = Path(destination)
    if dest.suffix.lower() == ".mp4":
        return dest
    if dest.suffix:
        return dest.with_suffix(".mp4")
    return dest.with_name(f"{dest.name}.mp4")


def _extract_heading_text(tag: Any) -> str:
    # Avoid including inline <svg><title>...</title></svg> badges in heading text.
    clone = BeautifulSoup(str(tag), "html.parser")
    for svg in clone.find_all("svg"):
        svg.decompose()
    return _clean_title_text(clone.get_text(" ", strip=True))


def _is_age_gate_heading(tag: Any, text: str) -> bool:
    lower = text.lower()
    if "are you 18" in lower or "18 or older" in lower or "age verification" in lower:
        return True
    node = tag
    for _ in range(4):
        parent = getattr(node, "parent", None)
        if parent is None:
            break
        node = parent
        attrs_blob = " ".join(
            [
                str(node.get("id") or ""),
                " ".join(node.get("class") or []) if isinstance(node.get("class"), list) else str(node.get("class") or ""),
            ]
        ).lower()
        if any(token in attrs_blob for token in ("age-gate", "agegate", "age_gate", "modal")):
            return True
    return False


def _extract_video_title(soup: BeautifulSoup, fallback_slug: str) -> str:
    for heading in soup.find_all("h1"):
        text = _extract_heading_text(heading)
        if text and not _is_age_gate_heading(heading, text):
            return text
    title_tag = soup.find("title")
    if title_tag is not None:
        text = _clean_title_text(title_tag.get_text(" ", strip=True))
        if text:
            return text
    return fallback_slug


def _extract_model_title(soup: BeautifulSoup, fallback_slug: str) -> str:
    for heading in soup.find_all("h1"):
        text = _extract_heading_text(heading)
        if text and not _is_age_gate_heading(heading, text):
            return text
    title_tag = soup.find("title")
    if title_tag is not None:
        text = _clean_title_text(title_tag.get_text(" ", strip=True))
        if text:
            return text
    return fallback_slug


def _extract_fv_player_data_item(soup: BeautifulSoup) -> dict[str, Any]:
    for tag in soup.find_all(attrs={"data-item": True}):
        raw_attr = str(tag.get("data-item") or "").strip()
        if not raw_attr:
            continue
        for candidate in (raw_attr, html.unescape(raw_attr)):
            try:
                parsed = json.loads(candidate)
            except ValueError:
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("sources"), list):
                return parsed
    raise VirtuaVixenError("Metadata player video VirtuaVixen tidak ditemukan pada halaman.")


def _select_highest_bandwidth_variant(master_url: str, playlist_text: str) -> str | None:
    lines = [line.strip() for line in playlist_text.splitlines()]
    best_bandwidth = -1
    best_uri = ""
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.upper().startswith("#EXT-X-STREAM-INF:"):
            bw_match = _BANDWIDTH_RE.search(line)
            bandwidth = int(bw_match.group(1)) if bw_match else 0
            next_idx = index + 1
            while next_idx < len(lines) and (not lines[next_idx] or lines[next_idx].startswith("#")):
                next_idx += 1
            if next_idx < len(lines):
                candidate_uri = lines[next_idx]
                if bandwidth >= best_bandwidth:
                    best_bandwidth = bandwidth
                    best_uri = candidate_uri
                index = next_idx + 1
                continue
        index += 1
    if not best_uri:
        return None
    resolved = urljoin(master_url, best_uri)
    return _validate_virtuavixen_url(resolved, allow_system_paths=True)


class VirtuaVixenResolver:
    """Resolver for VirtuaVixen model pages and single video HLS streams."""

    def __init__(self, *, client_factory: Callable[..., Any] = httpx.Client) -> None:
        self.client_factory = client_factory

    @staticmethod
    def is_supported_url(value: object) -> bool:
        try:
            _parse_page_url(value)
            return True
        except VirtuaVixenError:
            return False

    @staticmethod
    def is_model_url(value: object) -> bool:
        try:
            kind, _, _ = _parse_page_url(value)
            return kind == "model"
        except VirtuaVixenError:
            return False

    @staticmethod
    def normalize_source(value: object) -> str:
        kind, slug, _ = _parse_page_url(value)
        if kind == "model":
            return urlunsplit(("https", _CANONICAL_HOST, f"/model/{slug}/", "", ""))
        return urlunsplit(("https", _CANONICAL_HOST, f"/{slug}/", "", ""))

    @staticmethod
    def _normalize_model_page_url(value: object, expected_slug: str) -> str:
        kind, slug, page_num = _parse_page_url(value)
        if kind != "model" or slug.lower() != expected_slug.lower():
            raise VirtuaVixenError("URL pagination model VirtuaVixen tidak sesuai.")
        if page_num and page_num > 1:
            return urlunsplit(("https", _CANONICAL_HOST, f"/model/{slug}/page/{page_num}/", "", ""))
        return urlunsplit(("https", _CANONICAL_HOST, f"/model/{slug}/", "", ""))

    def _client(self, *, proxy_url: str | None = None, timeout: float = 20.0) -> Any:
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "follow_redirects": False,
            "trust_env": False,
            "headers": {
                "User-Agent": _DEFAULT_UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        }
        clean_proxy = _strip_crlf(proxy_url or "")
        if clean_proxy:
            kwargs["proxy"] = clean_proxy
        return self.client_factory(**kwargs)

    @staticmethod
    def _read_bounded_bytes(response: Any, max_bytes: int) -> bytes:
        raw_cl = str(response.headers.get("content-length") or "").strip()
        if raw_cl.isdigit() and int(raw_cl) > max_bytes:
            raise VirtuaVixenError("Ukuran respons VirtuaVixen melebihi batas.")
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            if not chunk:
                continue
            total += len(chunk)
            if total > max_bytes:
                raise VirtuaVixenError("Ukuran respons VirtuaVixen melebihi batas.")
            chunks.append(chunk)
        return b"".join(chunks)

    def _request_with_redirects(
        self,
        client: Any,
        url: str,
        *,
        cookie: str = "",
        referer: str = "",
        allow_system_paths: bool = False,
        max_bytes: int = _MAX_HTML_BYTES,
        require_html: bool = False,
    ) -> tuple[str, int, dict[str, str], bytes]:
        current = _validate_virtuavixen_url(url, allow_system_paths=allow_system_paths)
        headers: dict[str, str] = {}
        clean_referer = _strip_crlf(referer)
        clean_cookie = _strip_crlf(cookie)
        if clean_referer:
            headers["Referer"] = clean_referer
        if clean_cookie:
            headers["Cookie"] = clean_cookie

        for _ in range(_MAX_REDIRECTS + 1):
            try:
                with client.stream("GET", current, headers=headers) as response:
                    status_code = int(response.status_code)
                    resp_headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
                    if status_code in {301, 302, 303, 307, 308}:
                        location = resp_headers.get("location", "").strip()
                        if not location:
                            raise VirtuaVixenError("Pengalihan URL VirtuaVixen tidak valid.")
                        target = urljoin(current, location)
                        current = _validate_virtuavixen_url(
                            target, allow_system_paths=allow_system_paths
                        )
                        continue
                    if require_html and 200 <= status_code < 300:
                        content_type = resp_headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        if not (
                            content_type == "text/html"
                            or content_type.startswith("application/xhtml")
                        ):
                            raise VirtuaVixenError("Respons halaman VirtuaVixen bukan HTML yang valid.")
                    body = self._read_bounded_bytes(response, max_bytes)
                    return current, status_code, resp_headers, body
            except VirtuaVixenError:
                raise
            except Exception as exc:
                raise VirtuaVixenError("Gagal menghubungi server VirtuaVixen.") from exc
        raise VirtuaVixenError("Pengalihan URL VirtuaVixen terlalu banyak.")

    def _fetch_html(
        self,
        client: Any,
        url: str,
        *,
        cookie: str = "",
        referer: str = "",
    ) -> tuple[str, BeautifulSoup]:
        final_url, status_code, _headers, body = self._request_with_redirects(
            client,
            url,
            cookie=cookie,
            referer=referer,
            allow_system_paths=False,
            max_bytes=_MAX_HTML_BYTES,
            require_html=True,
        )
        if status_code in {401, 403}:
            raise VirtuaVixenError("VirtuaVixen menolak akses ke halaman (HTTP 403).")
        if status_code == 404:
            raise VirtuaVixenError("Halaman VirtuaVixen tidak ditemukan (HTTP 404).")
        if status_code >= 400:
            raise VirtuaVixenError(f"Halaman VirtuaVixen gagal dimuat (HTTP {status_code}).")
        return final_url, BeautifulSoup(body.decode("utf-8", errors="replace"), "html.parser")

    def _fetch_playlist(
        self,
        client: Any,
        url: str,
        *,
        cookie: str = "",
        referer: str = _DEFAULT_REFERER,
    ) -> tuple[str, str]:
        final_url, status_code, headers, body = self._request_with_redirects(
            client,
            url,
            cookie=cookie,
            referer=referer,
            allow_system_paths=True,
            max_bytes=_MAX_PLAYLIST_BYTES,
            require_html=False,
        )
        text = body.decode("utf-8", errors="replace")
        if status_code == 403 or headers.get("x-vv-guard") or "login required" in text.lower():
            raise VirtuaVixenError(_KEY_DENIED_MESSAGE)
        if status_code >= 400:
            raise VirtuaVixenError(f"Playlist HLS VirtuaVixen gagal dimuat (HTTP {status_code}).")
        if "#EXTM3U" not in text:
            raise VirtuaVixenError("Respons playlist HLS VirtuaVixen tidak valid.")
        return final_url, text

    def _probe_key_uri(
        self,
        client: Any,
        key_url: str,
        *,
        cookie: str = "",
        referer: str = _DEFAULT_REFERER,
    ) -> bytes:
        bust_url = _append_cache_buster(key_url)
        _final_url, status_code, headers, body = self._request_with_redirects(
            client,
            bust_url,
            cookie=cookie,
            referer=referer,
            allow_system_paths=True,
            max_bytes=_MAX_KEY_PROBE_BYTES,
            require_html=False,
        )
        body_lower = body.decode("utf-8", errors="replace").lower()
        if status_code == 403 or headers.get("x-vv-guard") or "login required" in body_lower:
            raise VirtuaVixenError(_KEY_DENIED_MESSAGE)
        if status_code >= 400:
            raise VirtuaVixenError(f"Kunci stream VirtuaVixen gagal diakses (HTTP {status_code}).")
        if len(body) != 16:
            raise VirtuaVixenError("Kunci dekripsi HLS VirtuaVixen tidak valid.")
        if _is_decoy_key(key_url, body):
            raise VirtuaVixenError(_KEY_DECOY_MESSAGE)
        return body

    def preview(
        self,
        source: object,
        *,
        cookie: str = "",
        proxy_url: str | None = None,
    ) -> dict[str, Any]:
        kind, slug, _ = _parse_page_url(source)
        clean_source = self.normalize_source(source)
        effective_cookie = _strip_crlf(cookie) or _strip_crlf(os.environ.get("VIRTUAVIXEN_COOKIE", ""))
        if kind == "model":
            return self._preview_model(
                clean_source,
                slug,
                cookie=effective_cookie,
                proxy_url=proxy_url,
            )
        return self._preview_video(
            clean_source,
            slug,
            cookie=effective_cookie,
            proxy_url=proxy_url,
        )

    def _preview_model(
        self,
        clean_source: str,
        model_slug: str,
        *,
        cookie: str = "",
        proxy_url: str | None = None,
    ) -> dict[str, Any]:
        visited: set[str] = set()
        items: dict[str, dict[str, Any]] = {}
        album_title = model_slug
        current_url: str | None = clean_source
        pages_crawled = 0
        requests_made = 0

        with self._client(proxy_url=proxy_url) as client:
            while (
                current_url
                and current_url not in visited
                and pages_crawled < _MAX_MODEL_PAGES
                and requests_made < _MAX_MODEL_REQUESTS
                and len(items) < _MAX_MODEL_FILES
            ):
                visited.add(current_url)
                requests_made += 1
                final_url, soup = self._fetch_html(
                    client,
                    current_url,
                    cookie=cookie,
                    referer=_DEFAULT_REFERER,
                )
                pages_crawled += 1
                if pages_crawled == 1:
                    album_title = _safe_name(_extract_model_title(soup, model_slug), model_slug)

                for article in soup.find_all("article", class_="vve-card"):
                    if len(items) >= _MAX_MODEL_FILES:
                        break
                    link = article.find("a", class_="vve-card__link", href=True) or article.find("a", href=True)
                    if link is None:
                        continue
                    raw_href = urljoin(final_url, str(link.get("href") or "").strip())
                    try:
                        item_kind, item_slug, _ = _parse_page_url(raw_href)
                    except VirtuaVixenError:
                        continue
                    if item_kind != "video" or item_slug in items:
                        continue
                    item_url = urlunsplit(("https", _CANONICAL_HOST, f"/{item_slug}/", "", ""))

                    img = article.find("img", class_="vve-card__img") or article.find("img")
                    thumb = ""
                    if img is not None:
                        for attr in ("data-src", "data-lazy-src", "data-original", "src"):
                            candidate = _sanitize_thumbnail_url(final_url, img.get(attr))
                            if candidate:
                                thumb = candidate
                                break

                    title = _clean_title_text(link.get("aria-label") or "")
                    if not title:
                        h3 = article.find("h3")
                        if h3 is not None:
                            title = _clean_title_text(h3.get_text(" ", strip=True))
                    if not title and img is not None:
                        title = _clean_title_text(img.get("alt") or "")
                    if not title:
                        title = _clean_title_text(link.get_text(" ", strip=True))

                    items[item_slug] = {
                        "item_id": item_slug,
                        "source_url": item_url,
                        "file_name": _safe_mp4_filename(title, item_slug),
                        "size_bytes": None,
                        "thumbnail_url": thumb,
                    }

                next_link = soup.select_one("a.next.page-numbers[href]")
                if next_link is None:
                    current_url = None
                    continue
                next_href = urljoin(final_url, str(next_link.get("href") or "").strip())
                try:
                    next_normalized = self._normalize_model_page_url(next_href, model_slug)
                except VirtuaVixenError:
                    current_url = None
                    continue
                current_url = None if next_normalized in visited else next_normalized

        files = list(items.values())
        if not files:
            raise VirtuaVixenError("Halaman model VirtuaVixen tidak berisi video yang dapat dibaca.")
        if len(files) == 1:
            return {
                "kind": "resolved_direct",
                "title": files[0]["file_name"],
                "files": files,
            }
        return {
            "kind": "album",
            "title": album_title,
            "files": files,
        }

    def _preview_video(
        self,
        clean_source: str,
        slug: str,
        *,
        cookie: str = "",
        proxy_url: str | None = None,
    ) -> dict[str, Any]:
        with self._client(proxy_url=proxy_url) as client:
            final_url, soup = self._fetch_html(
                client,
                clean_source,
                cookie=cookie,
                referer=_DEFAULT_REFERER,
            )
        title = _extract_video_title(soup, slug)
        file_name = _safe_mp4_filename(title, slug)
        data_item = _extract_fv_player_data_item(soup)
        sources = data_item.get("sources") or []
        first_src = ""
        for entry in sources:
            if isinstance(entry, dict) and str(entry.get("src") or "").strip():
                first_src = str(entry["src"]).strip()
                break
        if not first_src:
            raise VirtuaVixenError("Sumber stream HLS VirtuaVixen tidak ditemukan.")
        _validate_virtuavixen_url(urljoin(final_url, first_src), allow_system_paths=True)

        thumb = _sanitize_thumbnail_url(final_url, data_item.get("splash"))
        if not thumb:
            og_img = soup.find("meta", attrs={"property": "og:image"})
            if og_img is not None:
                thumb = _sanitize_thumbnail_url(final_url, og_img.get("content"))

        return {
            "kind": "resolved_direct",
            "title": file_name,
            "files": [
                {
                    "item_id": slug,
                    "source_url": clean_source,
                    "file_name": file_name,
                    "size_bytes": None,
                    "thumbnail_url": thumb,
                }
            ],
        }

    def resolve_stream(
        self,
        source_url: object,
        *,
        cookie: str = "",
        proxy_url: str | None = None,
    ) -> dict[str, Any]:
        kind, slug, _ = _parse_page_url(source_url)
        if kind != "video":
            raise VirtuaVixenError("URL stream VirtuaVixen harus mengarah ke halaman video tunggal.")
        clean_source = self.normalize_source(source_url)
        effective_cookie = _strip_crlf(cookie) or _strip_crlf(os.environ.get("VIRTUAVIXEN_COOKIE", ""))

        with self._client(proxy_url=proxy_url) as client:
            final_page_url, soup = self._fetch_html(
                client,
                clean_source,
                cookie=effective_cookie,
                referer=_DEFAULT_REFERER,
            )
            title = _extract_video_title(soup, slug)
            file_name = _safe_mp4_filename(title, slug)
            data_item = _extract_fv_player_data_item(soup)
            sources = data_item.get("sources") or []
            stream_src = ""
            for entry in sources:
                if isinstance(entry, dict) and str(entry.get("src") or "").strip():
                    stream_src = str(entry["src"]).strip()
                    break
            if not stream_src:
                raise VirtuaVixenError("Sumber stream HLS VirtuaVixen tidak ditemukan.")
            validated_master = _validate_virtuavixen_url(
                urljoin(final_page_url, stream_src),
                allow_system_paths=True,
            )

            final_master_url, master_text = self._fetch_playlist(
                client,
                validated_master,
                cookie=effective_cookie,
                referer=_DEFAULT_REFERER,
            )
            variant_url = _select_highest_bandwidth_variant(final_master_url, master_text)
            if variant_url:
                selected_url, media_text = self._fetch_playlist(
                    client,
                    variant_url,
                    cookie=effective_cookie,
                    referer=_DEFAULT_REFERER,
                )
            else:
                selected_url, media_text = final_master_url, master_text

            validated_key_urls: list[str] = []
            seen_key_urls: set[str] = set()
            for key_match in _EXT_X_KEY_URI_RE.finditer(media_text):
                key_url = _validate_virtuavixen_url(
                    urljoin(selected_url, key_match.group(1).strip()),
                    allow_system_paths=True,
                )
                if key_url not in seen_key_urls:
                    seen_key_urls.add(key_url)
                    validated_key_urls.append(key_url)
            verified_key_bytes: bytes | None = None
            if validated_key_urls:
                verified_key_bytes = self._probe_key_uri(
                    client,
                    validated_key_urls[0],
                    cookie=effective_cookie,
                    referer=_DEFAULT_REFERER,
                )

        return {
            "stream_url": selected_url,
            "file_name": file_name,
            "referer": _DEFAULT_REFERER,
            "cookie": effective_cookie,
            "media_text": media_text if len(validated_key_urls) == 1 else "",
            "key_bytes": verified_key_bytes if len(validated_key_urls) == 1 else None,
        }


def build_virtuavixen_hls_ffmpeg_command(
    *,
    hls_url: str,
    output_part_path: Path,
    proxy_url: str | None = None,
    cookie: str = "",
    referer: str = _DEFAULT_REFERER,
    local_m3u8_path: Path | None = None,
) -> list[str]:
    """Build ffmpeg remux command for VirtuaVixen HLS streams with strict URL allowlist."""
    use_local = local_m3u8_path is not None
    clean_url = str(local_m3u8_path) if use_local else _validate_virtuavixen_url(hls_url, allow_system_paths=True)
    whitelist = "file,https,tls,tcp,crypto,http" if use_local else "https,tls,tcp,crypto,http"
    cmd: list[str] = [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-protocol_whitelist",
        whitelist,
    ]
    if use_local:
        cmd.extend(["-allowed_extensions", "ALL"])
    cmd.extend(["-rw_timeout", "30000000"])
    clean_proxy = _strip_crlf(proxy_url or "")
    if clean_proxy:
        cmd.extend(["-http_proxy", clean_proxy])
    if not use_local:
        header_lines: list[str] = []
        clean_referer = _strip_crlf(referer or _DEFAULT_REFERER)
        clean_cookie = _strip_crlf(cookie or "")
        if clean_referer:
            header_lines.append(f"Referer: {clean_referer}")
        if clean_cookie:
            header_lines.append(f"Cookie: {clean_cookie}")
        if header_lines:
            cmd.extend(["-headers", "\r\n".join(header_lines) + "\r\n"])
    cmd.extend(
        [
            "-i",
            clean_url,
            "-c",
            "copy",
            "-bsf:a",
            "aac_adtstoasc",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(output_part_path),
        ]
    )
    return cmd


def _default_ffmpeg_runner(
    cmd: list[str],
    cancel_event: threading.Event,
    progress_cb: Callable[[int], None],
) -> int:
    def _lower_priority() -> None:
        try:
            os.nice(10)
        except Exception:
            pass

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        preexec_fn=_lower_priority if os.name == "posix" else None,
    )
    try:
        assert proc.stdout is not None
        last_bytes = 0
        while True:
            if cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return -15
            ready, _, _ = select.select([proc.stdout], [], [], 0.5)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                break
            if line.startswith("total_size="):
                raw = line.split("=", 1)[1].strip()
                if raw.isdigit():
                    val = int(raw)
                    if val > last_bytes:
                        last_bytes = val
                        progress_cb(val)
        return int(proc.wait())
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@dataclass
class _VirtuaVixenJob:
    gid: str
    source_url: str
    destination: Path
    proxy_url: str | None
    optional_cookie: str


class VirtuaVixenHlsRunner:
    """Runs VirtuaVixen HLS downloads strictly serially (max 1 ffmpeg process per worker)."""

    def __init__(
        self,
        *,
        resolver: VirtuaVixenResolver | None = None,
        on_update: Callable[[str, dict[str, Any]], None],
        ffmpeg_runner: Callable[[list[str], threading.Event, Callable[[int], None]], int] | None = None,
        workspace_root: Path | None = None,
    ) -> None:
        self._resolver = resolver or VirtuaVixenResolver()
        self._on_update = on_update
        self._ffmpeg_runner = ffmpeg_runner or _default_ffmpeg_runner
        self._workspace_root = workspace_root or Path(
            os.environ.get("UTILITY_WORKSPACE_ROOT", "/workspace")
        )
        self._queue: queue.Queue[_VirtuaVixenJob | None] = queue.Queue()
        self._lock = threading.Lock()
        self._queued_or_active: set[str] = set()
        self._cancelled: set[str] = set()
        self._paused: set[str] = set()
        self._active_gid: str | None = None
        self._active_cancel = threading.Event()
        self._closed = False
        self._thread = threading.Thread(
            target=self._worker_loop,
            name="virtuavixen-hls-runner",
            daemon=True,
        )
        self._thread.start()

    def is_managed(self, gid: str) -> bool:
        with self._lock:
            return gid in self._queued_or_active

    def enqueue(
        self,
        *,
        gid: str,
        source_url: str,
        destination: Path,
        proxy_url: str | None = None,
        optional_cookie: str = "",
    ) -> bool:
        with self._lock:
            if self._closed or gid in self._queued_or_active:
                return False
            self._queued_or_active.add(gid)
            self._cancelled.discard(gid)
            self._paused.discard(gid)
        self._on_update(
            gid,
            {
                "status": "waiting",
                "reason_code": "",
                "reason_message": "Antre unduhan HLS VirtuaVixen (1/worker)",
            },
        )
        self._queue.put(
            _VirtuaVixenJob(
                gid=gid,
                source_url=source_url,
                destination=Path(destination),
                proxy_url=_strip_crlf(proxy_url or "") or None,
                optional_cookie=_strip_crlf(optional_cookie),
            )
        )
        return True

    def cancel(self, gid: str, *, paused: bool = False) -> bool:
        with self._lock:
            if gid not in self._queued_or_active:
                return False
            if paused:
                self._paused.add(gid)
            else:
                self._cancelled.add(gid)
            if self._active_gid == gid:
                self._active_cancel.set()
            return True

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._active_cancel.set()
        self._queue.put(None)
        self._thread.join(timeout=5)

    def _worker_loop(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            pre_status: str | None = None
            with self._lock:
                if job.gid in self._cancelled:
                    self._queued_or_active.discard(job.gid)
                    self._cancelled.discard(job.gid)
                    self._paused.discard(job.gid)
                    pre_status = "removed"
                elif job.gid in self._paused:
                    self._queued_or_active.discard(job.gid)
                    self._paused.discard(job.gid)
                    pre_status = "paused"
                else:
                    self._active_gid = job.gid
                    self._active_cancel.clear()

            if pre_status == "removed":
                self._on_update(
                    job.gid,
                    {
                        "status": "removed",
                        "reason_code": "CANCELLED_BY_OPERATOR",
                        "reason_message": "Dibatalkan operator.",
                        "download_speed": 0,
                    },
                )
                continue
            if pre_status == "paused":
                self._on_update(
                    job.gid,
                    {
                        "status": "paused",
                        "reason_code": "OPERATOR_PAUSED",
                        "reason_message": "Dijeda operator.",
                        "download_speed": 0,
                    },
                )
                continue

            try:
                self._run_job(job)
            except Exception as exc:
                logger.warning("Unexpected error in VirtuaVixen HLS runner for %s: %s", job.gid, type(exc).__name__)
                try:
                    self._on_update(
                        job.gid,
                        {
                            "status": "error",
                            "reason_code": "VIRTUAVIXEN_HLS_FAILED",
                            "reason_message": "Gagal memproses stream HLS VirtuaVixen.",
                            "download_speed": 0,
                        },
                    )
                except Exception:
                    pass
            finally:
                with self._lock:
                    self._active_gid = None
                    self._queued_or_active.discard(job.gid)
                    self._cancelled.discard(job.gid)
                    self._paused.discard(job.gid)

    def _finish_interrupted(self, gid: str, part_path: Path) -> None:
        part_path.unlink(missing_ok=True)
        with self._lock:
            is_paused = gid in self._paused and gid not in self._cancelled
        if is_paused:
            self._on_update(
                gid,
                {
                    "status": "paused",
                    "reason_code": "OPERATOR_PAUSED",
                    "reason_message": "Dijeda operator.",
                    "download_speed": 0,
                },
            )
        else:
            self._on_update(
                gid,
                {
                    "status": "removed",
                    "reason_code": "CANCELLED_BY_OPERATOR",
                    "reason_message": "Dibatalkan operator.",
                    "download_speed": 0,
                },
            )

    def _validate_workspace_paths(self, destination: Path) -> tuple[Path, Path]:
        root = self._workspace_root.resolve()
        final_path = hls_output_mp4_path(destination)
        part_path = final_path.with_name(f".{final_path.stem}.part.mp4")
        if final_path.is_symlink() or part_path.is_symlink():
            raise VirtuaVixenError("Path tujuan VirtuaVixen tidak boleh berupa symlink.")
        try:
            resolved_parent = final_path.parent.resolve(strict=False)
            resolved_parent.relative_to(root)
            resolved_final = final_path.resolve(strict=False)
            resolved_final.relative_to(root)
            resolved_part = part_path.resolve(strict=False)
            resolved_part.relative_to(root)
        except ValueError as exc:
            raise VirtuaVixenError("Path tujuan VirtuaVixen harus berada di dalam /workspace.") from exc
        return resolved_final, resolved_part

    def _run_job(self, job: _VirtuaVixenJob) -> None:
        try:
            final_path, part_path = self._validate_workspace_paths(job.destination)
        except VirtuaVixenError as exc:
            self._on_update(
                job.gid,
                {
                    "status": "error",
                    "reason_code": "INVALID_DESTINATION",
                    "reason_message": str(exc),
                    "download_speed": 0,
                },
            )
            return

        self._on_update(
            job.gid,
            {
                "status": "active",
                "reason_code": "",
                "reason_message": "Menyiapkan stream HLS VirtuaVixen...",
            },
        )
        try:
            stream = self._resolver.resolve_stream(
                job.source_url,
                cookie=job.optional_cookie,
                proxy_url=job.proxy_url,
            )
        except VirtuaVixenError as exc:
            if self._active_cancel.is_set():
                self._finish_interrupted(job.gid, part_path)
                return
            msg = str(exc)
            code = "VIRTUAVIXEN_ACCESS_DENIED" if "403" in msg or "login required" in msg.lower() else "VIRTUAVIXEN_STREAM_FAILED"
            self._on_update(
                job.gid,
                {
                    "status": "error",
                    "reason_code": code,
                    "reason_message": msg,
                    "download_speed": 0,
                },
            )
            return

        if self._active_cancel.is_set():
            self._finish_interrupted(job.gid, part_path)
            return

        final_path.parent.mkdir(parents=True, exist_ok=True)
        # Re-verify parent containment after mkdir in case of pre-existing symlink parents.
        try:
            final_path.parent.resolve().relative_to(self._workspace_root.resolve())
        except ValueError:
            self._on_update(
                job.gid,
                {
                    "status": "error",
                    "reason_code": "INVALID_DESTINATION",
                    "reason_message": "Path tujuan VirtuaVixen harus berada di dalam /workspace.",
                    "download_speed": 0,
                },
            )
            return
        last_emit = 0.0

        def _on_progress(total_bytes: int) -> None:
            nonlocal last_emit
            now = time.monotonic()
            if now - last_emit >= 1.0:
                last_emit = now
                self._on_update(
                    job.gid,
                    {
                        "completed_length": total_bytes,
                        "total_length": max(total_bytes, 1),
                    },
                )

        media_text = stream.get("media_text")
        key_bytes = stream.get("key_bytes")
        use_local_playlist = (
            isinstance(media_text, str)
            and "#EXTM3U" in media_text
            and isinstance(key_bytes, (bytes, bytearray))
            and len(key_bytes) == 16
        )

        try:
            if use_local_playlist:
                with tempfile.TemporaryDirectory(prefix="vv-hls-") as tmp_dir:
                    key_path = Path(tmp_dir) / "hls.key"
                    m3u8_path = Path(tmp_dir) / "index.m3u8"
                    key_path.write_bytes(bytes(key_bytes))
                    try:
                        os.chmod(key_path, 0o600)
                    except OSError:
                        pass
                    rewritten = _rewrite_playlist_for_local_key(
                        media_text,
                        str(stream["stream_url"]),
                        key_path,
                    )
                    m3u8_path.write_text(rewritten, encoding="utf-8")
                    cmd = build_virtuavixen_hls_ffmpeg_command(
                        hls_url=str(stream["stream_url"]),
                        output_part_path=part_path,
                        proxy_url=job.proxy_url,
                        cookie="",
                        referer=str(stream.get("referer") or _DEFAULT_REFERER),
                        local_m3u8_path=m3u8_path,
                    )
                    rc = self._ffmpeg_runner(cmd, self._active_cancel, _on_progress)
            else:
                cmd = build_virtuavixen_hls_ffmpeg_command(
                    hls_url=str(stream["stream_url"]),
                    output_part_path=part_path,
                    proxy_url=job.proxy_url,
                    cookie=str(stream.get("cookie") or ""),
                    referer=str(stream.get("referer") or _DEFAULT_REFERER),
                )
                rc = self._ffmpeg_runner(cmd, self._active_cancel, _on_progress)
        except Exception as exc:
            logger.warning("VirtuaVixen HLS ffmpeg failed for %s: %s", job.gid, type(exc).__name__)
            rc = 1

        if self._active_cancel.is_set():
            self._finish_interrupted(job.gid, part_path)
            return

        if rc != 0 or not part_path.exists() or part_path.stat().st_size <= 0:
            part_path.unlink(missing_ok=True)
            self._on_update(
                job.gid,
                {
                    "status": "error",
                    "reason_code": "VIRTUAVIXEN_HLS_FAILED",
                    "reason_message": f"Gagal mengunduh stream HLS VirtuaVixen (ffmpeg exit {rc}).",
                    "download_speed": 0,
                },
            )
            return

        os.replace(part_path, final_path)
        ensure_workspace_permissions(
            final_path, workspace_root=self._workspace_root, recursive=False
        )
        final_size = final_path.stat().st_size
        self._on_update(
            job.gid,
            {
                "status": "complete",
                "destination": str(final_path),
                "file_name": final_path.name,
                "completed_length": final_size,
                "total_length": final_size,
                "download_speed": 0,
                "reason_code": "",
                "reason_message": "Selesai via HLS VirtuaVixen",
            },
        )
