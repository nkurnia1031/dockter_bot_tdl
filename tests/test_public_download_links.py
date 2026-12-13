import os
import stat
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tme3bot.api.worker import WorkerContext, create_worker_app
from tme3bot.worker.public_download_links import PublicDownloadLinks


class PublicDownloadLinksTests(unittest.TestCase):
    def test_database_and_sqlite_sidecars_are_private(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            database = root / "links.db"
            database.write_bytes(b"")
            os.chmod(database, 0o644)
            links = PublicDownloadLinks(database, workspace)

            self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o600)
            target = workspace / "public.txt"
            target.write_text("public", encoding="utf-8")
            links.create(
                target,
                public_base_url="https://worker.example.test",
                job_id="private-database-job",
                provider="telegram",
            )
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{database}{suffix}")
                if sidecar.exists():
                    self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode), 0o600)

    def test_link_is_idempotent_for_the_same_job_file_and_provider(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            target = workspace / "downloads" / "report.txt"
            target.parent.mkdir()
            target.write_text("ready", encoding="utf-8")
            links = PublicDownloadLinks(root / "links.db", workspace)

            first = links.create(
                target,
                public_base_url="https://worker.example.test/",
                job_id="job-one",
                provider="telegram",
            )
            retry = links.create(
                target,
                public_base_url="https://worker.example.test",
                job_id="job-one",
                provider="telegram",
            )

            self.assertEqual(retry["id"], first["id"])
            self.assertEqual(retry["token"], first["token"])
            self.assertEqual(len(links.active_links()), 1)
            self.assertEqual(links.public_file(first["token"])["path"], str(target))

    def test_link_is_public_only_for_exact_active_token_and_revoke_deletes_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            target = workspace / "report.txt"
            target.write_text("current contents", encoding="utf-8")
            links = PublicDownloadLinks(root / "links.db", workspace)
            link = links.create(
                target,
                public_base_url="https://worker.example.test",
                job_id="job-one",
                provider="rclone",
            )

            target.write_text("changed after publishing", encoding="utf-8")
            revoked = links.revoke(link["id"])

            self.assertEqual(revoked, {"revoked": True, "cleanup_status": "deleted"})
            self.assertFalse(target.exists())
            self.assertEqual(links.active_links(), [])
            self.assertIsNone(links.public_file(link["token"]))
            self.assertIsNone(links.public_file("a" * 43))

    def test_rejects_non_https_origins_and_files_outside_workspace(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            outside = root / "outside.txt"
            outside.write_text("private", encoding="utf-8")
            links = PublicDownloadLinks(root / "links.db", workspace)

            with self.assertRaises(ValueError):
                links.create(
                    outside,
                    public_base_url="https://worker.example.test",
                    job_id="job-one",
                    provider="telegram",
                )
            with self.assertRaises(ValueError):
                PublicDownloadLinks.normalize_public_base_url("http://worker.example.test")
            with self.assertRaises(ValueError):
                PublicDownloadLinks.normalize_public_base_url("https://worker.example.test:70000")

    def test_public_worker_route_streams_exact_token_without_auth_and_revoke_disables_it(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            target = workspace / "share.txt"
            target.write_text("public content", encoding="utf-8")
            registry = PublicDownloadLinks(root / "links.db", workspace)
            created = registry.create(
                target,
                public_base_url="https://worker.example.test",
                job_id="job-one",
                provider="telegram",
            )

            class Executor:
                def storage_download_public_file(self, token):
                    return registry.public_file(token)

                def storage_download_links(self):
                    return registry.active_links()

                def revoke_storage_download_link(self, link_id):
                    return registry.revoke(link_id)

            app = create_worker_app(
                WorkerContext(
                    type("Config", (), {"worker_api_token": "worker-secret"})(),
                    Executor(),
                )
            )
            with TestClient(app) as client:
                public = client.get(f"/public/download/{created['token']}")
                self.assertEqual(public.status_code, 200)
                self.assertEqual(public.content, b"public content")
                self.assertEqual(public.headers["content-disposition"].split("filename=")[-1], '"share.txt"')
                self.assertEqual(
                    client.get("/public/download/" + "a" * 43).status_code, 404
                )
                denied = client.get("/internal/v1/storage/download-links")
                self.assertEqual(denied.status_code, 401)
                headers = {"Authorization": "Bearer worker-secret"}
                listing = client.get("/internal/v1/storage/download-links", headers=headers)
                self.assertEqual(listing.status_code, 200)
                self.assertEqual(listing.json()["items"][0]["token"], created["token"])
                revoked = client.delete(
                    f"/internal/v1/storage/download-links/{created['id']}",
                    headers=headers,
                )
                self.assertEqual(revoked.status_code, 200)
                self.assertFalse(target.exists())
                self.assertEqual(
                    client.get(f"/public/download/{created['token']}").status_code,
                    404,
                )

    def test_active_links_filters_providers_and_scoped_revoke_protects_other_links(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            storage_file = workspace / "storage.mkv"
            storage_file.write_bytes(b"storage")
            zip_file = workspace / ".tmp-download-zips" / "archive.zip"
            zip_file.parent.mkdir(parents=True)
            zip_file.write_bytes(b"zipbytes")
            links = PublicDownloadLinks(root / "links.db", workspace)

            storage_link = links.create(
                storage_file,
                public_base_url="https://worker.example.test",
                job_id="storage-job-1",
                provider="telegram",
            )
            zip_link = links.create(
                zip_file,
                public_base_url="https://worker.example.test",
                job_id="download-job-1",
                provider="download_zip",
                ttl_seconds=3600,
            )

            permanent = links.active_links(exclude_providers={"download_zip"})
            self.assertEqual([item["id"] for item in permanent], [storage_link["id"]])

            zips = links.active_links(providers={"download_zip"})
            self.assertEqual([item["id"] for item in zips], [zip_link["id"]])

            # Reject cross-job / cross-provider revocation
            denied_storage = links.revoke(
                storage_link["id"],
                expected_job_id="download-job-1",
                expected_provider="download_zip",
            )
            self.assertEqual(denied_storage, {"revoked": False, "cleanup_status": "not_found"})
            self.assertTrue(storage_file.exists())

            denied_wrong_job = links.revoke(
                zip_link["id"],
                expected_job_id="other-job",
                expected_provider="download_zip",
            )
            self.assertEqual(denied_wrong_job, {"revoked": False, "cleanup_status": "not_found"})
            self.assertTrue(zip_file.exists())

            allowed = links.revoke(
                zip_link["id"],
                expected_job_id="download-job-1",
                expected_provider="download_zip",
            )
            self.assertEqual(allowed, {"revoked": True, "cleanup_status": "deleted"})
            self.assertFalse(zip_file.exists())
            self.assertTrue(storage_file.exists())

    def test_startup_purges_expired_ttl_links_and_rearms_remaining_timers(self):
        import sqlite3
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = root / "workspace"
            workspace.mkdir()
            db_path = root / "links.db"
            expired_zip = workspace / ".tmp-download-zips" / "expired.zip"
            expired_zip.parent.mkdir(parents=True)
            expired_zip.write_bytes(b"old")
            fresh_zip = workspace / ".tmp-download-zips" / "fresh.zip"
            fresh_zip.write_bytes(b"fresh")

            links = PublicDownloadLinks(db_path, workspace)
            expired_link = links.create(
                expired_zip,
                public_base_url="https://worker.example.test",
                job_id="job-expired",
                provider="download_zip",
                ttl_seconds=3600,
            )
            fresh_link = links.create(
                fresh_zip,
                public_base_url="https://worker.example.test",
                job_id="job-fresh",
                provider="download_zip",
                ttl_seconds=3600,
            )
            past_iso = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "UPDATE public_download_links SET expires_at=? WHERE id=?",
                    (past_iso, expired_link["id"]),
                )

            # Simulate worker restart by instantiating a fresh PublicDownloadLinks
            restarted = PublicDownloadLinks(db_path, workspace)
            try:
                self.assertFalse(expired_zip.exists())
                self.assertTrue(fresh_zip.exists())
                self.assertIsNone(restarted.public_file(expired_link["token"]))
                self.assertIsNotNone(restarted.public_file(fresh_link["token"]))
                remaining = restarted.active_links(providers={"download_zip"})
                self.assertEqual([item["id"] for item in remaining], [fresh_link["id"]])
            finally:
                if getattr(links, "_expiry_timer", None) is not None:
                    links._expiry_timer.cancel()
                if getattr(restarted, "_expiry_timer", None) is not None:
                    restarted._expiry_timer.cancel()

    def test_worker_executor_archive_link_lifecycle_safety_and_routes(self):
        import io
        import json
        import threading
        import zipfile
        from types import SimpleNamespace
        from tme3bot.worker.executor import WorkerJobExecutor

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            workspace = (root / "workspace").resolve()
            workspace.mkdir()
            outside = root / "outside-secret.txt"
            outside.write_text("TOP_SECRET", encoding="utf-8")

            done_dir = workspace / "_done"
            done_dir.mkdir()
            (done_dir / "My Album_3552.json").write_text(
                json.dumps({"tme3bot": {"label": "My Album"}}),
                encoding="utf-8",
            )
            # BatchDownloadService stores folders under slugify_label(stem)
            labeled_dir = workspace / "berlabel" / "my-album_3552"
            labeled_dir.mkdir(parents=True)
            (labeled_dir / "clip.mp4").write_bytes(b"video-bytes")
            (labeled_dir / "sub").mkdir()
            (labeled_dir / "sub" / "pic.jpg").write_bytes(b"pic-bytes")
            # Symlink inside labeled_dir pointing outside workspace must be skipped
            (labeled_dir / "leak.txt").symlink_to(outside)

            plain_dir = workspace / "biasa" / "tanpa_label-1"
            plain_dir.mkdir(parents=True)
            (plain_dir / "a.txt").write_bytes(b"plain")

            # Storage permanent link in same DB must never be leaked or deleted
            registry = PublicDownloadLinks((root / "links.db").resolve(), workspace)
            storage_file = workspace / "storage-keep.bin"
            storage_file.write_bytes(b"keep-me")
            storage_link = registry.create(
                storage_file,
                public_base_url="https://worker.example.test",
                job_id="storage-job-99",
                provider="telegram",
            )

            executor = object.__new__(WorkerJobExecutor)
            executor.config = SimpleNamespace(
                download_root=workspace,
                utility_workspace_root=workspace,
                export_done_dir=done_dir,
            )
            executor.profile_manager = None
            executor.public_download_links = registry
            executor._archive_link_lock = threading.RLock()
            executor.runtime_settings = SimpleNamespace(
                worker_token_matches=lambda tok: tok == "worker-secret"
            )

            app = create_worker_app(
                WorkerContext(
                    type("Config", (), {"worker_api_token": "worker-secret"})(),
                    executor,
                )
            )
            headers = {"Authorization": "Bearer worker-secret"}
            try:
                with TestClient(app) as client:
                    # Storage links listing must exclude download_zip links later too
                    created_resp = client.post(
                        "/internal/v1/downloads/archive-link",
                        headers=headers,
                        json={
                            "job_id": "dl-job-12345",
                            "artifact_key": "My Album_3552.json",
                            "public_base_url": "https://worker.example.test",
                        },
                    )
                    self.assertEqual(created_resp.status_code, 200, created_resp.text)
                    data = created_resp.json()
                    self.assertTrue(data["available"])
                    self.assertEqual(data["file_count"], 2)
                    self.assertEqual(data["folder_name"], "my-album_3552")
                    link = data["link"]
                    self.assertTrue(
                        link["url"].startswith("https://worker.example.test/public/download/"),
                        link["url"],
                    )
                    token = link["url"].split("/public/download/")[-1]

                    # Verify ZIP is downloadable via public /public/download/{token} without symlink leak
                    zip_resp = client.get(f"/public/download/{token}")
                    self.assertEqual(zip_resp.status_code, 200)
                    with zipfile.ZipFile(io.BytesIO(zip_resp.content)) as zf:
                        names = sorted(zf.namelist())
                        self.assertEqual(names, ["clip.mp4", "sub/pic.jpg"])
                        self.assertEqual(zf.read("clip.mp4"), b"video-bytes")

                    # Check plain folder resolves via slugify_label
                    plain_status = client.get(
                        "/internal/v1/downloads/archive-link",
                        headers=headers,
                        params={"job_id": "dl-plain-1", "artifact_key": "Tanpa Label_1.json"},
                    )
                    self.assertEqual(plain_status.status_code, 200)
                    self.assertFalse(plain_status.json()["available"])

                    plain_status2 = client.get(
                        "/internal/v1/downloads/archive-link",
                        headers=headers,
                        params={"job_id": "dl-plain-2", "artifact_key": "Tanpa_Label-1.json"},
                    )
                    self.assertEqual(plain_status2.status_code, 200)
                    self.assertTrue(plain_status2.json()["available"])

                    # Storage download-links listing must exclude download_zip
                    storage_list = client.get("/internal/v1/storage/download-links", headers=headers)
                    self.assertEqual(storage_list.status_code, 200)
                    self.assertEqual([item["id"] for item in storage_list.json()["items"]], [storage_link["id"]])

                    # DELETE archive-link cannot revoke storage_link or wrong job_id
                    denied_storage = client.delete(
                        f"/internal/v1/downloads/archive-link/{storage_link['id']}",
                        headers=headers,
                        params={"job_id": "dl-job-12345"},
                    )
                    self.assertEqual(denied_storage.status_code, 404)
                    self.assertTrue(storage_file.exists())

                    denied_job = client.delete(
                        f"/internal/v1/downloads/archive-link/{link['id']}",
                        headers=headers,
                        params={"job_id": "wrong-job"},
                    )
                    self.assertEqual(denied_job.status_code, 404)

                    # Legitimate DELETE revokes ZIP and removes temp file
                    deleted = client.delete(
                        f"/internal/v1/downloads/archive-link/{link['id']}",
                        headers=headers,
                        params={"job_id": "dl-job-12345"},
                    )
                    self.assertEqual(deleted.status_code, 200, deleted.text)
                    self.assertTrue(deleted.json()["revoked"])
                    self.assertEqual(client.get(f"/public/download/{token}").status_code, 404)
                    self.assertTrue(storage_file.exists())

                    # Missing artifact folder -> 404 DOWNLOAD_ARCHIVE_UNAVAILABLE; non-HTTPS -> 422
                    missing_resp = client.post(
                        "/internal/v1/downloads/archive-link",
                        headers=headers,
                        json={
                            "job_id": "dl-missing",
                            "artifact_key": "missing.json",
                            "public_base_url": "https://worker.example.test",
                        },
                    )
                    self.assertEqual(missing_resp.status_code, 404)
                    self.assertEqual(missing_resp.json()["error"]["code"], "DOWNLOAD_ARCHIVE_UNAVAILABLE")

                    bad_origin_resp = client.post(
                        "/internal/v1/downloads/archive-link",
                        headers=headers,
                        json={
                            "job_id": "dl-bad-url",
                            "artifact_key": "My Album_3552.json",
                            "public_base_url": "http://worker.example.test",
                        },
                    )
                    self.assertEqual(bad_origin_resp.status_code, 422)
            finally:
                if getattr(registry, "_expiry_timer", None) is not None:
                    registry._expiry_timer.cancel()


if __name__ == "__main__":
    unittest.main()
