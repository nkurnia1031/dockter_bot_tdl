from __future__ import annotations

import configparser
import hashlib
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from tme3bot.database_paths import _contains_symlink
from tme3bot.domain.models import DomainError

SECRET_SENTINEL = "***TERSUSUN***"
MANAGED_TERABOX_REMOTE = "terabox"
_MANAGED_HEADER = "# tme3bot managed rclone.conf\n"
_MAX_CONF_BYTES = 256 * 1024
_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_BACKEND_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_OPTION_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

_EXACT_SECRET_KEYS = frozenset(
    {
        "cookie",
        "ndus",
        "token",
        "client_secret",
        "pass",
        "password",
        "secret",
        "secret_access_key",
        "access_key_id",
        "sas_url",
        "service_account_credentials",
        "key",
        "refresh_token",
        "private_key",
        "oauth_token",
        "auth_token",
        "session_id",
        "pass2",
        "salt",
        "salt2",
    }
)
_URL_CREDENTIAL_RE = re.compile(r"(://[^:\s/@]+:)([^@\s/]+)(@)")


def is_rclone_secret_key(key: str) -> bool:
    normalized = str(key or "").strip().casefold()
    if not normalized:
        return False
    if normalized in _EXACT_SECRET_KEYS:
        return True
    if any(
        marker in normalized
        for marker in ("secret", "token", "password", "cookie", "credential", "private_key")
    ):
        return True
    return normalized.endswith("_key")


def _new_parser() -> configparser.RawConfigParser:
    parser = configparser.RawConfigParser(
        interpolation=None,
        default_section="__TME3BOT_NO_DEFAULT__",
    )
    parser.optionxform = str  # preserve exact option key case
    return parser


def _mask_url_credentials(value: str) -> str:
    return _URL_CREDENTIAL_RE.sub(lambda m: f"{m.group(1)}{SECRET_SENTINEL}{m.group(3)}", value)


def _extract_url_secrets(value: str) -> list[str]:
    return [m.group(2) for m in _URL_CREDENTIAL_RE.finditer(value) if m.group(2)]


def _restore_url_credentials(incoming_value: str, existing_value: str) -> str:
    if SECRET_SENTINEL not in incoming_value:
        return incoming_value
    existing_secrets = _extract_url_secrets(existing_value)
    if not existing_secrets:
        return incoming_value
    idx = 0

    def _replace(match: re.Match[str]) -> str:
        nonlocal idx
        if match.group(2) == SECRET_SENTINEL and idx < len(existing_secrets):
            secret = existing_secrets[idx]
            idx += 1
            return f"{match.group(1)}{secret}{match.group(3)}"
        return match.group(0)

    return _URL_CREDENTIAL_RE.sub(_replace, incoming_value)


class RcloneConfigManager:
    """Thread-safe, secret-masking manager for Gateway's canonical rclone.conf."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = Path(config_path)
        self._lock = threading.RLock()

    def _resolved_path(self) -> Path:
        raw_path = Path(self.config_path)
        if _contains_symlink(raw_path):
            raise DomainError(
                "RCLONE_CONFIG_PATH_INVALID",
                "Path konfigurasi rclone tidak boleh melewati symlink.",
                status_code=503,
            )
        # Check every prefix including relative first segment (not skipped).
        check_path = raw_path if raw_path.is_absolute() else (Path.cwd() / raw_path)
        curr = Path(check_path.anchor)
        for part in check_path.parts[1:]:
            curr = curr / part
            if curr.exists() and curr.is_symlink():
                raise DomainError(
                    "RCLONE_CONFIG_PATH_INVALID",
                    "Path konfigurasi rclone tidak boleh melewati symlink.",
                    status_code=503,
                )
        return raw_path.resolve()

    def _read_parser_locked(self) -> tuple[configparser.RawConfigParser, str]:
        resolved = self._resolved_path()
        parser = _new_parser()
        if not resolved.exists():
            return parser, ""
        if not resolved.is_file():
            raise DomainError(
                "RCLONE_CONFIG_INVALID",
                "Konfigurasi rclone bukan file biasa.",
                status_code=503,
            )
        try:
            raw = resolved.read_bytes()
        except OSError as exc:
            raise DomainError(
                "RCLONE_CONFIG_UNREADABLE",
                "Konfigurasi rclone pada Gateway tidak dapat dibaca.",
                status_code=503,
            ) from exc
        if len(raw) > _MAX_CONF_BYTES:
            raise DomainError(
                "RCLONE_CONFIG_TOO_LARGE",
                "Ukuran konfigurasi rclone melebihi batas 256 KB.",
                status_code=422,
            )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DomainError(
                "RCLONE_CONFIG_INVALID",
                "Konfigurasi rclone harus berupa teks UTF-8.",
                status_code=422,
            ) from exc
        if text.lstrip().startswith("RCLONE_ENCRYPT_V0:"):
            raise DomainError(
                "RCLONE_CONFIG_ENCRYPTED",
                "Konfigurasi rclone terenkripsi password tidak didukung editor ini.",
                status_code=422,
            )
        try:
            parser.read_string(text)
        except configparser.Error as exc:
            raise DomainError(
                "RCLONE_CONFIG_INVALID",
                "Format INI konfigurasi rclone pada disk tidak valid.",
                status_code=422,
            ) from exc
        return parser, hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _validate_remote_name(name: str) -> str:
        clean = str(name or "").strip()
        if not _REMOTE_NAME_RE.fullmatch(clean):
            raise DomainError(
                "RCLONE_REMOTE_INVALID",
                "Nama remote rclone hanya boleh berisi huruf, angka, titik, garis bawah, atau tanda hubung.",
                status_code=422,
            )
        return clean

    @staticmethod
    def _validate_backend_type(backend_type: str) -> str:
        clean = str(backend_type or "").strip().casefold()
        if not _BACKEND_TYPE_RE.fullmatch(clean):
            raise DomainError(
                "RCLONE_BACKEND_INVALID",
                "Tipe backend rclone tidak valid.",
                status_code=422,
            )
        return clean

    @staticmethod
    def _validate_option_entry(key: str, value: str) -> tuple[str, str]:
        clean_key = str(key or "").strip()
        if not _OPTION_KEY_RE.fullmatch(clean_key) or clean_key.casefold() == "type":
            raise DomainError(
                "RCLONE_CONFIG_OPTION_INVALID",
                f"Nama opsi rclone tidak valid: {clean_key or '(kosong)'}.",
                status_code=422,
            )
        clean_value = str(value if value is not None else "").strip()
        if any(ch in clean_value for ch in ("\r", "\n", "\0")):
            raise DomainError(
                "RCLONE_CONFIG_OPTION_INVALID",
                f"Nilai opsi '{clean_key}' tidak boleh berisi baris baru.",
                status_code=422,
            )
        return clean_key, clean_value

    @staticmethod
    def _serialize_parser(parser: configparser.RawConfigParser) -> str:
        sections = parser.sections()
        if not sections:
            return _MANAGED_HEADER
        blocks: list[str] = []
        for section in sections:
            lines = [f"[{section}]"]
            for key, val in parser.items(section):
                lines.append(f"{key} = {val}")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks) + "\n"

    def _write_parser_locked(self, parser: configparser.RawConfigParser) -> str:
        resolved = self._resolved_path()
        text = self._serialize_parser(parser)
        raw = text.encode("utf-8")
        if len(raw) > _MAX_CONF_BYTES:
            raise DomainError(
                "RCLONE_CONFIG_TOO_LARGE",
                "Ukuran konfigurasi rclone melebihi batas 256 KB.",
                status_code=422,
            )
        resolved.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".rclone.conf.", dir=str(resolved.parent))
        tmp_path = Path(tmp_name)
        try:
            os.chmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, resolved)
            os.chmod(resolved, 0o600)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _masked_state(parser: configparser.RawConfigParser, sha256: str) -> dict[str, Any]:
        masked_parser = _new_parser()
        remotes: list[dict[str, Any]] = []
        for section in parser.sections():
            if not _REMOTE_NAME_RE.fullmatch(section):
                continue
            masked_parser.add_section(section)
            options: dict[str, str] = {}
            secret_keys: list[str] = []
            backend_type = ""
            for key, value in parser.items(section):
                if key.casefold() == "type":
                    backend_type = str(value or "").strip().casefold()
                    masked_parser.set(section, key, backend_type)
                    continue
                if is_rclone_secret_key(key) and str(value or "") != "":
                    secret_keys.append(key)
                    options[key] = SECRET_SENTINEL
                    masked_parser.set(section, key, SECRET_SENTINEL)
                else:
                    masked_val = _mask_url_credentials(str(value or ""))
                    if masked_val != str(value or ""):
                        secret_keys.append(key)
                    options[key] = masked_val
                    masked_parser.set(section, key, masked_val)
            remotes.append(
                {
                    "name": section,
                    "type": backend_type,
                    "options": options,
                    "secret_keys": sorted(set(secret_keys)),
                    "managed": section == MANAGED_TERABOX_REMOTE,
                }
            )
        masked_ini = RcloneConfigManager._serialize_parser(masked_parser) if remotes else ""
        return {
            "remotes": remotes,
            "masked_ini": masked_ini,
            "sha256": sha256,
            "managed_terabox_remote": MANAGED_TERABOX_REMOTE,
            "secret_sentinel": SECRET_SENTINEL,
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            parser, sha256 = self._read_parser_locked()
            return self._masked_state(parser, sha256)

    def secret_values(self) -> list[str]:
        with self._lock:
            try:
                parser, _ = self._read_parser_locked()
            except DomainError:
                return []
            values: list[str] = []
            for section in parser.sections():
                for key, value in parser.items(section):
                    clean = str(value or "").strip()
                    if not clean:
                        continue
                    if is_rclone_secret_key(key):
                        values.append(clean)
                    values.extend(_extract_url_secrets(clean))
            return values

    def _resolve_incoming_section(
        self,
        existing: configparser.RawConfigParser,
        clean_section: str,
        items: list[tuple[str, str]],
    ) -> tuple[str, list[tuple[str, str]]]:
        type_val = next((val for k, val in items if k.casefold() == "type"), "")
        clean_type = self._validate_backend_type(type_val)
        resolved_entries: list[tuple[str, str]] = []
        for raw_k, raw_v in items:
            if raw_k.casefold() == "type":
                continue
            key, val = self._validate_option_entry(raw_k, raw_v)
            existing_val = (
                existing.get(clean_section, key, fallback="")
                if existing.has_section(clean_section)
                else ""
            )
            if val == SECRET_SENTINEL:
                if not existing_val:
                    raise DomainError(
                        "RCLONE_CONFIG_SECRET_MISSING",
                        f"Nilai rahasia '{key}' pada remote '{clean_section}' belum ada di server; isi nilai aslinya.",
                        status_code=422,
                    )
                resolved_entries.append((key, existing_val))
            elif val != "":
                resolved_val = _restore_url_credentials(val, existing_val)
                if SECRET_SENTINEL in resolved_val:
                    raise DomainError(
                        "RCLONE_CONFIG_SECRET_MISSING",
                        f"Kredensial URL pada opsi '{key}' di remote '{clean_section}' belum ada di server; isi nilai aslinya.",
                        status_code=422,
                    )
                resolved_entries.append((key, resolved_val))
        return clean_type, resolved_entries

    @staticmethod
    def _parse_ini_text(ini_text: str, *, allow_empty: bool) -> configparser.RawConfigParser:
        text = str(ini_text or "")
        if len(text.encode("utf-8")) > _MAX_CONF_BYTES:
            raise DomainError(
                "RCLONE_CONFIG_TOO_LARGE",
                "Ukuran konfigurasi rclone melebihi batas 256 KB.",
                status_code=422,
            )
        if text.lstrip().startswith("RCLONE_ENCRYPT_V0:"):
            raise DomainError(
                "RCLONE_CONFIG_ENCRYPTED",
                "Konfigurasi rclone terenkripsi tidak didukung.",
                status_code=422,
            )
        if not allow_empty and not text.strip():
            raise DomainError(
                "RCLONE_CONFIG_EMPTY",
                "Tempel minimal satu blok remote INI rclone untuk diimpor.",
                status_code=422,
            )
        parsed = _new_parser()
        try:
            parsed.read_string(text)
        except configparser.Error as exc:
            raise DomainError(
                "RCLONE_CONFIG_INVALID",
                f"Format INI rclone tidak valid: {exc}",
                status_code=422,
            ) from exc
        if not allow_empty and not parsed.sections():
            raise DomainError(
                "RCLONE_CONFIG_EMPTY",
                "Tidak ditemukan section [nama_remote] pada teks INI yang ditempel.",
                status_code=422,
            )
        return parsed

    def upsert_remote(
        self,
        name: str,
        *,
        backend_type: str,
        options: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        clean_name = self._validate_remote_name(name)
        if clean_name == MANAGED_TERABOX_REMOTE:
            raise DomainError(
                "RCLONE_MANAGED_REMOTE_PROTECTED",
                "Remote [terabox] dikelola otomatis dari Sesi TeraBox. Perbarui Sesi TeraBox atau buat remote bernama lain (mis. terabox-cadangan).",
                status_code=409,
            )
        clean_type = self._validate_backend_type(backend_type)
        raw_options = options if isinstance(options, dict) else {}

        with self._lock:
            parser, _ = self._read_parser_locked()
            existing_items = dict(parser.items(clean_name)) if parser.has_section(clean_name) else {}
            new_items: list[tuple[str, str]] = [("type", clean_type)]
            for raw_k, raw_v in raw_options.items():
                key, val = self._validate_option_entry(raw_k, raw_v)
                existing_val = existing_items.get(key, "")
                if val == SECRET_SENTINEL or (val == "" and is_rclone_secret_key(key)):
                    if existing_val:
                        new_items.append((key, existing_val))
                    elif val == SECRET_SENTINEL:
                        raise DomainError(
                            "RCLONE_CONFIG_SECRET_MISSING",
                            f"Nilai rahasia untuk opsi '{key}' pada remote '{clean_name}' harus diisi.",
                            status_code=422,
                        )
                    continue
                if val == "":
                    continue
                restored_val = _restore_url_credentials(val, existing_val)
                if SECRET_SENTINEL in restored_val:
                    raise DomainError(
                        "RCLONE_CONFIG_SECRET_MISSING",
                        f"Kredensial URL untuk opsi '{key}' pada remote '{clean_name}' harus diisi.",
                        status_code=422,
                    )
                new_items.append((key, restored_val))

            if parser.has_section(clean_name):
                parser.remove_section(clean_name)
            parser.add_section(clean_name)
            for key, val in new_items:
                parser.set(clean_name, key, val)

            sha256 = self._write_parser_locked(parser)
            return self._masked_state(parser, sha256)

    def delete_remote(self, name: str) -> dict[str, Any]:
        clean_name = self._validate_remote_name(name)
        if clean_name == MANAGED_TERABOX_REMOTE:
            raise DomainError(
                "RCLONE_MANAGED_REMOTE_PROTECTED",
                "Remote [terabox] dikelola otomatis oleh Sesi TeraBox. Hapus Sesi TeraBox untuk menghapus remote ini.",
                status_code=409,
            )
        with self._lock:
            parser, _ = self._read_parser_locked()
            if not parser.has_section(clean_name):
                raise DomainError(
                    "RCLONE_REMOTE_NOT_FOUND",
                    f"Remote '{clean_name}' tidak ditemukan.",
                    status_code=404,
                )
            parser.remove_section(clean_name)
            sha256 = self._write_parser_locked(parser)
            return self._masked_state(parser, sha256)

    def save_ini(self, ini_text: str) -> dict[str, Any]:
        incoming = self._parse_ini_text(ini_text, allow_empty=True)

        with self._lock:
            existing, _ = self._read_parser_locked()
            next_parser = _new_parser()
            seen_managed = False

            for section in incoming.sections():
                clean_section = self._validate_remote_name(section)
                if clean_section == MANAGED_TERABOX_REMOTE:
                    seen_managed = True
                    if not existing.has_section(MANAGED_TERABOX_REMOTE):
                        raise DomainError(
                            "RCLONE_MANAGED_REMOTE_PROTECTED",
                            "Remote [terabox] dikelola otomatis dari Sesi TeraBox dan tidak dapat dibuat lewat editor INI.",
                            status_code=409,
                        )
                    clean_type, resolved_entries = self._resolve_incoming_section(
                        existing, clean_section, list(incoming.items(section))
                    )
                    incoming_map = dict([("type", clean_type), *resolved_entries])
                    existing_map = dict(existing.items(MANAGED_TERABOX_REMOTE))
                    if incoming_map != existing_map:
                        raise DomainError(
                            "RCLONE_MANAGED_REMOTE_PROTECTED",
                            "Remote [terabox] dikelola otomatis dari Sesi TeraBox dan tidak dapat diubah di editor INI.",
                            status_code=409,
                        )
                    next_parser.add_section(MANAGED_TERABOX_REMOTE)
                    for k, v in existing.items(MANAGED_TERABOX_REMOTE):
                        next_parser.set(MANAGED_TERABOX_REMOTE, k, v)
                    continue

                clean_type, resolved_entries = self._resolve_incoming_section(
                    existing, clean_section, list(incoming.items(section))
                )
                next_parser.add_section(clean_section)
                next_parser.set(clean_section, "type", clean_type)
                for key, val in resolved_entries:
                    next_parser.set(clean_section, key, val)

            if existing.has_section(MANAGED_TERABOX_REMOTE) and not seen_managed:
                raise DomainError(
                    "RCLONE_MANAGED_REMOTE_PROTECTED",
                    "Remote [terabox] dikelola otomatis dari Sesi TeraBox dan tidak dapat dihapus lewat editor INI.",
                    status_code=409,
                )

            sha256 = self._write_parser_locked(next_parser)
            return self._masked_state(next_parser, sha256)

    def import_ini(self, ini_text: str) -> dict[str, Any]:
        incoming = self._parse_ini_text(ini_text, allow_empty=False)

        with self._lock:
            parser, _ = self._read_parser_locked()
            for section in incoming.sections():
                clean_section = self._validate_remote_name(section)
                if clean_section == MANAGED_TERABOX_REMOTE:
                    raise DomainError(
                        "RCLONE_MANAGED_REMOTE_PROTECTED",
                        "Remote [terabox] dikelola otomatis dari Sesi TeraBox. Ganti nama section (mis. [terabox-cadangan]) sebelum impor.",
                        status_code=409,
                    )
                clean_type, resolved_entries = self._resolve_incoming_section(
                    parser, clean_section, list(incoming.items(section))
                )
                if parser.has_section(clean_section):
                    parser.remove_section(clean_section)
                parser.add_section(clean_section)
                parser.set(clean_section, "type", clean_type)
                for key, val in resolved_entries:
                    parser.set(clean_section, key, val)

            sha256 = self._write_parser_locked(parser)
            return self._masked_state(parser, sha256)

    def sync_managed_terabox(self, cookie: str | None) -> dict[str, Any]:
        """Upsert or delete [terabox] automatically in sync with Sesi TeraBox."""
        clean_cookie = str(cookie or "").strip()
        if clean_cookie.lower().startswith("cookie:"):
            clean_cookie = clean_cookie[7:].strip()
        if ";" not in clean_cookie and clean_cookie.lower().startswith("ndus="):
            clean_cookie = clean_cookie[5:].strip()
        if any(ch in clean_cookie for ch in ("\r", "\n", "\0")):
            raise DomainError(
                "TERABOX_SESSION_INVALID",
                "Cookie TeraBox tidak valid.",
                status_code=422,
            )

        with self._lock:
            parser, _ = self._read_parser_locked()
            if not clean_cookie:
                if parser.has_section(MANAGED_TERABOX_REMOTE):
                    parser.remove_section(MANAGED_TERABOX_REMOTE)
                    sha256 = self._write_parser_locked(parser)
                    return self._masked_state(parser, sha256)
                return self._masked_state(parser, "")

            existing_items = (
                list(parser.items(MANAGED_TERABOX_REMOTE))
                if parser.has_section(MANAGED_TERABOX_REMOTE)
                else []
            )
            preserved = [
                (k, v)
                for k, v in existing_items
                if k.casefold() not in {"type", "cookie"}
            ]
            if parser.has_section(MANAGED_TERABOX_REMOTE):
                parser.remove_section(MANAGED_TERABOX_REMOTE)
            parser.add_section(MANAGED_TERABOX_REMOTE)
            parser.set(MANAGED_TERABOX_REMOTE, "type", "terabox")
            parser.set(MANAGED_TERABOX_REMOTE, "cookie", clean_cookie)
            for k, v in preserved:
                parser.set(MANAGED_TERABOX_REMOTE, k, v)
            sha256 = self._write_parser_locked(parser)
            return self._masked_state(parser, sha256)

    def backfill_managed_terabox_locked(self, load_cookie) -> dict[str, Any]:
        """Synchronize [terabox] from stored Sesi TeraBox atomically under _lock."""
        with self._lock:
            parser, sha256 = self._read_parser_locked()
            if not parser.has_section(MANAGED_TERABOX_REMOTE) and callable(load_cookie):
                cookie = load_cookie()
                if cookie:
                    return self.sync_managed_terabox(cookie)
            return self._masked_state(parser, sha256)


def sync_rclone_fleet(context: Any, *, secrets: list[str] = ()) -> dict[str, Any]:
    """Push Gateway's rclone.conf to enabled workers using FleetReconciler."""
    import logging
    from tme3bot.command_audit import sanitize_text

    logger = logging.getLogger(__name__)
    reconciler = getattr(context, "fleet_reconciler", None)
    if reconciler is None:
        from tme3bot.application.fleet_reconciler import FleetReconciler

        reconciler = FleetReconciler(
            worker_registry=getattr(context, "worker_registry", None),
            worker_dispatcher=getattr(context, "worker_dispatcher", None),
            profile_provisioner=getattr(context, "profile_provisioner", None),
            profile_distribution_store=getattr(context, "profile_distribution_store", None),
            profile_distribution_service=getattr(context, "profile_distribution_service", None),
            rclone_config_path=Path(
                getattr(getattr(context, "config", None), "rclone_config_path", "/data/.config/rclone.conf")
            ),
            auto_enabled=False,
        )
    try:
        return reconciler.reconcile_all(
            apply_image=False,
            apply_profiles=False,
            apply_rclone=True,
            force=False,
        )
    except Exception as exc:
        logger.warning("Failed to reconcile rclone.conf across fleet", exc_info=True)
        return {
            "desired_build_sha": "",
            "results": [],
            "sync_error": sanitize_text(str(exc), secrets=secrets)[:200],
        }
