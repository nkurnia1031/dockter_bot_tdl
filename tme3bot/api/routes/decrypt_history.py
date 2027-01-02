from __future__ import annotations

import os
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote

from fastapi import Depends, Query
from fastapi.responses import StreamingResponse

from tme3bot.api.schemas import DecryptHistoryCreateRequest
from tme3bot.application.getlink_runner import (
    GETLINK_MAX_BATCH_URLS,
    sanitize_getlink_chunk,
    validate_http_url,
)
from tme3bot.domain.models import DomainError


def _sanitize_getlink_chunk(text: str) -> str:
    return sanitize_getlink_chunk(text)


def _enrich_getlink_terabox_downloads(context: Any, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not items:
        return items
    from tme3bot.application.pikpak_jobs import (
        terabox_share_download_summaries,
        yandex_share_download_summaries,
    )
    from tme3bot.terabox import detect_share_provider, parse_terabox_share_url
    from tme3bot.yandex_disk import parse_yandex_share_url

    terabox_ids_by_index: dict[int, str] = {}
    yandex_ids_by_index: dict[int, str] = {}
    for index, item in enumerate(items):
        if item.get("status") != "succeeded":
            continue
        final_url = str(item.get("final_url") or "").strip()
        if not final_url:
            continue
        try:
            provider = detect_share_provider(final_url)
            if provider == "terabox":
                share_id = parse_terabox_share_url(final_url).share_id
                if share_id:
                    terabox_ids_by_index[index] = share_id
            elif provider == "yandex":
                share_id = parse_yandex_share_url(final_url).share_id
                if share_id:
                    yandex_ids_by_index[index] = share_id
        except DomainError:
            continue

    terabox_summaries = (
        terabox_share_download_summaries(context, set(terabox_ids_by_index.values()))
        if terabox_ids_by_index
        else {}
    )
    yandex_summaries = (
        yandex_share_download_summaries(context, set(yandex_ids_by_index.values()))
        if yandex_ids_by_index
        else {}
    )
    enriched: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        tb_id = terabox_ids_by_index.get(index)
        yd_id = yandex_ids_by_index.get(index)
        enriched.append(
            {
                **item,
                "terabox_download": terabox_summaries.get(tb_id) if tb_id else None,
                "yandex_download": yandex_summaries.get(yd_id) if yd_id else None,
            }
        )
    return enriched


def _validate_getlink_url(raw_url: str) -> str:
    validated = validate_http_url(raw_url)
    if not validated:
        raise DomainError(
            "GETLINK_URL_INVALID",
            "URL harus berupa http:// atau https:// yang valid tanpa kredensial.",
            status_code=422,
        )
    return validated


def _extract_getlink_batch_urls(body: dict[str, Any] | None) -> list[str]:
    payload = body if isinstance(body, dict) else {}
    raw_entries: list[str] = []
    if isinstance(payload.get("urls"), list):
        for entry in payload["urls"]:
            for line in str(entry or "").splitlines():
                stripped = line.strip()
                if stripped:
                    raw_entries.append(stripped)
    if payload.get("url"):
        for line in str(payload.get("url") or "").splitlines():
            stripped = line.strip()
            if stripped:
                raw_entries.append(stripped)
    if not raw_entries:
        raise DomainError("GETLINK_URL_INVALID", "Tempel minimal satu URL terlebih dahulu.", status_code=422)
    if len(raw_entries) > GETLINK_MAX_BATCH_URLS:
        raise DomainError(
            "GETLINK_BATCH_TOO_LARGE",
            f"Maksimal {GETLINK_MAX_BATCH_URLS} URL dalam sekali kirim.",
            status_code=422,
        )
    validated: list[str] = []
    for idx, raw_url in enumerate(raw_entries, start=1):
        clean = validate_http_url(raw_url)
        if not clean:
            raise DomainError(
                "GETLINK_URL_INVALID",
                f"Baris ke-{idx} bukan URL http:// atau https:// yang valid tanpa kredensial.",
                status_code=422,
            )
        validated.append(clean)
    return validated


def _require_getlink_runner(context):
    runner = getattr(context, "getlink_runner", None)
    store = getattr(context, "getlink_job_store", None)
    if runner is None or store is None:
        raise DomainError(
            "GETLINK_JOBS_UNAVAILABLE",
            "Layanan antrean Getlink latar belakang belum tersedia.",
            status_code=503,
        )
    return runner, store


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

    @app.post("/api/v1/decrypt/getlink/jobs", status_code=202)
    def submit_getlink_jobs(
        body: dict[str, Any],
        actor=Depends(current_actor),
    ):
        runner, _ = _require_getlink_runner(context)
        urls = _extract_getlink_batch_urls(body)
        items = runner.submit_batch(actor.telegram_user_id, urls)
        return {"items": items}

    @app.get("/api/v1/decrypt/getlink/jobs")
    def list_getlink_jobs(
        scope: str = Query("history", pattern="^(active|history)$"),
        limit: int = Query(10, ge=1, le=100),
        offset: int = Query(0, ge=0),
        actor=Depends(current_actor),
    ):
        _, store = _require_getlink_runner(context)
        actor_id = actor.telegram_user_id
        active_count = store.count_active(actor_id)
        if scope == "active":
            items = store.list_active(actor_id, limit=limit, offset=offset)
            total = active_count
        else:
            items = store.list_history(actor_id, limit=limit, offset=offset)
            total = store.count_history(actor_id)
            items = _enrich_getlink_terabox_downloads(context, items)
        next_offset = offset + len(items) if offset + len(items) < total else None
        return {
            "items": items,
            "total": total,
            "active_count": active_count,
            "next_offset": next_offset,
        }

    @app.post("/api/v1/decrypt/getlink/jobs/{job_id}/cancel")
    def cancel_getlink_job(
        job_id: str,
        actor=Depends(current_actor),
    ):
        runner, _ = _require_getlink_runner(context)
        item = runner.cancel(actor.telegram_user_id, job_id)
        if item is None:
            raise DomainError("GETLINK_JOB_NOT_FOUND", "Job Getlink tidak ditemukan.", status_code=404)
        return {"item": item}

    @app.post("/api/v1/decrypt/getlink/jobs/{job_id}/retry", status_code=202)
    def retry_getlink_job(
        job_id: str,
        actor=Depends(current_actor),
    ):
        runner, _ = _require_getlink_runner(context)
        try:
            item = runner.retry(actor.telegram_user_id, job_id)
        except ValueError as exc:
            raise DomainError("GETLINK_JOB_NOT_RETRYABLE", str(exc), status_code=409) from exc
        if item is None:
            raise DomainError("GETLINK_JOB_NOT_FOUND", "Job Getlink tidak ditemukan.", status_code=404)
        return {"item": item}

    @app.delete("/api/v1/decrypt/getlink/jobs/{job_id}")
    def delete_getlink_job(
        job_id: str,
        actor=Depends(current_actor),
    ):
        runner, _ = _require_getlink_runner(context)
        result = runner.delete(actor.telegram_user_id, job_id)
        if result is None:
            raise DomainError("GETLINK_JOB_NOT_FOUND", "Job Getlink tidak ditemukan.", status_code=404)
        return result
