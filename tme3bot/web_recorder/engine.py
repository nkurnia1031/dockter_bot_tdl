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
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit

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


_STANDBY_TLS = threading.local()
_HLS_CONCURRENCY = 8


def _standby_enabled() -> bool:
    return os.getenv("WEB_RECORDER_STANDBY_BROWSER", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _get_standby_browser(brave_path: str, launch_args: list[str]):
    """Return a persistent thread-local Brave Browser matching launch_args."""
    from playwright.sync_api import sync_playwright

    key = (brave_path, tuple(launch_args))
    pw = getattr(_STANDBY_TLS, "pw", None)
    if pw is None:
        pw = sync_playwright().start()
        _STANDBY_TLS.pw = pw

    cur_browser = getattr(_STANDBY_TLS, "browser", None)
    cur_key = getattr(_STANDBY_TLS, "browser_key", None)
    if cur_browser is not None:
        try:
            if cur_key == key and cur_browser.is_connected():
                return cur_browser
        except Exception:
            pass
        try:
            cur_browser.close()
        except Exception:
            pass
        _STANDBY_TLS.browser = None
        _STANDBY_TLS.browser_key = None

    browser = pw.chromium.launch(
        executable_path=brave_path,
        headless=True,
        ignore_default_args=["--mute-audio"],
        args=launch_args,
    )
    _STANDBY_TLS.browser = browser
    _STANDBY_TLS.browser_key = key
    return browser


def warmup_standby_browser(
    *,
    brave_path: str = "/usr/bin/brave-browser",
    use_tor: bool = True,
    tor_socks_url: str = "socks5://127.0.0.1:9050",
    proxy_bypass: str = DEFAULT_PROXY_BYPASS,
) -> bool:
    """Pre-launch headless Brave in standby on the current worker thread."""
    if not _standby_enabled():
        return False
    launch_args = [
        "--no-sandbox",
        "--autoplay-policy=no-user-gesture-required",
        "--disable-blink-features=AutomationControlled",
    ]
    if use_tor and tor_socks_url:
        launch_args.append(f"--proxy-server={tor_socks_url}")
        if proxy_bypass:
            launch_args.append(f"--proxy-bypass-list={proxy_bypass}")
    _get_standby_browser(brave_path, launch_args)
    return True


def close_standby_browser() -> None:
    """Close any standby Brave browser on the current worker thread."""
    browser = getattr(_STANDBY_TLS, "browser", None)
    if browser is not None:
        try:
            browser.close()
        except Exception:
            pass
    _STANDBY_TLS.browser = None
    _STANDBY_TLS.browser_key = None
    pw = getattr(_STANDBY_TLS, "pw", None)
    if pw is not None:
        try:
            pw.stop()
        except Exception:
            pass
    _STANDBY_TLS.pw = None


def is_hls_master_playlist(text: str) -> bool:
    return "#EXTM3U" in text and "#EXT-X-STREAM-INF" in text


def is_hls_media_playlist(text: str) -> bool:
    return "#EXTM3U" in text and "#EXTINF:" in text


def pick_best_hls_variant(master_text: str, master_url: str) -> str | None:
    """Pick highest-resolution / highest-bandwidth variant URL from an HLS master playlist."""
    lines = [ln.strip() for ln in master_text.splitlines() if ln.strip()]
    best_score = (-1, -1)
    best_url: str | None = None
    for idx, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        bw_match = re.search(r"BANDWIDTH=(\d+)", line)
        res_match = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        bw = int(bw_match.group(1)) if bw_match else 0
        pixels = int(res_match.group(1)) * int(res_match.group(2)) if res_match else 0
        for nxt in lines[idx + 1 :]:
            if nxt.startswith("#"):
                continue
            score = (pixels, bw)
            if score > best_score:
                best_score = score
                best_url = urljoin(master_url, nxt)
            break
    return best_url


def parse_hls_media_playlist(text: str, base_url: str) -> dict[str, Any]:
    """Parse VOD HLS media playlist into segments, keys, init maps, and duration."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    segments: list[str] = []
    key_urls: list[str] = []
    map_urls: list[str] = []
    total_duration = 0.0
    unsupported_drm = False

    for line in lines:
        if line.startswith("#EXT-X-KEY:"):
            method_m = re.search(r"METHOD=([^,\s]+)", line)
            method = method_m.group(1).upper() if method_m else ""
            if method and method not in ("NONE", "AES-128"):
                unsupported_drm = True
            uri_m = re.search(r'URI="([^"]+)"', line)
            if uri_m and method == "AES-128":
                full = urljoin(base_url, uri_m.group(1))
                if full not in key_urls:
                    key_urls.append(full)
        elif line.startswith("#EXT-X-MAP:"):
            uri_m = re.search(r'URI="([^"]+)"', line)
            if uri_m:
                full = urljoin(base_url, uri_m.group(1))
                if full not in map_urls:
                    map_urls.append(full)
        elif line.startswith("#EXTINF:"):
            dur_m = re.match(r"#EXTINF:([0-9.]+)", line)
            if dur_m:
                try:
                    total_duration += float(dur_m.group(1))
                except ValueError:
                    pass
        elif not line.startswith("#"):
            segments.append(urljoin(base_url, line))

    return {
        "segments": segments,
        "key_urls": key_urls,
        "map_urls": map_urls,
        "total_duration": round(total_duration, 2),
        "has_endlist": "#EXT-X-ENDLIST" in text,
        "unsupported_drm": unsupported_drm,
    }


def rewrite_hls_playlist_local(
    text: str,
    base_url: str,
    key_map: dict[str, str],
    map_map: dict[str, str],
    seg_names: list[str],
) -> str:
    """Rewrite remote segment, key, and init-map URIs to local filenames."""
    out_lines: list[str] = []
    seg_idx = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY:"):
            uri_m = re.search(r'URI="([^"]+)"', line)
            if uri_m:
                full = urljoin(base_url, uri_m.group(1))
                local_name = key_map.get(full)
                if local_name:
                    line = re.sub(r'URI="[^"]+"', f'URI="{local_name}"', line, count=1)
            out_lines.append(line)
        elif line.startswith("#EXT-X-MAP:"):
            uri_m = re.search(r'URI="([^"]+)"', line)
            if uri_m:
                full = urljoin(base_url, uri_m.group(1))
                local_name = map_map.get(full)
                if local_name:
                    line = re.sub(r'URI="[^"]+"', f'URI="{local_name}"', line, count=1)
            out_lines.append(line)
        elif line.startswith("#"):
            out_lines.append(line)
        else:
            if seg_idx < len(seg_names):
                out_lines.append(seg_names[seg_idx])
                seg_idx += 1
    if "#EXT-X-ENDLIST" not in text:
        out_lines.append("#EXT-X-ENDLIST")
    return "\n".join(out_lines) + "\n"


def remux_hls_to_mp4(local_m3u8: Path, mp4_path: Path) -> None:
    """Losslessly remux local HLS playlist (including AES-128 encrypted segments) to MP4."""
    mp4_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = mp4_path.with_suffix(".tmp.mp4")
    base_cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "warning",
        "-allowed_extensions",
        "ALL",
        "-protocol_whitelist",
        "file,crypto,data",
        "-i",
        str(local_m3u8),
        "-c",
        "copy",
    ]
    cmd = base_cmd + ["-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(tmp_out)]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size < 1024:
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)
        cmd2 = base_cmd + ["-movflags", "+faststart", str(tmp_out)]
        res2 = subprocess.run(cmd2, capture_output=True, text=True, timeout=300, check=False)
        if res2.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size < 1024:
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)
            raise RuntimeError("Remux HLS ffmpeg gagal memproses segmen.")
    os.replace(tmp_out, mp4_path)
    try:
        os.chmod(mp4_path, 0o666)
    except OSError:
        pass


_JS_FETCH_B64 = """async (u) => {
  const r = await fetch(u);
  if (!r.ok) return { ok: false, status: r.status };
  const buf = await r.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let bin = '';
  for (let i = 0; i < bytes.length; i += 32768) {
    bin += String.fromCharCode(...bytes.subarray(i, i + 32768));
  }
  return { ok: true, status: r.status, b64: btoa(bin), bytes: bytes.length };
}"""


_HLS_DIRECT_WORKERS = 12


def download_hls_segments_direct(
    *,
    segment_urls: list[str],
    segment_names: list[str],
    output_dir: Path,
    headers: dict[str, str] | None = None,
    max_workers: int = _HLS_DIRECT_WORKERS,
    timeout_sec: float = 20.0,
    is_cancelled: Callable[[], bool] | None = None,
    on_segment_done: Callable[[int, int, int], None] | None = None,
) -> int | None:
    """Download HLS segments directly in Python threads. Returns total bytes or None to signal fallback."""
    def check_cancelled() -> bool:
        return is_cancelled is not None and is_cancelled()

    if check_cancelled():
        raise RuntimeError("Dibatalkan oleh pengguna.")
    if not segment_urls or len(segment_urls) != len(segment_names):
        return None

    output_dir.mkdir(parents=True, exist_ok=True)
    req_headers = dict(headers or {})
    total_count = len(segment_urls)
    done_count = 0
    total_bytes = 0
    abort_ev = threading.Event()

    def record_segment(idx: int, data: bytes) -> None:
        nonlocal done_count, total_bytes
        (output_dir / segment_names[idx]).write_bytes(data)
        done_count += 1
        total_bytes += len(data)
        if on_segment_done is not None:
            on_segment_done(done_count, total_count, total_bytes)

    def fetch_one(url: str, *, retries: int = 3) -> bytes | None:
        for attempt in range(retries):
            if abort_ev.is_set() or check_cancelled():
                abort_ev.set()
                return None
            try:
                req = urllib.request.Request(url, headers=req_headers)
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403, 404, 410):
                    return None
            except Exception:
                pass
            if attempt >= retries - 1 or abort_ev.wait(0.4 * (attempt + 1)):
                return None
        return None

    # Probe segment 0 first so 403/TLS-blocked hosts fall back to Tier 2 immediately
    first_data = fetch_one(segment_urls[0], retries=3)
    if check_cancelled():
        raise RuntimeError("Dibatalkan oleh pengguna.")
    if first_data is None:
        return None
    record_segment(0, first_data)

    if total_count == 1:
        return total_bytes

    remaining = list(range(1, total_count))
    pool = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(remaining))))
    future_map = {pool.submit(fetch_one, segment_urls[idx]): idx for idx in remaining}
    aborted = False
    try:
        for fut in as_completed(future_map):
            if check_cancelled():
                aborted = True
                abort_ev.set()
                raise RuntimeError("Dibatalkan oleh pengguna.")
            idx = future_map[fut]
            data = fut.result()
            if data is None:
                aborted = True
                abort_ev.set()
                if check_cancelled():
                    raise RuntimeError("Dibatalkan oleh pengguna.")
                return None
            record_segment(idx, data)
    finally:
        if aborted:
            pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=True)

    return total_bytes

def _try_hls_download(
    *,
    page: Any,
    page_url: str,
    captured_m3u8: list[tuple[str, str]],
    captured_keys: dict[str, bytes],
    captured_seg_headers: dict[str, str],
    hls_dir: Path,
    width: int,
    height: int,
    video_duration: float,
    is_cancelled: Callable[[], bool],
    emit: Callable[..., None],
) -> tuple[Path, float, int, str] | None:
    """Attempt Tier-1 direct parallel HLS download, falling back to Tier-2 in-browser fetch."""
    media_url = ""
    media_text = ""

    for u, body in reversed(captured_m3u8):
        if is_hls_media_playlist(body):
            media_url, media_text = u, body
            break

    if not media_text:
        for u, body in reversed(captured_m3u8):
            if is_hls_master_playlist(body):
                variant_url = pick_best_hls_variant(body, u)
                if not variant_url:
                    continue
                try:
                    res = page.evaluate(
                        """async (u) => {
                          const r = await fetch(u);
                          if (!r.ok) return { ok: false };
                          return { ok: true, text: await r.text() };
                        }""",
                        variant_url,
                    )
                    if res and res.get("ok") and is_hls_media_playlist(res.get("text", "")):
                        media_url = variant_url
                        media_text = res["text"]
                        break
                except Exception:
                    continue

    if not media_text:
        return None

    parsed = parse_hls_media_playlist(media_text, media_url)
    segments: list[str] = parsed["segments"]
    if parsed["unsupported_drm"] or len(segments) < 2:
        return None

    try:
        page.evaluate(
            """() => {
              const v = document.querySelector('video');
              if (v) {
                try { v.pause(); } catch (e) {}
              }
            }"""
        )
    except Exception:
        pass

    hls_dir.mkdir(parents=True, exist_ok=True)
    total_dur = float(parsed["total_duration"] or video_duration or 0.0)
    emit(
        state="recording",
        width=width,
        height=height,
        duration=round(total_dur, 1),
        percent=0.0,
        message=f"Menyiapkan {len(segments)} segmen HLS...",
    )

    key_map: dict[str, str] = {}
    for idx, key_url in enumerate(parsed["key_urls"]):
        if is_cancelled():
            raise RuntimeError("Dibatalkan oleh pengguna.")
        raw_key = captured_keys.get(key_url)
        if not raw_key:
            res = page.evaluate(_JS_FETCH_B64, key_url)
            if not res or not res.get("ok"):
                return None
            raw_key = base64.b64decode(res["b64"])
        key_name = f"key_{idx}.bin"
        (hls_dir / key_name).write_bytes(raw_key)
        key_map[key_url] = key_name

    map_map: dict[str, str] = {}
    for idx, map_url in enumerate(parsed["map_urls"]):
        if is_cancelled():
            raise RuntimeError("Dibatalkan oleh pengguna.")
        res = page.evaluate(_JS_FETCH_B64, map_url)
        if not res or not res.get("ok"):
            return None
        map_name = f"init_{idx}.mp4"
        (hls_dir / map_name).write_bytes(base64.b64decode(res["b64"]))
        map_map[map_url] = map_name

    seg_names: list[str] = []
    for idx, seg_url in enumerate(segments):
        ext = ".m4s" if ".m4s" in urlsplit(seg_url).path.lower() else ".ts"
        seg_names.append(f"seg_{idx:05d}{ext}")

    total_segs = len(segments)
    page_parts = urlsplit(page_url)
    default_origin = f"{page_parts.scheme}://{page_parts.netloc}" if page_parts.scheme and page_parts.netloc else ""
    direct_headers: dict[str, str] = {
        "User-Agent": captured_seg_headers.get("user-agent") or DEFAULT_USER_AGENT,
    }
    referer = captured_seg_headers.get("referer") or (f"{default_origin}/" if default_origin else "")
    if referer:
        direct_headers["Referer"] = referer
    origin = captured_seg_headers.get("origin") or default_origin
    if origin:
        direct_headers["Origin"] = origin
    if captured_seg_headers.get("cookie"):
        direct_headers["Cookie"] = captured_seg_headers["cookie"]

    emit(
        state="recording",
        width=width,
        height=height,
        duration=round(total_dur, 1),
        percent=0.0,
        message=f"Tier-1 HLS: mengunduh {total_segs} segmen paralel...",
    )

    def on_tier1_progress(done: int, count: int, nbytes: int) -> None:
        if done == count or done == 1 or done % _HLS_CONCURRENCY == 0:
            pct = round(min(99.0, (done / count) * 100.0), 1)
            cur_time = round(total_dur * (done / count), 1) if total_dur > 0 else 0.0
            emit(
                state="recording",
                current_time=cur_time,
                duration=round(total_dur, 1),
                percent=pct,
                size_bytes=nbytes,
                message=f"Tier-1 HLS: {done}/{count} segmen ({nbytes / 1048576:.1f} MB)...",
            )

    tier1_bytes = download_hls_segments_direct(
        segment_urls=segments,
        segment_names=seg_names,
        output_dir=hls_dir,
        headers=direct_headers,
        is_cancelled=is_cancelled,
        on_segment_done=on_tier1_progress,
    )
    def finalize_playlist(nbytes: int, mode: str) -> tuple[Path, float, int, str]:
        local_m3u8 = hls_dir / "local.m3u8"
        local_m3u8.write_text(
            rewrite_hls_playlist_local(media_text, media_url, key_map, map_map, seg_names),
            encoding="utf-8",
        )
        return local_m3u8, total_dur, nbytes, mode

    if tier1_bytes is not None:
        return finalize_playlist(tier1_bytes, "hls_tier1")

    # Tier-1 blocked or failed: fall back cleanly to Tier-2 in-browser parallel fetch()
    emit(
        state="recording",
        width=width,
        height=height,
        duration=round(total_dur, 1),
        percent=0.0,
        message=f"Tier-2 HLS: mengunduh {total_segs} segmen lewat browser...",
    )
    total_bytes = [0]

    def write_hls_seg(seg_idx: int, b64_data: str) -> int:
        raw = base64.b64decode(b64_data)
        (hls_dir / seg_names[seg_idx]).write_bytes(raw)
        total_bytes[0] += len(raw)
        return len(raw)

    page.expose_function("__writeHlsSeg", write_hls_seg)

    done_segs = 0
    for start in range(0, total_segs, _HLS_CONCURRENCY):
        if is_cancelled():
            raise RuntimeError("Dibatalkan oleh pengguna.")
        batch = [(i, segments[i]) for i in range(start, min(start + _HLS_CONCURRENCY, total_segs))]
        ok_batch = page.evaluate(
            """async (items) => {
              const fetchOne = async ([idx, url]) => {
                for (let attempt = 0; attempt < 3; attempt++) {
                  try {
                    const r = await fetch(url);
                    if (!r.ok) {
                      if (attempt < 2) { await new Promise(res => setTimeout(res, 400 * (attempt + 1))); continue; }
                      return { idx, ok: false, status: r.status };
                    }
                    const buf = await r.arrayBuffer();
                    const bytes = new Uint8Array(buf);
                    let bin = '';
                    for (let i = 0; i < bytes.length; i += 32768) {
                      bin += String.fromCharCode(...bytes.subarray(i, i + 32768));
                    }
                    await window.__writeHlsSeg(idx, btoa(bin));
                    return { idx, ok: true };
                  } catch (e) {
                    if (attempt >= 2) return { idx, ok: false, err: String(e) };
                    await new Promise(res => setTimeout(res, 400 * (attempt + 1)));
                  }
                }
                return { idx, ok: false };
              };
              const results = await Promise.all(items.map(fetchOne));
              return results.every(r => r.ok);
            }""",
            batch,
        )
        if not ok_batch:
            return None
        done_segs += len(batch)
        pct = round(min(99.0, (done_segs / total_segs) * 100.0), 1)
        cur_time = round(total_dur * (done_segs / total_segs), 1) if total_dur > 0 else 0.0
        emit(
            state="recording",
            current_time=cur_time,
            duration=round(total_dur, 1),
            percent=pct,
            size_bytes=total_bytes[0],
            message=f"Tier-2 HLS: {done_segs}/{total_segs} segmen ({total_bytes[0] / 1048576:.1f} MB)...",
        )

    return finalize_playlist(total_bytes[0], "hls_tier2")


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
    hls_dir = Path(tempfile.mkdtemp(prefix="webrec-hls-"))

    bytes_written = [0]
    title = ""
    width = 0
    height = 0
    video_duration = 0.0
    stopped_by = "ended"
    hls_m3u8: Path | None = None
    captured_m3u8: list[tuple[str, str]] = []
    captured_keys: dict[str, bytes] = {}
    captured_seg_headers: dict[str, str] = {}
    use_standby = _standby_enabled()

    try:
        emit(state="opening", message="Membuka halaman di headless Brave...")
        with open(tmp_webm, "wb") as f_out:
            pw_ctx = None
            browser = None
            ctx = None
            try:
                if use_standby:
                    browser = _get_standby_browser(brave_path, launch_args)
                else:
                    pw_ctx = sync_playwright().start()
                    browser = pw_ctx.chromium.launch(
                        executable_path=brave_path,
                        headless=True,
                        ignore_default_args=["--mute-audio"],
                        args=launch_args,
                    )

                ctx = browser.new_context(
                    viewport={"width": 1280, "height": 720},
                    user_agent=DEFAULT_USER_AGENT,
                )
                if cookies:
                    ctx.add_cookies(cookies)
                page = ctx.new_page()

                def on_response(resp) -> None:
                    try:
                        if resp.status != 200:
                            return
                        u = resp.url
                        ct = (resp.headers.get("content-type") or "").lower()
                        low = u.lower()
                        if ".m3u8" in low or "mpegurl" in ct:
                            body = resp.text()
                            if "#EXTM3U" in body:
                                captured_m3u8.append((u, body))
                        elif "octet-stream" in ct or ".key" in low:
                            cl = int(resp.headers.get("content-length") or 0)
                            if 0 < cl <= 64 or ".key" in low:
                                raw = resp.body()
                                if 8 <= len(raw) <= 64:
                                    captured_keys[u] = raw
                        elif not captured_seg_headers and (
                            urlsplit(u).path.lower().endswith((".ts", ".m4s", ".aac"))
                            or "mp2t" in ct
                        ):
                            req_h = resp.request.all_headers()
                            for hkey in ("referer", "origin", "user-agent", "cookie"):
                                if req_h.get(hkey):
                                    captured_seg_headers[hkey] = str(req_h[hkey])
                    except Exception:
                        pass

                page.on("response", on_response)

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

                # Try Hybrid HLS (Tier-1 direct -> Tier-2 in-browser) before captureStream fallback
                if captured_m3u8:
                    hls_res = _try_hls_download(
                        page=page,
                        page_url=clean_url,
                        captured_m3u8=captured_m3u8,
                        captured_keys=captured_keys,
                        captured_seg_headers=captured_seg_headers,
                        hls_dir=hls_dir,
                        width=width,
                        height=height,
                        video_duration=video_duration,
                        is_cancelled=is_cancelled,
                        emit=emit,
                    )
                    if hls_res is not None:
                        hls_m3u8, hls_dur, hls_bytes, hls_mode = hls_res
                        video_duration = hls_dur or video_duration
                        bytes_written[0] = hls_bytes
                        stopped_by = hls_mode

                if hls_m3u8 is None:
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
                if ctx is not None:
                    try:
                        ctx.close()
                    except Exception:
                        pass
                if not use_standby:
                    if browser is not None:
                        try:
                            browser.close()
                        except Exception:
                            pass
                    if pw_ctx is not None:
                        try:
                            pw_ctx.stop()
                        except Exception:
                            pass

        if stopped_by == "cancelled":
            raise RuntimeError("Dibatalkan oleh pengguna.")

        prefix = sanitize_filename(filename_override or title or "web-recording")
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        out_mp4 = output_dir / f"{prefix}-{ts}.mp4"

        if hls_m3u8 is not None and hls_m3u8.is_file():
            emit(state="remuxing", message="Meremux segmen HLS ke MP4 (lossless)...")
            remux_hls_to_mp4(hls_m3u8, out_mp4)
        else:
            if not tmp_webm.is_file() or tmp_webm.stat().st_size < 1024:
                raise RuntimeError("Hasil capture kosong (0 bytes).")
            emit(state="remuxing", message="Meremux hasil capture ke MP4...")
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
        shutil.rmtree(hls_dir, ignore_errors=True)
