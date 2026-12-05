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
    """Outcome of one drive API call: ok | rejected | captcha | transient."""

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
        self._captcha_cache: dict[str, tuple[str, float]] = {}

    def _cached_captcha(self, account_id: str) -> str:
        if not account_id:
            return ""
        with self._captcha_lock:
            entry = self._captcha_cache.get(account_id)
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
        with self._captcha_lock:
            current = self._captcha_cache.get(account_id)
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
                if account_id:
                    self._captcha_cache[account_id] = (captcha_token, time.time() + max(30, ttl - 15))
                return captcha_token, ""
            return "", interactive_url

    def _raw_get(
        self,
        path: str,
        token: str,
        device_id: str,
        *,
        captcha_token: str = "",
        query: dict[str, str],
    ) -> ProbeResult:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Device-Id": device_id,
            "X-Client-Id": PIKPAK_CLIENT_ID,
            "X-Client-Version": PIKPAK_CLIENT_VERSION,
            "User-Agent": PIKPAK_DEFAULT_UA,
            "Accept": "application/json",
        }
        if captcha_token:
            headers["X-Captcha-Token"] = captcha_token
        request = urllib.request.Request(url, headers=headers)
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
        return ProbeResult("transient", status, body)

    def get(
        self,
        path: str,
        token: str,
        device_id: str,
        *,
        account_id: str = "",
        **query: str,
    ) -> ProbeResult:
        used_captcha = self._cached_captcha(account_id)
        result = self._raw_get(path, token, device_id, captcha_token=used_captcha, query=query)
        if result.outcome != "captcha":
            return result
        # Lazy captcha/init retry: if server issues a non-interactive captcha_token, retry once.
        # If server demands human verification (url non-empty), surface the block without bypassing.
        action_path = "/drive/v1/files" if path.startswith("/drive/v1/files/") else path
        fresh_token, interactive_url = self._init_captcha(
            account_id=account_id,
            device_id=device_id,
            action=f"GET:{action_path}",
            previous_token=used_captcha,
        )
        if fresh_token:
            return self._raw_get(path, token, device_id, captcha_token=fresh_token, query=query)
        if interactive_url:
            merged = dict(result.body)
            merged.setdefault("url", interactive_url)
            return ProbeResult("captcha", result.status, merged)
        return result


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
    def __init__(self, store, client: PikpakClient) -> None:
        self.store = store
        self.client = client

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

    def list_files(self, account_id: str, parent_id: str = "") -> dict[str, Any]:
        clean_id = str(account_id or "").strip()
        token, device_id = self._require_credentials(clean_id)
        raw_parent = str(parent_id or "").strip()
        normalized_parent = "" if raw_parent.lower() == "root" else raw_parent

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
                if not entry_id:
                    continue
                if bool(entry.get("trashed", False)):
                    continue
                kind = str(entry.get("kind") or "").strip()
                if kind not in {"drive#folder", "drive#file"}:
                    continue
                phase = str(entry.get("phase") or "").strip()
                if kind == "drive#file" and phase and phase != "PHASE_TYPE_COMPLETE":
                    continue
                items.append(
                    {
                        "id": entry_id,
                        "kind": kind,
                        "name": str(entry.get("name") or ""),
                        "parent_id": str(entry.get("parent_id") or normalized_parent),
                        "size": 0 if kind == "drive#folder" else self._parse_int(entry.get("size")),
                        "mime_type": str(entry.get("mime_type") or ""),
                        "file_extension": str(entry.get("file_extension") or ""),
                        "modified_time": str(entry.get("modified_time") or ""),
                        "created_time": str(entry.get("created_time") or ""),
                        "hash": str(entry.get("hash") or ""),
                        "phase": phase or "PHASE_TYPE_COMPLETE",
                    }
                )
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

        def walk_folder(folder_id: str, rel_parts: list[str], depth: int) -> None:
            if depth > max_depth or folder_id in visited_folders:
                return
            visited_folders.add(folder_id)
            listing = self.list_files(clean_account, parent_id=folder_id)
            children = listing.get("items") or []
            if not children:
                if rel_parts:
                    empty_dirs.append("/".join(rel_parts))
                return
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
            if mark_account_on_reject:
                # Only a definitive rejection of the stored token invalidates the saved account.
                self.store.mark_needs_new_token(account_id, "PIKPAK_TOKEN_REJECTED")
            raise DomainError(
                "PIKPAK_TOKEN_REJECTED",
                "PikPak menolak token ini (dicabut atau tidak valid). Buat token baru.",
                status_code=422,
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
        raise DomainError(
            "PIKPAK_UNAVAILABLE",
            "PikPak tidak dapat dihubungi atau sedang membatasi permintaan; token tidak "
            "dinilai salah. Coba lagi sebentar lagi.",
            status_code=502,
        )
