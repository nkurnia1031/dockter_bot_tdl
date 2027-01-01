"""Core headless Brave video.captureStream() engine and helpers.

Captures native <video> audio+video directly via MediaRecorder without Xvfb/x11grab,
supports optional Tor split-proxy (origin via Tor, CDN segments direct) and optional
user-supplied cookies, pauses recording during buffering, and remuxes fast to MP4.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

DEFAULT_PROXY_BYPASS = "*.b-cdn.net;*.digitaloceanspaces.com;fonts.googleapis.com;fonts.gstatic.com"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def redact_url_for_log(url: str) -> str:
    """Strip query strings and fragments so signed tokens never leak into logs/errors."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if not parts.scheme or not parts.netloc:
            return raw.split("?", 1)[0].split("#", 1)[0]
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except ValueError:
        return raw.split("?", 1)[0].split("#", 1)[0]


def redact_urls_in_text(text: str) -> str:
    """Redact query strings and fragments from any HTTP(S) URLs embedded in error/log text."""
    return re.sub(
        r"https?://[^\s\"'<>()]+",
        lambda m: redact_url_for_log(m.group(0)),
        str(text or ""),
    )


def validate_http_url(url: str) -> str:
    raw = str(url or "").strip()
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("URL harus diawali http:// atau https:// yang valid.")
    return raw


def sanitize_filename(title: str, fallback: str = "web-recording") -> str:
    text = str(title or "").strip()
    if not text:
        return fallback
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u2019", "'")
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._-")
    if len(clean) > 90:
        clean = clean[:90].rstrip("._-")
    return clean or fallback


def resolve_output_dir(workspace_root: str | Path, subdir: str = "web-recordings") -> Path:
    """Resolve output directory strictly inside workspace_root via resolve() + relative_to()."""
    root = Path(workspace_root).resolve()
    raw = str(subdir or "web-recordings").strip().replace("\\", "/")
    if ".." in raw.split("/"):
        raise ValueError("Folder output harus berada di dalam workspace.")
    if raw.startswith("/"):
        root_str = str(root).rstrip("/")
        if raw.rstrip("/") == root_str:
            rel = "web-recordings"
        elif raw.startswith(f"{root_str}/"):
            rel = raw[len(root_str) + 1 :].strip("/") or "web-recordings"
        else:
            raise ValueError("Folder output harus berada di dalam workspace.")
    else:
        rel = raw.strip("/") or "web-recordings"
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("Folder output harus berada di dalam workspace.") from exc
    return candidate


def parse_cookies_for_url(raw_cookies: str | None, url: str) -> list[dict[str, Any]]:
    """Parse raw Cookie header (`a=1; b=2`) or JSON cookie array into Playwright cookie dicts."""
    text = str(raw_cookies or "").strip()
    if not text:
        return []
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host:
        return []
    secure = parts.scheme == "https"

    if text.startswith("["):
        try:
            loaded = json.loads(text)
        except ValueError as exc:
            raise ValueError("Format JSON cookie tidak valid.") from exc
        if not isinstance(loaded, list):
            raise ValueError("Format JSON cookie harus berupa array objek.")
        out: list[dict[str, Any]] = []
        for item in loaded:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") if item.get("value") is not None else "")
            if not name:
                continue
            cookie: dict[str, Any] = {
                "name": name,
                "value": value,
                "domain": str(item.get("domain") or host),
                "path": str(item.get("path") or "/"),
                "secure": bool(item.get("secure", secure)),
            }
            if isinstance(item.get("httpOnly"), bool):
                cookie["httpOnly"] = item["httpOnly"]
            out.append(cookie)
        return out

    # Strip optional leading "Cookie:" header label
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()

    parsed: list[dict[str, Any]] = []
    for chunk in text.split(";"):
        pair = chunk.strip()
        if not pair or "=" not in pair:
            continue
        name, value = pair.split("=", 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        parsed.append(
            {
                "name": name,
                "value": value,
                "domain": host,
                "path": "/",
                "secure": secure,
            }
        )
    return parsed


def remux_webm_to_mp4(webm_path: Path, mp4_path: Path) -> None:
    """Fast-remux H.264/Opus WebM capture to MP4 (H.264 stream copy + AAC audio)."""
    mp4_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = mp4_path.with_suffix(".tmp.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "warning",
        "-fflags",
        "+genpts",
        "-i",
        str(webm_path),
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-af",
        "aresample=async=1:first_pts=0",
        "-movflags",
        "+faststart",
        str(tmp_out),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size < 1024:
        # Fallback: if video codec wasn't H.264 (e.g. VP8), transcode fast to H.264
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
        fallback_cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "warning",
            "-fflags",
            "+genpts",
            "-i",
            str(webm_path),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-af",
            "aresample=async=1:first_pts=0",
            "-movflags",
            "+faststart",
            str(tmp_out),
        ]
        res2 = subprocess.run(fallback_cmd, capture_output=True, text=True, timeout=600, check=False)
        if res2.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size < 1024:
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)
            raise RuntimeError("Remux ffmpeg gagal memproses hasil rekaman.")
    os.replace(tmp_out, mp4_path)
    try:
        os.chmod(mp4_path, 0o666)
    except OSError:
        pass


def probe_media_duration(file_path: Path) -> float:
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return round(float(res.stdout.strip()), 2)
    except (ValueError, OSError, subprocess.SubprocessError):
        return 0.0


def record_web_video(
    *,
    url: str,
    output_dir: Path,
    filename_override: str | None = None,
    cookies_raw: str | None = None,
    use_tor: bool = True,
    tor_socks_url: str = "socks5://127.0.0.1:9050",
    proxy_bypass: str = DEFAULT_PROXY_BYPASS,
    brave_path: str = "/usr/bin/brave-browser",
    stall_timeout_sec: int = 30,
    max_duration_sec: int = 3600,
    start_timeout_sec: int = 60,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run an end-to-end headless Brave video.captureStream() recording."""
    from playwright.sync_api import sync_playwright

    clean_url = validate_http_url(url)
    cookies = parse_cookies_for_url(cookies_raw, clean_url)
    output_dir.mkdir(parents=True, exist_ok=True)

    def emit(**fields: Any) -> None:
        if on_progress is not None:
            on_progress(fields)

    def is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    launch_args = [
        "--no-sandbox",
        "--autoplay-policy=no-user-gesture-required",
        "--disable-blink-features=AutomationControlled",
    ]
    if use_tor and tor_socks_url:
        launch_args.append(f"--proxy-server={tor_socks_url}")
        if proxy_bypass:
            launch_args.append(f"--proxy-bypass-list={proxy_bypass}")

    tmp_fd, tmp_webm_str = tempfile.mkstemp(prefix="webrec-", suffix=".webm")
    os.close(tmp_fd)
    tmp_webm = Path(tmp_webm_str)

    bytes_written = [0]
    title = ""
    width = 0
    height = 0
    video_duration = 0.0
    stopped_by = "ended"

    try:
        emit(state="opening", message="Membuka halaman di headless Brave...")
        with open(tmp_webm, "wb") as f_out:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path=brave_path,
                    headless=True,
                    ignore_default_args=["--mute-audio"],
                    args=launch_args,
                )
                try:
                    ctx = browser.new_context(
                        viewport={"width": 1280, "height": 720},
                        user_agent=DEFAULT_USER_AGENT,
                    )
                    if cookies:
                        ctx.add_cookies(cookies)
                    page = ctx.new_page()

                    def write_chunk(b64_data: str) -> None:
                        raw = base64.b64decode(b64_data)
                        f_out.write(raw)
                        bytes_written[0] += len(raw)

                    page.expose_function("__writeChunk", write_chunk)
                    page.goto(clean_url, wait_until="load", timeout=40000)
                    page.mouse.move(100, 100)
                    time.sleep(1.5)

                    if is_cancelled():
                        raise RuntimeError("Dibatalkan oleh pengguna.")

                    # Dismiss common age-gate modal if present
                    if page.locator("#sag-modal").is_visible():
                        page.evaluate(
                            """() => {
                              const els = [...document.querySelectorAll('#sag-modal button, #sag-modal a')];
                              const ok = els.find(e => /enter|yes|18|confirm|agree|masuk/i.test(e.innerText)) || els[0];
                              if (ok) ok.click();
                            }"""
                        )
                        time.sleep(1.5)

                    meta = page.evaluate(
                        """() => {
                          const og = document.querySelector('meta[property="og:title"]')?.content || '';
                          const h1 = document.querySelector('h1')?.innerText?.trim() || '';
                          return { title: og || h1 || document.title || '' };
                        }"""
                    )
                    title = str(meta.get("title") or "").strip()
                    emit(state="starting_player", title=title, message="Menjalankan player video...")

                    player_loc = page.locator(".freedomplayer, .flowplayer, .vve-player, video").first
                    box = None
                    if player_loc.count() > 0:
                        player_loc.scroll_into_view_if_needed()
                        box = player_loc.bounding_box()

                    # Wait until video actually plays
                    start_deadline = time.time() + start_timeout_sec
                    attempt = 0
                    started = False
                    while time.time() < start_deadline:
                        if is_cancelled():
                            raise RuntimeError("Dibatalkan oleh pengguna.")
                        st = page.evaluate(
                            """() => {
                              const v = document.querySelector('video');
                              if (!v) return { has: false };
                              v.muted = false;
                              v.volume = 1.0;
                              if (v.paused) v.play().catch(() => {});
                              return {
                                has: true,
                                ct: Number.isFinite(v.currentTime) ? v.currentTime : 0,
                                dur: Number.isFinite(v.duration) ? v.duration : 0,
                                w: v.videoWidth || 0,
                                h: v.videoHeight || 0,
                                rs: v.readyState || 0
                              };
                            }"""
                        )
                        if not st.get("has") and box and attempt in (0, 2, 5, 8, 12):
                            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                        if st.get("has") and st.get("ct", 0) > 0.3 and st.get("w", 0) > 0:
                            width = int(st["w"])
                            height = int(st["h"])
                            video_duration = float(st.get("dur") or 0.0)
                            started = True
                            break
                        attempt += 1
                        time.sleep(1.0)

                    if not started:
                        raise RuntimeError(
                            f"Video tidak mulai berjalan dalam {start_timeout_sec} detik "
                            f"(cek akses/cookie untuk {redact_url_for_log(clean_url)})."
                        )

                    # Seek to 0 and wait for playback to resume cleanly before starting MediaRecorder
                    page.evaluate(
                        """() => {
                          const v = document.querySelector('video');
                          if (!v) return;
                          v.muted = false;
                          v.volume = 1.0;
                          try { v.currentTime = 0; } catch (e) {}
                          v.play().catch(() => {});
                        }"""
                    )
                    seek_deadline = time.time() + 15
                    while time.time() < seek_deadline:
                        if is_cancelled():
                            raise RuntimeError("Dibatalkan oleh pengguna.")
                        st0 = page.evaluate(
                            """() => {
                              const v = document.querySelector('video');
                              return v ? { ct: v.currentTime, paused: v.paused, rs: v.readyState } : null;
                            }"""
                        )
                        if st0 and not st0["paused"] and st0["rs"] >= 3 and st0["ct"] >= 0.05:
                            break
                        time.sleep(0.25)

                    # Start buffering-aware MediaRecorder via video.captureStream()
                    rec_meta = page.evaluate(
                        """() => {
                          const v = document.querySelector('video');
                          const stream = v.captureStream();
                          const mime = MediaRecorder.isTypeSupported('video/webm;codecs=h264,opus')
                            ? 'video/webm;codecs=h264,opus'
                            : 'video/webm;codecs=vp8,opus';
                          const mr = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: 2500000 });
                          window.__mr = mr;
                          window.__mrEnded = false;
                          mr.ondataavailable = async (e) => {
                            if (e.data && e.data.size > 0) {
                              const buf = await e.data.arrayBuffer();
                              const bytes = new Uint8Array(buf);
                              let bin = '';
                              for (let i = 0; i < bytes.length; i += 8192) {
                                bin += String.fromCharCode(...bytes.subarray(i, i + 8192));
                              }
                              await window.__writeChunk(btoa(bin));
                            }
                          };
                          v.addEventListener('waiting', () => {
                            try { if (mr.state === 'recording') mr.pause(); } catch (e) {}
                          });
                          v.addEventListener('stalled', () => {
                            try { if (mr.state === 'recording') mr.pause(); } catch (e) {}
                          });
                          v.addEventListener('playing', () => {
                            try { if (mr.state === 'paused') mr.resume(); } catch (e) {}
                          });
                          v.addEventListener('ended', () => {
                            window.__mrEnded = true;
                          });
                          mr.start(1000);
                          return { mime, w: v.videoWidth || 0, h: v.videoHeight || 0 };
                        }"""
                    )
                    width = int(rec_meta.get("w") or width)
                    height = int(rec_meta.get("h") or height)
                    emit(
                        state="recording",
                        width=width,
                        height=height,
                        duration=round(video_duration, 1),
                        message=f"Merekam {width}x{height} ({rec_meta.get('mime')})...",
                    )

                    last_ct = -1.0
                    last_progress_ts = time.time()
                    rec_start_ts = time.time()
                    effective_cap = (video_duration + 300) if video_duration > 0 else max_duration_sec

                    while True:
                        if is_cancelled():
                            stopped_by = "cancelled"
                            break
                        time.sleep(2.0)
                        st = page.evaluate(
                            """() => {
                              const v = document.querySelector('video');
                              const fp = document.querySelector('.freedomplayer, .flowplayer');
                              return {
                                ct: v && Number.isFinite(v.currentTime) ? v.currentTime : 0,
                                dur: v && Number.isFinite(v.duration) ? v.duration : 0,
                                ended: !!(v && v.ended) || !!window.__mrEnded || !!(fp && fp.className.includes('is-finished')),
                                paused: !!(v && v.paused),
                                mrState: window.__mr ? window.__mr.state : 'inactive'
                              };
                            }"""
                        )
                        ct = float(st.get("ct") or 0.0)
                        dur = float(st.get("dur") or video_duration or 0.0)
                        if dur > 0:
                            video_duration = dur
                        if ct > last_ct + 0.1:
                            last_ct = ct
                            last_progress_ts = time.time()

                        pct = round(min(100.0, (ct / dur) * 100.0), 1) if dur > 0 else 0.0
                        emit(
                            state="recording",
                            current_time=round(ct, 1),
                            duration=round(dur, 1),
                            percent=pct,
                            size_bytes=bytes_written[0],
                        )

                        if st.get("ended") or (dur > 5 and ct >= dur - 0.5 and st.get("paused")):
                            stopped_by = "ended"
                            time.sleep(0.5)
                            break

                        now = time.time()
                        if now - last_progress_ts >= stall_timeout_sec:
                            stopped_by = "stall_timeout"
                            break
                        if now - rec_start_ts >= effective_cap:
                            stopped_by = "safety_cap"
                            break

                    page.evaluate(
                        """() => {
                          try {
                            if (window.__mr && window.__mr.state !== 'inactive') {
                              window.__mr.requestData();
                              window.__mr.stop();
                            }
                          } catch (e) {}
                        }"""
                    )
                    time.sleep(1.5)
                finally:
                    browser.close()

        if stopped_by == "cancelled":
            raise RuntimeError("Dibatalkan oleh pengguna.")
        if not tmp_webm.is_file() or tmp_webm.stat().st_size < 1024:
            raise RuntimeError("Hasil capture kosong (0 bytes).")

        emit(state="remuxing", message="Meremux hasil capture ke MP4...")
        prefix = sanitize_filename(filename_override or title or "web-recording")
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        out_mp4 = output_dir / f"{prefix}-{ts}.mp4"
        remux_webm_to_mp4(tmp_webm, out_mp4)
        final_dur = probe_media_duration(out_mp4)
        final_size = out_mp4.stat().st_size

        result = {
            "title": title or prefix,
            "output_file": str(out_mp4),
            "filename": out_mp4.name,
            "width": width,
            "height": height,
            "duration": final_dur or round(video_duration, 1),
            "size_bytes": final_size,
            "stopped_by": stopped_by,
        }
        emit(
            state="completed",
            percent=100.0,
            current_time=result["duration"],
            duration=result["duration"],
            output_file=result["output_file"],
            filename=result["filename"],
            size_bytes=final_size,
            stopped_by=stopped_by,
            message="Rekaman selesai.",
        )
        return result
    finally:
        tmp_webm.unlink(missing_ok=True)
