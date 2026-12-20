"""Yandex Disk public share inspection, direct download, HLS fallback, and captcha proxy.

Uses Yandex Disk's official public REST API (`cloud-api.yandex.net/v1/disk/public/resources`)
without requiring login. When direct public downloads hit traffic limits on video files,
extracts public HLS streams (`store-prefetch` / `/public/api/get-video-streams`) with a
720p-preferred selector. Optional cookies are stored encrypted on Gateway and never logged.
"""

from __future__ import annotations

import html as html_lib
import http.cookiejar
import json
import posixpath
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.cookies import SimpleCookie
from typing import Any, Callable

from tme3bot.domain.models import DomainError


YANDEX_PUBLIC_API_BASE = "https://cloud-api.yandex.net/v1/disk/public/resources"
_YANDEX_REGIONAL_TLDS = (
    r"(?:az|by|co(?:m(?:\.(?:am|ge|tr))?|\.il)|ee|fr|k[gz]|l[tv]|md|t[jm]|u[az]|ru|net)"
)
_YANDEX_HOST_RE = re.compile(
    rf"^(?:yadi\.sk|disk\.(?:360\.)?yandex\.{_YANDEX_REGIONAL_TLDS})$",
    re.IGNORECASE,
)
_YANDEX_ANY_DOMAIN_RE = re.compile(
    rf"^(?:(?:[a-z0-9-]+\.)*(?:yandex\.{_YANDEX_REGIONAL_TLDS}|yadi\.sk|ya\.ru))$",
    re.IGNORECASE,
)
_VIDEO_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".mkv",
        ".mov",
        ".avi",
        ".webm",
        ".m4v",
        ".flv",
        ".wmv",
        ".ts",
        ".m2ts",
        ".3gp",
        ".mpg",
        ".mpeg",
    }
)
_YANDEX_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_STORE_PREFETCH_RE = re.compile(
    r'<script[^>]+id=["\']store-prefetch["\'][^>]*>\s*(\{.+?\})\s*</script>',
    re.DOTALL | re.IGNORECASE,
)
_TRAILING_ELLIPSIS_RE = re.compile(r"(?:\u2026|%e2%80%a6)+$", re.IGNORECASE)
_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_COOKIE_VAL_RE = re.compile(r"^[^\r\n;]{1,8192}$")
_MAX_FILES_PER_BATCH = 500
_MAX_WALK_DEPTH = 32
_MAX_WALK_DIRS = 2000


@dataclass(frozen=True)
class YandexShareLink:
    share_id: str
    canonical_url: str
    host: str


class YandexUpstreamError(RuntimeError):
    """Safe upstream failure category; never expose cookies or raw upstream secrets."""

    _OUTCOMES = frozenset(
        {
            "share_not_found",
            "download_limit",
            "captcha_required",
            "hls_unavailable",
            "upstream_error",
        }
    )

    def __init__(self, outcome: str, *, captcha_url: str = "") -> None:
        if outcome not in self._OUTCOMES:
            raise ValueError(f"Unknown Yandex outcome: {outcome}")
        self.outcome = outcome
        self.captcha_url = captcha_url
        super().__init__(outcome)


def is_yandex_share_host(host: str) -> bool:
    return bool(_YANDEX_HOST_RE.match(str(host or "").strip().lower()))


def is_allowed_yandex_url(raw_url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(raw_url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    return bool(_YANDEX_ANY_DOMAIN_RE.match(parsed.hostname.lower()))


def _is_allowed_proxy_host(host: str) -> bool:
    return bool(_YANDEX_ANY_DOMAIN_RE.match(str(host or "").strip().lower()))


def parse_yandex_share_url(raw_url: str) -> YandexShareLink:
    cleaned = _TRAILING_ELLIPSIS_RE.sub("", str(raw_url or "").strip())
    parsed = urllib.parse.urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or not is_yandex_share_host(host):
        raise DomainError(
            "YANDEX_URL_INVALID",
            "URL Yandex Disk harus menggunakan HTTPS dan domain Yandex Disk yang didukung.",
            status_code=422,
        )
    parts = [segment for segment in parsed.path.split("/") if segment]
    if len(parts) >= 2 and parts[0] in {"d", "i"}:
        kind, token = parts[0], parts[1].strip()
        if not token or len(token) > 256:
            raise DomainError("YANDEX_URL_INVALID", "ID share Yandex Disk tidak valid.", status_code=422)
        canonical = f"https://{host}/{kind}/{token}"
        return YandexShareLink(share_id=f"{kind}:{token}", canonical_url=canonical, host=host)

    query = urllib.parse.parse_qs(parsed.query)
    raw_hash = (query.get("hash") or [""])[0].strip()
    if parts and parts[0] == "public" and raw_hash:
        encoded_hash = urllib.parse.quote(raw_hash, safe="")
        canonical = f"https://{host}/public?hash={encoded_hash}"
        return YandexShareLink(share_id=f"hash:{raw_hash}", canonical_url=canonical, host=host)

    raise DomainError(
        "YANDEX_URL_INVALID",
        "Format URL share Yandex Disk tidak dikenali (gunakan /d/..., /i/..., atau /public?hash=...).",
        status_code=422,
    )


def _normalize_yandex_path(raw_path: str) -> str:
    text = str(raw_path or "").strip()
    if not text or text == "/":
        return ""
    norm = posixpath.normpath("/" + text.lstrip("/"))
    if norm in {"/", "."}:
        return ""
    return norm


def _is_video_resource(name: str, mime_type: str = "", media_type: str = "") -> bool:
    if str(media_type or "").strip().lower() == "video":
        return True
    if str(mime_type or "").strip().lower().startswith("video/"):
        return True
    ext = posixpath.splitext(str(name or "").strip().lower())[1]
    return ext in _VIDEO_EXTENSIONS


def parse_yandex_cookie_input(raw_cookie: str) -> str:
    """Parse either a raw Cookie header or Netscape HTTP Cookie File for Yandex domains."""
    text = str(raw_cookie or "").strip()
    if not text:
        raise DomainError("YANDEX_COOKIE_INVALID", "Cookie Yandex tidak boleh kosong.", status_code=422)

    pairs: dict[str, str] = {}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    is_netscape = any("\t" in line and not line.startswith("#") for line in lines)

    if is_netscape:
        for line in lines:
            if line.startswith("#") and not line.startswith("#HttpOnly_"):
                continue
            cleaned_line = line[len("#HttpOnly_") :] if line.startswith("#HttpOnly_") else line
            cols = cleaned_line.split("\t")
            if len(cols) < 7:
                continue
            domain = cols[0].strip().lstrip(".").lower()
            name = cols[5].strip()
            value = cols[6].strip()
            if not _is_allowed_proxy_host(domain):
                continue
            if _COOKIE_NAME_RE.match(name) and _COOKIE_VAL_RE.match(value):
                pairs[name] = value
    else:
        header = re.sub(r"^cookie\s*:\s*", "", text, flags=re.IGNORECASE).strip()
        for chunk in header.split(";"):
            part = chunk.strip()
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            value = value.strip()
            if _COOKIE_NAME_RE.match(name) and _COOKIE_VAL_RE.match(value):
                pairs[name] = value

    if not pairs:
        raise DomainError(
            "YANDEX_COOKIE_INVALID",
            "Format cookie Yandex tidak valid. Gunakan header Cookie atau file Netscape HTTP Cookie.",
            status_code=422,
        )
    return "; ".join(f"{k}={v}" for k, v in pairs.items())


def select_hls_variant_720p(videos: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the best HLS variant targeting 720p: exact 720p -> smallest >=720p -> highest <720p -> adaptive."""
    valid: list[tuple[int | None, dict[str, Any]]] = []
    adaptive: dict[str, Any] | None = None
    for entry in videos or []:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "").strip()
        if not url or not is_allowed_yandex_url(url):
            continue
        dimension = str(entry.get("dimension") or "").strip().lower()
        if dimension == "adaptive":
            if adaptive is None:
                adaptive = {"url": url, "dimension": "adaptive", "height": None}
            continue
        height: int | None = None
        size_obj = entry.get("size")
        if isinstance(size_obj, dict) and size_obj.get("height") is not None:
            try:
                height = int(size_obj["height"])
            except (TypeError, ValueError):
                height = None
        if height is None:
            match = re.search(r"(\d{3,4})p", dimension)
            if match:
                height = int(match.group(1))
        valid.append((height, {"url": url, "dimension": dimension or (f"{height}p" if height else "hls"), "height": height}))

    with_height = [(h, item) for h, item in valid if h is not None and h > 0]
    if with_height:
        exact = [item for h, item in with_height if h == 720]
        if exact:
            return exact[0]
        above = sorted([(h, item) for h, item in with_height if h > 720], key=lambda pair: pair[0])
        if above:
            return above[0][1]
        below = sorted([(h, item) for h, item in with_height if h < 720], key=lambda pair: pair[0], reverse=True)
        if below:
            return below[0][1]
    if adaptive is not None:
        return adaptive
    return valid[0][1] if valid else None


def _looks_like_smartcaptcha(status_code: int, body: str, final_url: str = "") -> bool:
    lower_url = str(final_url or "").lower()
    if "showcaptcha" in lower_url or "checkcaptcha" in lower_url:
        return True
    lower_body = str(body or "")[:12000].lower()
    if "smartcaptcha" in lower_body or "showcaptcha" in lower_body or "/checkcaptcha" in lower_body:
        return True
    if status_code in {403, 429} and ("captcha" in lower_body or "robot" in lower_body):
        return True
    return False


class _RestrictedYandexRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        parsed = urllib.parse.urlparse(resolved)
        if parsed.scheme.lower() != "https" or not _is_allowed_proxy_host(parsed.hostname or ""):
            raise YandexUpstreamError("upstream_error")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


class YandexDiskClient:
    """HTTP client for Yandex Disk public REST API and public web HLS extraction."""

    def __init__(self, *, timeout: float = 25.0) -> None:
        self.timeout = float(timeout)

    def _http_text(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        proxy_url: str | None = None,
        cookie_jar: http.cookiejar.CookieJar | None = None,
    ) -> tuple[int, str, dict[str, str]]:
        handlers: list[Any] = [_RestrictedYandexRedirect()]
        if cookie_jar is not None:
            handlers.insert(0, urllib.request.HTTPCookieProcessor(cookie_jar))
        if proxy_url:
            handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        opener = urllib.request.build_opener(*handlers)
        req_headers = {"User-Agent": _YANDEX_WEB_UA, "Accept-Language": "en-US,en;q=0.9"}
        if headers:
            req_headers.update(headers)
        request = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        try:
            with opener.open(request, timeout=self.timeout) as response:
                raw = response.read(6_000_000)
                resp_headers = {k.lower(): v for k, v in response.headers.items()}
                resp_headers["x-final-url"] = str(response.geturl() or url)
                return int(response.status), raw.decode("utf-8", errors="replace"), resp_headers
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read(1_000_000)
            except Exception:
                pass
            resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
            resp_headers["x-final-url"] = str(getattr(exc, "url", None) or url)
            return int(exc.code), raw.decode("utf-8", errors="replace"), resp_headers
        except YandexUpstreamError:
            raise
        except Exception as exc:
            raise YandexUpstreamError("upstream_error") from exc

    def _api_json(self, endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None and v != ""})
        url = f"{endpoint}?{query}" if query else endpoint
        status, text, _ = self._http_text(url, headers={"Accept": "application/json"})
        if status == 404:
            raise YandexUpstreamError("share_not_found")
        if status in {403, 429, 507}:
            raise YandexUpstreamError("download_limit")
        if status >= 400:
            raise YandexUpstreamError("upstream_error")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise YandexUpstreamError("upstream_error") from exc
        if not isinstance(payload, dict):
            raise YandexUpstreamError("upstream_error")
        return payload

    def inspect_share(self, share_url: str, *, path: str = "") -> dict[str, Any]:
        norm_path = _normalize_yandex_path(path)
        limit = 100
        offset = 0
        all_items: list[dict[str, Any]] = []
        root_payload: dict[str, Any] | None = None

        while True:
            params: dict[str, Any] = {"public_key": share_url, "limit": limit, "offset": offset}
            if norm_path:
                params["path"] = norm_path
            payload = self._api_json(YANDEX_PUBLIC_API_BASE, params)
            if root_payload is None:
                root_payload = payload

            res_type = str(payload.get("type") or "").strip().lower()
            if res_type == "file":
                name = str(payload.get("name") or "file").strip() or "file"
                item_path = _normalize_yandex_path(str(payload.get("path") or norm_path or f"/{name}")) or f"/{name}"
                mime_type = str(payload.get("mime_type") or "").strip()
                media_type = str(payload.get("media_type") or "").strip()
                size = int(payload.get("size") or 0)
                return {
                    "title": name,
                    "owner": str((payload.get("owner") or {}).get("display_name") or "").strip(),
                    "is_single_file": True,
                    "items": [
                        {
                            "id": item_path,
                            "kind": "drive#file",
                            "name": name,
                            "size": size,
                            "path": item_path,
                            "mime_type": mime_type,
                            "media_type": media_type,
                            "is_video": _is_video_resource(name, mime_type, media_type),
                        }
                    ],
                }

            embedded = payload.get("_embedded") if isinstance(payload.get("_embedded"), dict) else {}
            batch_items = embedded.get("items") if isinstance(embedded.get("items"), list) else []
            for raw in batch_items:
                if not isinstance(raw, dict):
                    continue
                item_type = str(raw.get("type") or "").strip().lower()
                name = str(raw.get("name") or "").strip()
                raw_path = _normalize_yandex_path(str(raw.get("path") or ""))
                if not name or not raw_path:
                    continue
                mime_type = str(raw.get("mime_type") or "").strip()
                media_type = str(raw.get("media_type") or "").strip()
                is_dir = item_type == "dir"
                all_items.append(
                    {
                        "id": raw_path,
                        "kind": "drive#folder" if is_dir else "drive#file",
                        "name": name,
                        "size": 0 if is_dir else int(raw.get("size") or 0),
                        "path": raw_path,
                        "mime_type": "" if is_dir else mime_type,
                        "media_type": "" if is_dir else media_type,
                        "is_video": False if is_dir else _is_video_resource(name, mime_type, media_type),
                    }
                )

            total = int(embedded.get("total") or len(all_items))
            offset += len(batch_items)
            if not batch_items or offset >= total or offset >= 5000:
                break

        owner_obj = (root_payload or {}).get("owner")
        owner = str(owner_obj.get("display_name") or "").strip() if isinstance(owner_obj, dict) else ""
        return {
            "title": str((root_payload or {}).get("name") or "Yandex Disk").strip() or "Yandex Disk",
            "owner": owner,
            "is_single_file": False,
            "items": all_items,
        }

    def resolve_direct_download_link(self, share_url: str, *, path: str = "") -> str:
        params: dict[str, Any] = {"public_key": share_url}
        norm_path = _normalize_yandex_path(path)
        if norm_path:
            params["path"] = norm_path
        payload = self._api_json(f"{YANDEX_PUBLIC_API_BASE}/download", params)
        href = str(payload.get("href") or "").strip()
        if not href or not is_allowed_yandex_url(href):
            raise YandexUpstreamError("download_limit")
        return href

    def _build_public_web_url(self, share_url: str, path: str = "") -> str:
        norm_path = _normalize_yandex_path(path)
        if not norm_path:
            return share_url
        parsed = urllib.parse.urlparse(share_url)
        if parsed.path.startswith("/d/"):
            quoted = urllib.parse.quote(norm_path, safe="/")
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}{quoted}"
        return share_url

    def resolve_hls_stream(
        self,
        share_url: str,
        *,
        path: str = "",
        proxy_url: str | None = None,
        cookie: str | None = None,
    ) -> dict[str, Any]:
        """Extract best 720p-targeted HLS stream URL from Yandex Disk public page."""
        web_url = self._build_public_web_url(share_url, path)
        jar = http.cookiejar.CookieJar()
        headers: dict[str, str] = {"Accept": "text/html,application/xhtml+xml"}
        if cookie:
            headers["Cookie"] = cookie
        status, html, resp_headers = self._http_text(
            web_url,
            headers=headers,
            proxy_url=proxy_url,
            cookie_jar=jar,
        )
        final_url = resp_headers.get("x-final-url", web_url)
        if _looks_like_smartcaptcha(status, html, final_url):
            raise YandexUpstreamError("captcha_required", captcha_url=final_url)
        if status == 404:
            raise YandexUpstreamError("share_not_found")
        if status >= 400:
            raise YandexUpstreamError("hls_unavailable")

        match = _STORE_PREFETCH_RE.search(html)
        if not match:
            raise YandexUpstreamError("hls_unavailable")
        try:
            store = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise YandexUpstreamError("hls_unavailable") from exc
        if not isinstance(store, dict):
            raise YandexUpstreamError("hls_unavailable")

        resources = store.get("resources") if isinstance(store.get("resources"), dict) else {}
        norm_target = _normalize_yandex_path(path)
        resource: dict[str, Any] | None = None
        if norm_target:
            target_basename = posixpath.basename(norm_target)
            for candidate in resources.values():
                if not isinstance(candidate, dict):
                    continue
                cand_path = _normalize_yandex_path(str(candidate.get("path") or ""))
                if cand_path == norm_target or (
                    str(candidate.get("type") or "").lower() == "file"
                    and (cand_path.endswith(norm_target) or str(candidate.get("name") or "") == target_basename)
                ):
                    resource = candidate
                    break
        if resource is None:
            root_id = str(store.get("rootResourceId") or "")
            candidate_root = resources.get(root_id) if root_id in resources else None
            if isinstance(candidate_root, dict):
                resource = candidate_root
        if not isinstance(resource, dict):
            raise YandexUpstreamError("hls_unavailable")

        video_streams = resource.get("videoStreams") if isinstance(resource.get("videoStreams"), dict) else {}
        videos = video_streams.get("videos") if isinstance(video_streams.get("videos"), list) else []

        if not videos:
            env = store.get("environment") if isinstance(store.get("environment"), dict) else {}
            sk = str(env.get("sk") or "").strip()
            yandexuid = str(env.get("yandexuid") or "").strip()
            video_hash = str(resource.get("hash") or "").strip() or share_url
            if sk and yandexuid:
                parsed_final = urllib.parse.urlparse(final_url)
                if not any(c.name == "yandexuid" for c in jar):
                    jar.set_cookie(
                        http.cookiejar.Cookie(
                            version=0,
                            name="yandexuid",
                            value=yandexuid,
                            port=None,
                            port_specified=False,
                            domain=parsed_final.hostname or "",
                            domain_specified=True,
                            domain_initial_dot=False,
                            path="/",
                            path_specified=True,
                            secure=True,
                            expires=None,
                            discard=True,
                            comment=None,
                            comment_url=None,
                            rest={},
                            rfc2109=False,
                        )
                    )
                api_url = urllib.parse.urljoin(final_url, "/public/api/get-video-streams")
                origin = f"{parsed_final.scheme}://{parsed_final.hostname}"
                post_headers: dict[str, str] = {
                    "Content-Type": "text/plain",
                    "Referer": final_url,
                    "Origin": origin,
                }
                if cookie:
                    post_headers["Cookie"] = cookie
                current_sk = sk
                for attempt in range(2):
                    api_status, api_text, api_headers = self._http_text(
                        api_url,
                        method="POST",
                        headers=post_headers,
                        body=json.dumps({"hash": video_hash, "sk": current_sk}).encode("utf-8"),
                        proxy_url=proxy_url,
                        cookie_jar=jar,
                    )
                    if api_status in {403, 429} or _looks_like_smartcaptcha(
                        api_status, api_text, api_headers.get("x-final-url", api_url)
                    ):
                        raise YandexUpstreamError("captcha_required", captcha_url=final_url)
                    try:
                        parsed_api = json.loads(api_text)
                    except json.JSONDecodeError:
                        break
                    if (
                        attempt == 0
                        and isinstance(parsed_api, dict)
                        and parsed_api.get("wrongSk")
                        and parsed_api.get("newSk")
                    ):
                        current_sk = str(parsed_api["newSk"]).strip()
                        continue
                    if api_status < 400 and isinstance(parsed_api, dict):
                        api_data = parsed_api.get("data") or {}
                        if isinstance(api_data, dict) and isinstance(api_data.get("videos"), list):
                            videos = api_data["videos"]
                    break

        picked = select_hls_variant_720p(videos)
        if not picked:
            raise YandexUpstreamError("hls_unavailable")
        return {
            **picked,
            "referer": final_url,
        }


class YandexShareService:
    """Gateway service for no-login Yandex Disk public share inspection and download orchestration."""

    def __init__(self, store: Any, client: YandexDiskClient) -> None:
        self.store = store
        self.client = client

    def session_status(self) -> dict[str, bool]:
        return self.store.status()

    def save_session(self, raw_cookie: str) -> dict[str, bool]:
        parsed = parse_yandex_cookie_input(raw_cookie)
        self.store.save(parsed)
        return self.store.status()

    def remove_session(self) -> dict[str, bool]:
        self.store.delete()
        return self.store.status()

    def get_optional_cookie(self) -> str | None:
        return self.store.get_cookie()

    def inspect_share(self, raw_url: str, *, parent_id: str = "") -> dict[str, Any]:
        link = parse_yandex_share_url(raw_url)
        norm_parent = _normalize_yandex_path(parent_id)
        try:
            raw = self.client.inspect_share(link.canonical_url, path=norm_parent)
        except YandexUpstreamError as exc:
            self._raise_domain_error(exc)
        return self._normalize_inspection(link, norm_parent, raw)

    def prepare_download_manifest(
        self,
        *,
        share_id: str,
        share_url: str,
        selections: list[dict[str, Any]],
        include_share_root: bool = False,
    ) -> dict[str, Any]:
        link = parse_yandex_share_url(share_url)
        if link.share_id != str(share_id or "").strip():
            raise DomainError("YANDEX_URL_INVALID", "ID share Yandex Disk tidak cocok dengan URL.", status_code=422)
        if not selections:
            raise DomainError("YANDEX_SELECTION_EMPTY", "Pilih minimal satu file atau folder Yandex Disk.", status_code=422)

        root_info = self.inspect_share(link.canonical_url, parent_id="")
        root_folder_name = ""
        if include_share_root and not root_info.get("is_single_file"):
            root_folder_name = _safe_segment(str(root_info.get("title") or "Yandex Disk"))

        items: list[dict[str, Any]] = []
        empty_dirs: list[str] = []
        context_files: dict[str, dict[str, Any]] = {}
        seen_ids: set[str] = set()
        walked_dirs = 0

        def _append_file(entry: dict[str, Any], rel_dir: str) -> None:
            if len(items) >= _MAX_FILES_PER_BATCH:
                raise DomainError(
                    "YANDEX_BATCH_TOO_LARGE",
                    f"Maksimal {_MAX_FILES_PER_BATCH} file per batch unduhan Yandex Disk.",
                    status_code=422,
                )
            file_path = _normalize_yandex_path(str(entry.get("path") or entry.get("id") or ""))
            name = str(entry.get("name") or posixpath.basename(file_path) or "file").strip()
            file_id = file_path or f"/{name}"
            if file_id in seen_ids:
                return
            seen_ids.add(file_id)
            size = max(0, int(entry.get("size") or 0))
            mime_type = str(entry.get("mime_type") or "").strip()
            media_type = str(entry.get("media_type") or "").strip()
            is_video = bool(entry.get("is_video")) or _is_video_resource(name, mime_type, media_type)
            final_rel = _join_rel(root_folder_name, rel_dir)
            items.append(
                {
                    "file_id": file_id,
                    "file_name": name,
                    "name": name,
                    "relative_dir": final_rel,
                    "size": size,
                    "is_video": is_video,
                    "mime_type": mime_type,
                    "media_type": media_type,
                }
            )
            context_files[file_id] = {
                "path": "" if root_info.get("is_single_file") else file_path,
                "name": name,
                "size": size,
                "mime_type": mime_type,
                "media_type": media_type,
                "is_video": is_video,
            }

        def _walk_dir(dir_path: str, rel_dir: str, depth: int) -> None:
            nonlocal walked_dirs
            if depth > _MAX_WALK_DEPTH:
                raise DomainError("YANDEX_DEPTH_LIMIT", "Kedalaman folder Yandex Disk melebihi batas.", status_code=422)
            walked_dirs += 1
            if walked_dirs > _MAX_WALK_DIRS:
                raise DomainError("YANDEX_DIR_LIMIT", "Jumlah folder Yandex Disk melebihi batas.", status_code=422)
            try:
                listing = self.client.inspect_share(link.canonical_url, path=dir_path)
            except YandexUpstreamError as exc:
                self._raise_domain_error(exc)
            children = listing.get("items") or []
            if not children:
                empty_dirs.append(_join_rel(root_folder_name, rel_dir))
                return
            for child in children:
                if child.get("kind") == "drive#folder":
                    sub_rel = _join_rel(rel_dir, _safe_segment(str(child.get("name") or "folder")))
                    _walk_dir(str(child.get("path") or child.get("id") or ""), sub_rel, depth + 1)
                else:
                    _append_file(child, rel_dir)

        for sel in selections:
            kind = str(sel.get("kind") or "drive#file").strip()
            sel_path = _normalize_yandex_path(str(sel.get("path") or sel.get("id") or ""))
            sel_name = str(sel.get("name") or posixpath.basename(sel_path) or "item").strip()
            if kind == "drive#folder":
                _walk_dir(sel_path, _safe_segment(sel_name), 1)
            else:
                _append_file(
                    {
                        "id": sel_path or f"/{sel_name}",
                        "path": sel_path,
                        "name": sel_name,
                        "size": sel.get("size", 0),
                        "mime_type": sel.get("mime_type", ""),
                        "media_type": sel.get("media_type", ""),
                        "is_video": sel.get("is_video", False),
                    },
                    "",
                )

        return {
            "items": items,
            "empty_dirs": [d for d in empty_dirs if d],
            "context": {
                "share_id": link.share_id,
                "share_url": link.canonical_url,
                "is_single_file": bool(root_info.get("is_single_file")),
                "files": context_files,
            },
        }

    def resolve_download_link(self, batch_id: str, file_id: str) -> dict[str, Any]:
        ctx = self.store.get_download_context(batch_id)
        if not ctx:
            raise DomainError("YANDEX_CONTEXT_NOT_FOUND", "Konteks unduhan Yandex Disk tidak ditemukan.", status_code=404)
        files = ctx.get("files") if isinstance(ctx.get("files"), dict) else {}
        meta = files.get(str(file_id or "").strip())
        if not isinstance(meta, dict):
            raise DomainError("YANDEX_FILE_NOT_FOUND", "File tidak ditemukan pada batch Yandex Disk.", status_code=404)

        share_url = str(ctx.get("share_url") or "")
        file_path = str(meta.get("path") or "")
        file_name = str(meta.get("name") or "file")
        is_video = bool(meta.get("is_video")) or _is_video_resource(
            file_name, str(meta.get("mime_type") or ""), str(meta.get("media_type") or "")
        )
        optional_cookie = self.get_optional_cookie() or ""

        try:
            direct_url = self.client.resolve_direct_download_link(share_url, path=file_path)
            return {
                "mode": "direct",
                "url": direct_url,
                "share_url": share_url,
                "file_path": file_path,
                "file_name": file_name,
                "is_video": is_video,
                "optional_cookie": optional_cookie,
                "user_agent": _YANDEX_WEB_UA,
                "headers": {},
            }
        except YandexUpstreamError as exc:
            if is_video and exc.outcome in {"download_limit", "upstream_error", "captcha_required"}:
                return {
                    "mode": "hls_fallback",
                    "url": "",
                    "share_url": share_url,
                    "file_path": file_path,
                    "file_name": file_name,
                    "is_video": True,
                    "optional_cookie": optional_cookie,
                    "direct_error": exc.outcome,
                }
            self._raise_domain_error(exc)

    def _normalize_inspection(
        self, link: YandexShareLink, parent_path: str, raw: dict[str, Any]
    ) -> dict[str, Any]:
        files = raw.get("items") or []
        return {
            "provider": "yandex",
            "share_id": link.share_id,
            "url": link.canonical_url,
            "share_url": link.canonical_url,
            "title": str(raw.get("title") or "Yandex Disk"),
            "owner": str(raw.get("owner") or ""),
            "status": "OK",
            "status_text": "",
            "needs_pass_code": False,
            "pass_code_required": False,
            "pass_code_token": "",
            "is_single_file": bool(raw.get("is_single_file")),
            "parent_id": parent_path,
            "file_count": len(files),
            "items": files,
            "files": files,
        }

    @staticmethod
    def _raise_domain_error(exc: YandexUpstreamError) -> None:
        if exc.outcome == "share_not_found":
            raise DomainError("YANDEX_SHARE_NOT_FOUND", "Tautan berbagi Yandex Disk tidak ditemukan atau sudah dihapus.", status_code=404)
        if exc.outcome == "download_limit":
            raise DomainError(
                "YANDEX_DOWNLOAD_LIMIT",
                "Batas unduhan publik Yandex Disk tercapai untuk file non-video ini.",
                status_code=409,
            )
        if exc.outcome == "captcha_required":
            raise DomainError(
                "YANDEX_HLS_CAPTCHA_REQUIRED",
                "Yandex meminta verifikasi SmartCaptcha untuk mengambil stream HLS.",
                status_code=409,
            )
        if exc.outcome == "hls_unavailable":
            raise DomainError(
                "YANDEX_HLS_UNAVAILABLE",
                "Stream HLS video Yandex Disk tidak tersedia untuk file ini.",
                status_code=422,
            )
        raise DomainError("YANDEX_UPSTREAM_ERROR", "Gagal menghubungi Yandex Disk. Coba lagi beberapa saat.", status_code=502)


class YandexCaptchaProxyManager:
    """Short-lived same-origin proxy session so a human operator can solve SmartCaptcha and capture cookies."""

    def __init__(
        self,
        service: YandexShareService,
        *,
        requester: Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes, list[tuple[str, str]], str]] | None = None,
        ttl_seconds: int = 600,
        max_sessions: int = 10,
    ) -> None:
        self.service = service
        self._requester = requester or self._default_request
        self._ttl = int(ttl_seconds)
        self._max_sessions = int(max_sessions)
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def _prune_locked(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, data in self._sessions.items() if now - data["created_at"] > self._ttl]
        for sid in expired:
            self._sessions.pop(sid, None)
        while len(self._sessions) >= self._max_sessions:
            oldest = min(self._sessions.items(), key=lambda pair: pair[1]["created_at"])[0]
            self._sessions.pop(oldest, None)

    def create_session(self, share_url: str) -> dict[str, str]:
        link = parse_yandex_share_url(share_url)
        sid = secrets.token_hex(16)
        with self._lock:
            self._prune_locked()
            self._sessions[sid] = {
                "target_url": link.canonical_url,
                "cookies": {},
                "created_at": time.monotonic(),
            }
        return {
            "session_id": sid,
            "target_url": link.canonical_url,
            "frame_url": f"/api/v1/pikpak/yandex/captcha/sessions/{sid}/view",
        }

    def proxy_request(
        self,
        session_id: str,
        *,
        method: str = "GET",
        target_url: str | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> tuple[int, str, bytes]:
        with self._lock:
            self._prune_locked()
            session = self._sessions.get(session_id)
            if session is None:
                raise DomainError("YANDEX_CAPTCHA_SESSION_EXPIRED", "Sesi captcha Yandex sudah kedaluwarsa.", status_code=404)
            url = str(target_url or session["target_url"]).strip()
            cookie_header = "; ".join(f"{k}={v}" for k, v in session["cookies"].items())

        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() != "https" or not _is_allowed_proxy_host(parsed.hostname or ""):
            raise DomainError("YANDEX_URL_INVALID", "Host target proxy captcha Yandex tidak diizinkan.", status_code=422)

        headers = {"User-Agent": _YANDEX_WEB_UA, "Accept-Language": "en-US,en;q=0.9"}
        if cookie_header:
            headers["Cookie"] = cookie_header
        if content_type:
            headers["Content-Type"] = content_type

        status, resp_body, resp_headers, final_url = self._requester(url, method.upper(), headers, body)
        captured: dict[str, str] = {}
        resp_ct = "text/html; charset=utf-8"
        for key, value in resp_headers:
            lower = key.lower()
            if lower == "content-type":
                resp_ct = value
            elif lower == "set-cookie":
                jar = SimpleCookie()
                try:
                    jar.load(value)
                except Exception:
                    continue
                for cname, morsel in jar.items():
                    if _COOKIE_NAME_RE.match(cname) and _COOKIE_VAL_RE.match(morsel.value):
                        captured[cname] = morsel.value

        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                session["cookies"].update(captured)
                if final_url and _is_allowed_proxy_host(urllib.parse.urlparse(final_url).hostname or ""):
                    session["target_url"] = final_url

        if "text/html" in resp_ct.lower():
            resp_body = self._rewrite_html_for_proxy(resp_body, session_id, final_url or url)

        return status, resp_ct, resp_body

    def save_session_cookies(self, session_id: str) -> dict[str, bool]:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise DomainError("YANDEX_CAPTCHA_SESSION_EXPIRED", "Sesi captcha Yandex sudah kedaluwarsa.", status_code=404)
            cookies = dict(session["cookies"])
        if not cookies:
            raise DomainError(
                "YANDEX_COOKIE_EMPTY",
                "Belum ada cookie Yandex yang tertangkap. Selesaikan captcha terlebih dahulu atau tempel cookie manual.",
                status_code=422,
            )
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        status = self.service.save_session(cookie_str)
        with self._lock:
            self._sessions.pop(session_id, None)
        return status

    def _rewrite_html_for_proxy(self, body: bytes, session_id: str, base_url: str) -> bytes:
        text = body.decode("utf-8", errors="replace")
        proxy_base = f"/api/v1/pikpak/yandex/captcha/sessions/{session_id}/view"
        proxy_prefix = f"{proxy_base}?target="

        def _rewrite_form(match: re.Match[str]) -> str:
            open_tag = match.group(0)
            action_match = re.search(r'\baction=(["\'])([^"\']+)\1', open_tag, flags=re.IGNORECASE)
            raw_action = action_match.group(2) if action_match else base_url
            resolved = urllib.parse.urljoin(base_url, html_lib.unescape(raw_action))
            if not _is_allowed_proxy_host(urllib.parse.urlparse(resolved).hostname or ""):
                return open_tag
            method_match = re.search(r'\bmethod=(["\'])([^"\']+)\1', open_tag, flags=re.IGNORECASE)
            is_get = (method_match.group(2).strip().upper() if method_match else "GET") == "GET"
            if is_get:
                new_action = proxy_base
                hidden = f'<input type="hidden" name="target" value="{html_lib.escape(resolved, quote=True)}">'
            else:
                new_action = f'{proxy_prefix}{urllib.parse.quote(resolved, safe="")}'
                hidden = ""
            if action_match:
                rewritten = re.sub(
                    r'\baction=(["\'])([^"\']+)\1',
                    f'action="{html_lib.escape(new_action, quote=True)}"',
                    open_tag,
                    count=1,
                    flags=re.IGNORECASE,
                )
            else:
                rewritten = open_tag[:-1] + f' action="{html_lib.escape(new_action, quote=True)}">'
            return rewritten + hidden

        text = re.sub(r"<form\b[^>]*>", _rewrite_form, text, flags=re.IGNORECASE)
        safe_base = html_lib.escape(base_url, quote=True)
        base_tag = f'<base href="{safe_base}">'
        if re.search(r"<head\b[^>]*>", text, flags=re.IGNORECASE):
            text = re.sub(r"(<head\b[^>]*>)", rf"\1{base_tag}", text, count=1, flags=re.IGNORECASE)
        else:
            text = base_tag + text
        return text.encode("utf-8")

    @staticmethod
    def _default_request(
        url: str,
        method: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> tuple[int, bytes, list[tuple[str, str]], str]:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar),
            _RestrictedYandexRedirect(),
        )
        req = urllib.request.Request(url, data=body, headers=headers, method=method)

        def _merge_jar_headers(raw_hdrs: list[tuple[str, str]]) -> list[tuple[str, str]]:
            merged = list(raw_hdrs)
            for c in jar:
                if _is_allowed_proxy_host(str(c.domain or "").lstrip(".")):
                    merged.append(("Set-Cookie", f"{c.name}={c.value}"))
            return merged

        try:
            with opener.open(req, timeout=25) as resp:
                return (
                    int(resp.status),
                    resp.read(4_000_000),
                    _merge_jar_headers(list(resp.headers.items())),
                    str(resp.geturl() or url),
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read(1_000_000) if exc.fp else b""
            hdrs = list(exc.headers.items()) if exc.headers else []
            return int(exc.code), raw, _merge_jar_headers(hdrs), str(getattr(exc, "url", None) or url)
        except Exception as exc:
            raise DomainError("YANDEX_UPSTREAM_ERROR", "Gagal membuka halaman captcha Yandex.", status_code=502) from exc


def _safe_segment(name: str) -> str:
    cleaned = re.sub(r"[\\/\x00]+", "_", str(name or "").strip()).strip(". ")
    return cleaned or "folder"


def _join_rel(base: str, child: str) -> str:
    parts = [p.strip("/") for p in (base, child) if p and p.strip("/")]
    return "/".join(parts)
