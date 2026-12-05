"""PikPak personal-token accounts: JWT claim decoding, validation, service.

Identity (``sub``), ``exp`` and ``scope`` come from the JWT payload (decoded
only; the signature is not verified because PikPak is the authority, which we
ask through the drive API). Tokens are never logged, echoed or returned.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any

from tme3bot.domain.models import DomainError

PIKPAK_DRIVE_BASE_URL = "https://api-drive.mypikpak.com"
PIKPAK_CLIENT_ID = "YUMx5nI8ZU8Ap8pm"
CAPTCHA_ERROR_CODE = 9
UNAUTHENTICATED_ERROR_CODE = 16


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
    def __init__(self, base_url: str = PIKPAK_DRIVE_BASE_URL, timeout: float = 15) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def get(self, path: str, token: str, device_id: str, **query: str) -> ProbeResult:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Device-Id": device_id,
                "X-Client-Id": PIKPAK_CLIENT_ID,
                "Accept": "application/json",
            },
        )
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
        about = self.client.get("/drive/v1/about", token, device_id)
        self._raise_for_failure(about, account_id)
        listing = self.client.get(
            "/drive/v1/files",
            token,
            device_id,
            parent_id="",
            limit="10",
            filters='{"trashed":{"eq":false}}',
        )
        self._raise_for_failure(listing, account_id)
        link_check = self._check_link(listing.body, token, device_id)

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
            result = self.client.get("/drive/v1/files", token, device_id, **query)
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
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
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
        from tme3bot.worker.aria2_pikpak import sanitize_pikpak_component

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

    def _check_link(self, listing: dict[str, Any], token: str, device_id: str) -> dict[str, Any]:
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
            usage="FETCH",
        )
        ok = result.outcome == "ok" and bool(extract_download_url(result.body))
        return {"ok": ok, "reason": "" if ok else result.outcome}

    def _raise_for_failure(self, result: ProbeResult, account_id: str) -> None:
        if result.outcome == "ok":
            return
        if result.outcome == "rejected":
            # Only a definitive rejection invalidates an already saved account.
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
