from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tme3bot.domain.models import DomainError
from tme3bot.infrastructure.yandex_store import SqliteYandexSessionStore
from tme3bot.terabox import detect_share_provider
from tme3bot.yandex_disk import (
    YandexCaptchaProxyManager,
    YandexDiskClient,
    YandexShareService,
    YandexUpstreamError,
    parse_yandex_cookie_input,
    parse_yandex_share_url,
    select_hls_variant_720p,
)


class _StubYandexClient:
    def __init__(self) -> None:
        self.resources: dict[str, dict[str, Any]] = {}
        self.direct_links: dict[str, str | Exception] = {}
        self.inspect_calls: list[tuple[str, str]] = []

    def inspect_share(self, share_url: str, *, path: str = "") -> dict[str, Any]:
        self.inspect_calls.append((share_url, path))
        key = path or "/"
        if key not in self.resources:
            raise YandexUpstreamError("share_not_found")
        return self.resources[key]

    def resolve_direct_download_link(self, share_url: str, *, path: str = "") -> str:
        del share_url
        key = path or "/"
        value = self.direct_links.get(key)
        if isinstance(value, Exception):
            raise value
        if not isinstance(value, str) or not value:
            raise YandexUpstreamError("download_limit")
        return value


class YandexDiskCoreTests(unittest.TestCase):
    def test_parse_yandex_share_url_and_provider_detection(self):
        cases = [
            ("https://disk.yandex.ru/d/AbCdEf123", "d:AbCdEf123", "https://disk.yandex.ru/d/AbCdEf123"),
            ("https://disk.yandex.com/i/XyZ_987", "i:XyZ_987", "https://disk.yandex.com/i/XyZ_987"),
            ("https://disk.360.yandex.ru/d/TeamShare01", "d:TeamShare01", "https://disk.360.yandex.ru/d/TeamShare01"),
            ("https://yadi.sk/i/ShortKey99", "i:ShortKey99", "https://yadi.sk/i/ShortKey99"),
            (
                "https://disk.yandex.ru/public?hash=abc123%2Fdef%3D",
                "hash:abc123/def=",
                "https://disk.yandex.ru/public?hash=abc123%2Fdef%3D",
            ),
        ]
        for raw, expected_id, expected_url in cases:
            parsed = parse_yandex_share_url(raw)
            self.assertEqual(parsed.share_id, expected_id)
            self.assertEqual(parsed.canonical_url, expected_url)
            self.assertEqual(detect_share_provider(raw), "yandex")

        with self.assertRaises(DomainError) as ctx:
            parse_yandex_share_url("http://disk.yandex.ru/d/insecure")
        self.assertEqual(ctx.exception.code, "YANDEX_URL_INVALID")

        with self.assertRaises(DomainError):
            parse_yandex_share_url("https://evil.example/d/fake")

        self.assertEqual(detect_share_provider("https://1024terabox.com/s/1abcDEF"), "terabox")
        self.assertEqual(detect_share_provider("https://mypikpak.com/s/VOabc123"), "pikpak")

    def test_select_hls_variant_720p_prefers_720p_then_nearest_above_then_highest_below(self):
        # Exact 720p match
        picked = select_hls_variant_720p(
            [
                {"dimension": "adaptive", "url": "https://streaming.disk.yandex.net/hls/master.m3u8"},
                {"dimension": "1080p", "size": {"height": 1080}, "url": "https://streaming.disk.yandex.net/hls/1080.m3u8"},
                {"dimension": "720p", "size": {"height": 720}, "url": "https://streaming.disk.yandex.net/hls/720.m3u8"},
                {"dimension": "480p", "size": {"height": 480}, "url": "https://streaming.disk.yandex.net/hls/480.m3u8"},
            ]
        )
        self.assertEqual(picked["url"], "https://streaming.disk.yandex.net/hls/720.m3u8")
        self.assertEqual(picked["dimension"], "720p")

        # No 720p -> smallest >= 720p (1080p)
        picked = select_hls_variant_720p(
            [
                {"dimension": "480p", "size": {"height": 480}, "url": "https://streaming.disk.yandex.net/hls/480.m3u8"},
                {"dimension": "1080p", "size": {"height": 1080}, "url": "https://streaming.disk.yandex.net/hls/1080.m3u8"},
                {"dimension": "2160p", "size": {"height": 2160}, "url": "https://streaming.disk.yandex.net/hls/2160.m3u8"},
            ]
        )
        self.assertEqual(picked["url"], "https://streaming.disk.yandex.net/hls/1080.m3u8")

        # All < 720p -> highest available (480p)
        picked = select_hls_variant_720p(
            [
                {"dimension": "240p", "size": {"height": 240}, "url": "https://streaming.disk.yandex.net/hls/240.m3u8"},
                {"dimension": "480p", "size": {"height": 480}, "url": "https://streaming.disk.yandex.net/hls/480.m3u8"},
            ]
        )
        self.assertEqual(picked["url"], "https://streaming.disk.yandex.net/hls/480.m3u8")

        # Only adaptive master
        picked = select_hls_variant_720p(
            [{"dimension": "adaptive", "url": "https://streaming.disk.yandex.net/hls/master.m3u8"}]
        )
        self.assertEqual(picked["url"], "https://streaming.disk.yandex.net/hls/master.m3u8")

    def test_parse_yandex_cookie_input_supports_header_and_netscape_format(self):
        header_cookie = parse_yandex_cookie_input("Cookie: yandexuid=123456; _yasc=abcDEF; Session_id=xyz")
        self.assertIn("yandexuid=123456", header_cookie)
        self.assertIn("_yasc=abcDEF", header_cookie)
        self.assertIn("Session_id=xyz", header_cookie)

        netscape = (
            "# Netscape HTTP Cookie File\n"
            ".yandex.ru\tTRUE\t/\tTRUE\t1999999999\tyandexuid\t998877\n"
            ".disk.yandex.ru\tTRUE\t/\tTRUE\t1999999999\t_yasc\tnetscapeVal\n"
            ".evil.com\tTRUE\t/\tTRUE\t1999999999\tignored\tbad\n"
        )
        parsed = parse_yandex_cookie_input(netscape)
        self.assertIn("yandexuid=998877", parsed)
        self.assertIn("_yasc=netscapeVal", parsed)
        self.assertNotIn("ignored=bad", parsed)

    def test_client_extracts_hls_from_store_prefetch_and_detects_smartcaptcha(self):
        client = YandexDiskClient()
        store_payload = {
            "rootResourceId": "res-1",
            "environment": {"sk": "sk-token-1", "yandexuid": "uid-1"},
            "resources": {
                "res-1": {
                    "name": "clip.mkv",
                    "hash": "hash-abc",
                    "videoStreams": {
                        "videos": [
                            {"dimension": "720p", "size": {"height": 720}, "url": "https://streaming.disk.yandex.net/hls/720.m3u8"},
                        ]
                    },
                }
            },
        }
        html = f'<html><script id="store-prefetch">{json.dumps(store_payload)}</script></html>'

        def fake_fetch(url: str, *, method: str = "GET", headers=None, body=None, proxy_url=None, cookie_jar=None):
            del url, method, headers, body, proxy_url, cookie_jar
            return 200, html, {}

        client._http_text = fake_fetch  # type: ignore[method-assign]
        stream = client.resolve_hls_stream("https://disk.yandex.ru/i/clip1", path="")
        self.assertEqual(stream["url"], "https://streaming.disk.yandex.net/hls/720.m3u8")
        self.assertEqual(stream["dimension"], "720p")

        def fake_captcha(url: str, *, method: str = "GET", headers=None, body=None, proxy_url=None, cookie_jar=None):
            del method, headers, body, proxy_url, cookie_jar
            return 200, "<html><title>SmartCaptcha</title><form action='/checkcaptcha'></form></html>", {"X-Final-Url": url}

        client._http_text = fake_captcha  # type: ignore[method-assign]
        with self.assertRaises(YandexUpstreamError) as ctx:
            client.resolve_hls_stream("https://disk.yandex.ru/i/clip1", path="")
        self.assertEqual(ctx.exception.outcome, "captcha_required")

    def test_service_inspect_manifest_and_hls_fallback_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteYandexSessionStore(Path(tmp) / "storage.db", Path(tmp) / "yandex.key")
            client = _StubYandexClient()
            client.resources["/"] = {
                "title": "Album",
                "owner": "yandex-user",
                "is_single_file": False,
                "items": [
                    {
                        "id": "/clip.mkv",
                        "kind": "drive#file",
                        "name": "clip.mkv",
                        "size": 1024,
                        "path": "/clip.mkv",
                        "mime_type": "video/x-matroska",
                        "media_type": "video",
                        "is_video": True,
                    },
                    {
                        "id": "/notes.pdf",
                        "kind": "drive#file",
                        "name": "notes.pdf",
                        "size": 512,
                        "path": "/notes.pdf",
                        "mime_type": "application/pdf",
                        "media_type": "document",
                        "is_video": False,
                    },
                ],
            }
            client.direct_links["/clip.mkv"] = YandexUpstreamError("download_limit")
            client.direct_links["/notes.pdf"] = "https://downloader.disk.yandex.ru/disk/notes.pdf"

            service = YandexShareService(store, client)  # type: ignore[arg-type]
            inspected = service.inspect_share("https://disk.yandex.ru/d/Album123")
            self.assertEqual(inspected["provider"], "yandex")
            self.assertEqual(inspected["share_id"], "d:Album123")
            self.assertEqual(len(inspected["files"]), 2)

            manifest = service.prepare_download_manifest(
                share_id="d:Album123",
                share_url="https://disk.yandex.ru/d/Album123",
                selections=[
                    {"id": "/clip.mkv", "kind": "drive#file", "name": "clip.mkv", "size": 1024, "path": "/clip.mkv"},
                    {"id": "/notes.pdf", "kind": "drive#file", "name": "notes.pdf", "size": 512, "path": "/notes.pdf"},
                ],
                include_share_root=True,
            )
            batch_id = "a" * 32
            store.save_download_context(batch_id, manifest["context"])

            # Optional cookie saved in encrypted store
            status_before = service.session_status()
            self.assertFalse(status_before["configured"])
            service.save_session("yandexuid=4242; _yasc=ok123")
            self.assertTrue(service.session_status()["configured"])

            # Non-video direct download succeeds
            pdf_link = service.resolve_download_link(batch_id, "/notes.pdf")
            self.assertEqual(pdf_link["mode"], "direct")
            self.assertEqual(pdf_link["url"], "https://downloader.disk.yandex.ru/disk/notes.pdf")

            # Video direct download hits limit -> returns hls_fallback descriptor with optional cookie
            vid_link = service.resolve_download_link(batch_id, "/clip.mkv")
            self.assertEqual(vid_link["mode"], "hls_fallback")
            self.assertTrue(vid_link["is_video"])
            self.assertEqual(vid_link["file_path"], "/clip.mkv")
            self.assertIn("yandexuid=4242", vid_link["optional_cookie"])

            # Non-video hitting download_limit fails cleanly (no HLS fallback)
            client.direct_links["/notes.pdf"] = YandexUpstreamError("download_limit")
            with self.assertRaises(DomainError) as ctx:
                service.resolve_download_link(batch_id, "/notes.pdf")
            self.assertEqual(ctx.exception.code, "YANDEX_DOWNLOAD_LIMIT")

    def test_captcha_proxy_manager_captures_set_cookie_and_saves_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteYandexSessionStore(Path(tmp) / "storage.db", Path(tmp) / "yandex.key")
            service = YandexShareService(store, _StubYandexClient())  # type: ignore[arg-type]

            def fake_raw_request(url, method, headers, body):
                del url, method, headers, body
                return (
                    200,
                    b"<html><body>Solve captcha</body></html>",
                    [
                        ("Content-Type", "text/html; charset=utf-8"),
                        ("Set-Cookie", "yandexuid=777888; Path=/; Domain=.yandex.ru"),
                        ("Set-Cookie", "_yasc=solvedToken; Path=/; Domain=.yandex.ru"),
                    ],
                    "https://disk.yandex.ru/showcaptcha",
                )

            manager = YandexCaptchaProxyManager(service, requester=fake_raw_request)
            created = manager.create_session("https://disk.yandex.ru/i/clip1")
            sid = created["session_id"]
            status_code, content_type, body = manager.proxy_request(sid, method="GET")
            self.assertEqual(status_code, 200)
            self.assertIn("text/html", content_type)
            self.assertIn(b"Solve captcha", body)

            saved = manager.save_session_cookies(sid)
            self.assertTrue(saved["configured"])
            self.assertIn("yandexuid=777888", store.get_cookie() or "")
            self.assertIn("_yasc=solvedToken", store.get_cookie() or "")

    def test_nested_folder_hls_lookup_and_regional_domain_allowlist(self):
        client = YandexDiskClient()
        store_payload = {
            "rootResourceId": "root-folder",
            "environment": {"sk": "sk-2", "yandexuid": "uid-2"},
            "resources": {
                "root-folder": {"type": "dir", "name": "Album", "path": "/"},
                "nested-video": {
                    "type": "file",
                    "name": "ep1.mkv",
                    "path": "/Season1/ep1.mkv",
                    "hash": "hash-ep1",
                    "videoStreams": {
                        "videos": [
                            {"dimension": "720p", "size": {"height": 720}, "url": "https://streaming.disk.yandex.kz/hls/ep1.m3u8"},
                        ]
                    },
                },
            },
        }
        html = f'<html><script id="store-prefetch">{json.dumps(store_payload)}</script></html>'

        client._http_text = lambda *a, **kw: (200, html, {})  # type: ignore[method-assign]
        stream = client.resolve_hls_stream("https://disk.yandex.kz/d/AlbumKZ", path="/Season1/ep1.mkv")
        self.assertEqual(stream["url"], "https://streaming.disk.yandex.kz/hls/ep1.m3u8")

class SubmitYandexShareDownloadJobTests(unittest.TestCase):
    def test_submit_yandex_share_download_job_validates_directory_and_enqueues(self) -> None:
        from types import SimpleNamespace
        from tme3bot.application.pikpak_jobs import submit_yandex_share_download_job

        dispatched = []
        saved_ctx = {}

        class _FakeStore:
            def save_download_context(self, batch_id, ctx):
                saved_ctx[batch_id] = ctx

            def delete_download_context(self, batch_id):
                saved_ctx.pop(batch_id, None)

        class _FakeService:
            store = _FakeStore()

            def prepare_download_manifest(self, **kwargs):
                return {
                    "items": [{"file_id": "/a.mp4", "file_name": "a.mp4", "name": "a.mp4", "relative_dir": "root", "size": 10}],
                    "empty_dirs": [],
                    "context": {"share_id": kwargs["share_id"], "share_url": kwargs["share_url"]},
                }

        def _dispatch(context, worker, action, payload, require_enabled=True):
            dispatched.append((worker, action, payload))
            return {"ok": True, "tasks": [{"file_id": "/a.mp4"}]}

        created_jobs = {}

        class _FakeJobStore:
            def __init__(self):
                self._events = {}

            def create(self, job):
                created_jobs[job.id] = job
                self._events[job.id] = []
                return job

            def get(self, job_id):
                return created_jobs.get(job_id)

            def list_events(self, job_id):
                return list(self._events.get(job_id, []))

            def append_event(self, event):
                from dataclasses import replace

                job = created_jobs[event.job_id]
                job = replace(
                    job,
                    status=event.status,
                    progress=event.progress if event.progress is not None else job.progress,
                )
                created_jobs[event.job_id] = job
                self._events[event.job_id].append(event)
                return job, event

        res = submit_yandex_share_download_job(
            SimpleNamespace(control_plane=SimpleNamespace(jobs=_FakeJobStore())),
            actor=SimpleNamespace(profile="default", telegram_user_id=12345),
            share_id="d:LtyYRGKho761fg",
            share_url="https://disk.yandex.com/d/LtyYRGKho761fg",
            selections=[{"id": "/a.mp4", "kind": "drive#file", "name": "a.mp4", "path": "/a.mp4", "size": 10}],
            worker_name="bot.utama.naufix.space",
            directory="/workspace/aria2",
            include_share_root=True,
            dispatch_fn=_dispatch,
            service=_FakeService(),
            run_inline=True,
        )
        self.assertTrue(res["accepted"])
        self.assertEqual(res["directory"], "/workspace/aria2")
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][2]["provider"], "yandex")
        self.assertEqual(dispatched[0][2]["directory"], "/workspace/aria2")
        self.assertIn(res["job_id"], created_jobs)
        self.assertEqual(created_jobs[res["job_id"]].actor_user_id, 12345)


if __name__ == "__main__":
    unittest.main()
