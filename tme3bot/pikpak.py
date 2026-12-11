"""PikPak personal-token accounts: JWT claim decoding, validation, service.

Identity (``sub``), ``exp`` and ``scope`` come from the JWT payload (decoded
only; the signature is not verified because PikPak is the authority, which we
ask through the drive API). Tokens are never logged, echoed or returned.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any

from tme3bot.domain.models import DomainError

PIKPAK_DRIVE_BASE_URL = "https://api-drive.mypikpak.com"
PIKPAK_AUTH_BASE_URL = "https://user.mypikpak.com"
PIKPAK_CLIENT_ID = "YUMx5nI8ZU8Ap8pm"
PIKPAK_CLIENT_VERSION = "2.0.0"
PIKPAK_PACKAGE_NAME = "mypikpak.com"
PIKPAK_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
PIKPAK_TASK_ACTIONS = frozenset({"pause", "resume", "cancel"})
PIKPAK_IMPORT_STAGING_ROOT = "_tme3bot_import"
PIKPAK_WEB_CAPTCHA_SALTS: tuple[str, ...] = (
    "C9qPpZLN8ucRTaTiUMWYS9cQvWOE",
    "+r6CQVxjzJV6LCV",
    "F",
    "pFJRC",
    "9WXYIDGrwTCz2OiVlgZa90qpECPD6olt",
    "/750aCr4lm/Sly/c",
    "RB+DT/gZCrbV",
    "",
    "CyLsf7hdkIRxRm215hl",
    "7xHvLi2tOYP0Y92b",
    "ZGTXXxu8E/MIWaEDB+Sm/",
    "1UI3",
    "E7fP5Pfijd+7K+t6Tg/NhuLq0eEUVChpJSkrKxpO",
    "ihtqpG6FMt65+Xk+tWUH2",
    "NhXXU9rg4XXdzo7u5o",
)
CAPTCHA_ERROR_CODE = 9
UNAUTHENTICATED_ERROR_CODE = 16
_UNSAFE_PATH_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_pikpak_component(name: str, fallback: str = "download") -> str:
    cleaned = _UNSAFE_PATH_CHARS.sub("_", str(name or ""))
    cleaned = re.sub(r"\.{2,}", "_", cleaned).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned[:240]


def compute_captcha_sign(
    device_id: str,
    *,
    timestamp_ms: str | None = None,
    client_id: str = PIKPAK_CLIENT_ID,
    client_version: str = PIKPAK_CLIENT_VERSION,
    package_name: str = PIKPAK_PACKAGE_NAME,
    salts: tuple[str, ...] = PIKPAK_WEB_CAPTCHA_SALTS,
) -> tuple[str, str]:
    ts = str(timestamp_ms or int(time.time() * 1000))
    digest = f"{client_id}{client_version}{package_name}{device_id}{ts}"
    for salt in salts:
        digest = hashlib.md5((digest + salt).encode("utf-8")).hexdigest()
    return f"1.{digest}", ts


class PikpakTokenError(ValueError):
    """The pasted token is not a usable PikPak JWT (message never has the token)."""


def decode_token_claims(token: str) -> dict[str, Any]:
    parts = str(token or "").strip().split(".")
    if len(parts) != 3:
        raise PikpakTokenError("Format token PikPak tidak valid.")
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except (ValueError, UnicodeError):
        raise PikpakTokenError("Format token PikPak tidak valid.") from None
    if not isinstance(claims, dict) or not str(claims.get("sub") or "").strip():
        raise PikpakTokenError("Token PikPak tidak memuat ID pengguna.")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise PikpakTokenError("Token PikPak tidak memuat masa berlaku.")
    return claims


@dataclass
class ProbeResult:
    """Outcome of one drive API call: ok | rejected | forbidden | captcha | client_error | transient."""

    outcome: str
    status: int = 0
    body: dict[str, Any] = field(default_factory=dict)


class PikpakClient:
    def __init__(
        self,
        base_url: str = PIKPAK_DRIVE_BASE_URL,
        timeout: float = 15,
        *,
        auth_base_url: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth_base_url = (
            auth_base_url.rstrip("/")
            if auth_base_url
            else (PIKPAK_AUTH_BASE_URL if self.base_url == PIKPAK_DRIVE_BASE_URL else self.base_url)
        )
        self.timeout = timeout
        self._captcha_lock = threading.Lock()
        self._captcha_cache: dict[tuple[str, str], tuple[str, float]] = {}

    @staticmethod
    def _captcha_key(account_id: str, action: str) -> tuple[str, str]:
        return (account_id or "__anon__", action)

    @staticmethod
    def _captcha_action(method: str, path: str) -> str:
        clean_method = method.upper()
        if path.startswith("/drive/v1/files/") and ":" not in path:
            return f"{clean_method}:/drive/v1/files"
        return f"{clean_method}:{path}"

    def _cached_captcha(self, account_id: str, action: str) -> str:
        key = self._captcha_key(account_id, action)
        with self._captcha_lock:
            entry = self._captcha_cache.get(key)
            if entry and entry[1] > time.time():
                return entry[0]
            return ""

    def _init_captcha(
        self,
        *,
        account_id: str,
        device_id: str,
        action: str,
        previous_token: str,
    ) -> tuple[str, str]:
        """Single-flight /v1/shield/captcha/init. Returns (captcha_token, interactive_url)."""
        key = self._captcha_key(account_id, action)
        with self._captcha_lock:
            current = self._captcha_cache.get(key)
            if current and current[1] > time.time() and current[0] != previous_token:
                return current[0], ""
            sign, ts = compute_captcha_sign(device_id)
            payload = {
                "action": action,
                "captcha_token": previous_token,
                "client_id": PIKPAK_CLIENT_ID,
                "device_id": device_id,
                "meta": {
                    "captcha_sign": sign,
                    "client_version": PIKPAK_CLIENT_VERSION,
                    "package_name": PIKPAK_PACKAGE_NAME,
                    "timestamp": ts,
                    "user_id": account_id,
                },
            }
            url = (
                f"{self.auth_base_url}/v1/shield/captcha/init"
                f"?client_id={urllib.parse.quote(PIKPAK_CLIENT_ID, safe='')}"
            )
            request = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "X-Device-Id": device_id,
                    "X-Client-Id": PIKPAK_CLIENT_ID,
                    "X-Client-Version": PIKPAK_CLIENT_VERSION,
                    "User-Agent": PIKPAK_DEFAULT_UA,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read(256_000)
            except urllib.error.HTTPError as exc:
                raw = exc.read(256_000)
            except (urllib.error.URLError, OSError, ValueError):
                return "", ""
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                return "", ""
            captcha_token = str(body.get("captcha_token") or "").strip()
            interactive_url = str(body.get("url") or body.get("error_url") or "").strip()
            if captcha_token and not interactive_url:
                ttl = int(body.get("expires_in") or 300)
                self._captcha_cache[key] = (captcha_token, time.time() + max(30, ttl - 15))
                return captcha_token, ""
            return "", interactive_url

    def _raw_request(
        self,
        method: str,
        path: str,
        token: str,
        device_id: str,
        *,
        captcha_token: str = "",
        query: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        anonymous: bool = False,
    ) -> ProbeResult:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {
            "X-Device-Id": device_id,
            "X-Client-Id": PIKPAK_CLIENT_ID,
            "X-Client-Version": PIKPAK_CLIENT_VERSION,
            "User-Agent": PIKPAK_DEFAULT_UA,
            "Accept": "application/json",
        }
        if not anonymous and token:
            headers["Authorization"] = f"Bearer {token}"
        if captcha_token:
            headers["X-Captcha-Token"] = captcha_token
        data: bytes | None = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(json_body).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status, raw = response.status, response.read(1_000_000)
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read(1_000_000)
        except (urllib.error.URLError, OSError, ValueError):
            return ProbeResult("transient")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if 200 <= status < 300:
            return ProbeResult("ok", status, body)
        code = body.get("error_code")
        error_name = str(body.get("error") or "").strip().lower()
        if code == CAPTCHA_ERROR_CODE and error_name.startswith("captcha"):
            return ProbeResult("captcha", status, body)
        if status == 401 or code == UNAUTHENTICATED_ERROR_CODE:
            return ProbeResult("rejected", status, body)
        if status == 403:
            return ProbeResult("forbidden", status, body)
        if status in {400, 404, 409, 422}:
            return ProbeResult("client_error", status, body)
        return ProbeResult("transient", status, body)

    def _raw_get(
        self,
        path: str,
        token: str,
        device_id: str,
        *,
        captcha_token: str = "",
        query: dict[str, str],
    ) -> ProbeResult:
        return self._raw_request(
            "GET",
            path,
            token,
            device_id,
            captcha_token=captcha_token,
            query=query,
        )

    def _request_with_captcha(
        self,
        method: str,
        path: str,
        token: str,
        device_id: str,
        *,
        account_id: str = "",
        query: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        anonymous: bool = False,
    ) -> ProbeResult:
        action = self._captcha_action(method, path)
        used_captcha = self._cached_captcha(account_id, action)

        def send(captcha_tok: str) -> ProbeResult:
            if method.upper() == "GET" and not anonymous and json_body is None:
                return self._raw_get(
                    path, token, device_id, captcha_token=captcha_tok, query=query or {}
                )
            return self._raw_request(
                method,
                path,
                token,
                device_id,
                captcha_token=captcha_tok,
                query=query,
                json_body=json_body,
                anonymous=anonymous,
            )

        result = send(used_captcha)
        if result.outcome != "captcha":
            return result
        # Lazy captcha/init retry: if server issues a non-interactive captcha_token, retry once.
        # If server demands human verification (url non-empty), surface the block without bypassing.
        fresh_token, interactive_url = self._init_captcha(
            account_id=account_id,
            device_id=device_id,
            action=action,
            previous_token=used_captcha,
        )
        if fresh_token:
            return send(fresh_token)
        if interactive_url:
            merged = dict(result.body)
            merged.setdefault("url", interactive_url)
            return ProbeResult("captcha", result.status, merged)
        return result

    def get(
        self,
        path: str,
        token: str,
        device_id: str,
        *,
        account_id: str = "",
        anonymous: bool = False,
        **query: str,
    ) -> ProbeResult:
        return self._request_with_captcha(
            "GET",
            path,
            token,
            device_id,
            account_id=account_id,
            query=query,
            anonymous=anonymous,
        )

    def post(
        self,
        path: str,
        token: str,
        device_id: str,
        *,
        account_id: str = "",
        json_body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
        anonymous: bool = False,
    ) -> ProbeResult:
        return self._request_with_captcha(
            "POST",
            path,
            token,
            device_id,
            account_id=account_id,
            query=query,
            json_body=json_body,
            anonymous=anonymous,
        )

    def patch(
        self,
        path: str,
        token: str,
        device_id: str,
        *,
        account_id: str = "",
        json_body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
    ) -> ProbeResult:
        return self._request_with_captcha(
            "PATCH",
            path,
            token,
            device_id,
            account_id=account_id,
            query=query,
            json_body=json_body,
        )


def extract_download_url(detail: dict[str, Any]) -> str:
    links = detail.get("links")
    if isinstance(links, dict):
        octet = links.get("application/octet-stream")
        if isinstance(octet, dict):
            url = str(octet.get("url") or "").strip()
            if url:
                return url
    return str(detail.get("web_content_link") or "").strip()


def looks_like_netscape_cookie(raw: str) -> bool:
    text = str(raw or "")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if (
            lower.startswith("# netscape http cookie file")
            or lower.startswith("# http cookie file")
            or lower.startswith("#httponly_")
        ):
            return True
        if not stripped.startswith("#"):
            parts = stripped.split("\t")
            if (
                len(parts) >= 7
                and parts[1].upper() in {"TRUE", "FALSE"}
                and parts[3].upper() in {"TRUE", "FALSE"}
            ):
                return True
    return False


class PikpakAccountService:
    def __init__(
        self,
        store,
        client: PikpakClient,
        *,
        task_wait_timeout: float = 10.0,
        task_poll_interval: float = 0.5,
    ) -> None:
        self.store = store
        self.client = client
        self.task_wait_timeout = task_wait_timeout
        self.task_poll_interval = task_poll_interval
        self._share_device_id = uuid.uuid4().hex

    @staticmethod
    def _validate_label(label: str) -> str:
        clean = str(label or "").strip()
        if not 1 <= len(clean) <= 80:
            raise DomainError(
                "PIKPAK_LABEL_INVALID", "Label akun PikPak wajib 1-80 karakter.", status_code=422
            )
        return clean

    @staticmethod
    def _parse_personal_token(raw_token: str) -> tuple[str, str, list[str], int]:
        token = str(raw_token or "").strip()
        if looks_like_netscape_cookie(token):
            raise DomainError(
                "PIKPAK_COOKIE_NOT_SUPPORTED",
                "File cookie Netscape tidak didukung oleh PikPak karena web PikPak "
                "menyimpan sesi di localStorage, bukan HTTP Cookie. Buat Token pribadi "
                "PikPak di pengaturan akun web mypikpak.com lalu tempel di sini.",
                status_code=422,
            )
        try:
            claims = decode_token_claims(token)
        except PikpakTokenError as exc:
            raise DomainError("PIKPAK_TOKEN_INVALID", str(exc), status_code=422) from None
        expires_at = int(claims["exp"])
        if expires_at <= time.time():
            raise DomainError(
                "PIKPAK_TOKEN_INVALID", "Token PikPak sudah kedaluwarsa.", status_code=422
            )
        account_id = str(claims["sub"]).strip()
        scope = str(claims.get("scope") or "").split()
        return token, account_id, scope, expires_at

    def _validate_and_save(
        self,
        *,
        account_id: str,
        label: str,
        token: str,
        scope: list[str],
        expires_at: int,
    ) -> dict[str, Any]:
        device_id = self.store.get_device_id(account_id) or uuid.uuid4().hex
        about = self.client.get("/drive/v1/about", token, device_id, account_id=account_id)
        # Candidate token rejection must not invalidate an already-saved valid account.
        self._raise_for_failure(about, account_id, mark_account_on_reject=False)
        listing = self.client.get(
            "/drive/v1/files",
            token,
            device_id,
            account_id=account_id,
            parent_id="",
            limit="10",
            filters='{"trashed":{"eq":false}}',
        )
        self._raise_for_failure(listing, account_id, mark_account_on_reject=False)
        link_check = self._check_link(listing.body, token, device_id, account_id=account_id)

        quota = about.body.get("quota")
        user_type = about.body.get("user_type")
        self.store.upsert(
            account_id,
            label=label,
            token=token,
            device_id=device_id,
            scope=scope,
            expires_at=expires_at,
            user_type=user_type if isinstance(user_type, int) else None,
            quota=quota if isinstance(quota, dict) else {},
        )
        account = next(a for a in self.list_accounts() if a["id"] == account_id)
        account["link_check"] = link_check
        return account

    def add_account(self, token: str, label: str) -> dict[str, Any]:
        clean_label = self._validate_label(label)
        clean_token, account_id, scope, expires_at = self._parse_personal_token(token)
        return self._validate_and_save(
            account_id=account_id,
            label=clean_label,
            token=clean_token,
            scope=scope,
            expires_at=expires_at,
        )

    def _format_account(self, account: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
        current_now = time.time() if now is None else now
        item = dict(account)
        expires_at = item.get("expires_at")
        if item["status"] == "valid" and expires_at is not None and expires_at <= current_now:
            item["status"] = "needs_new_token"
        return item

    def list_accounts(self) -> list[dict[str, Any]]:
        now = time.time()
        return [self._format_account(account, now=now) for account in self.store.list_accounts()]

    def active_account_id(self) -> str | None:
        return self.store.get_active_account_id()

    def activate_account(self, account_id: str) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        if not self.store.set_active_account_id(clean_id):
            raise DomainError(
                "PIKPAK_ACCOUNT_NOT_FOUND", "Akun PikPak tidak ditemukan.", status_code=404
            )
        account = self.store.get_account(clean_id)
        assert account is not None
        return self._format_account(account)

    def rename_account(self, account_id: str, label: str) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        clean_label = self._validate_label(label)
        if not self.store.rename(clean_id, clean_label):
            raise DomainError(
                "PIKPAK_ACCOUNT_NOT_FOUND", "Akun PikPak tidak ditemukan.", status_code=404
            )
        account = self.store.get_account(clean_id)
        assert account is not None
        return self._format_account(account)

    def delete_account(self, account_id: str) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        if not self.store.delete(clean_id):
            raise DomainError(
                "PIKPAK_ACCOUNT_NOT_FOUND", "Akun PikPak tidak ditemukan.", status_code=404
            )
        return {
            "deleted": True,
            "id": clean_id,
            "active_account_id": self.store.get_active_account_id(),
        }

    def replace_token(self, account_id: str, token: str) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        existing = self.store.get_account(clean_id)
        if existing is None:
            raise DomainError(
                "PIKPAK_ACCOUNT_NOT_FOUND", "Akun PikPak tidak ditemukan.", status_code=404
            )
        clean_token, token_account_id, scope, expires_at = self._parse_personal_token(token)
        if token_account_id != clean_id:
            raise DomainError(
                "PIKPAK_ACCOUNT_MISMATCH",
                "Token baru berasal dari akun PikPak yang berbeda. Akun lama tidak diubah.",
                status_code=422,
            )
        return self._validate_and_save(
            account_id=clean_id,
            label=str(existing["label"]),
            token=clean_token,
            scope=scope,
            expires_at=expires_at,
        )

    def _require_credentials(self, account_id: str) -> tuple[str, str]:
        clean_id = str(account_id or "").strip()
        account = self.store.get_account(clean_id)
        if account is None:
            raise DomainError(
                "PIKPAK_ACCOUNT_NOT_FOUND", "Akun PikPak tidak ditemukan.", status_code=404
            )
        expires_at = account.get("expires_at")
        if expires_at is not None and expires_at <= time.time():
            self.store.mark_needs_new_token(clean_id, "PIKPAK_TOKEN_EXPIRED")
            raise DomainError(
                "PIKPAK_TOKEN_REJECTED",
                "Token akun PikPak sudah kedaluwarsa. Ganti dengan token baru.",
                status_code=422,
            )
        token = self.store.get_token(clean_id)
        device_id = self.store.get_device_id(clean_id) or uuid.uuid4().hex
        return token, device_id

    @staticmethod
    def _parse_int(value: Any) -> int:
        try:
            parsed = int(value or 0)
            return parsed if parsed >= 0 else 0
        except (TypeError, ValueError):
            return 0

    def list_files(
        self,
        account_id: str,
        parent_id: str = "",
        *,
        include_incomplete: bool = False,
    ) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        token, device_id = self._require_credentials(clean_id)
        normalized_parent = self._normalize_parent_id(parent_id)

        items: list[dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()
        for _ in range(100):
            query: dict[str, str] = {
                "parent_id": normalized_parent,
                "limit": "500",
                "filters": '{"trashed":{"eq":false}}',
            }
            if page_token:
                query["page_token"] = page_token
            result = self.client.get(
                "/drive/v1/files", token, device_id, account_id=clean_id, **query
            )
            self._raise_for_failure(result, clean_id)
            for entry in result.body.get("files") or []:
                if not isinstance(entry, dict):
                    continue
                entry_id = str(entry.get("id") or "").strip()
                if not entry_id or bool(entry.get("trashed", False)):
                    continue
                kind = str(entry.get("kind") or "").strip()
                if kind not in {"drive#folder", "drive#file"}:
                    continue
                phase = str(entry.get("phase") or "").strip()
                if (
                    not include_incomplete
                    and kind == "drive#file"
                    and phase
                    and phase != "PHASE_TYPE_COMPLETE"
                ):
                    continue
                items.append(self._normalize_entry(entry, fallback_parent=normalized_parent))
            next_token = str(result.body.get("next_page_token") or "").strip()
            if not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            page_token = next_token

        return {
            "account_id": clean_id,
            "parent_id": normalized_parent,
            "items": items,
        }

    def mint_download_link(self, account_id: str, file_id: str) -> dict[str, Any]:
        clean_account = str(account_id or "").strip()
        clean_file = str(file_id or "").strip()
        if not clean_file:
            raise DomainError(
                "PIKPAK_FILE_INVALID", "ID file PikPak wajib diisi.", status_code=422
            )
        token, device_id = self._require_credentials(clean_account)
        result = self.client.get(
            f"/drive/v1/files/{urllib.parse.quote(clean_file, safe='')}",
            token,
            device_id,
            account_id=clean_account,
            usage="FETCH",
            thumbnail_size="SIZE_SMALL",
        )
        self._raise_for_failure(result, clean_account)
        url = extract_download_url(result.body)
        if not url:
            raise DomainError(
                "PIKPAK_LINK_UNAVAILABLE",
                "PikPak tidak mengembalikan link unduh untuk file ini.",
                status_code=502,
            )
        expire = ""
        links = result.body.get("links")
        if isinstance(links, dict) and isinstance(links.get("application/octet-stream"), dict):
            expire = str(links["application/octet-stream"].get("expire") or "")
        return {
            "url": url,
            "file_name": str(result.body.get("name") or ""),
            "size": self._parse_int(result.body.get("size")),
            "expire": expire,
            "user_agent": PIKPAK_DEFAULT_UA,
            "headers": {"Referer": "https://mypikpak.com/"},
        }

    def build_download_manifest(
        self,
        account_id: str,
        items: list[dict[str, Any]],
        *,
        max_files: int = 2000,
        max_depth: int = 32,
    ) -> dict[str, Any]:
        clean_account = str(account_id or "").strip()
        # Validate account & credentials up front before walking or dispatching.
        self._require_credentials(clean_account)
        if not items:
            raise DomainError(
                "PIKPAK_ITEMS_REQUIRED",
                "Pilih minimal satu file atau folder PikPak untuk diunduh.",
                status_code=422,
            )

        manifest_files: list[dict[str, Any]] = []
        empty_dirs: list[str] = []
        visited_folders: set[str] = set()
        folder_ids_bottom_up: list[str] = []
        seen_bottom_up: set[str] = set()

        def walk_folder(folder_id: str, rel_parts: list[str], depth: int) -> None:
            if depth > max_depth or folder_id in visited_folders:
                return
            visited_folders.add(folder_id)
            listing = self.list_files(clean_account, parent_id=folder_id)
            children = listing.get("items") or []
            if not children:
                if rel_parts:
                    empty_dirs.append("/".join(rel_parts))
            else:
                for child in children:
                    if len(manifest_files) >= max_files:
                        raise DomainError(
                            "PIKPAK_MANIFEST_TOO_LARGE",
                            f"Jumlah file melebihi batas {max_files} file per permintaan.",
                            status_code=422,
                        )
                    child_kind = str(child.get("kind") or "")
                    child_name = sanitize_pikpak_component(
                        str(child.get("name") or ""),
                        fallback="folder" if child_kind == "drive#folder" else "download",
                    )
                    if child_kind == "drive#folder":
                        walk_folder(str(child["id"]), [*rel_parts, child_name], depth + 1)
                    elif child_kind == "drive#file":
                        manifest_files.append(
                            {
                                "file_id": str(child["id"]),
                                "file_name": child_name,
                                "relative_dir": "/".join(rel_parts),
                                "size": self._parse_int(child.get("size")),
                            }
                        )
            if folder_id not in seen_bottom_up:
                seen_bottom_up.add(folder_id)
                folder_ids_bottom_up.append(folder_id)

        for raw in items:
            item_id = str(raw.get("id") or "").strip()
            kind = str(raw.get("kind") or "").strip()
            raw_name = str(raw.get("name") or "").strip()
            if not item_id or kind not in {"drive#file", "drive#folder"} or not raw_name:
                raise DomainError(
                    "PIKPAK_ITEM_INVALID",
                    "Item pilihan Unduhan PikPak tidak valid.",
                    status_code=422,
                )
            safe_name = sanitize_pikpak_component(
                raw_name, fallback="folder" if kind == "drive#folder" else "download"
            )
            if kind == "drive#file":
                manifest_files.append(
                    {
                        "file_id": item_id,
                        "file_name": safe_name,
                        "relative_dir": "",
                        "size": self._parse_int(raw.get("size")),
                    }
                )
            else:
                walk_folder(item_id, [safe_name], 1)

        if not manifest_files and not empty_dirs:
            raise DomainError(
                "PIKPAK_NO_DOWNLOADABLE_FILES",
                "Tidak ada file selesai yang siap diunduh pada pilihan tersebut.",
                status_code=422,
            )
        return {
            "account_id": clean_account,
            "items": manifest_files,
            "empty_dirs": empty_dirs,
            "folder_ids_bottom_up": folder_ids_bottom_up,
        }

    @staticmethod
    def _normalize_parent_id(parent_id: str | None) -> str:
        raw = str(parent_id or "").strip()
        return "" if raw.lower() == "root" else raw

    @staticmethod
    def _validate_entry_name(name: str) -> str:
        clean = str(name or "").strip()
        if (
            not 1 <= len(clean) <= 255
            or clean in {".", ".."}
            or any(ch in clean for ch in ("/", "\\", "\x00"))
            or any(ord(ch) < 32 for ch in clean)
        ):
            raise DomainError(
                "PIKPAK_NAME_INVALID",
                "Nama file atau folder PikPak tidak valid (1-255 karakter, tanpa / atau \\).",
                status_code=422,
            )
        return clean

    @staticmethod
    def _validate_entry_ids(ids: list[str], *, max_items: int = 500) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in ids or []:
            entry_id = str(raw or "").strip()
            if not entry_id:
                continue
            if entry_id not in seen:
                seen.add(entry_id)
                cleaned.append(entry_id)
        if not cleaned or len(cleaned) > max_items:
            raise DomainError(
                "PIKPAK_ITEMS_REQUIRED",
                f"Pilih antara 1 hingga {max_items} item PikPak yang valid.",
                status_code=422,
            )
        return cleaned

    def _normalize_entry(self, entry: dict[str, Any], *, fallback_parent: str = "") -> dict[str, Any]:
        kind = str(entry.get("kind") or "").strip() or "drive#file"
        params = entry.get("params") if isinstance(entry.get("params"), dict) else {}
        if kind == "drive#folder":
            size = self._parse_int(params.get("total_size")) or self._parse_int(entry.get("size"))
            total_count = self._parse_int(params.get("total_count"))
        else:
            size = self._parse_int(entry.get("size"))
            total_count = 0
        return {
            "id": str(entry.get("id") or "").strip(),
            "kind": kind,
            "name": str(entry.get("name") or ""),
            "parent_id": str(entry.get("parent_id") or fallback_parent),
            "size": size,
            "total_count": total_count,
            "mime_type": str(entry.get("mime_type") or ""),
            "file_extension": str(entry.get("file_extension") or ""),
            "modified_time": str(entry.get("modified_time") or ""),
            "created_time": str(entry.get("created_time") or ""),
            "hash": str(entry.get("hash") or ""),
            "phase": str(entry.get("phase") or "") or "PHASE_TYPE_COMPLETE",
        }

    def _require_scope(
        self,
        account_id: str,
        required_any: tuple[str, ...],
        *,
        action_label: str,
    ) -> tuple[str, str]:
        clean_id = str(account_id or "").strip()
        token, device_id = self._require_credentials(clean_id)
        account = self.store.get_account(clean_id)
        scopes = set(account.get("scope") or []) if isinstance(account, dict) else set()
        if scopes and not any(scope in scopes for scope in required_any):
            needed = " atau ".join(required_any)
            raise DomainError(
                "PIKPAK_SCOPE_INSUFFICIENT",
                f"Token akun PikPak tidak memiliki izin ({needed}) untuk {action_label}. "
                "Ganti token dengan izin yang sesuai di tab Akun.",
                status_code=403,
            )
        return token, device_id

    def require_manage_scope(
        self,
        account_id: str,
        *,
        action_label: str = "menghapus item PikPak secara otomatis",
    ) -> tuple[str, str]:
        return self._require_scope(
            account_id,
            ("files:manage",),
            action_label=action_label,
        )

    def _wait_for_task(
        self,
        account_id: str,
        token: str,
        device_id: str,
        task_id: str,
        *,
        timeout: float | None = None,
    ) -> str:
        clean_task = str(task_id or "").strip()
        if not clean_task:
            return "complete"
        effective_timeout = self.task_wait_timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, float(effective_timeout))
        poll_interval = max(0.01, float(self.task_poll_interval))
        while True:
            result = self.client.get(
                f"/drive/v1/tasks/{urllib.parse.quote(clean_task, safe='')}",
                token,
                device_id,
                account_id=account_id,
            )
            if result.outcome == "ok":
                phase = str(result.body.get("phase") or "").strip().upper()
                if phase == "PHASE_TYPE_COMPLETE":
                    return "complete"
                if phase == "PHASE_TYPE_ERROR":
                    msg = str(result.body.get("message") or "").strip()
                    raise DomainError(
                        "PIKPAK_OPERATION_FAILED",
                        msg or "Operasi PikPak gagal diproses di server.",
                        status_code=422,
                    )
            elif result.outcome in {"rejected", "captcha", "forbidden"}:
                self._raise_for_failure(result, account_id)
            if time.monotonic() >= deadline:
                return "pending"
            time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))

    def create_folder(self, account_id: str, parent_id: str, name: str) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        token, device_id = self._require_scope(
            clean_id, ("files:write", "files:manage"), action_label="membuat folder"
        )
        clean_name = self._validate_entry_name(name)
        normalized_parent = self._normalize_parent_id(parent_id)
        payload: dict[str, Any] = {"kind": "drive#folder", "name": clean_name}
        if normalized_parent:
            payload["parent_id"] = normalized_parent
        result = self.client.post(
            "/drive/v1/files",
            token,
            device_id,
            account_id=clean_id,
            json_body=payload,
        )
        self._raise_for_failure(result, clean_id)
        raw_entry = result.body.get("file") if isinstance(result.body.get("file"), dict) else result.body
        return self._normalize_entry(raw_entry, fallback_parent=normalized_parent)

    def ensure_import_staging_folder(self, account_id: str, batch_id: str) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        self.require_manage_scope(
            clean_id, action_label="membuat folder staging import PikPak"
        )
        root_listing = self.list_files(clean_id, parent_id="")
        staging_root_id = ""
        for entry in root_listing.get("items") or []:
            if (
                entry.get("kind") == "drive#folder"
                and str(entry.get("name") or "") == PIKPAK_IMPORT_STAGING_ROOT
            ):
                staging_root_id = str(entry.get("id") or "").strip()
                if staging_root_id:
                    break
        if not staging_root_id:
            created_root = self.create_folder(clean_id, "", PIKPAK_IMPORT_STAGING_ROOT)
            staging_root_id = str(created_root.get("id") or "").strip()
        clean_suffix = re.sub(r"[^A-Za-z0-9_-]", "", str(batch_id or ""))[:12] or uuid.uuid4().hex[:12]
        return self.create_folder(clean_id, staging_root_id, f"imp-{clean_suffix}")

    def rename_entry(self, account_id: str, file_id: str, name: str) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        clean_file = str(file_id or "").strip()
        if not clean_file:
            raise DomainError("PIKPAK_FILE_INVALID", "ID item PikPak wajib diisi.", status_code=422)
        token, device_id = self._require_scope(
            clean_id, ("files:write", "files:manage"), action_label="mengganti nama item"
        )
        clean_name = self._validate_entry_name(name)
        result = self.client.patch(
            f"/drive/v1/files/{urllib.parse.quote(clean_file, safe='')}",
            token,
            device_id,
            account_id=clean_id,
            json_body={"name": clean_name},
        )
        self._raise_for_failure(result, clean_id)
        return self._normalize_entry(result.body)

    def move_entries(self, account_id: str, ids: list[str], parent_id: str) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        token, device_id = self._require_scope(
            clean_id, ("files:write", "files:manage"), action_label="memindahkan item"
        )
        clean_ids = self._validate_entry_ids(ids)
        normalized_parent = self._normalize_parent_id(parent_id)
        if normalized_parent and normalized_parent in clean_ids:
            raise DomainError(
                "PIKPAK_MOVE_INVALID",
                "Tidak dapat memindahkan folder ke dalam dirinya sendiri.",
                status_code=422,
            )
        result = self.client.post(
            "/drive/v1/files:batchMove",
            token,
            device_id,
            account_id=clean_id,
            json_body={"ids": clean_ids, "to": {"parent_id": normalized_parent}},
        )
        self._raise_for_failure(result, clean_id)
        task_id = str(result.body.get("task_id") or "").strip()
        status = self._wait_for_task(clean_id, token, device_id, task_id) if task_id else "complete"
        return {
            "status": status,
            "task_id": task_id,
            "parent_id": normalized_parent,
            "ids": clean_ids,
        }

    @staticmethod
    def _is_missing_or_trashed_result(result: ProbeResult) -> bool:
        if result.outcome != "client_error":
            return False
        if result.status == 404:
            return True
        err_key = str(result.body.get("error") or "").strip().lower()
        return err_key in {"file_not_found", "file_in_recycle_bin", "not_found"}

    def trash_entries(
        self,
        account_id: str,
        ids: list[str],
        *,
        ignore_missing: bool = False,
    ) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        token, device_id = self._require_scope(
            clean_id, ("files:manage",), action_label="menghapus item ke Trash"
        )
        clean_ids = self._validate_entry_ids(ids)
        result = self.client.post(
            "/drive/v1/files:batchTrash",
            token,
            device_id,
            account_id=clean_id,
            json_body={"ids": clean_ids},
        )
        if ignore_missing and self._is_missing_or_trashed_result(result):
            return {"status": "complete", "task_id": "", "ids": clean_ids}
        self._raise_for_failure(result, clean_id)
        task_id = str(result.body.get("task_id") or "").strip()
        status = self._wait_for_task(clean_id, token, device_id, task_id) if task_id else "complete"
        return {
            "status": status,
            "task_id": task_id,
            "ids": clean_ids,
        }

    def trash_entries_if_empty(self, account_id: str, folder_ids: list[str]) -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        self.require_manage_scope(
            clean_id, action_label="memindahkan folder kosong ke Trash"
        )
        clean_ids = self._validate_entry_ids(folder_ids)
        trashed_ids: list[str] = []
        skipped_non_empty_ids: list[str] = []
        for folder_id in clean_ids:
            try:
                listing = self.list_files(
                    clean_id, parent_id=folder_id, include_incomplete=True
                )
            except DomainError as exc:
                if exc.status_code == 404 or "not_found" in str(exc).lower() or "recycle" in str(exc).lower():
                    trashed_ids.append(folder_id)
                    continue
                raise
            if listing.get("items"):
                skipped_non_empty_ids.append(folder_id)
                continue
            self.trash_entries(clean_id, [folder_id], ignore_missing=True)
            trashed_ids.append(folder_id)
        return {
            "status": "complete",
            "trashed_ids": trashed_ids,
            "skipped_non_empty_ids": skipped_non_empty_ids,
        }

    @staticmethod
    def _is_valid_pikpak_id(value: str) -> bool:
        return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,256}", str(value or "")))

    @staticmethod
    def _validate_pass_code(raw_code: str, *, code: str) -> str:
        clean = str(raw_code or "").strip()
        if len(clean) > 128 or any(ord(ch) < 32 for ch in clean):
            raise DomainError(code, "Kode ekstraksi link share tidak valid.", status_code=422)
        return clean

    @classmethod
    def parse_share_url(cls, raw_url: str) -> tuple[str, str, str]:
        raw = str(raw_url or "").strip()
        if (
            not raw
            or len(raw) > 8192
            or "\\" in raw
            or any(ch.isspace() or ord(ch) < 32 for ch in raw)
        ):
            raise DomainError(
                "PIKPAK_SHARE_URL_INVALID",
                "Link share PikPak tidak valid. Gunakan format https://mypikpak.com/s/<id>.",
                status_code=422,
            )
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or host not in {"mypikpak.com", "www.mypikpak.com"}
            or parsed.username
            or parsed.password
            or parsed.port is not None
            or parsed.fragment
        ):
            raise DomainError(
                "PIKPAK_SHARE_URL_INVALID",
                "Link share harus berasal dari https://mypikpak.com/s/<id>.",
                status_code=422,
            )
        segments = [seg for seg in parsed.path.split("/") if seg]
        if len(segments) < 2 or segments[0] != "s" or not all(
            cls._is_valid_pikpak_id(seg) for seg in segments[1:]
        ):
            raise DomainError(
                "PIKPAK_SHARE_URL_INVALID",
                "Link share PikPak tidak memuat ID share yang valid.",
                status_code=422,
            )
        share_id = segments[1]
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        pass_codes = query.get("pass_code") or []
        passwords = query.get("password") or []
        if (
            len(pass_codes) > 1
            or len(passwords) > 1
            or (pass_codes and passwords and pass_codes[0] != passwords[0])
        ):
            raise DomainError(
                "PIKPAK_SHARE_URL_INVALID",
                "Parameter kode ekstraksi pada link share tidak valid.",
                status_code=422,
            )
        linked_code = cls._validate_pass_code(
            pass_codes[0] if pass_codes else (passwords[0] if passwords else ""),
            code="PIKPAK_SHARE_URL_INVALID",
        )
        canonical = f"https://mypikpak.com/s/{share_id}"
        if linked_code:
            canonical += "?" + urllib.parse.urlencode({"pass_code": linked_code})
        return share_id, canonical, linked_code

    def inspect_share(
        self,
        url: str,
        *,
        pass_code: str = "",
        parent_id: str = "",
        pass_code_token: str = "",
    ) -> dict[str, Any]:
        share_id, canonical_url, linked_code = self.parse_share_url(url)
        clean_code = self._validate_pass_code(
            str(pass_code or "").strip() or linked_code,
            code="PIKPAK_SHARE_PASSCODE_INVALID",
        )
        clean_parent = self._normalize_parent_id(parent_id)
        if clean_parent and not self._is_valid_pikpak_id(clean_parent):
            raise DomainError(
                "PIKPAK_SHARE_PARENT_INVALID",
                "ID folder pada link share tidak valid.",
                status_code=422,
            )
        clean_token = str(pass_code_token or "").strip()
        if len(clean_token) > 8192 or any(ord(ch) < 32 for ch in clean_token):
            raise DomainError(
                "PIKPAK_SHARE_TOKEN_INVALID",
                "Token akses share tidak valid.",
                status_code=422,
            )

        items: list[dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()
        title = ""
        owner = ""
        share_status = "OK"
        status_text = ""
        file_count = 0
        resolved_token = clean_token

        for page_index in range(50):
            query: dict[str, str] = {
                "share_id": share_id,
                "limit": "100",
                "thumbnail_size": "SIZE_MEDIUM",
            }
            if resolved_token:
                query["pass_code_token"] = resolved_token
            if page_token:
                query["page_token"] = page_token
            if clean_parent:
                query["parent_id"] = clean_parent
                endpoint = "/drive/v1/share/detail"
            else:
                if clean_code:
                    query["pass_code"] = clean_code
                endpoint = "/drive/v1/share"
            result = self.client.get(
                endpoint,
                "",
                self._share_device_id,
                account_id="",
                anonymous=True,
                **query,
            )
            self._raise_for_failure(result, "", mark_account_on_reject=False)
            body = result.body
            if page_index == 0:
                title = str(body.get("title") or "").strip()
                user_info = body.get("user_info")
                if isinstance(user_info, dict):
                    owner = str(
                        user_info.get("nickname") or user_info.get("name") or ""
                    ).strip()
                file_count = self._parse_int(body.get("file_num"))
            share_status = str(body.get("share_status") or "OK").strip()
            status_text = str(body.get("share_status_text") or "").strip()
            if body.get("pass_code_token"):
                resolved_token = str(body.get("pass_code_token") or "").strip()

            if share_status in {"PASS_CODE_EMPTY", "PASS_CODE_ERROR"}:
                return {
                    "share_id": share_id,
                    "url": canonical_url,
                    "title": title,
                    "owner": owner,
                    "status": share_status,
                    "status_text": status_text,
                    "needs_pass_code": True,
                    "file_count": file_count,
                    "parent_id": clean_parent,
                    "pass_code_token": "",
                    "items": [],
                }
            if share_status and share_status != "OK":
                raise DomainError(
                    "PIKPAK_SHARE_UNAVAILABLE",
                    status_text or "Link share PikPak tidak tersedia atau sudah kedaluwarsa.",
                    status_code=404,
                )

            for entry in body.get("files") or []:
                if not isinstance(entry, dict):
                    continue
                entry_id = str(entry.get("id") or "").strip()
                if not entry_id or bool(entry.get("trashed", False)):
                    continue
                kind = str(entry.get("kind") or "").strip()
                if kind not in {"drive#folder", "drive#file"}:
                    continue
                items.append(self._normalize_entry(entry, fallback_parent=clean_parent))

            next_token = str(body.get("next_page_token") or "").strip()
            if not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            page_token = next_token

        return {
            "share_id": share_id,
            "url": canonical_url,
            "title": title,
            "owner": owner,
            "status": share_status or "OK",
            "status_text": status_text,
            "needs_pass_code": False,
            "file_count": file_count or len(items),
            "parent_id": clean_parent,
            "pass_code_token": resolved_token,
            "items": items,
        }

    def validate_share_import_inputs(
        self,
        *,
        share_id: str,
        file_ids: list[str],
        pass_code_token: str = "",
    ) -> tuple[str, list[str], str]:
        clean_share_id = str(share_id or "").strip()
        if not self._is_valid_pikpak_id(clean_share_id):
            raise DomainError(
                "PIKPAK_SHARE_URL_INVALID",
                "ID share PikPak tidak valid.",
                status_code=422,
            )
        clean_ids = self._validate_entry_ids(file_ids)
        if not all(self._is_valid_pikpak_id(fid) for fid in clean_ids):
            raise DomainError(
                "PIKPAK_ITEMS_REQUIRED",
                "ID item share tidak valid.",
                status_code=422,
            )
        clean_pct = str(pass_code_token or "").strip()
        if len(clean_pct) > 8192 or any(ord(ch) < 32 for ch in clean_pct):
            raise DomainError(
                "PIKPAK_SHARE_TOKEN_INVALID",
                "Token akses share tidak valid.",
                status_code=422,
            )
        return clean_share_id, clean_ids, clean_pct

    def import_share(
        self,
        account_id: str,
        *,
        share_id: str,
        pass_code_token: str = "",
        file_ids: list[str],
        parent_id: str = "",
        wait_timeout: float | None = None,
    ) -> dict[str, Any]:
        clean_account = str(account_id or "").strip()
        token, device_id = self._require_scope(
            clean_account,
            ("files:write", "files:manage"),
            action_label="mengimpor item dari link share",
        )
        clean_share_id, clean_ids, clean_pct = self.validate_share_import_inputs(
            share_id=share_id,
            file_ids=file_ids,
            pass_code_token=pass_code_token,
        )
        clean_parent = self._normalize_parent_id(parent_id)
        if clean_parent and not self._is_valid_pikpak_id(clean_parent):
            raise DomainError(
                "PIKPAK_PARENT_INVALID",
                "ID folder tujuan tidak valid.",
                status_code=422,
            )
        payload: dict[str, Any] = {
            "parent_id": clean_parent,
            "share_id": clean_share_id,
            "pass_code_token": clean_pct,
            "file_ids": clean_ids,
            "ancestor_ids": [],
            "specify_parent_id": True,
            "params": {"trace_file_ids": ",".join(clean_ids)},
        }
        result = self.client.post(
            "/drive/v1/share/restore",
            token,
            device_id,
            account_id=clean_account,
            json_body=payload,
        )
        self._raise_for_failure(result, clean_account)
        body = result.body
        share_status = str(body.get("share_status") or "").strip()
        if share_status and share_status != "OK":
            status_text = str(body.get("share_status_text") or "").strip()
            raise DomainError(
                "PIKPAK_SHARE_UNAVAILABLE",
                status_text or "Link share tidak tersedia atau kode akses sudah kedaluwarsa.",
                status_code=404,
            )
        restore_status = str(body.get("restore_status") or "").strip()
        task_id = str(body.get("restore_task_id") or body.get("task_id") or "").strip()
        if restore_status == "RESTORE_COMPLETE":
            status = "complete"
        elif restore_status == "RESTORE_START" and task_id:
            status = self._wait_for_task(
                clean_account, token, device_id, task_id, timeout=wait_timeout
            )
        elif restore_status == "RESTORE_START":
            status = "pending"
        else:
            status = (
                self._wait_for_task(
                    clean_account, token, device_id, task_id, timeout=wait_timeout
                )
                if task_id
                else "complete"
            )
        return {
            "status": status,
            "task_id": task_id,
            "share_id": clean_share_id,
            "parent_id": clean_parent,
            "file_ids": clean_ids,
            "count": len(clean_ids),
        }

    def _check_link(
        self,
        listing: dict[str, Any],
        token: str,
        device_id: str,
        *,
        account_id: str = "",
    ) -> dict[str, Any]:
        files = [
            f
            for f in listing.get("files") or []
            if isinstance(f, dict) and f.get("kind") == "drive#file" and f.get("id")
        ]
        if not files:
            return {"ok": None, "reason": "no_file"}
        result = self.client.get(
            f"/drive/v1/files/{urllib.parse.quote(str(files[0]['id']), safe='')}",
            token,
            device_id,
            account_id=account_id,
            usage="FETCH",
        )
        ok = result.outcome == "ok" and bool(extract_download_url(result.body))
        return {"ok": ok, "reason": "" if ok else result.outcome}

    def _raise_for_failure(
        self,
        result: ProbeResult,
        account_id: str,
        *,
        mark_account_on_reject: bool = True,
    ) -> None:
        if result.outcome == "ok":
            return
        if result.outcome == "rejected":
            if mark_account_on_reject and account_id:
                # Only a definitive rejection of the stored token invalidates the saved account.
                self.store.mark_needs_new_token(account_id, "PIKPAK_TOKEN_REJECTED")
            raise DomainError(
                "PIKPAK_TOKEN_REJECTED",
                "PikPak menolak token ini (dicabut atau tidak valid). Buat token baru.",
                status_code=422,
            )
        if result.outcome == "forbidden":
            desc = str(result.body.get("error_description") or "").strip()
            raise DomainError(
                "PIKPAK_FORBIDDEN",
                desc
                or "Token akun PikPak tidak memiliki izin untuk aksi ini. "
                "Pastikan token memiliki izin yang sesuai.",
                status_code=403,
            )
        if result.outcome == "captcha":
            captcha_url = str(
                result.body.get("url") or result.body.get("error_url") or ""
            ).strip()
            raise DomainError(
                "PIKPAK_CAPTCHA_REQUIRED",
                "PikPak meminta verifikasi captcha untuk akun ini; coba lagi nanti "
                "atau selesaikan verifikasi di aplikasi/web PikPak.",
                status_code=409,
                details={"captcha_url": captcha_url} if captcha_url else None,
            )
        if result.outcome == "client_error":
            desc = str(
                result.body.get("error_description") or result.body.get("error") or ""
            ).strip()
            mapped_status = result.status if result.status in {404, 409, 422} else 422
            raise DomainError(
                "PIKPAK_REQUEST_REJECTED",
                desc[:240] if desc else "PikPak menolak permintaan ini.",
                status_code=mapped_status,
            )
        raise DomainError(
            "PIKPAK_UNAVAILABLE",
            "PikPak tidak dapat dihubungi atau sedang membatasi permintaan; token tidak "
            "dinilai salah. Coba lagi sebentar lagi.",
            status_code=502,
        )
