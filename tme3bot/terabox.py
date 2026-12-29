"""TeraBox share inspection adapter.

This adapter uses TeraBox's web/PCS share endpoint with the operator's NDUS
session cookie. That endpoint is not the official OAuth Open Platform API and
may change without notice. Provider responses, cookies, and signed links are
never included in application errors or logs.
"""

from __future__ import annotations

import http.cookiejar
import json
import logging
import posixpath
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from tme3bot.domain.models import DomainError

logger = logging.getLogger(__name__)


TERABOX_SHARE_HOSTS = frozenset(
    {
        "terabox.com",
        "www.terabox.com",
        "terabox.app",
        "www.terabox.app",
        "1024terabox.com",
        "www.1024terabox.com",
        "1024tera.com",
        "www.1024tera.com",
        "freeterabox.com",
        "www.freeterabox.com",
        "teraboxapp.com",
        "www.teraboxapp.com",
        "dm.terabox.com",
        "dm.1024tera.com",
        "nephobox.com",
        "www.nephobox.com",
    }
)
TERABOX_WEB_BASE_URL = "https://www.terabox.com"
_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_COOKIE_VALUE_RE = re.compile(r"^[A-Za-z0-9._~-]{8,8192}$")
_TRAILING_ELLIPSIS_RE = re.compile(r"(?:\u2026|%e2%80%a6)+$", re.IGNORECASE)
_TOKEN_PATTERNS = (
    re.compile(r"(?:window\.)?jsToken\s*[:=]\s*['\"]([^'\"]+)['\"]"),
    re.compile(r"jsToken%22%3A%22([^%]+)"),
    re.compile(r"fn%28(?:%22|%27)([A-Za-z0-9_-]{16,512})(?:%22|%27)%29", re.IGNORECASE),
)
_TERABOX_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_DOWNLOAD_HOST_SUFFIXES = (
    ".terabox.com", ".terabox.app", ".1024terabox.com", ".1024tera.com",
    ".dubox.com", ".teraboxcdn.com",
)


@dataclass(frozen=True)
class TeraBoxShareLink:
    share_id: str
    canonical_url: str
    pass_code: str


class TeraBoxUpstreamError(RuntimeError):
    """Safe category only; never attach an upstream response or URL."""

    _OUTCOMES = frozenset(
        {
            "session_invalid",
            "passcode_required",
            "passcode_invalid",
            "verification_required",
            "share_not_found",
            "unavailable",
        }
    )

    def __init__(self, outcome: str) -> None:
        self.outcome = outcome if outcome in self._OUTCOMES else "unavailable"
        super().__init__(self.outcome)


class _RestrictedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        try:
            parsed = urllib.parse.urlsplit(new_url)
            port = parsed.port
        except ValueError:
            return None
        if (
            parsed.scheme != "https"
            or (parsed.hostname or "").lower() not in TERABOX_SHARE_HOSTS
            or parsed.username
            or parsed.password
            or port is not None
        ):
            return None
        return super().redirect_request(request, fp, code, message, headers, new_url)


class TeraBoxClient:
    """Talk to the upstream share page and list endpoint over HTTPS."""

    def __init__(
        self,
        *,
        timeout: float = 15.0,
        max_response_bytes: int = 5_000_000,
        tor_proxy_url: Callable[[], str | None] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        direct_retries: int = 2,
    ) -> None:
        self.timeout = float(timeout)
        self.max_response_bytes = int(max_response_bytes)
        self._tor_proxy_url = tor_proxy_url
        self._sleep = sleep_fn
        self._direct_retries = max(0, int(direct_retries))

    def _resolve_tor_proxy_url(self) -> str | None:
        if not callable(self._tor_proxy_url):
            return None
        try:
            url = str(self._tor_proxy_url() or "").strip()
        except Exception:
            return None
        return url or None

    def _fetch_share_page(
        self,
        share_url: str,
        share_id: str,
        cookie: str,
        *,
        jar: http.cookiejar.CookieJar | None = None,
        proxy_url: str | None = None,
    ) -> tuple[bytes, str]:
        try:
            return self._request(share_url, cookie, jar=jar, proxy_url=proxy_url)
        except urllib.error.HTTPError as exc:
            parsed = urllib.parse.urlsplit(share_url)
            host = (parsed.hostname or "").lower()
            base = f"https://{host}" if host in TERABOX_SHARE_HOSTS else TERABOX_WEB_BASE_URL
            if exc.code == 404 and parsed.path.startswith("/s/") and _SHARE_ID_RE.fullmatch(share_id):
                fallback_url = f"{base}/sharing/link?surl={share_id}"
                return self._request(fallback_url, cookie, jar=jar, proxy_url=proxy_url)
            raise

    def _fetch_share_listing_once(
        self,
        *,
        share_id: str,
        share_url: str,
        parent_id: str,
        pass_code: str,
        cookie: str,
        proxy_url: str | None = None,
    ) -> dict[str, Any]:
        route = "tor" if proxy_url else "direct"
        payload: Any = None
        for attempt in range(2):
            jar = http.cookiejar.CookieJar()
            try:
                page, final_url = self._fetch_share_page(
                    share_url, share_id, cookie, jar=jar, proxy_url=proxy_url
                )
                final = urllib.parse.urlsplit(final_url)
                if (
                    final.scheme != "https"
                    or (final.hostname or "").lower() not in TERABOX_SHARE_HOSTS
                    or final.username
                    or final.password
                    or final.port is not None
                ):
                    raise TeraBoxUpstreamError("unavailable")
                query = urllib.parse.parse_qs(final.query)
                final_surl = next(iter(query.get("surl", [])), "")
                short_id = final_surl or share_id
                if not _SHARE_ID_RE.fullmatch(short_id):
                    raise TeraBoxUpstreamError("share_not_found")
                js_token = self._extract_js_token(page)
                params = {
                    "app_id": "250528",
                    "web": "1",
                    "channel": "dubox",
                    "clienttype": "0",
                    "shorturl": short_id,
                }
                if js_token:
                    params["jsToken"] = js_token
                if parent_id:
                    params["dir"] = parent_id
                else:
                    params["root"] = "1"
                if pass_code:
                    params["pwd"] = pass_code
                api_base = f"https://{final.hostname}" if final.hostname else TERABOX_WEB_BASE_URL
                api_url = f"{api_base}/share/list?{urllib.parse.urlencode(params)}"
                raw, _ = self._request(
                    api_url, cookie, jar=jar, referer=final_url, proxy_url=proxy_url
                )
                payload = json.loads(raw.decode("utf-8"))
            except TeraBoxUpstreamError:
                raise
            except urllib.error.HTTPError as exc:
                logger.warning(
                    "TeraBox share listing HTTP error (route=%s, status=%s)",
                    route,
                    exc.code,
                )
                if exc.code == 401:
                    raise TeraBoxUpstreamError("session_invalid") from None
                if exc.code == 403:
                    raise TeraBoxUpstreamError("verification_required") from None
                if exc.code == 404:
                    raise TeraBoxUpstreamError("share_not_found") from None
                raise TeraBoxUpstreamError("unavailable") from None
            except Exception as exc:
                logger.warning(
                    "TeraBox share listing transport error (route=%s, type=%s)",
                    route,
                    type(exc).__name__,
                )
                raise TeraBoxUpstreamError("unavailable") from None

            if not isinstance(payload, dict):
                raise TeraBoxUpstreamError("unavailable")
            try:
                errno = int(payload.get("errno", 0) or 0)
            except (TypeError, ValueError, OverflowError):
                errno = -1
            if attempt == 0 and not js_token and errno == 4000020:
                continue
            if errno != 0:
                logger.warning(
                    "TeraBox share listing upstream errno (route=%s, errno=%s)",
                    route,
                    errno,
                )
            self._raise_for_upstream_payload(payload, pass_code)
            return payload

        raise TeraBoxUpstreamError("unavailable")

    def _fetch_share_listing(
        self,
        *,
        share_id: str,
        share_url: str,
        parent_id: str,
        pass_code: str,
        cookie: str,
    ) -> dict[str, Any]:
        last_exc: TeraBoxUpstreamError | None = None
        for attempt in range(self._direct_retries + 1):
            try:
                return self._fetch_share_listing_once(
                    share_id=share_id,
                    share_url=share_url,
                    parent_id=parent_id,
                    pass_code=pass_code,
                    cookie=cookie,
                    proxy_url=None,
                )
            except TeraBoxUpstreamError as exc:
                if exc.outcome != "unavailable":
                    raise
                last_exc = exc
                if attempt < self._direct_retries:
                    self._sleep(0.8 * (attempt + 1))

        tor_url = self._resolve_tor_proxy_url()
        if tor_url:
            logger.warning("TeraBox share listing direct unavailable; retrying via Tor proxy")
            return self._fetch_share_listing_once(
                share_id=share_id,
                share_url=share_url,
                parent_id=parent_id,
                pass_code=pass_code,
                cookie=cookie,
                proxy_url=tor_url,
            )

        raise last_exc or TeraBoxUpstreamError("unavailable")

    def inspect_share(
        self,
        *,
        share_id: str,
        share_url: str,
        parent_id: str,
        pass_code: str,
        cookie: str,
    ) -> dict[str, Any]:
        payload = self._fetch_share_listing(
            share_id=share_id,
            share_url=share_url,
            parent_id=parent_id,
            pass_code=pass_code,
            cookie=cookie,
        )
        raw_items = payload.get("list")
        if not isinstance(raw_items, list):
            raise TeraBoxUpstreamError("unavailable")
        items = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            item_id = str(entry.get("fs_id") or entry.get("id") or "").strip()
            name = str(entry.get("server_filename") or entry.get("name") or "").strip()
            if not _FILE_ID_RE.fullmatch(item_id) or not name:
                continue
            try:
                size = max(0, int(entry.get("size") or 0))
            except (TypeError, ValueError, OverflowError):
                size = 0
            is_folder = str(entry.get("isdir") or "0").lower() in {"1", "true"}
            items.append(
                {
                    "id": item_id[:256],
                    "kind": "drive#folder" if is_folder else "drive#file",
                    "name": name[:300],
                    "size": size,
                    "path": str(entry.get("path") or "")[:4096],
                }
            )
        share_info = payload.get("shareinfo")
        if not isinstance(share_info, dict):
            share_info = {}
        owner_info = payload.get("owner_info")
        if not isinstance(owner_info, dict):
            owner_info = {}
        try:
            file_count = max(0, int(payload.get("file_num") or 0))
        except (TypeError, ValueError, OverflowError):
            file_count = len(items)
        return {
            "title": str(payload.get("title") or share_info.get("title") or "").strip()[:300],
            "owner": str(payload.get("owner") or owner_info.get("name") or "").strip()[:200],
            "file_count": file_count,
            "items": items,
        }

    def resolve_download_link(
        self,
        *,
        share_id: str,
        share_url: str,
        parent_id: str,
        pass_code: str,
        cookie: str,
        file_id: str,
    ) -> str:
        """Resolve one file from its parent listing without exposing upstream data."""
        payload = self._fetch_share_listing(
            share_id=share_id,
            share_url=share_url,
            parent_id=parent_id,
            pass_code=pass_code,
            cookie=cookie,
        )
        raw_items = payload.get("list")
        if not isinstance(raw_items, list):
            raise TeraBoxUpstreamError("unavailable")
        selected = next(
            (entry for entry in raw_items
             if isinstance(entry, dict)
             and str(entry.get("fs_id") or entry.get("id") or "").strip() == file_id),
            None,
        )
        if selected is None or str(selected.get("isdir") or "0").lower() in {"1", "true"}:
            raise TeraBoxUpstreamError("share_not_found")
        direct_url = str(selected.get("dlink") or "").strip()
        try:
            parsed = urllib.parse.urlsplit(direct_url)
            host = (parsed.hostname or "").lower()
            safe_host = host in {suffix[1:] for suffix in _DOWNLOAD_HOST_SUFFIXES} or any(
                host.endswith(suffix) for suffix in _DOWNLOAD_HOST_SUFFIXES
            )
            if (
                parsed.scheme != "https" or not safe_host or parsed.username
                or parsed.password or parsed.port is not None or not parsed.path.startswith("/")
            ):
                raise ValueError("invalid direct link")
        except (TypeError, ValueError):
            raise TeraBoxUpstreamError("unavailable") from None
        return direct_url

    def _request(
        self,
        url: str,
        cookie: str,
        *,
        jar: http.cookiejar.CookieJar | None = None,
        referer: str = "https://www.terabox.com/",
        proxy_url: str | None = None,
    ) -> tuple[bytes, str]:
        parsed = urllib.parse.urlsplit(url)
        if (
            parsed.scheme != "https"
            or (parsed.hostname or "").lower() not in TERABOX_SHARE_HOSTS
            or parsed.username
            or parsed.password
            or parsed.port is not None
        ):
            raise TeraBoxUpstreamError("unavailable")
        cookie_parts: list[str] = []
        seen_names: set[str] = set()
        if "=" in cookie:
            for part in cookie.split(";"):
                cleaned = part.strip()
                if not cleaned or "=" not in cleaned:
                    continue
                k, _ = cleaned.split("=", 1)
                name = k.strip()
                if name:
                    seen_names.add(name)
                    cookie_parts.append(cleaned)
        else:
            cookie_parts.append(f"ndus={cookie}")
            seen_names.add("ndus")
        if jar is not None:
            for item in jar:
                if item.name and item.name not in seen_names and item.value is not None:
                    cookie_parts.append(f"{item.name}={item.value}")
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "text/html,application/json, */*",
                "Cookie": "; ".join(cookie_parts),
                "Referer": referer or "https://www.terabox.com/",
                "User-Agent": _TERABOX_WEB_UA,
            },
        )
        handlers: list[Any] = [
            urllib.request.ProxyHandler(
                {"https": proxy_url, "http": proxy_url} if proxy_url else {}
            ),
            _RestrictedRedirectHandler(),
        ]
        if jar is not None:
            handlers.append(urllib.request.HTTPCookieProcessor(jar))
        opener = urllib.request.build_opener(*handlers)
        with opener.open(request, timeout=self.timeout) as response:
            body = response.read(self.max_response_bytes + 1)
            if len(body) > self.max_response_bytes:
                raise TeraBoxUpstreamError("unavailable")
            return body, str(response.geturl())

    @staticmethod
    def _extract_js_token(page: bytes) -> str:
        source = page.decode("utf-8", errors="ignore")
        for pattern in _TOKEN_PATTERNS:
            match = pattern.search(source)
            if match:
                return match.group(1)[:1024]
        return ""

    @staticmethod
    def _raise_for_upstream_payload(payload: dict[str, Any], pass_code: str) -> None:
        try:
            errno = int(payload.get("errno", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            errno = -1
        message = str(payload.get("errmsg") or payload.get("show_msg") or "").lower()
        if errno == 0:
            return
        if errno in {4000023} or any(
            word in message for word in ("login", "cookie", "session", "token expired", "expired token")
        ):
            raise TeraBoxUpstreamError("session_invalid")
        if errno == 400141:
            if any(word in message for word in ("captcha", "verification", "verify")):
                raise TeraBoxUpstreamError("verification_required")
            raise TeraBoxUpstreamError(
                "verification_required" if pass_code else "passcode_required"
            )
        if errno in {4000020, 450016, 400210} or any(
            word in message for word in ("captcha", "verification", "verify")
        ):
            raise TeraBoxUpstreamError("verification_required")
        if errno == -12 or "password" in message or "passcode" in message:
            raise TeraBoxUpstreamError("passcode_invalid" if pass_code else "passcode_required")
        if errno in {105, 404}:
            raise TeraBoxUpstreamError("share_not_found")
        if any(word in message for word in ("login", "cookie", "session", "expired")):
            raise TeraBoxUpstreamError("session_invalid")
        raise TeraBoxUpstreamError("unavailable")


def _share_url_for_id(share_id: str) -> str:
    clean = str(share_id or "").strip()
    if not _SHARE_ID_RE.fullmatch(clean):
        raise DomainError("TERABOX_SHARE_URL_INVALID", "Link share TeraBox tidak valid.", status_code=422)
    if clean.startswith("1") and len(clean) > 1:
        return f"{TERABOX_WEB_BASE_URL}/s/{clean}"
    return f"{TERABOX_WEB_BASE_URL}/sharing/link?surl={clean}"


def parse_terabox_share_url(raw_url: str) -> TeraBoxShareLink:
    raw = _TRAILING_ELLIPSIS_RE.sub("", str(raw_url or "").strip())
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        parsed, host, port = None, "", None
    if (
        not raw
        or len(raw) > 8192
        or "\\" in raw
        or any(ch.isspace() or ord(ch) < 32 for ch in raw)
        or parsed is None
        or parsed.scheme != "https"
        or host not in TERABOX_SHARE_HOSTS
        or parsed.username
        or parsed.password
        or port is not None
        or parsed.fragment
    ):
        raise DomainError(
            "TERABOX_SHARE_URL_INVALID",
            "Link share TeraBox tidak valid atau host belum didukung.",
            status_code=422,
        )

    segments = [segment for segment in parsed.path.split("/") if segment]
    share_id = ""
    from_surl_query = False
    if len(segments) == 2 and segments[0].lower() == "s":
        share_id = _TRAILING_ELLIPSIS_RE.sub("", segments[1])
    elif len(segments) == 2 and segments[0].lower() == "sharing" and segments[1].lower() == "link":
        values = urllib.parse.parse_qs(parsed.query, keep_blank_values=True).get("surl", [])
        if len(values) == 1:
            share_id = _TRAILING_ELLIPSIS_RE.sub("", values[0])
            from_surl_query = True
    if not _SHARE_ID_RE.fullmatch(share_id):
        raise DomainError(
            "TERABOX_SHARE_URL_INVALID",
            "Link share TeraBox tidak memuat ID share yang valid.",
            status_code=422,
        )

    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    code_values = query.get("pwd", []) + query.get("pass_code", [])
    if len(code_values) > 1 and len(set(code_values)) != 1:
        raise DomainError(
            "TERABOX_SHARE_URL_INVALID",
            "Parameter kode ekstraksi pada link share tidak valid.",
            status_code=422,
        )
    pass_code = code_values[0] if code_values else ""
    if len(pass_code) > 128 or any(ord(char) < 32 for char in pass_code):
        raise DomainError(
            "TERABOX_SHARE_URL_INVALID",
            "Parameter kode ekstraksi pada link share tidak valid.",
            status_code=422,
        )
    canonical_host = (parsed.hostname or "www.terabox.com").lower()
    canonical_url = (
        f"https://{canonical_host}/sharing/link?surl={share_id}"
        if from_surl_query
        else f"https://{canonical_host}/s/{share_id}"
    )
    return TeraBoxShareLink(
        share_id=share_id,
        canonical_url=canonical_url,
        pass_code=pass_code,
    )


def detect_share_provider(raw_url: str) -> str:
    """Classify by an exact host allowlist before any upstream request."""

    raw = str(raw_url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or "").lower()
    except ValueError:
        host = ""
    if host in TERABOX_SHARE_HOSTS:
        return "terabox"
    if host in {"mypikpak.com", "www.mypikpak.com"}:
        return "pikpak"
    from tme3bot.yandex_disk import is_yandex_share_host

    if is_yandex_share_host(host):
        return "yandex"
    raise DomainError(
        "SHARE_URL_UNSUPPORTED",
        "Host link share tidak didukung. Gunakan link PikPak, TeraBox, atau Yandex Disk.",
        status_code=422,
    )


class TeraBoxShareService:
    def __init__(self, store, client: TeraBoxClient) -> None:
        self.store = store
        self.client = client

    @staticmethod
    def _extract_ndus(raw_cookie: str) -> str | None:
        value = str(raw_cookie or "").strip()
        if value.lower().startswith("cookie:"):
            value = value[7:].strip()
        if ";" not in value:
            if value.lower().startswith("ndus="):
                value = value[5:].strip()
            return value if _COOKIE_VALUE_RE.fullmatch(value) else None
        for segment in value.split(";"):
            part = segment.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            if k.strip().lower() == "ndus":
                candidate = v.strip()
                return candidate if _COOKIE_VALUE_RE.fullmatch(candidate) else None
        return None

    @staticmethod
    def _parse_cookie(raw_cookie: str) -> str:
        value = str(raw_cookie or "").strip()
        if value.lower().startswith("cookie:"):
            value = value[7:].strip()
        if not value or len(value) > 8192 or any(ord(ch) < 32 or ord(ch) > 126 for ch in value):
            raise DomainError(
                "TERABOX_SESSION_INVALID",
                "Cookie TeraBox tidak valid. Tempel nilai ndus atau header Cookie browser yang berisi ndus.",
                status_code=422,
            )
        if ";" not in value:
            if value.lower().startswith("ndus="):
                value = value[5:].strip()
            if not _COOKIE_VALUE_RE.fullmatch(value):
                raise DomainError(
                    "TERABOX_SESSION_INVALID",
                    "Cookie TeraBox tidak valid. Tempel nilai ndus atau header Cookie browser yang berisi ndus.",
                    status_code=422,
                )
            return value
        cookie_name_re = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
        pairs: list[str] = []
        ndus_found: str | None = None
        for segment in value.split(";"):
            part = segment.strip()
            if not part:
                continue
            if "=" not in part:
                raise DomainError(
                    "TERABOX_SESSION_INVALID",
                    "Format header Cookie TeraBox tidak valid.",
                    status_code=422,
                )
            k, v = part.split("=", 1)
            key = k.strip()
            val = v.strip()
            if not key or not cookie_name_re.fullmatch(key):
                raise DomainError(
                    "TERABOX_SESSION_INVALID",
                    "Format header Cookie TeraBox tidak valid.",
                    status_code=422,
                )
            if key.lower() == "ndus":
                if not _COOKIE_VALUE_RE.fullmatch(val):
                    raise DomainError(
                        "TERABOX_SESSION_INVALID",
                        "Nilai ndus di dalam header Cookie TeraBox tidak valid.",
                        status_code=422,
                    )
                ndus_found = val
            pairs.append(f"{key}={val}")
        if not ndus_found:
            raise DomainError(
                "TERABOX_SESSION_INVALID",
                "Header Cookie TeraBox harus memuat pasangan ndus=<nilai>.",
                status_code=422,
            )
        return "; ".join(pairs)

    def session_status(self) -> dict[str, bool]:
        return self.store.status()

    def save_session(self, raw_cookie: str) -> dict[str, bool]:
        cookie = self._parse_cookie(raw_cookie)
        self.store.save(cookie)
        return self.session_status()

    def remove_session(self) -> dict[str, bool]:
        self.store.delete()
        return self.session_status()

    @staticmethod
    def _normalize_parent_id(raw_parent_id: str) -> str:
        value = str(raw_parent_id or "").strip()
        if (
            len(value) > 4096
            or "\\" in value
            or any(ord(char) < 32 for char in value)
            or any(segment == ".." for segment in value.split("/"))
        ):
            raise DomainError(
                "TERABOX_SHARE_PARENT_INVALID",
                "Folder pada link share TeraBox tidak valid.",
                status_code=422,
            )
        return value

    def inspect_share(
        self,
        url: str,
        *,
        pass_code: str = "",
        parent_id: str = "",
    ) -> dict[str, Any]:
        # Validate the public URL before touching the configured session or upstream.
        link = parse_terabox_share_url(url)
        clean_code = str(pass_code or "").strip() or link.pass_code
        if len(clean_code) > 128 or any(ord(char) < 32 for char in clean_code):
            raise DomainError(
                "TERABOX_SHARE_PASSCODE_INVALID",
                "Kode ekstraksi TeraBox tidak valid.",
                status_code=422,
            )
        clean_parent = self._normalize_parent_id(parent_id)
        status = self.store.status()
        if not status["configured"]:
            raise DomainError(
                "TERABOX_SESSION_REQUIRED",
                "Simpan cookie TeraBox terlebih dahulu untuk membuka link share.",
                status_code=409,
            )
        if status["needs_replacement"]:
            raise DomainError(
                "TERABOX_SESSION_INVALID",
                "Cookie TeraBox sudah tidak berfungsi. Ganti cookie pada bagian Sesi TeraBox.",
                status_code=409,
            )
        cookie = self.store.get_cookie()
        if not cookie:
            raise DomainError(
                "TERABOX_SESSION_REQUIRED",
                "Simpan cookie TeraBox terlebih dahulu untuk membuka link share.",
                status_code=409,
            )
        try:
            result = self.client.inspect_share(
                share_id=link.share_id,
                share_url=link.canonical_url,
                parent_id=clean_parent,
                pass_code=clean_code,
                cookie=cookie,
            )
        except TeraBoxUpstreamError as exc:
            if exc.outcome == "session_invalid":
                self.store.mark_needs_replacement()
                raise DomainError(
                    "TERABOX_SESSION_INVALID",
                    "Cookie TeraBox sudah kedaluwarsa atau ditolak. Ganti cookie lalu coba lagi.",
                    status_code=409,
                ) from None
            errors = {
                "passcode_required": (
                    "TERABOX_SHARE_PASSCODE_REQUIRED",
                    "Share TeraBox ini meminta kode ekstraksi.",
                    422,
                ),
                "passcode_invalid": (
                    "TERABOX_SHARE_PASSCODE_INVALID",
                    "Kode ekstraksi TeraBox salah.",
                    422,
                ),
                "verification_required": (
                    "TERABOX_VERIFICATION_REQUIRED",
                    "TeraBox meminta verifikasi tambahan untuk link ini.",
                    409,
                ),
                "share_not_found": (
                    "TERABOX_SHARE_UNAVAILABLE",
                    "Link TeraBox tidak ditemukan atau sudah kedaluwarsa.",
                    404,
                ),
            }
            code, message, http_status = errors.get(
                exc.outcome,
                (
                    "TERABOX_UPSTREAM_UNAVAILABLE",
                    "Layanan TeraBox sementara tidak dapat dihubungi.",
                    502,
                ),
            )
            raise DomainError(code, message, status_code=http_status) from None
        except Exception:
            raise DomainError(
                "TERABOX_UPSTREAM_UNAVAILABLE",
                "Layanan TeraBox sementara tidak dapat dihubungi.",
                status_code=502,
            ) from None
        return self._normalize_inspection(link, clean_parent, result)

    def prepare_download_manifest(
        self,
        share_id: str,
        *,
        share_url: str = "",
        pass_code: str = "",
        selections: list[dict[str, Any]],
        include_share_root: bool = False,
    ) -> dict[str, Any]:
        """Expand selected share entries into a bounded file manifest and private refresh map."""
        clean_share_id = str(share_id or "").strip()
        if not _SHARE_ID_RE.fullmatch(clean_share_id):
            raise DomainError("TERABOX_SHARE_URL_INVALID", "Link share TeraBox tidak valid.", status_code=422)
        clean_code = str(pass_code or "").strip()
        if len(clean_code) > 128 or any(ord(char) < 32 for char in clean_code):
            raise DomainError("TERABOX_SHARE_PASSCODE_INVALID", "Kode ekstraksi TeraBox tidak valid.", status_code=422)
        if not isinstance(selections, list) or not selections or len(selections) > 500:
            raise DomainError("TERABOX_SELECTION_INVALID", "Pilihan item TeraBox tidak valid.", status_code=422)
        clean_share_url = str(share_url or "").strip()
        if clean_share_url:
            parsed_share = parse_terabox_share_url(clean_share_url)
            if parsed_share.share_id != clean_share_id:
                raise DomainError("TERABOX_SHARE_URL_INVALID", "Link share TeraBox tidak cocok dengan ID share.", status_code=422)
            canonical_url = parsed_share.canonical_url
        else:
            canonical_url = _share_url_for_id(clean_share_id)
        keep_share_root = bool(include_share_root)
        manifest: list[dict[str, Any]] = []
        empty_dirs: list[str] = []
        file_context: dict[str, dict[str, str]] = {}
        seen_files: set[str] = set()
        seen_dirs: set[str] = set()

        def clean_path(value: object) -> str:
            raw = str(value or "").strip()
            if (not raw.startswith("/") or "\\" in raw or len(raw) > 4096
                    or any(ord(char) < 32 for char in raw)):
                raise DomainError("TERABOX_SHARE_PARENT_INVALID", "Path item share TeraBox tidak valid.", status_code=422)
            parts = [part for part in raw.split("/") if part]
            if any(part in {".", ".."} for part in parts):
                raise DomainError("TERABOX_SHARE_PARENT_INVALID", "Path item share TeraBox tidak valid.", status_code=422)
            return "/" + "/".join(parts)

        def relative_dir_for_share_path(path_value: str) -> str:
            parts = [part for part in str(path_value or "").split("/") if part]
            if not keep_share_root:
                parts = parts[1:]
            return "/".join(parts)

        def listing(parent_id: str) -> list[dict[str, Any]]:
            result = self.inspect_share(canonical_url, pass_code=clean_code, parent_id=parent_id)
            return [item for item in result.get("items", []) if isinstance(item, dict)]

        def add_file(item: dict[str, Any], relative_dir: str, parent_id: str) -> None:
            file_id = str(item.get("id") or "").strip()
            name = str(item.get("name") or "").strip()
            if not _FILE_ID_RE.fullmatch(file_id) or not name or file_id in seen_files:
                return
            if len(manifest) >= 500:
                raise DomainError("TERABOX_SELECTION_TOO_LARGE", "Pilihan share berisi lebih dari 500 file.", status_code=422)
            try:
                size = max(0, int(item.get("size") or 0))
            except (TypeError, ValueError, OverflowError):
                size = 0
            manifest.append({
                "file_id": file_id,
                "file_name": name,
                "size": size,
                "relative_dir": relative_dir,
            })
            file_context[file_id] = {"parent_id": parent_id}
            seen_files.add(file_id)

        def walk_folder(folder: dict[str, Any], relative_dir: str, depth: int = 0) -> None:
            if depth > 32 or len(seen_dirs) >= 2000:
                raise DomainError("TERABOX_SELECTION_TOO_LARGE", "Struktur folder share terlalu dalam atau besar.", status_code=422)
            folder_path = clean_path(folder.get("path"))
            if folder_path in seen_dirs:
                return
            seen_dirs.add(folder_path)
            children = listing(folder_path)
            if not children:
                if relative_dir:
                    empty_dirs.append(relative_dir)
                return
            for child in children:
                child_path = clean_path(child.get("path"))
                child_kind = str(child.get("kind") or "")
                if child_kind == "drive#folder":
                    name = str(child.get("name") or "").strip()
                    walk_folder(child, f"{relative_dir}/{name}" if relative_dir else name, depth + 1)
                elif child_kind == "drive#file":
                    child_parent = posixpath.dirname(child_path)
                    add_file(child, relative_dir, child_parent)

        for raw in selections:
            if not isinstance(raw, dict):
                raise DomainError("TERABOX_SELECTION_INVALID", "Pilihan item TeraBox tidak valid.", status_code=422)
            selected_id = str(raw.get("id") or "").strip()
            selected_kind = str(raw.get("kind") or "")
            selected_path = clean_path(raw.get("path"))
            if not _FILE_ID_RE.fullmatch(selected_id) or selected_kind not in {"drive#file", "drive#folder"}:
                raise DomainError("TERABOX_SELECTION_INVALID", "Pilihan item TeraBox tidak valid.", status_code=422)
            parent_path = posixpath.dirname(selected_path)
            if parent_path == "/":
                parent_path = ""
            resolved_parent_id = parent_path
            actual = None
            if parent_path:
                try:
                    actual = next((item for item in listing(parent_path) if str(item.get("id") or "") == selected_id), None)
                except DomainError as exc:
                    if exc.code not in {"TERABOX_UPSTREAM_UNAVAILABLE", "TERABOX_SHARE_UNAVAILABLE"}:
                        raise
            if actual is None:
                resolved_parent_id = ""
                actual = next((item for item in listing("") if str(item.get("id") or "") == selected_id), None)
            if actual is None or str(actual.get("kind") or "") != selected_kind or clean_path(actual.get("path")) != selected_path:
                raise DomainError("TERABOX_SELECTION_STALE", "Isi share berubah. Muat ulang folder lalu pilih kembali item.", status_code=409)
            if selected_kind == "drive#file":
                add_file(actual, relative_dir_for_share_path(parent_path), resolved_parent_id)
            else:
                folder_rel = relative_dir_for_share_path(selected_path)
                walk_folder(actual, folder_rel)
        if not manifest and not empty_dirs:
            raise DomainError("TERABOX_SELECTION_EMPTY", "Pilihan tidak berisi file atau folder yang dapat diunduh.", status_code=422)
        return {
            "items": manifest,
            "empty_dirs": list(dict.fromkeys(empty_dirs)),
            "context": {
                "share_id": clean_share_id,
                "share_url": canonical_url,
                "pass_code": clean_code,
                "files": file_context,
            },
        }

    def resolve_download_link(self, batch_id: str, file_id: str) -> dict[str, str]:
        """Resolve a fresh signed URL for an allowlisted file in an encrypted batch context."""
        context = self.store.get_download_context(batch_id)
        file_context = context.get("files", {}).get(str(file_id)) if isinstance(context, dict) else None
        if not isinstance(file_context, dict):
            raise DomainError("TERABOX_DOWNLOAD_CONTEXT_NOT_FOUND", "Konteks unduhan TeraBox sudah tidak tersedia.", status_code=404)
        status = self.store.status()
        if not status["configured"]:
            raise DomainError("TERABOX_SESSION_REQUIRED", "Sesi TeraBox tidak tersedia.", status_code=409)
        if status["needs_replacement"]:
            raise DomainError("TERABOX_SESSION_INVALID", "Cookie TeraBox perlu diganti.", status_code=409)
        cookie = self.store.get_cookie()
        if not cookie:
            raise DomainError("TERABOX_SESSION_REQUIRED", "Sesi TeraBox tidak tersedia.", status_code=409)
        share_id = str(context.get("share_id") or "")
        saved_share_url = str(context.get("share_url") or "").strip()
        pass_code = str(context.get("pass_code") or "")
        try:
            url = self.client.resolve_download_link(
                share_id=share_id,
                share_url=saved_share_url or _share_url_for_id(share_id),
                parent_id=str(file_context.get("parent_id") or ""),
                pass_code=pass_code,
                cookie=cookie,
                file_id=str(file_id),
            )
        except TeraBoxUpstreamError as exc:
            if exc.outcome == "session_invalid":
                self.store.mark_needs_replacement()
                raise DomainError("TERABOX_SESSION_INVALID", "Cookie TeraBox sudah kedaluwarsa atau ditolak.", status_code=409) from None
            errors = {
                "passcode_required": ("TERABOX_SHARE_PASSCODE_REQUIRED", "Share meminta kode ekstraksi.", 422),
                "passcode_invalid": ("TERABOX_SHARE_PASSCODE_INVALID", "Kode ekstraksi TeraBox salah.", 422),
                "verification_required": ("TERABOX_VERIFICATION_REQUIRED", "TeraBox meminta verifikasi tambahan.", 409),
                "share_not_found": ("TERABOX_SHARE_UNAVAILABLE", "Item share tidak tersedia.", 404),
            }
            code, message, http_status = errors.get(exc.outcome, ("TERABOX_UPSTREAM_UNAVAILABLE", "TeraBox sementara tidak dapat dihubungi.", 502))
            raise DomainError(code, message, status_code=http_status) from None
        except Exception:
            raise DomainError("TERABOX_UPSTREAM_UNAVAILABLE", "TeraBox sementara tidak dapat dihubungi.", status_code=502) from None
        ndus_cookie = self._extract_ndus(cookie) or cookie
        return {
            "url": url,
            "cookie": ndus_cookie,
            "user_agent": _TERABOX_WEB_UA,
            "headers": {"Referer": "https://www.terabox.com/"},
        }

    @staticmethod
    def _normalize_inspection(
        link: TeraBoxShareLink, parent_id: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        raw_items = result.get("items") if isinstance(result, dict) else None
        for item in raw_items if isinstance(raw_items, list) else []:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "").strip()[:256]
            name = str(item.get("name") or "").strip()[:300]
            kind = str(item.get("kind") or "")
            if not _FILE_ID_RE.fullmatch(item_id) or not name or kind not in {"drive#file", "drive#folder"}:
                continue
            try:
                size = max(0, int(item.get("size") or 0))
            except (TypeError, ValueError, OverflowError):
                size = 0
            items.append(
                {
                    "id": item_id,
                    "kind": kind,
                    "name": name,
                    "size": size,
                    "path": str(item.get("path") or "")[:4096],
                }
            )
        try:
            file_count = max(0, int(result.get("file_count") or 0))
        except (TypeError, ValueError, OverflowError, AttributeError):
            file_count = len(items)
        return {
            "provider": "terabox",
            "share_id": link.share_id,
            "url": link.canonical_url,
            "title": str(result.get("title") or "").strip()[:300],
            "owner": str(result.get("owner") or "").strip()[:200],
            "status": "OK",
            "status_text": "",
            "needs_pass_code": False,
            "file_count": file_count,
            "parent_id": parent_id,
            "pass_code_token": "",
            "items": items,
        }
