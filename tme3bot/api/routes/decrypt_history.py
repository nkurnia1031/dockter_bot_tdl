from __future__ import annotations

import html
import os
import re
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import Depends, Query
from fastapi.responses import StreamingResponse

from tme3bot.api.schemas import DecryptHistoryCreateRequest
from tme3bot.domain.models import DomainError

_HTML_BREAK_RE = re.compile(r"<(?:br\s*/?|/p|/div|/li|/tr)>", re.IGNORECASE)
_HTML_BLOCK_STRIP_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _sanitize_getlink_chunk(text: str) -> str:
    cleaned = _HTML_BLOCK_STRIP_RE.sub("", text)
    cleaned = _HTML_BREAK_RE.sub("\n", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    return html.unescape(cleaned)


def _validate_getlink_url(raw_url: str) -> str:
    candidate = str(raw_url or "").strip()
    if not candidate or len(candidate) > 4096:
        raise DomainError("GETLINK_URL_INVALID", "URL tidak valid atau terlalu panjang.", status_code=422)
    try:
        parsed = urlparse(candidate)
    except ValueError as exc:
        raise DomainError("GETLINK_URL_INVALID", "Format URL tidak valid.", status_code=422) from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise DomainError("GETLINK_URL_INVALID", "URL harus berupa http:// atau https:// tanpa kredensial.", status_code=422)
    return candidate


def register_decrypt_history(app, context, *, current_actor) -> None:
    @app.get("/api/v1/decrypt/history")
    def list_decrypt_history(
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
        actor=Depends(current_actor),
    ):
        store = context.decrypt_history_store
        if store is None:
            raise DomainError(
                "DECRYPT_HISTORY_UNAVAILABLE",
                "Penyimpanan riwayat dekripsi belum tersedia.",
                status_code=503,
            )
        items = store.list_for_actor(actor.telegram_user_id, limit=limit, offset=offset)
        total = store.count_for_actor(actor.telegram_user_id)
        next_offset = offset + len(items) if offset + len(items) < total else None
        return {"items": items, "total": total, "next_offset": next_offset}

    @app.post("/api/v1/decrypt/history", status_code=201)
    def save_decrypt_history(
        body: DecryptHistoryCreateRequest,
        actor=Depends(current_actor),
    ):
        store = context.decrypt_history_store
        if store is None:
            raise DomainError(
                "DECRYPT_HISTORY_UNAVAILABLE",
                "Penyimpanan riwayat dekripsi belum tersedia.",
                status_code=503,
            )
        result = body.result
        if not result or len(result) > 65536:
            raise DomainError(
                "DECRYPT_HISTORY_INVALID",
                "Hasil dekripsi kosong atau terlalu panjang untuk disimpan.",
                status_code=422,
            )
        try:
            item = store.add(actor.telegram_user_id, result)
        except ValueError as exc:
            raise DomainError(
                "DECRYPT_HISTORY_INVALID",
                "Hasil dekripsi tidak dapat disimpan.",
                status_code=422,
            ) from exc
        return {"item": item}

    @app.post("/api/v1/decrypt/getlink")
    def stream_decrypt_getlink(
        body: dict[str, Any],
        _actor=Depends(current_actor),
    ):
        import codecs

        target_url = _validate_getlink_url(str((body or {}).get("url") or ""))
        base = os.environ.get("GETLINK_BASE_URL", "http://getlink.naufix.space/").strip() or "http://getlink.naufix.space/"
        upstream_url = f"{base.rstrip('/')}/?url={quote(target_url, safe='')}"
        req = urllib.request.Request(
            upstream_url,
            headers={
                "User-Agent": "tme3bot-gateway/1.0",
                "Accept": "text/event-stream, text/plain, text/html, */*",
            },
        )
        try:
            upstream = urllib.request.urlopen(req, timeout=120)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise DomainError(
                "GETLINK_UPSTREAM_FAILED",
                f"Gagal menghubungi layanan Getlink: {exc}",
                status_code=502,
            ) from exc

        max_bytes = 1024 * 1024

        def _stream():
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            read_fn = getattr(upstream, "readline", None) or upstream.read
            total = 0
            try:
                while True:
                    chunk = read_fn(4096)
                    if not chunk:
                        break
                    total += len(chunk)
                    text = decoder.decode(chunk, final=False)
                    sanitized = _sanitize_getlink_chunk(text)
                    if sanitized:
                        yield sanitized.encode("utf-8")
                    if total >= max_bytes:
                        yield b"\n[Log dipotong: melebihi batas 1 MiB]\n"
                        break
                tail = decoder.decode(b"", final=True)
                if tail:
                    sanitized_tail = _sanitize_getlink_chunk(tail)
                    if sanitized_tail:
                        yield sanitized_tail.encode("utf-8")
            except (TimeoutError, OSError) as exc:
                yield f"\n[Koneksi Getlink terputus: {exc}]\n".encode("utf-8")
            finally:
                upstream.close()

        return StreamingResponse(
            _stream(),
            media_type="text/plain; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
