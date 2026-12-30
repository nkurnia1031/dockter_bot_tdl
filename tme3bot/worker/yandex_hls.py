"""Serial Yandex Disk HLS fallback downloader + x265 720p CRF 23 encoder for 1 GB RAM workers."""

from __future__ import annotations

import logging
import os
import queue
import select
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from tme3bot.workspace_permissions import ensure_workspace_permissions

from tme3bot.yandex_disk import YandexDiskClient, YandexUpstreamError, is_allowed_yandex_url


logger = logging.getLogger(__name__)


def _strip_crlf(value: str) -> str:
    return str(value or "").replace("\r", "").replace("\n", "").strip()


def hls_output_mp4_path(destination: Path) -> Path:
    """Ensure HLS fallback output always ends with .mp4."""
    dest = Path(destination)
    if dest.suffix.lower() == ".mp4":
        return dest
    if dest.suffix:
        return dest.with_suffix(".mp4")
    return dest.with_name(f"{dest.name}.mp4")


def _unique_mp4_path(path: Path) -> Path:
    """Avoid silently overwriting an existing .mp4 when converting non-.mp4 video names."""
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix or ".mp4"
    for idx in range(1, 10_000):
        candidate = path.with_name(f"{stem} ({idx}){suffix}")
        if not candidate.exists():
            return candidate
    return path


def build_hls_x265_ffmpeg_command(
    *,
    hls_url: str,
    output_part_path: Path,
    proxy_url: str | None = None,
    cookie: str | None = None,
    referer: str | None = None,
) -> list[str]:
    """Build low-CPU/low-RAM libx265 720p CRF 23 ffmpeg command for Yandex HLS streams."""
    clean_url = _strip_crlf(hls_url)
    if not is_allowed_yandex_url(clean_url):
        raise ValueError("URL HLS Yandex Disk tidak valid atau di luar allowlist.")
    cmd: list[str] = [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-protocol_whitelist",
        "https,tls,tcp,crypto,http",
        "-rw_timeout",
        "30000000",
    ]
    if proxy_url:
        cmd.extend(["-http_proxy", _strip_crlf(proxy_url)])
    header_lines: list[str] = []
    clean_cookie = _strip_crlf(cookie or "")
    clean_referer = _strip_crlf(referer or "")
    if clean_cookie:
        header_lines.append(f"Cookie: {clean_cookie}")
    if clean_referer:
        header_lines.append(f"Referer: {clean_referer}")
    if header_lines:
        cmd.extend(["-headers", "\r\n".join(header_lines) + "\r\n"])
    cmd.extend(
        [
            "-i",
            clean_url,
            "-c",
            "copy",
            "-bsf:a",
            "aac_adtstoasc",
            "-movflags",
            "+faststart",
            str(output_part_path),
        ]
    )
    return cmd


build_hls_remux_ffmpeg_command = build_hls_x265_ffmpeg_command


@dataclass
class _HlsJob:
    task_key: str
    share_url: str
    file_path: str
    destination: Path
    optional_cookie: str


def _default_ffmpeg_runner(
    cmd: list[str],
    cancel_event: threading.Event,
    progress_cb: Callable[[int], None],
) -> int:
    def _lower_priority() -> None:
        try:
            os.nice(10)
        except Exception:
            pass

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        preexec_fn=_lower_priority if os.name == "posix" else None,
    )
    try:
        assert proc.stdout is not None
        last_bytes = 0
        while True:
            if cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return -15
            ready, _, _ = select.select([proc.stdout], [], [], 0.5)
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                break
            if line.startswith("total_size="):
                raw = line.split("=", 1)[1].strip()
                if raw.isdigit():
                    val = int(raw)
                    if val > last_bytes:
                        last_bytes = val
                        progress_cb(val)
        return int(proc.wait())
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


class YandexHlsFallbackRunner:
    """Runs Yandex HLS fallback jobs strictly serially (max 1 ffmpeg process per worker)."""

    def __init__(
        self,
        *,
        client: YandexDiskClient | None = None,
        tor_proxy_url: Callable[[], str | None] | None = None,
        on_update: Callable[[str, dict[str, Any]], None],
        ffmpeg_runner: Callable[[list[str], threading.Event, Callable[[int], None]], int] | None = None,
        workspace_root: Path | None = None,
    ) -> None:
        self._client = client or YandexDiskClient()
        self._tor_proxy_url = tor_proxy_url or (lambda: None)
        self._on_update = on_update
        self._ffmpeg_runner = ffmpeg_runner or _default_ffmpeg_runner
        self._workspace_root = workspace_root or Path(
            os.environ.get("UTILITY_WORKSPACE_ROOT", "/workspace")
        )
        self._queue: queue.Queue[_HlsJob | None] = queue.Queue()
        self._lock = threading.Lock()
        self._queued_or_active: set[str] = set()
        self._cancelled: set[str] = set()
        self._paused: set[str] = set()
        self._active_task_key: str | None = None
        self._active_cancel = threading.Event()
        self._closed = False
        self._thread = threading.Thread(
            target=self._worker_loop,
            name="yandex-hls-fallback",
            daemon=True,
        )
        self._thread.start()

    def is_managed(self, task_key: str) -> bool:
        with self._lock:
            return task_key in self._queued_or_active

    def enqueue(
        self,
        *,
        task_key: str,
        share_url: str,
        file_path: str,
        destination: Path,
        optional_cookie: str = "",
    ) -> bool:
        with self._lock:
            if self._closed or task_key in self._queued_or_active:
                return False
            self._queued_or_active.add(task_key)
            self._cancelled.discard(task_key)
            self._paused.discard(task_key)
        self._on_update(
            task_key,
            {
                "status": "active",
                "reason_code": "YANDEX_HLS_FALLBACK",
                "reason_message": "Antre fallback HLS remux MP4 (1/worker)",
            },
        )
        self._queue.put(
            _HlsJob(
                task_key=task_key,
                share_url=share_url,
                file_path=file_path,
                destination=Path(destination),
                optional_cookie=str(optional_cookie or "").strip(),
            )
        )
        return True

    def cancel(self, task_key: str, *, paused: bool = False) -> bool:
        with self._lock:
            if task_key not in self._queued_or_active:
                return False
            if paused:
                self._paused.add(task_key)
            else:
                self._cancelled.add(task_key)
            if self._active_task_key == task_key:
                self._active_cancel.set()
            return True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._active_cancel.set()
        self._queue.put(None)
        self._thread.join(timeout=5)

    def _resolve_stream_three_tier(
        self, job: _HlsJob
    ) -> tuple[dict[str, Any], str | None, str | None]:
        """Try direct (no login) -> Tor proxy -> optional cookie."""
        tor_url = None
        try:
            tor_url = self._tor_proxy_url()
        except Exception:
            tor_url = None

        attempts: list[tuple[str | None, str | None, str]] = [(None, None, "direct")]
        if tor_url:
            attempts.append((tor_url, None, "tor"))
        if job.optional_cookie:
            attempts.append((None, job.optional_cookie, "cookie"))
            if tor_url:
                attempts.append((tor_url, job.optional_cookie, "tor+cookie"))

        last_exc: YandexUpstreamError | None = None
        saw_captcha: YandexUpstreamError | None = None
        for proxy_url, cookie, label in attempts:
            try:
                stream = self._client.resolve_hls_stream(
                    job.share_url,
                    path=job.file_path,
                    proxy_url=proxy_url,
                    cookie=cookie,
                )
                return stream, proxy_url, cookie
            except YandexUpstreamError as exc:
                last_exc = exc
                if exc.outcome == "captcha_required" and saw_captcha is None:
                    saw_captcha = exc
                logger.info("Yandex HLS resolve tier=%s failed for %s: %s", label, job.task_key, exc.outcome)
                continue
        raise saw_captcha or last_exc or YandexUpstreamError("hls_unavailable")

    def _worker_loop(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            pre_status: str | None = None
            with self._lock:
                if job.task_key in self._cancelled:
                    self._queued_or_active.discard(job.task_key)
                    self._cancelled.discard(job.task_key)
                    self._paused.discard(job.task_key)
                    pre_status = "cancelled"
                elif job.task_key in self._paused:
                    self._queued_or_active.discard(job.task_key)
                    self._paused.discard(job.task_key)
                    pre_status = "paused"
                else:
                    self._active_task_key = job.task_key
                    self._active_cancel.clear()

            if pre_status == "cancelled":
                self._on_update(
                    job.task_key,
                    {
                        "status": "cancelled",
                        "reason_code": "OPERATOR_CANCELLED",
                        "reason_message": "Dibatalkan operator.",
                        "download_speed": 0,
                    },
                )
                continue
            if pre_status == "paused":
                self._on_update(
                    job.task_key,
                    {
                        "status": "paused",
                        "reason_code": "OPERATOR_PAUSED",
                        "reason_message": "Dijeda operator.",
                        "download_speed": 0,
                    },
                )
                continue

            try:
                self._run_job(job)
            except Exception as exc:
                logger.warning("Unexpected error in Yandex HLS runner for %s: %s", job.task_key, exc)
                try:
                    self._on_update(
                        job.task_key,
                        {
                            "status": "error",
                            "reason_code": "YANDEX_HLS_ENCODE_FAILED",
                            "reason_message": "Gagal memproses fallback HLS Yandex Disk.",
                            "download_speed": 0,
                        },
                    )
                except Exception:
                    pass
            finally:
                with self._lock:
                    self._active_task_key = None
                    self._queued_or_active.discard(job.task_key)
                    self._cancelled.discard(job.task_key)
                    self._paused.discard(job.task_key)

    def _finish_interrupted(self, task_key: str, part_path: Path) -> None:
        part_path.unlink(missing_ok=True)
        with self._lock:
            is_paused = task_key in self._paused and task_key not in self._cancelled
        if is_paused:
            self._on_update(
                task_key,
                {
                    "status": "paused",
                    "reason_code": "OPERATOR_PAUSED",
                    "reason_message": "Dijeda operator.",
                    "download_speed": 0,
                },
            )
        else:
            self._on_update(
                task_key,
                {
                    "status": "cancelled",
                    "reason_code": "OPERATOR_CANCELLED",
                    "reason_message": "Dibatalkan operator.",
                    "download_speed": 0,
                },
            )

    def _run_job(self, job: _HlsJob) -> None:
        base_mp4 = hls_output_mp4_path(job.destination)
        final_path = _unique_mp4_path(base_mp4)
        part_path = final_path.with_name(f".{final_path.stem}.part.mp4")
        try:
            stream, used_proxy, used_cookie = self._resolve_stream_three_tier(job)
        except YandexUpstreamError as exc:
            code = (
                "YANDEX_HLS_CAPTCHA_REQUIRED"
                if exc.outcome == "captcha_required"
                else "YANDEX_HLS_UNAVAILABLE"
            )
            msg = (
                "Yandex meminta SmartCaptcha saat mengambil stream HLS. Selesaikan captcha atau simpan Cookie Yandex opsional lalu coba lagi."
                if code == "YANDEX_HLS_CAPTCHA_REQUIRED"
                else "Stream HLS Yandex Disk tidak tersedia untuk video ini."
            )
            self._on_update(
                job.task_key,
                {
                    "status": "error",
                    "reason_code": code,
                    "reason_message": msg,
                    "download_speed": 0,
                },
            )
            return

        if self._active_cancel.is_set():
            self._finish_interrupted(job.task_key, part_path)
            return

        final_path.parent.mkdir(parents=True, exist_ok=True)
        dimension = str(stream.get("dimension") or "720p")
        self._on_update(
            job.task_key,
            {
                "status": "active",
                "destination": str(final_path),
                "file_name": final_path.name,
                "reason_code": "YANDEX_HLS_FALLBACK",
                "reason_message": f"HLS {dimension} → remux MP4",
            },
        )
        cmd = build_hls_x265_ffmpeg_command(
            hls_url=str(stream["url"]),
            output_part_path=part_path,
            proxy_url=used_proxy,
            cookie=used_cookie,
            referer=str(stream.get("referer") or job.share_url),
        )
        last_emit = 0.0

        def _on_progress(total_bytes: int) -> None:
            nonlocal last_emit
            now = time.monotonic()
            if now - last_emit >= 1.0:
                last_emit = now
                self._on_update(
                    job.task_key,
                    {
                        "completed_length": total_bytes,
                        "total_length": max(total_bytes, 1),
                    },
                )

        try:
            rc = self._ffmpeg_runner(cmd, self._active_cancel, _on_progress)
        except Exception as exc:
            logger.warning("Yandex HLS ffmpeg failed for %s: %s", job.task_key, exc)
            rc = 1

        if self._active_cancel.is_set():
            self._finish_interrupted(job.task_key, part_path)
            return

        if rc != 0 or not part_path.exists() or part_path.stat().st_size <= 0:
            part_path.unlink(missing_ok=True)
            self._on_update(
                job.task_key,
                {
                    "status": "error",
                    "reason_code": "YANDEX_HLS_ENCODE_FAILED",
                    "reason_message": f"Gagal mengunduh/mengonversi stream HLS Yandex (ffmpeg exit {rc}).",
                    "download_speed": 0,
                },
            )
            return

        os.replace(part_path, final_path)
        ensure_workspace_permissions(
            final_path, workspace_root=self._workspace_root, recursive=False
        )
        final_size = final_path.stat().st_size
        self._on_update(
            job.task_key,
            {
                "status": "complete",
                "destination": str(final_path),
                "file_name": final_path.name,
                "completed_length": final_size,
                "total_length": final_size,
                "download_speed": 0,
                "reason_code": "YANDEX_HLS_FALLBACK",
                "reason_message": f"Selesai via HLS {dimension} → remux MP4",
            },
        )
