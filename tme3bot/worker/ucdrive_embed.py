"""Resolve Global and China Domestic UC Drive share links without login or cookies."""

from __future__ import annotations

import html
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit, urlunsplit

import httpx

from tme3bot.worker.vidoy_embed import (
    ResolvedDirectFile,
    _is_public_host,
    _is_public_host_lexical,
)


_GLOBAL_HOSTS = frozenset({
    "uc-share.com",
    "www.uc-share.com",
    "drive.ucweb.com",
    "www.drive.ucweb.com",
})
_CN_HOSTS = frozenset({
    "drive.uc.cn",
    "fast.uc.cn",
})
_PWD_ID = re.compile(r"^[0-9A-Za-z]{4,64}$")
_STOKEN_RE = re.compile(r'"stoken"\s*:\s*"([^"]+)"')

_GLOBAL_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 14_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.0 Mobile/15E148 Safari/604.1"
)
_CN_PC_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

_GLOBAL_DETAIL_URL = "https://m-intldrive.ucweb.com/1/clouddrive/share/sharepage/detail"
_GLOBAL_VIDEO_PREVIEW_URL = "https://m-intldrive.ucweb.com/1/clouddrive/share/sharepage/video_preview"
_GLOBAL_DOWNLOAD_URL = "https://m-intldrive.ucweb.com/1/clouddrive/share/sharepage/download_url"

_CN_TOKEN_URL = "https://pc-api.uc.cn/1/clouddrive/share/sharepage/token"
_CN_DETAIL_URL = "https://pc-api.uc.cn/1/clouddrive/share/sharepage/detail"
_CN_DOWNLOAD_URL = "https://pc-api.uc.cn/1/clouddrive/file/download"

_MAX_HTML_BYTES = 2 * 1024 * 1024
_MAX_JSON_BYTES = 4 * 1024 * 1024
_MAX_DEPTH = 6
_MAX_FILES = 500
_PAGE_SIZE = 100
_MAX_PAGES_PER_FOLDER = 10


class UCDriveError(ValueError):
    """Safe, displayable UC Drive resolution failure."""


@dataclass(frozen=True)
class _UCDriveEntry:
    fid: str
    fid_token: str
    file_name: str
    size_bytes: int | None


def _safe_name(value: str, fallback: str) -> str:
    name = html.unescape(" ".join(str(value or "").split())).strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if name in {"", ".", ".."}:
        name = fallback
    return name[:240]


def _as_optional_nonnegative_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _decode_json_string(raw: str) -> str:
    if "\\" not in raw:
        return raw
    try:
        decoded = json.loads(f'"{raw}"')
        if isinstance(decoded, str):
            return decoded
    except Exception:
        pass
    return raw


class UCDriveResolver:
    """Resolve Global (drive.ucweb.com / uc-share.com) and CN (drive.uc.cn / fast.uc.cn) shares."""

    def __init__(
        self,
        *,
        client_factory: Callable[..., Any] = httpx.Client,
        public_host_checker: Callable[[str], bool] = _is_public_host,
        clock: Callable[[], float] = time.time,
        max_depth: int = _MAX_DEPTH,
        max_files: int = _MAX_FILES,
    ):
        self.client_factory = client_factory
        self.public_host_checker = public_host_checker
        self.clock = clock
        self.max_depth = max(0, int(max_depth))
        self.max_files = max(1, int(max_files))

    @classmethod
    def _parse_source(cls, value: object) -> tuple[str, str, str, str]:
        raw = str(value or "").strip()
        if len(raw) > 4096:
            raise UCDriveError("URL UC Drive terlalu panjang.")
        try:
            parsed = urlsplit(raw)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError as exc:
            raise UCDriveError("URL UC Drive tidak valid.") from exc
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not host
            or parsed.username
            or parsed.password
            or port not in (None, 80, 443)
        ):
            raise UCDriveError("URL UC Drive tidak valid.")
        if host in _GLOBAL_HOSTS:
            region = "global"
            canonical_host = "drive.ucweb.com"
        elif host in _CN_HOSTS:
            region = "cn"
            canonical_host = "drive.uc.cn"
        else:
            raise UCDriveError("Host UC Drive tidak didukung.")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) != 2 or parts[0].lower() != "s" or not _PWD_ID.fullmatch(parts[1]):
            raise UCDriveError("Format link share UC Drive tidak valid (gunakan /s/<id>).")
        pwd_id = parts[1]
        clean_source = urlunsplit(("https", canonical_host, f"/s/{pwd_id}", "", ""))
        passcode = ""
        if region == "cn" and parsed.query:
            query = parse_qs(parsed.query, keep_blank_values=False)
            for key in ("pwd", "passcode", "code"):
                vals = query.get(key)
                if vals and vals[0].strip():
                    passcode = vals[0].strip()[:32]
                    break
        return region, pwd_id, clean_source, passcode

    @classmethod
    def is_supported_url(cls, value: object) -> bool:
        try:
            cls._parse_source(value)
            return True
        except UCDriveError:
            return False

    @classmethod
    def normalize_source(cls, value: object) -> str:
        _, _, clean_source, _ = cls._parse_source(value)
        return clean_source

    def _validate_public_http_url(self, value: object, *, label: str) -> str:
        raw = str(value or "").strip()
        if not raw or len(raw) > 8192:
            raise UCDriveError(f"URL {label} UC Drive tidak valid.")
        try:
            parsed = urlsplit(raw)
            port = parsed.port
        except ValueError as exc:
            raise UCDriveError(f"URL {label} UC Drive tidak valid.") from exc
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise UCDriveError(f"URL {label} UC Drive harus memakai HTTP atau HTTPS.")
        host = parsed.hostname.lower().rstrip(".")
        if not _is_public_host_lexical(host) or not self.public_host_checker(host):
            raise UCDriveError(f"Host {label} UC Drive tidak diizinkan.")
        return raw

    def _validate_optional_thumbnail(self, value: object) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        try:
            return self._validate_public_http_url(raw, label="thumbnail")
        except UCDriveError:
            return ""

    def _client(self, *, user_agent: str, timeout: float = 20.0):
        return self.client_factory(
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            headers={
                "User-Agent": user_agent,
                "Accept": "application/json,text/html,application/xhtml+xml,*/*;q=0.8",
            },
        )

    def _timestamp_ms(self) -> str:
        return str(int(self.clock() * 1000))

    @staticmethod
    def _read_bounded_bytes(response: Any, *, max_bytes: int, label: str) -> bytes:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise UCDriveError(f"Ukuran respons {label} UC Drive melebihi batas.")
            chunks.append(chunk)
        return b"".join(chunks)

    def _request_text(
        self,
        client: Any,
        method: str,
        url: str,
        *,
        max_bytes: int,
        label: str,
        **kwargs: Any,
    ) -> tuple[int, str]:
        try:
            with client.stream(method, url, **kwargs) as response:
                status_code = int(response.status_code)
                body = self._read_bounded_bytes(response, max_bytes=max_bytes, label=label)
        except UCDriveError:
            raise
        except Exception as exc:
            raise UCDriveError(f"Gagal menghubungi layanan UC Drive ({label}).") from exc
        return status_code, body.decode("utf-8", errors="replace")

    def _request_json(
        self,
        client: Any,
        method: str,
        url: str,
        *,
        label: str,
        allow_404: bool = False,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any] | None]:
        status_code, text = self._request_text(
            client,
            method,
            url,
            max_bytes=_MAX_JSON_BYTES,
            label=label,
            **kwargs,
        )
        if allow_404 and status_code == 404:
            return status_code, None
        if status_code >= 400 or status_code in {301, 302, 303, 307, 308}:
            raise UCDriveError(f"UC Drive mengembalikan HTTP {status_code} ({label}).")
        try:
            payload = json.loads(text)
        except Exception as exc:
            raise UCDriveError(f"Format respons JSON UC Drive tidak valid ({label}).") from exc
        if not isinstance(payload, dict):
            raise UCDriveError(f"Format respons JSON UC Drive tidak dikenal ({label}).")
        return status_code, payload

    @staticmethod
    def _raise_for_cn_code(code: object) -> None:
        try:
            numeric = int(str(code))
        except (TypeError, ValueError):
            numeric = -1
        if numeric == 0:
            return
        if numeric == 41008:
            raise UCDriveError("Link UC Drive memerlukan kode akses (passcode).")
        if numeric == 41007:
            raise UCDriveError("Kode akses (passcode) UC Drive salah.")
        if numeric == 41006:
            raise UCDriveError("Link UC Drive tidak ditemukan atau sudah kedaluwarsa.")
        raise UCDriveError(f"UC Drive menolak permintaan (kode {numeric}).")

    def _fetch_global_stoken(self, client: Any, pwd_id: str) -> str:
        url = f"https://drive.ucweb.com/s/{pwd_id}"
        status_code, html_text = self._request_text(
            client,
            "GET",
            url,
            params={"la": "id"},
            max_bytes=_MAX_HTML_BYTES,
            label="halaman share",
        )
        if status_code == 404:
            raise UCDriveError("Link UC Drive tidak ditemukan atau sudah kedaluwarsa.")
        if status_code >= 400 or status_code in {301, 302, 303, 307, 308}:
            raise UCDriveError(f"Halaman share UC Drive gagal dimuat (HTTP {status_code}).")
        match = _STOKEN_RE.search(html_text)
        if not match:
            raise UCDriveError("Token share UC Drive tidak ditemukan pada halaman.")
        stoken = _decode_json_string(match.group(1)).strip()
        if not stoken:
            raise UCDriveError("Token share UC Drive kosong.")
        return stoken

    def _fetch_cn_stoken(self, client: Any, pwd_id: str, passcode: str) -> str:
        _, payload = self._request_json(
            client,
            "POST",
            _CN_TOKEN_URL,
            params={"pr": "UCBrowser", "fr": "pc"},
            json={"pwd_id": pwd_id, "passcode": passcode},
            headers={
                "Origin": "https://drive.uc.cn",
                "Referer": "https://drive.uc.cn/",
            },
            label="token",
        )
        assert payload is not None
        self._raise_for_cn_code(payload.get("code", -1))
        data = payload.get("data")
        stoken = str(data.get("stoken") or "").strip() if isinstance(data, dict) else ""
        if not stoken:
            raise UCDriveError("Token share UC Drive tidak tersedia.")
        return stoken

    def _list_files(
        self,
        client: Any,
        *,
        region: str,
        pwd_id: str,
        stoken: str,
    ) -> tuple[str, list[_UCDriveEntry]]:
        files: list[_UCDriveEntry] = []
        root_fid = "" if region == "global" else "0"
        visited_fids: set[str] = {root_fid}
        share_title = ""

        if region == "global":
            detail_url = _GLOBAL_DETAIL_URL
            fr = "h5"
            headers = {
                "Origin": "https://drive.ucweb.com",
                "Referer": f"https://drive.ucweb.com/s/{pwd_id}",
            }
        else:
            detail_url = _CN_DETAIL_URL
            fr = "pc"
            headers = {
                "Origin": "https://drive.uc.cn",
                "Referer": "https://drive.uc.cn/",
            }

        def walk(pdir_fid: str, depth: int) -> None:
            nonlocal share_title
            for page in range(1, _MAX_PAGES_PER_FOLDER + 1):
                if len(files) >= self.max_files:
                    return
                _, payload = self._request_json(
                    client,
                    "GET",
                    detail_url,
                    params={
                        "pr": "UCBrowser",
                        "fr": fr,
                        "__t": self._timestamp_ms(),
                        "pwd_id": pwd_id,
                        "stoken": stoken,
                        "pdir_fid": pdir_fid,
                        "force": "0",
                        "_page": str(page),
                        "_size": str(_PAGE_SIZE),
                        "_fetch_banner": "0",
                        "_fetch_share": "1",
                        "_fetch_total": "1",
                        "_sort": "file_type:asc,updated_at:desc",
                    },
                    headers=headers,
                    label="daftar file",
                )
                assert payload is not None
                code = payload.get("code", 0)
                if region == "cn":
                    self._raise_for_cn_code(code)
                elif code not in (0, "0", None):
                    raise UCDriveError(f"UC Drive gagal memuat daftar file (kode {code}).")

                data = payload.get("data")
                if not isinstance(data, dict):
                    break
                if not share_title:
                    share = data.get("share")
                    if isinstance(share, dict):
                        share_title = str(share.get("title") or "").strip()

                raw_items = data.get("list")
                if not isinstance(raw_items, list) or not raw_items:
                    break

                subfolders: list[str] = []
                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    fid = str(item.get("fid") or "").strip()
                    if not fid:
                        continue
                    is_dir = item.get("dir") is True or item.get("file") is False
                    if is_dir:
                        if depth < self.max_depth and fid not in visited_fids:
                            visited_fids.add(fid)
                            subfolders.append(fid)
                    else:
                        if len(files) >= self.max_files:
                            break
                        fid_token = str(
                            item.get("share_fid_token") or item.get("fid_token") or ""
                        ).strip()
                        file_name = _safe_name(str(item.get("file_name") or ""), fid)
                        size_bytes = _as_optional_nonnegative_int(item.get("size"))
                        files.append(
                            _UCDriveEntry(
                                fid=fid,
                                fid_token=fid_token,
                                file_name=file_name,
                                size_bytes=size_bytes,
                            )
                        )

                for sub_fid in subfolders:
                    if len(files) >= self.max_files:
                        return
                    walk(sub_fid, depth + 1)

                if len(raw_items) < _PAGE_SIZE:
                    break

        walk(root_fid, 0)
        return _safe_name(share_title, pwd_id), files

    def _resolve_global_entry(
        self,
        client: Any,
        *,
        pwd_id: str,
        stoken: str,
        clean_source: str,
        entry: _UCDriveEntry,
    ) -> ResolvedDirectFile:
        headers = {
            "Origin": "https://drive.ucweb.com",
            "Referer": f"https://drive.ucweb.com/s/{pwd_id}",
        }
        base_params = {
            "pr": "UCBrowser",
            "fr": "h5",
            "__t": self._timestamp_ms(),
            "pwd_id": pwd_id,
            "stoken": stoken,
            "fid": entry.fid,
            "fid_token": entry.fid_token,
        }

        direct_raw = ""
        thumbnail_raw = ""

        status_code, payload = self._request_json(
            client,
            "GET",
            _GLOBAL_VIDEO_PREVIEW_URL,
            params=base_params,
            headers=headers,
            label="video preview",
            allow_404=True,
        )
        if status_code != 404 and payload is not None and payload.get("code") in (0, "0"):
            data = payload.get("data")
            if isinstance(data, dict):
                play_info = data.get("play_info")
                if isinstance(play_info, dict):
                    direct_raw = str(play_info.get("url") or "").strip()
                if not direct_raw:
                    direct_raw = str(data.get("download_url") or data.get("url") or "").strip()
                thumbnail_raw = str(data.get("preview_url") or "").strip()

        if not direct_raw:
            dl_params = {**base_params, "__t": self._timestamp_ms()}
            _, dl_payload = self._request_json(
                client,
                "GET",
                _GLOBAL_DOWNLOAD_URL,
                params=dl_params,
                headers=headers,
                label="download url",
            )
            assert dl_payload is not None
            if dl_payload.get("code") not in (0, "0"):
                raise UCDriveError(
                    f"UC Drive gagal mengambil URL unduhan (kode {dl_payload.get('code')})."
                )
            dl_data = dl_payload.get("data")
            if isinstance(dl_data, dict):
                play_info = dl_data.get("play_info")
                if isinstance(play_info, dict):
                    direct_raw = str(play_info.get("url") or "").strip()
                if not direct_raw:
                    direct_raw = str(
                        dl_data.get("download_url") or dl_data.get("url") or ""
                    ).strip()
                if not thumbnail_raw:
                    thumbnail_raw = str(dl_data.get("preview_url") or "").strip()

        if not direct_raw:
            raise UCDriveError("URL unduhan UC Drive tidak ditemukan.")

        direct_url = self._validate_public_http_url(direct_raw, label="unduhan")
        thumbnail_url = self._validate_optional_thumbnail(thumbnail_raw)
        return ResolvedDirectFile(
            item_id=entry.fid,
            source_url=clean_source,
            file_name=entry.file_name,
            direct_url=direct_url,
            headers={
                "User-Agent": _GLOBAL_UA,
                "Referer": f"https://drive.ucweb.com/s/{pwd_id}",
            },
            size_bytes=entry.size_bytes,
            thumbnail_url=thumbnail_url,
        )

    def _resolve_cn_entry(
        self,
        client: Any,
        *,
        pwd_id: str,
        stoken: str,
        clean_source: str,
        entry: _UCDriveEntry,
    ) -> ResolvedDirectFile:
        _, payload = self._request_json(
            client,
            "POST",
            _CN_DOWNLOAD_URL,
            params={"pr": "UCBrowser", "fr": "pc"},
            json={
                "fids": [entry.fid],
                "pwd_id": pwd_id,
                "stoken": stoken,
                "fids_token": [entry.fid_token],
            },
            headers={
                "Origin": "https://drive.uc.cn",
                "Referer": "https://drive.uc.cn/",
            },
            label="download url",
        )
        assert payload is not None
        self._raise_for_cn_code(payload.get("code", -1))
        data = payload.get("data")
        first = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else None
        direct_raw = str(first.get("download_url") or "").strip() if first else ""
        if not direct_raw:
            raise UCDriveError("URL unduhan UC Drive tidak tersedia.")
        direct_url = self._validate_public_http_url(direct_raw, label="unduhan")
        thumbnail_url = self._validate_optional_thumbnail(first.get("preview_url") if first else "")
        return ResolvedDirectFile(
            item_id=entry.fid,
            source_url=clean_source,
            file_name=entry.file_name,
            direct_url=direct_url,
            headers={
                "User-Agent": _CN_PC_UA,
                "Referer": "https://drive.uc.cn/",
            },
            size_bytes=entry.size_bytes,
            thumbnail_url=thumbnail_url,
        )

    def _open_share(
        self,
        client: Any,
        *,
        region: str,
        pwd_id: str,
        passcode: str,
    ) -> tuple[str, str, list[_UCDriveEntry]]:
        if region == "global":
            stoken = self._fetch_global_stoken(client, pwd_id)
        else:
            stoken = self._fetch_cn_stoken(client, pwd_id, passcode)
        share_title, files = self._list_files(
            client,
            region=region,
            pwd_id=pwd_id,
            stoken=stoken,
        )
        return stoken, share_title, files

    def _resolve_entry(
        self,
        client: Any,
        *,
        region: str,
        pwd_id: str,
        stoken: str,
        clean_source: str,
        entry: _UCDriveEntry,
    ) -> ResolvedDirectFile:
        if region == "global":
            return self._resolve_global_entry(
                client,
                pwd_id=pwd_id,
                stoken=stoken,
                clean_source=clean_source,
                entry=entry,
            )
        return self._resolve_cn_entry(
            client,
            pwd_id=pwd_id,
            stoken=stoken,
            clean_source=clean_source,
            entry=entry,
        )

    def preview(self, source: object) -> dict[str, Any]:
        region, pwd_id, clean_source, passcode = self._parse_source(source)
        user_agent = _GLOBAL_UA if region == "global" else _CN_PC_UA
        with self._client(user_agent=user_agent) as client:
            stoken, share_title, files = self._open_share(
                client,
                region=region,
                pwd_id=pwd_id,
                passcode=passcode,
            )
            if not files:
                raise UCDriveError("Link UC Drive tidak berisi file yang dapat diunduh.")
            if len(files) == 1:
                resolved = self._resolve_entry(
                    client,
                    region=region,
                    pwd_id=pwd_id,
                    stoken=stoken,
                    clean_source=clean_source,
                    entry=files[0],
                )
                return {
                    "kind": "resolved_direct",
                    "title": resolved.file_name,
                    "files": [
                        {
                            "item_id": resolved.item_id,
                            "source_url": resolved.source_url,
                            "file_name": resolved.file_name,
                            "size_bytes": resolved.size_bytes,
                            "thumbnail_url": resolved.thumbnail_url,
                            "direct_url": resolved.direct_url,
                            "headers": dict(resolved.headers),
                        }
                    ],
                }
            return {
                "kind": "album",
                "title": share_title,
                "files": [
                    {
                        "item_id": entry.fid,
                        "source_url": clean_source,
                        "file_name": entry.file_name,
                        "size_bytes": entry.size_bytes,
                        "thumbnail_url": "",
                    }
                    for entry in files
                ],
            }

    def resolve_file(self, source: object, item_id: str | None = None) -> ResolvedDirectFile:
        region, pwd_id, clean_source, passcode = self._parse_source(source)
        user_agent = _GLOBAL_UA if region == "global" else _CN_PC_UA
        target_id = str(item_id or "").strip()
        with self._client(user_agent=user_agent) as client:
            stoken, _, files = self._open_share(
                client,
                region=region,
                pwd_id=pwd_id,
                passcode=passcode,
            )
            if not files:
                raise UCDriveError("Link UC Drive tidak berisi file yang dapat diunduh.")
            if target_id:
                match = next((entry for entry in files if entry.fid == target_id), None)
                if match is None:
                    raise UCDriveError("File tidak ditemukan pada link UC Drive.")
            elif len(files) == 1:
                match = files[0]
            else:
                raise UCDriveError("Link UC Drive berisi beberapa file; pilih file yang spesifik.")
            return self._resolve_entry(
                client,
                region=region,
                pwd_id=pwd_id,
                stoken=stoken,
                clean_source=clean_source,
                entry=match,
            )
