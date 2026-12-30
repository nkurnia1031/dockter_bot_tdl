from __future__ import annotations

import unittest

import httpx

from tme3bot.worker.vidoy_embed import VidoyEmbedError, VidoyEmbedResolver


def _card_html(
    item_id: str,
    file_name: str,
    *,
    prefix: str = "d",
    thumb: str = "",
) -> str:
    img_src = thumb or f"https://i.xapd.online/image/{item_id}.jpg"
    return (
        '<article class="drive-file-card">'
        f'<a href="/{prefix}/{item_id}" class="thumb-link" aria-label="{file_name}">'
        f'<img src="{img_src}" alt="{file_name}"></a>'
        f'<a href="/{prefix}/{item_id}" class="file-name" title="{file_name}">{file_name}</a>'
        "</article>"
    )


def _folder_page_html(
    *,
    title: str = "",
    h1: str = "",
    cards: list[str] | None = None,
    subfolders: list[tuple[str, str]] | None = None,
    next_href: str = "",
) -> str:
    title_tag = f"<title>{title}</title>" if title else ""
    h1_tag = f"<h1>{h1}</h1>" if h1 else ""
    sub_html = ""
    if subfolders:
        links = "".join(f'<a href="{href}">{label}</a>' for href, label in subfolders)
        sub_html = f'<div class="folder-row">{links}</div>'
    grid_html = f'<div class="file-grid">{"".join(cards or [])}</div>'
    nav_html = ""
    if next_href:
        nav_html = (
            '<nav class="drive-pagination" aria-label="Pagination">'
            f'<a class="page-btn" href="{next_href}">2</a>'
            f'<a class="page-btn" href="{next_href}">&rarr;</a>'
            "</nav>"
        )
    return f"<html><head>{title_tag}</head><body>{h1_tag}{sub_html}{grid_html}{nav_html}</body></html>"


def _embed_player_html(item_id: str, file_name: str, direct_url: str, thumb: str = "") -> str:
    thumb_tag = f'<img class="thumbnail" src="{thumb}">' if thumb else ""
    return (
        f"<html><head><title>{file_name}</title></head><body>"
        f"{thumb_tag}"
        f'<video><source src="{direct_url}" type="video/mp4"/></video>'
        "</body></html>"
    )


class VidoyFolderResolverTests(unittest.TestCase):
    def test_normalize_folder_source_and_is_folder_url(self):
        self.assertEqual(
            VidoyEmbedResolver.normalize_folder_source("https://xapd.online/f/xkctaehoy5o?p=1#top"),
            "https://xapd.online/f/xkctaehoy5o",
        )
        self.assertEqual(
            VidoyEmbedResolver.normalize_folder_source("http://www.twgd.online/f/abc_123-XYZ?p=3"),
            "https://www.twgd.online/f/abc_123-XYZ",
        )
        self.assertTrue(VidoyEmbedResolver.is_folder_url("https://tribunvideo.com/f/folder01"))
        self.assertFalse(VidoyEmbedResolver.is_folder_url("https://xapd.online/d/video01"))
        self.assertFalse(VidoyEmbedResolver.is_folder_url("https://xapd.online/e/video01"))
        self.assertFalse(VidoyEmbedResolver.is_folder_url("https://xapd.online/f/"))
        self.assertFalse(VidoyEmbedResolver.is_folder_url("https://example.com/f/folder01"))
        self.assertTrue(
            VidoyEmbedResolver.is_folder_url("https://mirror.example.com/f/folder01", allow_any_host=True)
        )
        self.assertEqual(
            VidoyEmbedResolver.normalize_folder_source(
                "http://mirror.example.com/f/folder01?p=2", allow_any_host=True
            ),
            "https://mirror.example.com/f/folder01",
        )

        # Reject private/loopback/local hosts, userinfo, non-standard ports, invalid paths
        for bad in (
            "https://localhost/f/abc123",
            "https://127.0.0.1/f/abc123",
            "https://192.168.1.5/f/abc123",
            "https://10.0.0.1/f/abc123",
            "https://printer.local/f/abc123",
            "https://user:pass@xapd.online/f/abc123",
            "https://xapd.online:8080/f/abc123",
            "ftp://xapd.online/f/abc123",
            "https://xapd.online/f/bad id!",
        ):
            self.assertFalse(VidoyEmbedResolver.is_folder_url(bad, allow_any_host=True), bad)
            with self.assertRaises(VidoyEmbedError):
                VidoyEmbedResolver.normalize_folder_source(bad, allow_any_host=True)

        # Known Vidoy folder URLs must not be treated as generic probe candidates
        resolver = VidoyEmbedResolver(public_host_checker=lambda _h: True)
        self.assertFalse(resolver.is_generic_probe_candidate("https://xapd.online/f/xkctaehoy5o?p=1"))

    def test_preview_folder_multi_page_23_items_and_thumbnail_filtering(self):
        requests_log: list[httpx.Request] = []
        page1_cards = [
            _card_html(
                f"vid{i:02d}",
                f"Episode {i:02d}.mp4",
                thumb=(
                    "/blank.jpg"
                    if i == 2
                    else "http://127.0.0.1/secret.jpg"
                    if i == 3
                    else f"https://i.xapd.online/image/vid{i:02d}.jpg"
                ),
            )
            for i in range(1, 21)
        ]
        page2_cards = [
            _card_html(f"vid{i:02d}", f"Episode {i:02d}.mp4")
            for i in range(21, 24)
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            requests_log.append(request)
            if request.url.host == "xapd.online" and request.url.path == "/f/xkctaehoy5o":
                page = request.url.params.get("p")
                if page == "1":
                    return httpx.Response(
                        200,
                        headers={"Content-Type": "text/html; charset=utf-8"},
                        text=_folder_page_html(
                            title="📂 Petualangan Roni",
                            h1="Petualangan Roni",
                            cards=page1_cards,
                            next_href="/f/xkctaehoy5o?p=2",
                        ),
                    )
                if page == "2":
                    return httpx.Response(
                        200,
                        headers={"Content-Type": "text/html; charset=utf-8"},
                        text=_folder_page_html(
                            title="📂 Petualangan Roni",
                            h1="Petualangan Roni",
                            cards=page2_cards,
                        ),
                    )
            self.fail(f"unexpected request: {request.url}")

        resolver = VidoyEmbedResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
        )
        result = resolver.preview_folder("https://xapd.online/f/xkctaehoy5o?p=1")
        self.assertEqual(result["kind"], "album")
        self.assertEqual(result["title"], "Petualangan Roni")
        self.assertEqual(len(result["files"]), 23)
        self.assertEqual(result["files"][0]["item_id"], "vid01")
        self.assertEqual(result["files"][0]["source_url"], "https://xapd.online/d/vid01")
        self.assertEqual(result["files"][0]["file_name"], "Episode 01.mp4")
        self.assertIsNone(result["files"][0]["size_bytes"])
        self.assertEqual(result["files"][0]["thumbnail_url"], "https://i.xapd.online/image/vid01.jpg")
        # /blank.jpg and private-IP thumbnail hosts are ignored
        self.assertEqual(result["files"][1]["thumbnail_url"], "")
        self.assertEqual(result["files"][2]["thumbnail_url"], "")
        self.assertEqual(result["files"][-1]["item_id"], "vid23")
        self.assertEqual(len(requests_log), 2)

    def test_preview_folder_recursive_subfolders_and_cycle_protection(self):
        requests_log: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_log.append(request)
            if request.url.host == "xapd.online" and request.url.path == "/f/rootA":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=_folder_page_html(
                        title="📂 Root Folder",
                        cards=[_card_html("v1", "Part 1.mp4")],
                        subfolders=[("/f/subB", "Sub B")],
                    ),
                )
            if request.url.host == "xapd.online" and request.url.path == "/f/subB":
                # Circular link back to rootA + duplicate v1 + new v2
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=_folder_page_html(
                        h1="Sub B",
                        cards=[_card_html("v1", "Part 1.mp4"), _card_html("v2", "Part 2.mp4")],
                        subfolders=[("/f/rootA", "Back to Root")],
                    ),
                )
            self.fail(f"unexpected request: {request.url}")

        resolver = VidoyEmbedResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
        )
        result = resolver.preview_folder("https://xapd.online/f/rootA")
        self.assertEqual(result["kind"], "album")
        # Fallback <title> stripped of leading emoji when <h1> is absent
        self.assertEqual(result["title"], "Root Folder")
        self.assertEqual([item["item_id"] for item in result["files"]], ["v1", "v2"])
        self.assertEqual(len(requests_log), 2)

    def test_preview_folder_single_file_returns_resolved_direct(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "xapd.online" and request.url.path == "/f/solo1":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=_folder_page_html(
                        h1="Solo Folder",
                        cards=[_card_html("onlyvid", "solo_clip.mp4", thumb="https://i.xapd.online/image/onlyvid.jpg")],
                    ),
                )
            if request.url.host == "xapd.online" and request.url.path == "/d/onlyvid":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    text=_embed_player_html(
                        "onlyvid",
                        "solo_clip.mp4",
                        "https://mp4-01.overfetch.video/s/sig/1234/i/onlyvid",
                    ),
                )
            if request.url.host == "mp4-01.overfetch.video":
                return httpx.Response(
                    206,
                    content=b"\x00",
                    headers={"Content-Range": "bytes 0-0/987654"},
                )
            self.fail(f"unexpected request: {request.url}")

        resolver = VidoyEmbedResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
        )
        result = resolver.preview_folder("https://xapd.online/f/solo1")
        self.assertEqual(result["kind"], "resolved_direct")
        self.assertEqual(result["title"], "solo_clip.mp4")
        self.assertEqual(len(result["files"]), 1)
        f0 = result["files"][0]
        self.assertEqual(f0["item_id"], "onlyvid")
        self.assertEqual(f0["source_url"], "https://xapd.online/d/onlyvid")
        self.assertEqual(f0["direct_url"], "https://mp4-01.overfetch.video/s/sig/1234/i/onlyvid")
        self.assertEqual(f0["headers"], {"Referer": "https://xapd.online/"})
        self.assertEqual(f0["size_bytes"], 987654)
        self.assertEqual(f0["thumbnail_url"], "https://i.xapd.online/image/onlyvid.jpg")

    def test_preview_folder_empty_raises_vidoy_embed_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                text=_folder_page_html(h1="Empty Folder", cards=[]),
            )

        resolver = VidoyEmbedResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
        )
        with self.assertRaises(VidoyEmbedError) as ctx:
            resolver.preview_folder("https://xapd.online/f/empty01")
        self.assertIn("tidak memiliki video", str(ctx.exception))

    def test_resolve_folder_item_resolves_d_and_falls_back_to_e(self):
        seen_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_paths.append(request.url.path)
            if request.url.host == "xapd.online" and request.url.path == "/d/ok_d":
                return httpx.Response(
                    200,
                    text=_embed_player_html(
                        "ok_d",
                        "from_d.mp4",
                        "https://mp4-01.overfetch.video/s/sig/1/i/ok_d",
                    ),
                )
            if request.url.host == "xapd.online" and request.url.path == "/d/fallback_e":
                return httpx.Response(404, text="not found")
            if request.url.host == "xapd.online" and request.url.path == "/e/fallback_e":
                return httpx.Response(
                    200,
                    text=_embed_player_html(
                        "fallback_e",
                        "from_e.mp4",
                        "https://mp4-01.overfetch.video/s/sig/2/i/fallback_e",
                    ),
                )
            if request.url.host == "mp4-01.overfetch.video":
                return httpx.Response(206, content=b"\x00", headers={"Content-Range": "bytes 0-0/4096"})
            self.fail(f"unexpected request: {request.url}")

        resolver = VidoyEmbedResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
        )
        res_d = resolver.resolve_folder_item("https://xapd.online/f/folder1", "ok_d")
        self.assertEqual(res_d.source_url, "https://xapd.online/d/ok_d")
        self.assertEqual(res_d.file_name, "from_d.mp4")

        res_e = resolver.resolve_folder_item("https://xapd.online/f/folder1", "fallback_e")
        self.assertEqual(res_e.source_url, "https://xapd.online/e/fallback_e")
        self.assertEqual(res_e.file_name, "from_e.mp4")
        self.assertIn("/d/fallback_e", seen_paths)
        self.assertIn("/e/fallback_e", seen_paths)

    def test_preview_folder_rejects_disallowed_redirect_and_non_html_and_private_dns(self):
        def redirect_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "https://evil.example/f/pwn"})

        resolver_redir = VidoyEmbedResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(redirect_handler), **kw),
        )
        with self.assertRaises(VidoyEmbedError):
            resolver_redir.preview_folder("https://xapd.online/f/redir01")

        def non_html_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=b"\x89PNG\r\n",
                headers={"Content-Type": "application/octet-stream"},
            )

        resolver_bin = VidoyEmbedResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(non_html_handler), **kw),
        )
        with self.assertRaises(VidoyEmbedError):
            resolver_bin.preview_folder("https://xapd.online/f/bin01")

        resolver_dns = VidoyEmbedResolver(
            public_host_checker=lambda host: False,
        )
        with self.assertRaises(VidoyEmbedError):
            resolver_dns.preview_folder("https://mirror.example/f/priv01", allow_any_host=True)

    def test_preview_folder_enforces_global_request_cap_on_subfolder_fanout(self):
        request_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal request_count
            request_count += 1
            folder_id = request.url.path.rstrip("/").split("/")[-1]
            # Root has 150 subfolders and 2 videos; each subfolder has 20 more unique subfolders.
            if folder_id == "rootcap":
                subs = [(f"/f/sub_{i}", f"Sub {i}") for i in range(150)]
                cards = [
                    _card_html("cap_v1", "cap_v1.mp4", thumb="https://i.xapd.online/image/1.jpg"),
                    _card_html("cap_v2", "cap_v2.mp4", thumb="https://i.xapd.online/image/2.jpg"),
                ]
                return httpx.Response(
                    200,
                    text=_folder_page_html(h1="Cap Root", cards=cards, subfolders=subs),
                    headers={"Content-Type": "text/html; charset=utf-8"},
                )
            subs = [(f"/f/{folder_id}_c{i}", f"Child {i}") for i in range(20)]
            return httpx.Response(
                200,
                text=_folder_page_html(h1=folder_id, cards=[], subfolders=subs),
                headers={"Content-Type": "text/html; charset=utf-8"},
            )

        resolver = VidoyEmbedResolver(
            client_factory=lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
        )
        result = resolver.preview_folder("https://xapd.online/f/rootcap")
        self.assertEqual(result["kind"], "album")
        self.assertEqual(len(result["files"]), 2)
        self.assertLessEqual(request_count, 100)


if __name__ == "__main__":
    unittest.main()
