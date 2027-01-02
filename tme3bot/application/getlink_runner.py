from __future__ import annotations

import codecs
import html
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable
from urllib.parse import quote, urlparse

from tme3bot.infrastructure.getlink_job_store import SqliteGetlinkJobStore

DEFAULT_GETLINK_BASE_URL = "http://getlink.naufix.space/"
DEFAULT_GETLINK_MAX_CONCURRENCY = 4
GETLINK_MAX_BATCH_URLS = 50
GETLINK_MAX_UPSTREAM_BYTES = 1024 * 1024
GETLINK_ERROR_LOG_MAX_LINES = 100
GETLINK_ERROR_LOG_MAX_CHARS = 32_768
_LOG_LINE_THROTTLE_SECONDS = 0.25

_HTML_BREAK_RE = re.compile(r"<(?:br\s*/?|/p|/div|/li|/tr)>", re.IGNORECASE)
_HTML_BLOCK_STRIP_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_URL_CANDIDATE_RE = re.compile(r"https?://[^\s<>\"'`)\]\u2026]+", re.IGNORECASE)
_TRAILING_ENCODED_ELLIPSIS_RE = re.compile(r"(?:%e2%80%a6)+$", re.IGNORECASE)


def sanitize_getlink_chunk(text: str) -> str:
    cleaned = _HTML_BLOCK_STRIP_RE.sub("", text)
    cleaned = _HTML_BREAK_RE.sub("\n", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    return html.unescape(cleaned)


GETLINK_INTERMEDIATE_MAX_RETRIES = 2


def is_getlink_intermediate_url(raw_url: str | None) -> bool:
    candidate = str(raw_url or "").strip()
    if not candidate:
        return False
    try:
        host = (urlparse(candidate).hostname or "").strip().rstrip(".").lower()
    except ValueError:
        return False
    if not host:
        return False
    return (
        host == "droplink.co"
        or host.endswith(".droplink.co")
        or host == "vuotlink.im"
        or host == "ez4short.com"
        or host.endswith(".ez4short.com")
    )


def validate_http_url(raw_url: str) -> str | None:
    candidate = str(raw_url or "").strip()
    if not candidate or len(candidate) > 4096:
        return None
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        return None
    return candidate


def extract_last_http_url(text: str) -> str | None:
    matches = _URL_CANDIDATE_RE.findall(text or "")
    for raw in reversed(matches):
        trimmed = raw.rstrip(".,;:!?\u2026")
        trimmed = _TRAILING_ENCODED_ELLIPSIS_RE.sub("", trimmed)
        candidate = validate_http_url(trimmed)
        if candidate:
            return candidate
    return None


def _bounded_tail_text(lines: deque[str]) -> str | None:
    if not lines:
        return None
    kept: list[str] = []
    total_chars = 0
    for line in reversed(lines):
        projected = total_chars + len(line) + (1 if kept else 0)
        if projected > GETLINK_ERROR_LOG_MAX_CHARS:
            if not kept:
                kept.append(line[-GETLINK_ERROR_LOG_MAX_CHARS:])
            break
        kept.append(line)
        total_chars = projected
    kept.reverse()
    return "\n".join(kept) if kept else None


def _default_upstream_opener(upstream_url: str, timeout: int):
    req = urllib.request.Request(
        upstream_url,
        headers={
            "User-Agent": "tme3bot-gateway/1.0",
            "Accept": "text/event-stream, text/plain, text/html, */*",
        },
    )
    return urllib.request.urlopen(req, timeout=timeout)


class _RunningHandle:
    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.upstream: Any = None

    def attach(self, upstream: Any) -> bool:
        with self.lock:
            if self.cancelled.is_set():
                return False
            self.upstream = upstream
            return True

    def cancel(self) -> None:
        with self.lock:
            self.cancelled.set()
            upstream = self.upstream
            self.upstream = None
        if upstream is not None:
            try:
                upstream.close()
            except Exception:
                pass


class GetlinkBackgroundRunner:
    """Manage concurrent background Getlink resolution jobs in Gateway."""

    def __init__(
        self,
        store: SqliteGetlinkJobStore,
        *,
        max_concurrency: int | None = None,
        base_url: str | None = None,
        upstream_opener: Callable[[str, int], Any] | None = None,
        upstream_timeout: int = 120,
    ) -> None:
        if max_concurrency is None:
            raw_env = os.environ.get("GETLINK_MAX_CONCURRENCY", str(DEFAULT_GETLINK_MAX_CONCURRENCY)).strip()
            try:
                max_concurrency = int(raw_env)
            except ValueError:
                max_concurrency = DEFAULT_GETLINK_MAX_CONCURRENCY
        self.max_concurrency = max(1, min(10, int(max_concurrency)))
        self.store = store
        self._base_url_override = base_url
        self._upstream_opener = upstream_opener or _default_upstream_opener
        self._upstream_timeout = max(5, int(upstream_timeout))
        self._lock = threading.RLock()
        self._handles: dict[str, _RunningHandle] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_concurrency,
            thread_name_prefix="getlink-job",
        )
        self._closed = False

    def _base_url(self) -> str:
        if self._base_url_override:
            return self._base_url_override
        return os.environ.get("GETLINK_BASE_URL", DEFAULT_GETLINK_BASE_URL).strip() or DEFAULT_GETLINK_BASE_URL

    def submit_batch(self, actor_user_id: int, target_urls: list[str]) -> list[dict[str, Any]]:
        created = self.store.create_many(actor_user_id, target_urls)
        for item in created:
            self._enqueue_job(str(item["id"]))
        return created

    def retry(self, actor_user_id: int, job_id: str) -> dict[str, Any] | None:
        retried = self.store.reset_for_retry(actor_user_id, job_id)
        if retried is None:
            return None
        self._enqueue_job(str(retried["id"]))
        return retried

    def cancel(self, actor_user_id: int, job_id: str) -> dict[str, Any] | None:
        existing = self.store.get_for_actor(actor_user_id, job_id)
        if existing is None:
            return None
        with self._lock:
            handle = self._handles.get(str(job_id))
        if handle is not None:
            handle.cancel()
        return self.store.mark_cancelled(str(job_id))

    def delete(self, actor_user_id: int, job_id: str) -> dict[str, Any] | None:
        existing = self.store.get_for_actor(actor_user_id, job_id)
        if existing is None:
            return None
        with self._lock:
            handle = self._handles.pop(str(job_id), None)
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                pass
        deleted = self.store.delete_for_actor(actor_user_id, str(job_id))
        if deleted is None:
            return None
        return {
            "deleted": True,
            "id": str(job_id),
            "cancelled": str(existing.get("status") or "") in {"queued", "running"},
        }

    def shutdown(self, *, wait: bool = False) -> None:
        with self._lock:
            self._closed = True
            handles = list(self._handles.values())
        for handle in handles:
            handle.cancel()
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def _enqueue_job(self, job_id: str) -> None:
        handle = _RunningHandle()
        with self._lock:
            if self._closed:
                return
            self._handles[job_id] = handle
            self._executor.submit(self._run_job, job_id, handle)

    def _run_job(self, job_id: str, handle: _RunningHandle) -> None:
        tail_lines: deque[str] = deque(maxlen=GETLINK_ERROR_LOG_MAX_LINES)
        last_url: str | None = None
        last_persisted_at = 0.0
        pending_line = ""

        def record_line(raw_line: str) -> None:
            nonlocal last_url, last_persisted_at, pending_line
            clean = raw_line.strip()
            if not clean:
                return
            tail_lines.append(clean)
            candidate_url = extract_last_http_url(clean)
            if candidate_url:
                last_url = candidate_url
            now = time.monotonic()
            if now - last_persisted_at >= _LOG_LINE_THROTTLE_SECONDS:
                self.store.update_last_log_line(job_id, clean)
                last_persisted_at = now
                pending_line = ""
            else:
                pending_line = clean

        try:
            if handle.cancelled.is_set():
                self.store.mark_cancelled(job_id)
                return
            job = self.store.mark_running(job_id)
            if job is None:
                return
            target_url = str(job.get("target_url") or "")
            upstream_url = f"{self._base_url().rstrip('/')}/?url={quote(target_url, safe='')}"
            max_attempts = 1 + GETLINK_INTERMEDIATE_MAX_RETRIES
            for attempt in range(max_attempts):
                last_url = None
                try:
                    upstream = self._upstream_opener(upstream_url, self._upstream_timeout)
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    if handle.cancelled.is_set():
                        self.store.mark_cancelled(job_id, error_log=_bounded_tail_text(tail_lines))
                        return
                    self.store.mark_failed(
                        job_id,
                        f"Gagal menghubungi layanan Getlink: {exc}",
                        error_log=_bounded_tail_text(tail_lines),
                    )
                    return

                if not handle.attach(upstream):
                    try:
                        upstream.close()
                    except Exception:
                        pass
                    self.store.mark_cancelled(job_id, error_log=_bounded_tail_text(tail_lines))
                    return

                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                read_fn = getattr(upstream, "readline", None) or upstream.read
                total = 0
                line_buffer = ""
                try:
                    while not handle.cancelled.is_set():
                        chunk = read_fn(4096)
                        if not chunk:
                            break
                        total += len(chunk)
                        text = decoder.decode(chunk, final=False)
                        sanitized = sanitize_getlink_chunk(text)
                        if sanitized:
                            line_buffer += sanitized
                            parts = line_buffer.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                            line_buffer = parts.pop()
                            for part in parts:
                                record_line(part)
                        if total >= GETLINK_MAX_UPSTREAM_BYTES:
                            record_line("[Log dipotong: melebihi batas 1 MiB]")
                            break
                    tail = decoder.decode(b"", final=True)
                    if tail:
                        line_buffer += sanitize_getlink_chunk(tail)
                    if line_buffer:
                        for part in line_buffer.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                            record_line(part)
                    if pending_line and not handle.cancelled.is_set():
                        self.store.update_last_log_line(job_id, pending_line)
                except (TimeoutError, OSError) as exc:
                    if handle.cancelled.is_set():
                        self.store.mark_cancelled(job_id, error_log=_bounded_tail_text(tail_lines))
                        return
                    record_line(f"[Koneksi Getlink terputus: {exc}]")
                    self.store.mark_failed(
                        job_id,
                        f"Koneksi layanan Getlink terputus: {exc}",
                        error_log=_bounded_tail_text(tail_lines),
                    )
                    return
                finally:
                    try:
                        upstream.close()
                    except Exception:
                        pass

                if handle.cancelled.is_set():
                    self.store.mark_cancelled(job_id, error_log=_bounded_tail_text(tail_lines))
                    return

                if last_url and is_getlink_intermediate_url(last_url):
                    if attempt + 1 < max_attempts:
                        record_line(f"[Percobaan {attempt + 1}/{max_attempts} berhenti di URL perantara: {last_url}; mencoba ulang...]")
                        continue
                    record_line(f"[Percobaan {attempt + 1}/{max_attempts} masih di URL perantara: {last_url}]")
                    self.store.mark_failed(
                        job_id,
                        f"GetLink masih berhenti di URL perantara setelah {max_attempts} percobaan: {last_url}",
                        error_log=_bounded_tail_text(tail_lines),
                    )
                    return
                break

            if last_url:
                self.store.mark_succeeded(job_id, last_url)
            else:
                self.store.mark_failed(
                    job_id,
                    "Tidak ada URL tujuan yang terdeteksi dari output Getlink.",
                    error_log=_bounded_tail_text(tail_lines),
                )
        except Exception:
            if handle.cancelled.is_set():
                self.store.mark_cancelled(job_id, error_log=_bounded_tail_text(tail_lines))
            else:
                self.store.mark_failed(
                    job_id,
                    "Terjadi kesalahan internal saat memproses Getlink.",
                    error_log=_bounded_tail_text(tail_lines),
                )
        finally:
            with self._lock:
                if self._handles.get(job_id) is handle:
                    self._handles.pop(job_id, None)
