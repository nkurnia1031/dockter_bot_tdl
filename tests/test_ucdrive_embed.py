from __future__ import annotations

import json
import unittest
from typing import Any

import httpx

from tme3bot.worker.ucdrive_embed import (
    UCDriveError,
    UCDriveResolver,
    _CN_PC_UA,
    _GLOBAL_UA,
)


class UCDriveResolverTests(unittest.TestCase):
    def test_normalize_source_and_allowlist(self):
        self.assertEqual(
            UCDriveResolver.normalize_source("http://uc-share.com/s/AbCd1234/?la=id&sig=secret#frag"),
            "https://drive.ucweb.com/s/AbCd1234",
        )
        self.assertEqual(
            UCDriveResolver.normalize_source("https://www.drive.ucweb.com/s/99aaBBcc"),
            "https://drive.ucweb.com/s/99aaBBcc",
        )
        self.assertEqual(
            UCDriveResolver.normalize_source("https://fast.uc.cn/s/XyZ98765?pwd=1234#top"),
            "https://drive.uc.cn/s/XyZ98765",
        )
        self.assertTrue(UCDriveResolver.is_supported_url("https://www.uc-share.com/s/AbCd1234"))
        self.assertTrue(UCDriveResolver.is_supported_url("https://drive.uc.cn/s/AbCd1234"))

        for bad in (
            "https://evil.example.com/s/AbCd1234",
            "https://drive.ucweb.com.evil.com/s/AbCd1234",
            "https://drive.ucweb.com/f/AbCd1234",
            "https://drive.ucweb.com/s/abc",
            "https://drive.ucweb.com/s/bad-id!",
            "https://drive.ucweb.com/s/AbCd1234/extra",
            "https://user:pass@drive.ucweb.com/s/AbCd1234",
            "https://drive.ucweb.com:8443/s/AbCd1234",
            "ftp://drive.ucweb.com/s/AbCd1234",
        ):
            self.assertFalse(UCDriveResolver.is_supported_url(bad), bad)
            with self.assertRaises(UCDriveError):
                UCDriveResolver.normalize_source(bad)

    def test_global_single_file_preview_uses_video_preview_and_validates_client_flags(self):
        client_kwargs_seen: list[dict[str, Any]] = []
        requests_log: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_log.append(request)
            if request.url.host == "drive.ucweb.com" and request.url.path == "/s/AbCd1234":
                self.assertEqual(request.url.params.get("la"), "id")
                self.assertEqual(request.headers.get("user-agent"), _GLOBAL_UA)
                return httpx.Response(
                    200,
                    text='<html><script>window.__INIT__={"stoken":"tok\\/123"};</script></html>',
                )
            if request.url.host == "m-intldrive.ucweb.com" and request.url.path.endswith("/detail"):
                self.assertEqual(request.url.params.get("pwd_id"), "AbCd1234")
                self.assertEqual(request.url.params.get("stoken"), "tok/123")
                self.assertEqual(request.url.params.get("pdir_fid"), "")
                self.assertEqual(request.headers.get("origin"), "https://drive.ucweb.com")
                self.assertEqual(request.headers.get("referer"), "https://drive.ucweb.com/s/AbCd1234")
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "share": {"title": "Single Share"},
                            "list": [
                                {
                                    "fid": "fid1",
                                    "share_fid_token": "ftok1",
                                    "file_name": "clip.mp4",
                                    "size": 123456,
                                    "file": True,
                                    "dir": False,
                                }
                            ],
                        },
                    },
                )
            if request.url.host == "m-intldrive.ucweb.com" and request.url.path.endswith("/video_preview"):
                self.assertEqual(request.url.params.get("fid"), "fid1")
                self.assertEqual(request.url.params.get("fid_token"), "ftok1")
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "play_info": {"url": "https://cdn.ucweb.com/media/clip.mp4?sig=secret"},
                            "preview_url": "https://img.ucweb.com/thumb/clip.jpg",
                        },
                    },
                )
            self.fail(f"unexpected request: {request.url}")

        def factory(**kwargs: Any) -> httpx.Client:
            client_kwargs_seen.append(dict(kwargs))
            return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

        resolver = UCDriveResolver(
            client_factory=factory,
            public_host_checker=lambda host: host in {"cdn.ucweb.com", "img.ucweb.com"},
            clock=lambda: 1700000000.0,
        )
        preview = resolver.preview("https://uc-share.com/s/AbCd1234?utm=1")
        self.assertEqual(preview["kind"], "resolved_direct")
        self.assertEqual(preview["title"], "clip.mp4")
        self.assertEqual(len(preview["files"]), 1)
        f0 = preview["files"][0]
        self.assertEqual(f0["item_id"], "fid1")
        self.assertEqual(f0["source_url"], "https://drive.ucweb.com/s/AbCd1234")
        self.assertEqual(f0["file_name"], "clip.mp4")
        self.assertEqual(f0["size_bytes"], 123456)
        self.assertEqual(f0["thumbnail_url"], "https://img.ucweb.com/thumb/clip.jpg")
        self.assertEqual(f0["direct_url"], "https://cdn.ucweb.com/media/clip.mp4?sig=secret")
        self.assertEqual(
            f0["headers"],
            {
                "User-Agent": _GLOBAL_UA,
                "Referer": "https://drive.ucweb.com/s/AbCd1234",
            },
        )
        self.assertTrue(all(kw.get("follow_redirects") is False for kw in client_kwargs_seen))
        self.assertTrue(all(kw.get("trust_env") is False for kw in client_kwargs_seen))

    def test_global_video_preview_404_falls_back_to_download_url(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.host == "drive.ucweb.com":
                return httpx.Response(200, text='{"stoken":"st1"}')
            if request.url.path.endswith("/detail"):
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "share": {"title": "Archive"},
                            "list": [
                                {
                                    "fid": "fidzip",
                                    "share_fid_token": "ftokzip",
                                    "file_name": "archive.zip",
                                    "size": 9999,
                                    "file": True,
                                }
                            ],
                        },
                    },
                )
            if request.url.path.endswith("/video_preview"):
                return httpx.Response(404, text="Not Found")
            if request.url.path.endswith("/download_url"):
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "download_url": "https://dl.ucweb.com/archive.zip?exp=1",
                            "preview_url": "http://127.0.0.1/private-thumb.jpg",
                        },
                    },
                )
            self.fail(f"unexpected request: {request.url}")

        resolver = UCDriveResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
            public_host_checker=lambda host: host == "dl.ucweb.com",
        )
        resolved = resolver.resolve_file("https://drive.ucweb.com/s/Zip1234")
        self.assertEqual(resolved.file_name, "archive.zip")
        self.assertEqual(resolved.direct_url, "https://dl.ucweb.com/archive.zip?exp=1")
        self.assertEqual(resolved.thumbnail_url, "")
        self.assertIn("/1/clouddrive/share/sharepage/video_preview", calls)
        self.assertIn("/1/clouddrive/share/sharepage/download_url", calls)

    def test_global_recursive_folders_circular_fid_and_pagination(self):
        detail_calls: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "drive.ucweb.com":
                return httpx.Response(200, text='{"stoken":"st_multi"}')
            if request.url.path.endswith("/detail"):
                pdir = request.url.params.get("pdir_fid", "")
                page = request.url.params.get("_page", "1")
                detail_calls.append((pdir, page))
                if pdir == "" and page == "1":
                    # 100 items on page 1 (99 files + 1 folder) to trigger page 2
                    items = [
                        {
                            "fid": f"f{i}",
                            "share_fid_token": f"t{i}",
                            "file_name": f"file_{i}.bin",
                            "size": i + 1,
                            "file": True,
                            "dir": False,
                        }
                        for i in range(99)
                    ]
                    items.append({"fid": "dir1", "file_name": "Subfolder", "dir": True, "file": False})
                    return httpx.Response(
                        200,
                        json={"code": 0, "data": {"share": {"title": "Big Folder"}, "list": items}},
                    )
                if pdir == "" and page == "2":
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {
                                "list": [
                                    {
                                        "fid": "f_page2",
                                        "share_fid_token": "t_page2",
                                        "file_name": "page2.bin",
                                        "size": 500,
                                        "file": True,
                                    }
                                ]
                            },
                        },
                    )
                if pdir == "dir1":
                    # Includes circular reference back to dir1 and root ""
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {
                                "list": [
                                    {"fid": "dir1", "file_name": "LoopSelf", "dir": True, "file": False},
                                    {
                                        "fid": "f_sub",
                                        "share_fid_token": "t_sub",
                                        "file_name": "nested.mp4",
                                        "size": 777,
                                        "file": True,
                                    },
                                ]
                            },
                        },
                    )
            self.fail(f"unexpected request: {request.url}")

        resolver = UCDriveResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
            public_host_checker=lambda _h: True,
        )
        preview = resolver.preview("https://drive.ucweb.com/s/Multi999")
        self.assertEqual(preview["kind"], "album")
        self.assertEqual(preview["title"], "Big Folder")
        self.assertEqual(len(preview["files"]), 101)
        self.assertNotIn("direct_url", preview["files"][0])
        self.assertEqual(detail_calls, [("", "1"), ("dir1", "1"), ("", "2")])

    def test_cn_ucdrive_passcode_and_error_codes(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "pc-api.uc.cn" and request.url.path.endswith("/token"):
                body = json.loads(request.content.decode("utf-8"))
                self.assertEqual(request.headers.get("origin"), "https://drive.uc.cn")
                self.assertEqual(request.headers.get("referer"), "https://drive.uc.cn/")
                if body["pwd_id"] == "NeedPwd1" and not body["passcode"]:
                    return httpx.Response(200, json={"code": 41008, "message": "need passcode"})
                if body["pwd_id"] == "BadPwd11":
                    return httpx.Response(200, json={"code": 41007, "message": "wrong passcode"})
                if body["pwd_id"] == "Gone1234":
                    return httpx.Response(200, json={"code": 41006, "message": "not found"})
                self.assertEqual(body["passcode"], "4321")
                return httpx.Response(200, json={"code": 0, "data": {"stoken": "cn_tok_1"}})
            if request.url.host == "pc-api.uc.cn" and request.url.path.endswith("/detail"):
                self.assertEqual(request.url.params.get("pdir_fid"), "0")
                self.assertEqual(request.url.params.get("stoken"), "cn_tok_1")
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "share": {"title": "CN Share"},
                            "list": [
                                {
                                    "fid": "cnfid1",
                                    "share_fid_token": "cnftok1",
                                    "file_name": "movie.mkv",
                                    "size": 888888,
                                    "file": True,
                                }
                            ],
                        },
                    },
                )
            if request.url.host == "pc-api.uc.cn" and request.url.path.endswith("/file/download"):
                body = json.loads(request.content.decode("utf-8"))
                self.assertEqual(body["fids"], ["cnfid1"])
                self.assertEqual(body["fids_token"], ["cnftok1"])
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": [
                            {"download_url": "https://dl-cn.uc.cn/files/movie.mkv?auth=secret"}
                        ],
                    },
                )
            self.fail(f"unexpected request: {request.url}")

        resolver = UCDriveResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
            public_host_checker=lambda host: host == "dl-cn.uc.cn",
        )

        with self.assertRaisesRegex(UCDriveError, "passcode"):
            resolver.preview("https://drive.uc.cn/s/NeedPwd1")
        with self.assertRaisesRegex(UCDriveError, "salah"):
            resolver.preview("https://drive.uc.cn/s/BadPwd11?pwd=0000")
        with self.assertRaisesRegex(UCDriveError, "kedaluwarsa"):
            resolver.preview("https://fast.uc.cn/s/Gone1234")

        preview = resolver.preview("https://fast.uc.cn/s/CnOk1234?pwd=4321#frag")
        self.assertEqual(preview["kind"], "resolved_direct")
        file_entry = preview["files"][0]
        self.assertEqual(file_entry["source_url"], "https://drive.uc.cn/s/CnOk1234")
        self.assertEqual(file_entry["direct_url"], "https://dl-cn.uc.cn/files/movie.mkv?auth=secret")
        self.assertEqual(
            file_entry["headers"],
            {"User-Agent": _CN_PC_UA, "Referer": "https://drive.uc.cn/"},
        )

    def test_ssrf_blocks_private_or_untrusted_direct_url(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "drive.ucweb.com":
                return httpx.Response(200, text='{"stoken":"st1"}')
            if request.url.path.endswith("/detail"):
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "list": [
                                {"fid": "f1", "share_fid_token": "t1", "file_name": "a.mp4", "file": True}
                            ]
                        },
                    },
                )
            if request.url.path.endswith("/video_preview"):
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "play_info": {"url": "http://169.254.169.254/latest/meta-data/"},
                        },
                    },
                )
            self.fail(f"unexpected request: {request.url}")

        resolver = UCDriveResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
            public_host_checker=lambda _h: True,
        )
        with self.assertRaises(UCDriveError):
            resolver.preview("https://drive.ucweb.com/s/Ssrf1234")


if __name__ == "__main__":
    unittest.main()
