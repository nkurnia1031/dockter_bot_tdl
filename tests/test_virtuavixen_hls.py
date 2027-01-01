from __future__ import annotations

import html
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from tme3bot.worker.virtuavixen_hls import (
    VirtuaVixenError,
    VirtuaVixenHlsRunner,
    VirtuaVixenResolver,
    build_virtuavixen_hls_ffmpeg_command,
)


def _model_page_html(
    *,
    title_html: str,
    cards: list[tuple[str, str, str, str]],
    next_href: str = "",
) -> str:
    articles = []
    for slug, aria_label, data_src, img_src in cards:
        articles.append(
            '<article class="vve-card">'
            f'<a class="vve-card__link" href="https://virtuavixen.com/{slug}/" '
            f'aria-label="{html.escape(aria_label, quote=True)}">'
            f'<img class="vve-card__img" src="{html.escape(img_src, quote=True)}" '
            f'data-src="{html.escape(data_src, quote=True)}" alt="{html.escape(aria_label, quote=True)}">'
            f"<h3>{html.escape(aria_label)}</h3>"
            "</a></article>"
        )
    nav = (
        f'<a class="next page-numbers" href="{html.escape(next_href, quote=True)}">Next ›</a>'
        if next_href
        else ""
    )
    return (
        "<!doctype html><html><head><title>Model – VirtuaVixen</title></head><body>"
        f"<h1>{title_html}</h1>"
        + "".join(articles)
        + nav
        + "</body></html>"
    )


def _video_page_html(
    *,
    title: str,
    stream_src: str,
    splash: str = "https://virtuavixen.b-cdn.net/splash.jpg",
    og_image: str = "",
) -> str:
    data_item = json.dumps(
        {
            "sources": [
                {
                    "src": stream_src,
                    "type": "application/x-mpegurl",
                    "fv_title": "Roni-Hospital-1-vv/index",
                }
            ],
            "id": "11077",
            "splash": splash,
            "fvhkey": "true",
            "duration": 945,
        }
    )
    og_tag = (
        f'<meta property="og:image" content="{html.escape(og_image, quote=True)}">'
        if og_image
        else ""
    )
    return (
        "<!doctype html><html><head>"
        f"<title>{html.escape(title)} – VirtuaVixen</title>{og_tag}"
        "</head><body>"
        '<div class="age-gate-modal"><h1>Are you 18 or older?</h1></div>'
        f"<h1>{html.escape(title)}</h1>"
        f'<div class="flowplayer" data-item="{html.escape(data_item, quote=True)}"></div>'
        "</body></html>"
    )


class VirtuaVixenResolverTests(unittest.TestCase):
    def test_url_normalization_and_ssrf_rejections(self):
        self.assertTrue(VirtuaVixenResolver.is_supported_url("https://virtuavixen.com/model/petualangan-roni/"))
        self.assertTrue(VirtuaVixenResolver.is_model_url("https://www.virtuavixen.com/model/petualangan-roni/page/2/?foo=1"))
        self.assertEqual(
            VirtuaVixenResolver.normalize_source("https://www.virtuavixen.com/model/petualangan-roni/page/2/?x=1#top"),
            "https://virtuavixen.com/model/petualangan-roni/",
        )
        self.assertFalse(VirtuaVixenResolver.is_model_url("https://virtuavixen.com/roni-hospital-1/"))
        self.assertEqual(
            VirtuaVixenResolver.normalize_source("https://www.virtuavixen.com/roni-hospital-1?token=secret#frag"),
            "https://virtuavixen.com/roni-hospital-1/",
        )

        rejected = [
            "http://virtuavixen.com/roni-hospital-1/",
            "https://user:pass@virtuavixen.com/roni-hospital-1/",
            "https://virtuavixen.com:8443/roni-hospital-1/",
            "https://evil.com/roni-hospital-1/",
            "https://virtuavixen.com.evil.com/roni-hospital-1/",
            "https://virtuavixen.com/../etc/passwd",
            "https://virtuavixen.com/%2e%2e/secret",
            "https://virtuavixen.com/wp-admin/",
            "https://virtuavixen.com/wp-json/wp/v2/posts",
            "https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php",
            "https://virtuavixen.com/wp-includes/js/jquery.js",
            "https://virtuavixen.com/wp-login.php",
            "https://virtuavixen.com/feed/",
            "https://virtuavixen.com/ai-porn-studio/",
            "https://virtuavixen.com/submit-video/",
            "https://virtuavixen.com/",
        ]
        for bad in rejected:
            with self.subTest(url=bad):
                self.assertFalse(VirtuaVixenResolver.is_supported_url(bad))
                with self.assertRaises(VirtuaVixenError):
                    VirtuaVixenResolver.normalize_source(bad)

    def test_multipage_model_crawl_33_items_and_thumbnail_filtering(self):
        placeholder = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="
        page1_cards = [
            (
                f"roni-ep-{i}",
                f"Roni Episode {i}",
                "https://127.0.0.1/private.jpg" if i == 1 else f"https://virtuavixen.b-cdn.net/t/{i}.jpg",
                placeholder,
            )
            for i in range(1, 21)
        ]
        page2_cards = [
            (
                f"roni-ep-{i}",
                f"Roni Episode {i}",
                "https://internal.local/bad.jpg" if i == 21 else f"https://virtuavixen.b-cdn.net/t/{i}.jpg",
                placeholder,
            )
            for i in range(21, 34)
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/model/petualangan-roni/":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=UTF-8"},
                    text=_model_page_html(
                        title_html='Petualangan Roni <svg><title>Verified</title></svg>',
                        cards=page1_cards,
                        next_href="https://virtuavixen.com/model/petualangan-roni/page/2/",
                    ),
                )
            if path == "/model/petualangan-roni/page/2/":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=UTF-8"},
                    text=_model_page_html(
                        title_html="Petualangan Roni",
                        cards=page2_cards,
                    ),
                )
            raise AssertionError(f"Unexpected URL: {request.url}")

        resolver = VirtuaVixenResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw)
        )
        preview = resolver.preview("https://virtuavixen.com/model/petualangan-roni/page/2/")
        self.assertEqual(preview["kind"], "album")
        self.assertEqual(preview["title"], "Petualangan Roni")
        self.assertEqual(len(preview["files"]), 33)
        self.assertEqual(preview["files"][0]["item_id"], "roni-ep-1")
        self.assertEqual(preview["files"][0]["file_name"], "Roni Episode 1.mp4")
        self.assertEqual(preview["files"][0]["thumbnail_url"], "")
        self.assertEqual(preview["files"][1]["thumbnail_url"], "https://virtuavixen.b-cdn.net/t/2.jpg")
        self.assertEqual(preview["files"][20]["thumbnail_url"], "")
        self.assertEqual(preview["files"][32]["source_url"], "https://virtuavixen.com/roni-ep-33/")
        self.assertIsNone(preview["files"][32]["size_bytes"])

    def test_single_file_model_returns_resolved_direct_and_empty_raises(self):
        placeholder = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/model/solo-model/":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=UTF-8"},
                    text=_model_page_html(
                        title_html="Solo Model",
                        cards=[("solo-vid", "Solo Video", "https://virtuavixen.b-cdn.net/solo.jpg", placeholder)],
                    ),
                )
            if request.url.path == "/model/empty-model/":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=UTF-8"},
                    text=_model_page_html(title_html="Empty Model", cards=[]),
                )
            raise AssertionError(f"Unexpected URL: {request.url}")

        resolver = VirtuaVixenResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw)
        )
        solo = resolver.preview("https://virtuavixen.com/model/solo-model/")
        self.assertEqual(solo["kind"], "resolved_direct")
        self.assertEqual(solo["title"], "Solo Video.mp4")
        self.assertEqual(len(solo["files"]), 1)
        self.assertEqual(solo["files"][0]["source_url"], "https://virtuavixen.com/solo-vid/")

        with self.assertRaises(VirtuaVixenError):
            resolver.preview("https://virtuavixen.com/model/empty-model/")

    def test_single_video_preview_and_resolve_stream_happy_path_and_cookies(self):
        seen_requests: list[tuple[str, str, str]] = []
        master_url = (
            "https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php"
            "?stream_loader=11077&expire=999999&signature=sigmaster"
        )
        media_low = (
            "https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php"
            "?stream_loader=11077&pl=1&expire=999999&signature=siglow"
        )
        media_high = (
            "https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php"
            "?stream_loader=11077&pl=3&expire=999999&signature=sighigh"
        )
        key_url = "https://virtuavixen.com/?stream_optim=keytoken123"

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(
                (
                    str(request.url),
                    request.headers.get("cookie", ""),
                    request.headers.get("referer", ""),
                )
            )
            url_str = str(request.url)
            if request.url.path == "/roni-hospital-1/":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=UTF-8"},
                    text=_video_page_html(
                        title="Roni Hospital Part 1",
                        stream_src=master_url,
                        splash="https://virtuavixen.b-cdn.net/hospital.jpg",
                    ),
                )
            if url_str == master_url:
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/vnd.apple.mpegurl"},
                    text=(
                        "#EXTM3U\n"
                        "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n"
                        f"{media_low}\n"
                        "#EXT-X-STREAM-INF:BANDWIDTH=3500000,RESOLUTION=1920x1080\n"
                        f"{media_high}\n"
                    ),
                )
            if url_str == media_high:
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/vnd.apple.mpegurl"},
                    text=(
                        "#EXTM3U\n"
                        "#EXT-X-VERSION:3\n"
                        f'#EXT-X-KEY:METHOD=AES-128,URI="{key_url}"\n'
                        "#EXTINF:6.0,\n"
                        "https://vv-video.b-cdn.net/seg1.ts?sig=1\n"
                    ),
                )
            if url_str.startswith(key_url):
                return httpx.Response(200, content=b"0123456789abcdef")
            raise AssertionError(f"Unexpected URL: {url_str}")

        resolver = VirtuaVixenResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw)
        )
        preview = resolver.preview("https://virtuavixen.com/roni-hospital-1/")
        self.assertEqual(preview["kind"], "resolved_direct")
        self.assertEqual(preview["title"], "Roni Hospital Part 1.mp4")
        self.assertEqual(preview["files"][0]["thumbnail_url"], "https://virtuavixen.b-cdn.net/hospital.jpg")

        seen_requests.clear()
        stream = resolver.resolve_stream(
            "https://virtuavixen.com/roni-hospital-1/",
            cookie="wordpress_logged_in_abc=secret_val\r\nInjected: bad",
        )
        self.assertEqual(stream["stream_url"], media_high)
        self.assertEqual(stream["file_name"], "Roni Hospital Part 1.mp4")
        self.assertEqual(stream["referer"], "https://virtuavixen.com/")
        self.assertEqual(stream["cookie"], "wordpress_logged_in_abc=secret_valInjected: bad")
        self.assertTrue(all(cookie == stream["cookie"] for _, cookie, _ in seen_requests))
        self.assertTrue(all(ref == "https://virtuavixen.com/" for _, _, ref in seen_requests))

        # Test VIRTUAVIXEN_COOKIE env fallback when cookie=""
        seen_requests.clear()
        with mock.patch.dict(os.environ, {"VIRTUAVIXEN_COOKIE": "vv_env_cookie=from_env"}):
            env_stream = resolver.resolve_stream("https://virtuavixen.com/roni-hospital-1/")
        self.assertEqual(env_stream["cookie"], "vv_env_cookie=from_env")
        self.assertTrue(all(cookie == "vv_env_cookie=from_env" for _, cookie, _ in seen_requests))

    def test_resolve_stream_403_guard_raises_clear_error(self):
        master_url = "https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php?stream_loader=11077&sig=1"
        media_url = "https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php?stream_loader=11077&pl=3&sig=2"
        key_url = "https://virtuavixen.com/?stream_optim=blocked"

        def handler(request: httpx.Request) -> httpx.Response:
            url_str = str(request.url)
            if request.url.path == "/roni-blocked/":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=UTF-8"},
                    text=_video_page_html(title="Blocked Video", stream_src=master_url),
                )
            if url_str == master_url:
                return httpx.Response(
                    200,
                    text=f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000\n{media_url}\n",
                )
            if url_str == media_url:
                return httpx.Response(
                    200,
                    text=f'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="{key_url}"\nhttps://vv-video.b-cdn.net/1.ts\n',
                )
            if url_str.startswith(key_url):
                return httpx.Response(403, headers={"x-vv-guard": "dc"}, text="login required")
            raise AssertionError(f"Unexpected URL: {url_str}")

        resolver = VirtuaVixenResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw)
        )
        with self.assertRaises(VirtuaVixenError) as ctx:
            resolver.resolve_stream("https://virtuavixen.com/roni-blocked/")
        msg = str(ctx.exception)
        self.assertIn("403", msg)
        self.assertIn("login required", msg)
        self.assertIn("Cookie", msg)
        self.assertIn("Tor", msg)

    def test_resolve_stream_rejects_decoy_key_and_uses_cache_buster(self):
        seen_urls: list[str] = []
        decoy_bytes = bytes(b ^ 0xFF for b in b"/frontend/Roni-H")

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            url = str(request.url)
            if url.endswith("/roni-decoy/"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html"},
                    text=(
                        '<html><head><title>Roni Decoy - VirtuaVixen</title></head><body>'
                        '<div class="flowplayer" data-item=\'{"sources":[{"src":"https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php?stream_loader=1&sig=a"}]}\'></div>'
                        "</body></html>"
                    ),
                )
            if "stream-loader.php" in url:
                return httpx.Response(
                    200,
                    headers={"content-type": "application/x-mpegURL"},
                    text=(
                        "#EXTM3U\n"
                        '#EXT-X-KEY:METHOD=AES-128,URI="https://virtuavixen.com/?stream_optim=%2Ffrontend%2FRoni-Hospital-1-vv%2Findex"\n'
                        "#EXTINF:4.0,\n"
                        "https://vv-video.b-cdn.net/seg-0.ts\n"
                    ),
                )
            if "stream_optim=" in url:
                return httpx.Response(200, content=decoy_bytes)
            return httpx.Response(404)

        resolver = VirtuaVixenResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw)
        )
        with self.assertRaises(VirtuaVixenError) as ctx:
            resolver.resolve_stream("https://virtuavixen.com/roni-decoy/", cookie="vv_sg=1")
        self.assertIn("kunci dekripsi palsu", str(ctx.exception).lower())
        key_req = next(u for u in seen_urls if "stream_optim=" in u)
        self.assertIn("&_=", key_req)


class VirtuaVixenFfmpegAndRunnerTests(unittest.TestCase):
    def test_build_ffmpeg_command_with_cookie_proxy_and_ssrf_rejection(self):
        cmd = build_virtuavixen_hls_ffmpeg_command(
            hls_url="https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php?stream_loader=1&sig=abc",
            output_part_path=Path("/workspace/.video.part.mp4"),
            proxy_url="http://aria2:tok@tts-1:8118",
            cookie="vv_session=abc123",
            referer="https://virtuavixen.com/",
        )
        self.assertEqual(cmd[0], "ffmpeg")
        self.assertIn("-protocol_whitelist", cmd)
        self.assertIn("https,tls,tcp,crypto,http", cmd)
        self.assertIn("-http_proxy", cmd)
        self.assertEqual(cmd[cmd.index("-http_proxy") + 1], "http://aria2:tok@tts-1:8118")
        headers_arg = cmd[cmd.index("-headers") + 1]
        self.assertIn("Referer: https://virtuavixen.com/\r\n", headers_arg)
        self.assertIn("Cookie: vv_session=abc123\r\n", headers_arg)
        self.assertEqual(cmd[-1], "/workspace/.video.part.mp4")
        self.assertIn("-f", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "mp4")

        local_cmd = build_virtuavixen_hls_ffmpeg_command(
            hls_url="https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php?stream_loader=1&sig=abc",
            output_part_path=Path("/workspace/.video.part.mp4"),
            local_m3u8_path=Path("/tmp/vv-hls-1/index.m3u8"),
        )
        self.assertEqual(
            local_cmd[local_cmd.index("-protocol_whitelist") + 1],
            "file,https,tls,tcp,crypto,http",
        )
        self.assertIn("-allowed_extensions", local_cmd)
        self.assertEqual(local_cmd[local_cmd.index("-allowed_extensions") + 1], "ALL")
        self.assertNotIn("-headers", local_cmd)
        self.assertEqual(local_cmd[local_cmd.index("-i") + 1], "/tmp/vv-hls-1/index.m3u8")

        for bad_url in (
            "https://evil.example/stream.m3u8",
            "http://virtuavixen.com/stream.m3u8",
            "https://user@virtuavixen.com/stream.m3u8",
            "https://virtuavixen.com:8443/stream.m3u8",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(VirtuaVixenError):
                    build_virtuavixen_hls_ffmpeg_command(
                        hls_url=bad_url,
                        output_part_path=Path("/workspace/.video.part.mp4"),
                    )

    def test_runner_serial_execution_progress_atomic_rename_and_cancel_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            updates: list[tuple[str, dict]] = []
            updates_lock = threading.Lock()
            active_count = 0
            max_active = 0
            started_job3 = threading.Event()
            done_event = threading.Event()

            def on_update(gid: str, fields: dict) -> None:
                with updates_lock:
                    updates.append((gid, dict(fields)))
                if gid == "vv-000000000002" and fields.get("status") == "complete":
                    done_event.set()

            class FakeResolver:
                def resolve_stream(self, source_url: str, *, cookie: str = "", proxy_url=None):
                    return {
                        "stream_url": "https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php?stream_loader=1&pl=3",
                        "file_name": "video.mp4",
                        "referer": "https://virtuavixen.com/",
                        "cookie": cookie,
                    }

            def fake_ffmpeg(cmd: list[str], cancel_event: threading.Event, progress_cb) -> int:
                nonlocal active_count, max_active
                out_path = Path(cmd[-1])
                active_count += 1
                max_active = max(max_active, active_count)
                try:
                    out_path.write_bytes(b"mp4data-chunk")
                    progress_cb(1024)
                    if out_path.name == ".job3.part.mp4":
                        started_job3.set()
                        cancel_event.wait(timeout=3.0)
                        return -15
                    time.sleep(0.05)
                    return 0
                finally:
                    active_count -= 1

            runner = VirtuaVixenHlsRunner(
                resolver=FakeResolver(),
                on_update=on_update,
                ffmpeg_runner=fake_ffmpeg,
                workspace_root=workspace,
            )
            try:
                dest1 = workspace / "job1.mp4"
                dest2 = workspace / "job2.mp4"
                dest3 = workspace / "job3.mp4"
                self.assertTrue(runner.enqueue(gid="vv-000000000001", source_url="https://virtuavixen.com/v1/", destination=dest1))
                self.assertTrue(runner.enqueue(gid="vv-000000000002", source_url="https://virtuavixen.com/v2/", destination=dest2))
                self.assertTrue(done_event.wait(timeout=5.0))
                self.assertEqual(max_active, 1)
                self.assertTrue(dest1.exists())
                self.assertTrue(dest2.exists())
                self.assertFalse((workspace / ".job1.part.mp4").exists())
                self.assertFalse((workspace / ".job2.part.mp4").exists())

                # Verify progress update was emitted
                self.assertTrue(
                    any(gid == "vv-000000000001" and f.get("completed_length") == 1024 for gid, f in updates)
                )

                # Test cancel cleanup removes .part.mp4 and emits status="removed"
                cancel_done = threading.Event()
                orig_on_update = runner._on_update

                def track_cancel(gid: str, fields: dict) -> None:
                    orig_on_update(gid, fields)
                    if gid == "vv-000000000003" and fields.get("status") == "removed":
                        cancel_done.set()

                runner._on_update = track_cancel
                runner.enqueue(gid="vv-000000000003", source_url="https://virtuavixen.com/v3/", destination=dest3)
                self.assertTrue(started_job3.wait(timeout=3.0))
                self.assertTrue(runner.cancel("vv-000000000003", paused=False))
                self.assertTrue(cancel_done.wait(timeout=3.0))
                self.assertFalse(dest3.exists())
                self.assertFalse((workspace / ".job3.part.mp4").exists())
            finally:
                runner.close()

    def test_runner_writes_local_key_and_rewritten_playlist_when_key_bytes_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            captured: dict[str, object] = {}
            done_event = threading.Event()

            class LocalKeyResolver:
                def resolve_stream(self, source_url: str, *, cookie: str = "", proxy_url=None):
                    return {
                        "stream_url": "https://virtuavixen.com/wp-content/plugins/fv-player-pro/stream-loader.php?stream_loader=1&pl=1",
                        "file_name": "local.mp4",
                        "referer": "https://virtuavixen.com/",
                        "cookie": cookie,
                        "media_text": (
                            "#EXTM3U\n"
                            '#EXT-X-KEY:METHOD=AES-128,URI="https://virtuavixen.com/?stream_optim=%2Ffrontend%2Fdemo"\n'
                            "#EXTINF:4.0,\n"
                            "https://vv-video.b-cdn.net/seg-0.ts\n"
                        ),
                        "key_bytes": b"0123456789abcdef",
                    }

            def fake_ffmpeg(cmd: list[str], cancel_event: threading.Event, progress_cb) -> int:
                m3u8_path = Path(cmd[cmd.index("-i") + 1])
                captured["cmd"] = cmd
                captured["m3u8_text"] = m3u8_path.read_text(encoding="utf-8")
                captured["key_bytes"] = (m3u8_path.parent / "hls.key").read_bytes()
                Path(cmd[-1]).write_bytes(b"mp4-local-key-ok")
                return 0

            def on_update(gid: str, fields: dict) -> None:
                if fields.get("status") == "complete":
                    done_event.set()

            runner = VirtuaVixenHlsRunner(
                resolver=LocalKeyResolver(),
                on_update=on_update,
                ffmpeg_runner=fake_ffmpeg,
                workspace_root=workspace,
            )
            try:
                dest = workspace / "local.mp4"
                self.assertTrue(
                    runner.enqueue(gid="vv-000000000099", source_url="https://virtuavixen.com/v/", destination=dest)
                )
                self.assertTrue(done_event.wait(timeout=5.0))
                self.assertEqual(captured["key_bytes"], b"0123456789abcdef")
                self.assertIn("hls.key", str(captured["m3u8_text"]))
                self.assertNotIn("stream_optim", str(captured["m3u8_text"]))
                self.assertIn("file,https,tls,tcp,crypto,http", captured["cmd"])
                self.assertTrue(dest.exists())
            finally:
                runner.close()

    def test_tick_without_local_vv_runner_preserves_fresh_active_and_queued_tasks_but_marks_stale(self):
        from tme3bot.worker.aria2_bunkr import Aria2BunkrLinks

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now_val = [1000.0]
            svc = Aria2BunkrLinks(
                workspace_root=root / "ws",
                state_root=root / "state",
                rpc=lambda method, *args: [],
                clock=lambda: now_val[0],
            )
            k1 = svc.store.reserve(
                {
                    "kind": "virtuavixen",
                    "source_url": "https://virtuavixen.com/v1/",
                    "item_id": "v1",
                    "album_name": "",
                    "file_name": "v1.mp4",
                    "destination": str(root / "ws" / "v1.mp4"),
                    "route": "non",
                },
                destination_exists=False,
            )
            svc.store.set_gid(k1, "vv-active000001", status="active")
            k2 = svc.store.reserve(
                {
                    "kind": "virtuavixen",
                    "source_url": "https://virtuavixen.com/v2/",
                    "item_id": "v2",
                    "album_name": "",
                    "file_name": "v2.mp4",
                    "destination": str(root / "ws" / "v2.mp4"),
                    "route": "non",
                },
                destination_exists=False,
            )
            svc.store.set_gid(k2, "vv-wait00000002", status="waiting")
            # Simulate aria2 supervisor container (vv_runner is None) ticking while active task is fresh
            active_ts = svc.store.get("vv-active000001")["updated_at"]
            now_val[0] = active_ts + 30.0
            svc.tick()
            self.assertEqual(svc.store.get("vv-active000001")["status"], "active")
            self.assertEqual(svc.store.get("vv-wait00000002")["status"], "waiting")

            # Simulate waiting task older than 120s while active task is still fresh
            with svc.store._connect() as conn:
                conn.execute(
                    "UPDATE aria2_link_tasks SET updated_at=? WHERE gid=?",
                    (active_ts - 300.0, "vv-wait00000002"),
                )
            now_val[0] = active_ts + 20.0
            svc.tick()
            self.assertEqual(svc.store.get("vv-active000001")["status"], "active")
            self.assertEqual(svc.store.get("vv-wait00000002")["status"], "waiting")

            # Once active task itself becomes stale (>120s without progress), both are marked restarted
            now_val[0] = active_ts + 200.0
            svc.tick()
            self.assertEqual(svc.store.get("vv-active000001")["reason_code"], "VIRTUAVIXEN_WORKER_RESTARTED")
            self.assertEqual(svc.store.get("vv-wait00000002")["reason_code"], "VIRTUAVIXEN_WORKER_RESTARTED")


if __name__ == "__main__":
    unittest.main()
