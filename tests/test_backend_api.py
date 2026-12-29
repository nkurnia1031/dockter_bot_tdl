import hashlib
import asyncio
import tempfile
import unittest
import base64
import json
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from fastapi import Request
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tme3bot.api.backend import BackendContext, create_backend_app, job_dict
from tme3bot.api.routes.pikpak import _dispatch_worker_pikpak
from tme3bot.api.worker import WorkerContext, create_worker_app
from tme3bot.backend_runtime_settings import BackendRuntimeSettings
from tme3bot.application.control_plane import ControlPlane
from tme3bot.application.operations import OperationsService, PreparedOperation
from tme3bot.application.runtime_readiness import RuntimeReadinessGate
from tme3bot.application.worker_health import WorkerHealthMonitor
from tme3bot.application.worker_restart import WorkerRestartCoordinator
from tme3bot.domain.models import Actor, DomainError, Job, JobEvent, JobStatus
from tme3bot.export_catalog import ExportArtifactCatalog
from tme3bot.infrastructure.auth import BotAuthService, SqliteAuthRepository
from tme3bot.infrastructure.activity_journal import ActivityJournalStore
from tme3bot.infrastructure.database_compaction import DatabaseCompactionService
from tme3bot.infrastructure.decrypt_history_store import SqliteDecryptHistoryStore
from tme3bot.infrastructure.pikpak_store import SqlitePikpakAccountStore
from tme3bot.infrastructure.terabox_store import SqliteTeraBoxSessionStore
from tme3bot.pikpak import PikpakAccountService, PikpakClient
from tme3bot.terabox import TeraBoxShareService, TeraBoxUpstreamError
from tests.test_terabox_share import FakeTeraBoxApi
from tests.pikpak_fake import FakePikpakServer, make_jwt
from tme3bot.infrastructure.device_auth import DeviceAuthService, challenge_payload
from tme3bot.infrastructure.job_store import SqliteJobRepository
from tme3bot.infrastructure.http_client import JsonHttpError, WorkerHttpDispatcher
from tme3bot.infrastructure.local_profile_catalog import LocalProfileCatalog
from tme3bot.infrastructure.profile_scan_store import ProfileScanOperationStore
from tme3bot.infrastructure.operation_store import SqliteOperationStore
from tme3bot.infrastructure.runtime_readiness_store import RuntimeReadinessStore
from tme3bot.infrastructure.worker_restart_store import SqliteWorkerRestartStore
from tme3bot.infrastructure.settings_store import SqliteSettingsStore
from tme3bot.infrastructure.tdl_access_store import SqliteTdlAccessStore
from tme3bot.profile_provisioning import ProfileProvisioningStore, build_profile_bundle
from tme3bot.profile_distribution_store import ProfileDistributionStore
from tme3bot.profile_registry import ProfileRegistry
from tme3bot.profiles import ProfileManager
from tme3bot.storage_catalog import StorageCatalog
from tme3bot.storage_links import sign_storage_item
from tme3bot.utility import UtilityFolderStore, UtilitySettingsStore
from tme3bot.worker.aria2_cookie_relay import Aria2CookieRelayServer
from tme3bot.worker.aria2_runtime import Aria2Runtime
from tme3bot.worker.supervisor_auth import derive_supervisor_token


class FakeProfiles:
    def __init__(self):
        self.route = "local"

    def profile_for_user(self, user_id):
        return "default" if int(user_id) in {42, 43} else None

    def worker_route(self, profile):
        return self.route

    def set_worker_route(self, profile, route):
        self.route = route
        return route

    def download_mode(self, profile):
        return "shared"

    def list_profiles(self):
        return ["default", "archive"]


class JobDictionaryTests(unittest.TestCase):
    def test_public_job_payload_hides_worker_only_reconciliation_marker(self):
        job = Job(
            id="reconcile-job", kind="storage_reconcile", profile="default",
            actor_user_id=42, worker="remote-1", status=JobStatus.QUEUED,
            payload={
                "source_job_id": "upload-job",
                "provider": "telegram",
                "_storage_reconcile_final_for_source": True,
            },
        )

        public = job_dict(job)

        self.assertEqual(public["payload"]["provider"], "telegram")
        self.assertNotIn("_storage_reconcile_final_for_source", public["payload"])

    def test_public_storage_results_hide_worker_file_identity(self):
        job = Job(
            id="move-job", kind="storage_upload", profile="default", actor_user_id=42,
            worker="local", status=JobStatus.SUCCEEDED, payload={"provider": "telegram"},
            result={"value": {"items": [{
                "path": "file.bin", "status": "succeeded",
                "source_identity": {"device": 10, "inode": 20, "size": 30, "mtime_ns": 40},
            }]}},
        )
        public = job_dict(job)
        self.assertEqual(public["result"]["value"]["items"][0]["path"], "file.bin")
        self.assertNotIn("source_identity", str(public))

    def test_storage_retryable_requires_a_terminal_job_and_safe_file(self):
        base = {
            "id": "storage-job",
            "kind": "storage_upload",
            "profile": "default",
            "actor_user_id": 42,
            "worker": "local",
            "payload": {},
            "result": {
                "value": {
                    "items": [
                        {"status": "failed", "retryable": True},
                        {"status": "needs_reconciliation", "retryable": False},
                    ]
                }
            },
        }

        active = Job(status=JobStatus.RUNNING, **base)
        terminal = Job(status=JobStatus.FAILED, **base)
        cancelled = Job(status=JobStatus.CANCELLED, **base)
        ambiguous_only = Job(
            status=JobStatus.FAILED,
            **{
                **base,
                "result": {
                    "value": {
                        "items": [
                            {"status": "needs_reconciliation", "retryable": False}
                        ]
                    }
                },
            },
        )

        self.assertFalse(job_dict(active)["retryable"])
        self.assertTrue(job_dict(terminal)["retryable"])
        self.assertTrue(job_dict(cancelled)["retryable"])
        self.assertFalse(job_dict(ambiguous_only)["retryable"])

    def test_retryable_flags_for_tts_transfer_pikpak_and_safelink(self):
        common = {
            "profile": "default",
            "actor_user_id": 42,
            "worker": "local",
            "result": {},
        }
        tts_failed = Job(id="tts-1", kind="tts", status=JobStatus.FAILED, payload={}, **common)
        tts_ok = Job(id="tts-2", kind="tts", status=JobStatus.SUCCEEDED, payload={}, **common)
        transfer_cancel = Job(id="tr-1", kind="storage_transfer", status=JobStatus.CANCELLED, payload={}, **common)
        safelink_fail = Job(id="sl-1", kind="safelink_resolve", status=JobStatus.FAILED, payload={}, **common)
        tb_retry = Job(
            id="tb-1",
            kind="pikpak_download",
            status=JobStatus.FAILED,
            payload={"provider": "terabox", "share_id": "1demo", "selections": [{"fs_id": "1"}]},
            **common,
        )
        pp_no_retry = Job(
            id="pp-1",
            kind="pikpak_download",
            status=JobStatus.FAILED,
            payload={"provider": "pikpak", "share_id": "1demo", "selections": [{"fs_id": "1"}]},
            **common,
        )

        self.assertTrue(job_dict(tts_failed)["retryable"])
        self.assertFalse(job_dict(tts_ok)["retryable"])
        self.assertTrue(job_dict(transfer_cancel)["retryable"])
        self.assertTrue(job_dict(safelink_fail)["retryable"])
        self.assertTrue(job_dict(tb_retry)["retryable"])
        self.assertFalse(job_dict(pp_no_retry)["retryable"])


class FakeDispatcher:
    def __init__(self):
        self.commands = []
        self.durable_commands = []
        self.progress_snapshot_calls = []
        self.progress_snapshots = {}
        self.progress_snapshot_errors = {}
        self.storage_available = True
        self.tts_ready = False
        self.tts_health_result = {
            "helpers_ready": False,
            "available_profiles": ["default"],
            "helpers": [
                {"slot": slot, "status": "tor_unreachable", "bootstrap_percent": None, "checked_at": "now"}
                for slot in range(1, 4)
            ],
        }
        self.tts_health_calls = []
        self.aria2_health_calls = []
        self.aria2_rpc_calls = []
        self.aria2_asset_calls = []
        self.aria2_links_calls = []
        self.aria2_health_result = {
            "ready": True,
            "reason_code": "",
            "engine": {"ready": True, "version": "1.36.0"},
            "hook": {
                "ready": True, "script_present": True, "configured": True,
                "run_count": 2, "last_run_at": "2026-11-09T10:00:00Z",
                "last_result": "retry-resumed",
            },
        }
        self.aria2_recovery_settings_calls = []
        self.aria2_recovery_settings_value = {"speed_threshold_bytes_per_second": 100000}
        self.tts_recoveries = []
        self.storage_fingerprint_overrides = {}
        self.rclone_browse_calls = []
        self.rclone_summary_calls = []
        self.rclone_mutation_calls = []
        self.rclone_trash_calls = []
        self.public_download_link_calls = []
        self.public_download_links_result = {"items": []}
        self.public_download_link_revocations = []
        self.download_archive_link_status_calls = []
        self.download_archive_link_create_calls = []
        self.download_archive_link_revocations = []
        self.download_archive_link_status_result = {
            "available": True,
            "file_count": 1,
            "folder_name": "folder-a",
            "link": None,
        }
        self.download_archive_link_create_result = None
        self.download_archive_link_error = None
        self.profile_tdl_diagnostic_calls = []
        self.profile_readiness_canary_calls = []
        self.profile_readiness_canary_scopes = []
        self.profile_readiness_canaries = {}
        self.profile_readiness_canary_messages = []
        self.profile_tdl_diagnostic_result = {
            "worker": "local",
            "profile": "default",
            "checked_at": "2026-10-11T06:46:22+00:00",
            "ready": True,
            "identity_match": True,
            "reason_codes": [],
            "sessions": [
                {"name": name, "ready": True, "code": "OK", "identity_matches_metadata": True}
                for name in ("root", "user1")
            ],
        }
        self.quick_scan = {"local": {"worker": "local", "items": []}}
        self.quick_verifications = []
        self.quick_deletions = []
        self.fast_worker_checks = []
        self.gateway_origin_updates = []
        self.runtime_settings = {
            "storage_profile": "storage",
            "storage_profile_available": True,
            "available_storage_profiles": ["storage", "archive"],
            "worker_api_token_configured": True,
            "tts_helper_urls": ["http://tts-1:5000", "http://tts-2:5000", "http://tts-3:5000"],
            "tts_tor_control_hosts": ["tor-1", "tor-2", "tor-3"],
            "tts_tor_control_ports": [9051, 9051, 9051],
            "tts_part_retries": 4,
            "tts_retry_base_seconds": 2.0,
            "tts_newnym_after_retries": 3,
        }

    def dispatch(self, worker, payload):
        self.commands.append((worker, payload))
        return {"position": 1}

    def update_gateway_origin(self, worker, origin):
        self.gateway_origin_updates.append((worker, origin))
        return {"origin": origin, "applied": True}

    def job_progress_snapshots(self, worker, job_ids):
        selected = [str(job_id) for job_id in job_ids]
        self.progress_snapshot_calls.append((worker, selected))
        error = self.progress_snapshot_errors.get(worker)
        if error is not None:
            raise error
        snapshots = self.progress_snapshots.get(worker, {})
        return [dict(snapshots[job_id]) for job_id in selected if job_id in snapshots]

    def rclone_storage_remotes(self, worker):
        self.rclone_remotes_calls = getattr(self, "rclone_remotes_calls", [])
        self.rclone_remotes_calls.append(worker)
        return {
            "items": [
                {"name": "googledrive", "type": "drive"},
                {"name": "pikpak", "type": "webdav"},
                {"name": "drive", "type": "drive"},
            ]
        }

    def rclone_storage_browse(self, worker, destination, **kwargs):
        self.rclone_browse_calls.append((worker, destination, kwargs))
        return {"path": kwargs.get("path", ""), "breadcrumbs": [], "items": [],
                "total": 0, "limit": kwargs.get("limit", 100), "offset": kwargs.get("offset", 0)}

    def rclone_storage_folder_summaries(self, worker, destination, *, path=""):
        self.rclone_summary_calls.append((worker, destination, path))
        return {"path": path, "summaries": []}

    def rclone_storage_mutate(self, worker, destination, *, action, path, name):
        self.rclone_mutation_calls.append((worker, destination, action, path, name))
        result_path = "/".join(part for part in (path, name) if part)
        return {"action": action, "path": result_path}

    def rclone_storage_trash(self, worker, destination, *, limit=100, offset=0):
        self.rclone_trash_calls.append((worker, destination, limit, offset))
        return {"supported": True, "items": [], "total": 0, "limit": limit, "offset": offset}

    def public_download_links(self, worker):
        self.public_download_link_calls.append(worker)
        return dict(self.public_download_links_result)

    def revoke_public_download_link(self, worker, link_id):
        self.public_download_link_revocations.append((worker, link_id))
        return {"revoked": True, "cleanup_status": "deleted"}

    def download_archive_link_status(self, worker, job_id, artifact_key, *, profile=""):
        self.download_archive_link_status_calls.append((worker, job_id, artifact_key, profile))
        if self.download_archive_link_error is not None:
            raise self.download_archive_link_error
        return dict(self.download_archive_link_status_result)

    def create_download_archive_link(
        self, worker, job_id, artifact_key, public_base_url="", *, profile=""
    ):
        self.download_archive_link_create_calls.append(
            (worker, job_id, artifact_key, public_base_url, profile)
        )
        if self.download_archive_link_error is not None:
            raise self.download_archive_link_error
        if self.download_archive_link_create_result is not None:
            return dict(self.download_archive_link_create_result)
        base = (public_base_url or "https://worker.example.test").rstrip("/")
        return {
            "available": True,
            "file_count": 2,
            "folder_name": "folder-a",
            "link": {
                "id": "11111111-1111-1111-1111-111111111111",
                "file_name": "folder-a_deadbeef.zip",
                "url": f"{base}/public/download/{'b' * 43}",
                "created_at": "2026-12-13T00:00:00Z",
                "expires_at": "2026-12-13T01:00:00Z",
            },
        }

    def revoke_download_archive_link(self, worker, job_id, link_id):
        self.download_archive_link_revocations.append((worker, job_id, link_id))
        if self.download_archive_link_error is not None:
            raise self.download_archive_link_error
        return {"revoked": True, "cleanup_status": "deleted"}

    def dispatch_command(self, worker, envelope):
        self.durable_commands.append(envelope)
        job = envelope["job"]
        self.dispatch(worker, {
            "job_id": envelope["job_id"],
            "attempt": envelope["attempt"],
            "kind": job["kind"],
            "profile": job["profile"],
            "actor_user_id": job["actor_user_id"],
            "worker": job["worker"],
            "payload": job["payload"],
            "execution": envelope["execution_plan"],
            "event_sequence_start": envelope["event_sequence_start"],
        })
        return {"accepted": True}

    def capabilities(self, worker):
        del worker
        health = dict(self.tts_health_result)
        if self.tts_ready:
            health["helpers_ready"] = True
            health["helpers"] = [
                {"slot": slot, "status": "ready", "bootstrap_percent": 100, "checked_at": "now"}
                for slot in range(1, 4)
            ]
        # Profile sessions are independent of addon readiness. TTS capability
        # still follows helper health, while Storage and other TDL jobs can
        # use the same local session inventory without a TTS helper.
        profiles = list(health.get("available_profiles") or [])
        storage_fingerprints = {
            profile: self.storage_fingerprint_overrides.get(
                profile,
                hashlib.sha256(f"upload-session:{profile}".encode("utf-8")).hexdigest(),
            )
            for profile in profiles
        }
        return {
            "tts": self.tts_ready,
            "capabilities": ["tts"] if self.tts_ready else [],
            "tts_profiles": profiles if self.tts_ready else [],
            "profiles": profiles,
            "export_profiles": profiles,
            "available_storage_profiles": profiles,
            "storage_upload_fingerprints": storage_fingerprints,
            "tts_health": health,
        }

    def tts_health(self, worker):
        self.tts_health_calls.append(worker)
        return dict(self.tts_health_result)

    def aria2_health(self, worker):
        self.aria2_health_calls.append(worker)
        return dict(self.aria2_health_result)

    def aria2_recovery_settings(self, worker):
        self.aria2_recovery_settings_calls.append((worker, "get"))
        return dict(self.aria2_recovery_settings_value)

    def update_aria2_recovery_settings(self, worker, payload):
        self.aria2_recovery_settings_calls.append((worker, dict(payload)))
        self.aria2_recovery_settings_value = dict(payload)
        return dict(payload)

    def aria2_rpc(self, worker, payload):
        self.aria2_rpc_calls.append((worker, dict(payload)))
        return {"jsonrpc": "2.0", "id": payload.get("id"), "result": "gid-123"}

    def aria2_links_preview(self, worker, payload):
        self.aria2_links_calls.append(("preview", worker, dict(payload)))
        return {"items": [{"source_index": 0, "kind": "album", "title": "Album", "files": [{"item_id": "one", "file_name": "one.bin", "thumbnail_url": ""}], "error": ""}]}

    def aria2_links_enqueue(self, worker, payload):
        self.aria2_links_calls.append(("enqueue", worker, dict(payload)))
        return {"items": [{"gid": "0000000000000001", "file_name": "one.bin", "status": "queued", "route": "tor"}]}

    def aria2_links_tasks(self, worker):
        self.aria2_links_calls.append(("tasks", worker))
        return {"items": []}

    def aria2_link_task_control(self, worker, gid, action, payload):
        self.aria2_links_calls.append((action, worker, gid, dict(payload)))
        return {"gid": gid, "route": payload.get("route", "tor"), "status": "paused"}

    def aria2_pikpak_enqueue(self, worker, payload):
        self.aria2_links_calls.append(("pikpak_enqueue", worker, dict(payload)))
        return {
            "items": [
                {
                    "task_key": "pk-1",
                    "gid": "0000000000000009",
                    "file_name": item["file_name"],
                    "relative_dir": item.get("relative_dir", ""),
                    "status": "active",
                }
                for item in payload.get("items") or []
            ]
        }

    def aria2_pikpak_tasks(self, worker):
        self.aria2_links_calls.append(("pikpak_tasks", worker))
        return {"items": [{"task_key": "pk-1", "gid": "0000000000000009", "file_name": "Clip.mp4", "status": "active"}]}

    def aria2_pikpak_task_control(self, worker, task_key, action):
        self.aria2_links_calls.append(("pikpak_" + action, worker, task_key))
        return {"item": {"task_key": task_key, "status": "paused" if action == "pause" else "cancelled"}}

    def aria2_ui_asset(self, worker, asset_path):
        self.aria2_asset_calls.append((worker, asset_path))
        return b"<html><head></head><body>AriaNg</body></html>", "text/html; charset=utf-8"

    def recover_tts_helper(self, worker, slot):
        self.tts_recoveries.append((worker, slot))
        return {"accepted": True, "status": "restarting"}

    def profile_tdl_diagnostics(self, worker, profile):
        self.profile_tdl_diagnostic_calls.append((worker, profile))
        return {
            **self.profile_tdl_diagnostic_result,
            "sessions": [dict(item) for item in self.profile_tdl_diagnostic_result["sessions"]],
        }

    def start_profile_readiness_canary(
        self, worker, profile, storage_target, tts_target, checks=None
    ):
        from uuid import uuid4

        self.profile_readiness_canary_calls.append((worker, profile, storage_target, tts_target))
        self.profile_readiness_canary_scopes.append(tuple(checks or ("full",)))
        operation = {
            "id": str(uuid4()),
            "profile": profile,
            "status": "succeeded",
            "phase": "complete",
            "checks": {
                name: {"ready": True, "reason_code": ""}
                for name in ("export", "download", "upload", "storage", "tts")
            },
            "messages": list(self.profile_readiness_canary_messages),
            "session_fingerprint": "",
            "upload_session_fingerprint": "",
            "error_code": "",
        }
        self.profile_readiness_canaries[operation["id"]] = operation
        return dict(operation)

    def profile_readiness_canary(self, _worker, operation_id):
        operation = self.profile_readiness_canaries.get(operation_id)
        return dict(operation) if operation else None

    def worker_settings(self, worker):
        return dict(self.runtime_settings)

    def update_worker_settings(self, worker, payload):
        selected = payload.get("storage_profile")
        if selected and selected not in self.runtime_settings["available_storage_profiles"]:
            from tme3bot.infrastructure.http_client import JsonHttpError

            raise JsonHttpError(
                409,
                "Profil Storage belum tersedia.",
                {"error": {"code": "STORAGE_PROFILE_UNAVAILABLE", "message": "Profil Storage belum tersedia."}},
            )
        if selected:
            self.runtime_settings["storage_profile"] = selected
        if payload.get("worker_api_token"):
            self.runtime_settings["worker_api_token_configured"] = True
        return dict(self.runtime_settings)

    def cancel(self, worker, job_id):
        return True

    def job_log(self, worker, job_id):
        return {
            "log": {
                "lines": [f"{worker}:{job_id}:active"],
                "line_count": 1,
                "truncated": False,
            }
        }

    def check_worker(self, worker):
        return {
            "healthy": True,
            "profiles": ["default", "archive"],
            "storage_profile": "storage",
            "storage_profile_available": self.storage_available,
            "workspace": True,
        }

    def check_worker_fast(self, worker):
        self.fast_worker_checks.append(worker)
        return {"healthy": True}

    def quickmode_scan(self, worker):
        return self.quick_scan.get(worker, {"worker": worker, "items": []})

    def quickmode_verify(self, worker, stage_job_id, expected_phase="uploading"):
        self.quick_verifications.append((worker, stage_job_id, expected_phase))
        return {
            "stage_job_id": stage_job_id,
            "status": "verified",
            "channel_expected": 3,
            "channel_found": 3,
            "drive_expected": 2,
            "drive_found": 2,
            "staging_cleaned": True,
        }

    def quickmode_delete(self, worker, stage_job_id):
        self.quick_deletions.append((worker, stage_job_id))
        return {"stage_job_id": stage_job_id, "deleted": True}


class FakeWorkers:
    def __init__(self):
        self.values = {"local": {"url": "http://worker", "token": "secret", "enabled": True}}

    def list(self):
        return dict(self.values)

    def resolve_name(self, name):
        return name

    def record_gateway_origin_update(self, name, update):
        if name not in self.values:
            return False
        self.values[name]["gateway_origin_update"] = dict(update)
        return True

    def names(self):
        return sorted(self.values)

    def get(self, name):
        return self.values.get(name)

    def upsert(self, name, url, token, enabled=None, public_url=None):
        current = self.values.get(name, {})
        self.values[name] = {
            "url": url,
            "token": token,
            "enabled": current.get("enabled", True) if enabled is None else bool(enabled),
            "public_url": (
                current.get("public_url", "") if public_url is None else public_url
            ),
        }
        return name

    def set_enabled(self, name, enabled):
        if name not in self.values:
            return False
        self.values[name]["enabled"] = bool(enabled)
        return True

    def remove(self, name):
        return self.values.pop(name, None) is not None


class FakeTelegramBot:
    def __init__(self):
        self.copy_calls = []
        self.chat_lookups = []
        self.delete_calls = []
        self.delete_error = False

    def get_chat(self, chat_id):
        self.chat_lookups.append(chat_id)
        return type("Chat", (), {"id": -100987654321, "username": "backupchannel", "title": "Backup"})()

    def copy_message(self, **values):
        self.copy_calls.append(values)
        return type("CopiedMessage", (), {"message_id": 777})()

    def delete_message(self, **values):
        self.delete_calls.append(values)
        if self.delete_error:
            raise RuntimeError("Bot API deletion denied")
        return True


class FakeProfileProvisioner:
    def __init__(self):
        self.uploaded = None
        self.login = None
        self.delete_vault_call = None
        self.store = FakeDiagnosticStore()

    def profiles(self, actor_user_id=None):
        del actor_user_id
        return [{"name": "default", "active": True, "status": "legacy", "vault": False, "workers": []}]

    def upload(self, name, worker, data, actor_user_id, *, local_only=False):
        self.uploaded = (name, worker, data, actor_user_id, local_only)
        return "operation-upload"

    def start_login(self, name, worker, method, phone, actor_user_id, *, local_only=False):
        self.login = (name, worker, method, phone, actor_user_id, local_only)
        return "operation-login"

    def operation(self, operation_id, actor_user_id):
        if operation_id == "operation-upload" and self.uploaded and actor_user_id == self.uploaded[3]:
            return {
                "id": operation_id,
                "profile": self.uploaded[0],
                "status": "distributing" if self.uploaded[4] else "active",
                "workers": [],
            }
        if operation_id != "operation-login" or actor_user_id != 42:
            raise KeyError(operation_id)
        return {"id": operation_id, "profile": "novel", "status": "authenticating", "login": {"step": "qr", "qr_text": "qr-payload"}, "workers": []}

    def login_input(self, operation_id, actor_user_id, field, value):
        self.login_input_call = (operation_id, actor_user_id, field, value)
        return {"status": "waiting_input", "step": "password"}

    def diagnose_adoption(self, profile, worker, actor_user_id):
        self.store.append_diagnostic_log(
            category="profile_export",
            actor_user_id=actor_user_id,
            profile=profile,
            worker=worker,
            event_type="source_check",
            code="PROFILE_SOURCE_READY",
            details={"ready": True},
        )
        return {
            "profile": profile,
            "worker": worker,
            "ready": True,
            "reason_codes": [],
            "checks": [{"name": "root_session", "ready": True, "code": "PROFILE_ROOT_SESSION_READY"}],
            "logs_url": "/api/v1/diagnostics/profile-exports/logs?limit=100",
        }

    def retry(self, operation_id, actor_user_id, source_worker=None):
        self.retry_call = (operation_id, actor_user_id, source_worker)
        return None

    def cancel(self, operation_id, actor_user_id):
        return {"cancelled": True}

    def adopt(self, profile, worker, actor_user_id):
        self.adopt_call = (profile, worker, actor_user_id)
        return "operation-adopt"

    def delete_vault_bundle(self, profile, actor_user_id):
        self.delete_vault_call = (profile, actor_user_id)
        return {"deleted": True, "profile": profile, "local_copies_unchanged": True}


class FakeDiagnosticStore:
    def __init__(self):
        self.logs = []

    def append_diagnostic_log(self, **values):
        self.logs.append(dict(values))

    def diagnostic_logs(self, actor_user_id, category, limit=100):
        return [
            {"worker": item.get("worker"), "code": item.get("code"), "details": item.get("details") or {}}
            for item in self.logs
            if item.get("actor_user_id") == actor_user_id and item.get("category") == category
        ][:limit]

    def provisioning_logs(self, operation_id, actor_user_id, limit=500):
        del operation_id, actor_user_id, limit
        return []


class BackendApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        (root / "workspace").mkdir()
        db = root / "app.db"
        self.profiles = FakeProfiles()
        self.profiles.profile_registry = ProfileRegistry(root / "profiles.json", "default")
        self.dispatcher = FakeDispatcher()
        self.jobs = SqliteJobRepository(db)
        self.catalog = StorageCatalog(db)
        self.export_catalog = ExportArtifactCatalog(db)
        self.workers = FakeWorkers()
        self.local_profile_catalog = LocalProfileCatalog(root / "local-profile-catalog.json")
        self.profile_scan_store = ProfileScanOperationStore(db)
        self.runtime_readiness_store = RuntimeReadinessStore(
            root / "runtime-readiness.json"
        )
        self.activity_journal = ActivityJournalStore(db)
        self.operation_service = OperationsService(
            SqliteOperationStore(self.jobs), activity_journal=self.activity_journal
        )
        self.bot = FakeTelegramBot()
        self.control = ControlPlane(
            self.jobs,
            self.dispatcher,
            self.profiles,
            storage_catalog=self.catalog,
            export_catalog=self.export_catalog,
            worker_registry=self.workers,
        )
        self.auth = BotAuthService(
            SqliteAuthRepository(db),
            self.control.actor,
            "a" * 48,
            "my_bot",
        )
        self.auth_repository = self.auth.repository
        config = type(
            "Config",
            (),
            {
                "frontend_service_token": "frontend",
                "auth_jwt_secret": "a" * 48,
                "bot_username": "my_bot",
                "backend_internal_token": "internal",
                "management_api_token": "management",
                "storage_channel": "123",
                "storage_channel_id": -100123,
                "backup_enabled": True,
                "backup_schedule": "03:00",
                "backup_timezone": "Asia/Jakarta",
                "backup_retention": 7,
                "backup_volume_size": "45m",
                "backup_channel": "456",
                "backup_channel_ref": "-100456",
                "backup_channel_id": -100456,
                "backup_channel_username": "456",
                "storage_trash_retention_days": 30,
                "job_stall_timeout_seconds": 600,
                "job_cancel_grace_seconds": 30,
                "bot_token": "123456:abcdefghijklmnopqrstuvwxyzABCDE12345",
                "telegram_tts_chat_id": "123456789",
                "web_cookie_secret": "w" * 48,
                "web_cookie_secure": False,
                "web_public_origin": "",
                "safelink_resolver_enabled": True,
            },
        )()
        runtime_settings = BackendRuntimeSettings(
            root / "runtime-settings.json",
            {
                "backup_enabled": True,
                "backup_schedule": "03:00",
                "backup_timezone": "Asia/Jakarta",
                "backup_retention": 7,
                "backup_volume_size": "45m",
                "backup_channel": "456",
                "backup_channel_id": -100456,
                "storage_trash_retention_days": 30,
                "job_stall_timeout_seconds": 600,
                "job_cancel_grace_seconds": 30,
                "bot_token": "123456:abcdefghijklmnopqrstuvwxyzABCDE12345",
                "telegram_tts_chat_id": "123456789",
            },
        )
        utility_settings = UtilitySettingsStore(root / "settings.json")
        runtime_settings_store = SqliteSettingsStore(
            db, root / "runtime-settings" / "settings.key"
        )
        self.decrypt_history_store = SqliteDecryptHistoryStore(
            db, root / "runtime-settings" / "settings.key"
        )
        self.fake_pikpak = FakePikpakServer().start()
        self.addCleanup(self.fake_pikpak.stop)
        self.pikpak_service = PikpakAccountService(
            SqlitePikpakAccountStore(db, root / "pikpak" / "pikpak.key"),
            PikpakClient(self.fake_pikpak.base_url, timeout=5),
        )
        runtime_settings_store.seed_once(
            "test-runtime-seed-v1", runtime_settings.get(), source="test-env"
        )
        runtime_settings_store.seed_once(
            "test-utility-seed-v1", utility_settings.get(), source="test-json"
        )
        runtime_settings.attach_settings_store(runtime_settings_store)
        self.control.runtime_settings_store = runtime_settings_store
        self.control.tdl_access_store = SqliteTdlAccessStore(db)
        self.control.tdl_access_target_resolver = lambda purpose: (
            "123456789" if purpose == "tts" else "123" if purpose == "storage" else ""
        )
        context = BackendContext(
            config=config,
            control_plane=self.control,
            auth=self.auth,
            profile_manager=self.profiles,
            storage_catalog=self.catalog,
            export_catalog=self.export_catalog,
            worker_registry=self.workers,
            utility_folders=UtilityFolderStore(
                root / "folders.json", root / "workspace"
            ),
            utility_settings=UtilitySettingsStore(
                root / "settings.json", desired_store=runtime_settings_store
            ),
            worker_dispatcher=self.dispatcher,
            local_profile_catalog=self.local_profile_catalog,
            profile_scan_store=self.profile_scan_store,
            runtime_readiness_store=self.runtime_readiness_store,
            activity_journal=self.activity_journal,
            decrypt_history_store=self.decrypt_history_store,
            pikpak_service=self.pikpak_service,
            bot=self.bot,
            runtime_settings=runtime_settings,
            runtime_settings_store=runtime_settings_store,
            device_auth=DeviceAuthService(
                self.auth_repository, self.auth, "https://ui.example.test"
            ),
            operation_service=self.operation_service,
        )
        self.context = context
        self.app = create_backend_app(context)
        self.client = TestClient(self.app)

    def test_terabox_session_and_share_inspect_api_redact_cookie(self):
        root = Path(self.temp.name)
        fake_api = FakeTeraBoxApi()
        service = TeraBoxShareService(
            SqliteTeraBoxSessionStore(
                root / "app.db", root / "terabox" / "terabox.key"
            ),
            fake_api,
        )
        self.context.terabox_share_service = service
        auth = self.login(42)
        cookie = "ndus=private-session-value-123456789"

        saved = self.client.put(
            "/api/v1/pikpak/terabox/session",
            headers=auth,
            json={"cookie": cookie},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json(), {"configured": True, "needs_replacement": False})
        self.assertNotIn(cookie, saved.text)

        unsupported = self.client.post(
            "/api/v1/pikpak/shares/inspect",
            headers=auth,
            json={"url": "https://terabox.com.evil.example/s/1ShareKey"},
        )
        self.assertEqual(unsupported.status_code, 422)
        self.assertEqual(fake_api.calls, [])

        inspected = self.client.post(
            "/api/v1/pikpak/shares/inspect",
            headers=auth,
            json={
                "url": "https://www.terabox.com/s/1ShareKey?pwd=abcd",
                "parent_id": "/Folder",
            },
        )
        self.assertEqual(inspected.status_code, 200, inspected.text)
        self.assertEqual(inspected.json()["provider"], "terabox")
        self.assertEqual(inspected.json()["items"][0]["id"], "fs-root")
        self.assertNotIn(cookie, inspected.text)
        self.assertEqual(fake_api.calls[0]["cookie"], "private-session-value-123456789")

        fake_api.error = TeraBoxUpstreamError("session_invalid")
        expired = self.client.post(
            "/api/v1/pikpak/shares/inspect",
            headers=auth,
            json={"url": "https://www.terabox.com/s/1ShareKey"},
        )
        self.assertEqual(expired.status_code, 409)
        self.assertNotIn(cookie, expired.text)
        self.assertTrue(
            self.client.get(
                "/api/v1/pikpak/terabox/session", headers=auth
            ).json()["needs_replacement"]
        )

    def test_terabox_download_api_keeps_passcode_out_of_job_and_worker_manifest(self):
        root = Path(self.temp.name)
        fake_api = FakeTeraBoxApi()
        fake_api.response = {
            "title": "Share",
            "file_count": 1,
            "items": [{
                "id": "file-1", "kind": "drive#file", "name": "clip.bin",
                "size": 64, "path": "/clip.bin",
            }],
        }
        service = TeraBoxShareService(
            SqliteTeraBoxSessionStore(root / "app.db", root / "terabox" / "terabox.key"),
            fake_api,
        )
        service.save_session("ndus=private-session-value-123456789")
        self.context.terabox_share_service = service
        auth = self.login(42)
        response = self.client.post(
            "/api/v1/pikpak/shares/terabox/downloads",
            headers=auth,
            json={
                "share_id": "1ShareKey",
                "pass_code": "private-passcode-123",
                "selections": [{
                    "id": "file-1", "kind": "drive#file", "name": "clip.bin",
                    "size": 64, "path": "/clip.bin",
                }],
                "worker": "local",
                "directory": "/workspace/downloads",
            },
        )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertNotIn("private-passcode-123", response.text)
        self.assertNotIn("private-session-value-123456789", response.text)
        batch_id = response.json()["batch_id"]
        deadline = time.time() + 3
        worker_payload = None
        while time.time() < deadline:
            calls = [call for call in self.dispatcher.aria2_links_calls if call[0] == "pikpak_enqueue"]
            if calls:
                worker_payload = calls[-1][2]
                break
            time.sleep(0.01)
        self.assertIsNotNone(worker_payload)
        self.assertEqual(worker_payload["provider"], "terabox")
        self.assertEqual(worker_payload["items"][0]["file_id"], "file-1")
        self.assertNotIn("private-passcode-123", repr(worker_payload))
        self.assertNotIn("private-session-value-123456789", repr(worker_payload))
        deadline = time.time() + 3
        job = self.jobs.get(response.json()["job_id"])
        while time.time() < deadline and (job.progress.get("pikpak") or {}).get("preparing"):
            time.sleep(0.01)
            job = self.jobs.get(response.json()["job_id"])
        self.assertEqual(job.payload["provider"], "terabox")
        self.assertNotIn("pass_code", job.payload)
        self.assertNotIn("share_url", job.payload)
        self.assertEqual(service.store.get_download_context(batch_id)["pass_code"], "private-passcode-123")

        unauthorized = self.client.post(
            f"/internal/v1/pikpak/terabox/batches/{batch_id}/files/file-1/link"
        )
        self.assertEqual(unauthorized.status_code, 401)
        internal = self.client.post(
            f"/internal/v1/pikpak/terabox/batches/{batch_id}/files/file-1/link",
            headers={"Authorization": "Bearer internal"},
        )
        self.assertEqual(internal.status_code, 200, internal.text)
        self.assertEqual(internal.json()["cookie"], "private-session-value-123456789")
        self.assertEqual(internal.json()["url"], fake_api.resolve_result)

    def test_terabox_download_rejection_cleans_private_context(self):
        root = Path(self.temp.name)
        fake_api = FakeTeraBoxApi()
        fake_api.response = {
            "title": "Share",
            "file_count": 1,
            "items": [{
                "id": "file-1", "kind": "drive#file", "name": "clip.bin",
                "size": 64, "path": "/clip.bin",
            }],
        }
        service = TeraBoxShareService(
            SqliteTeraBoxSessionStore(root / "app.db", root / "terabox" / "terabox.key"),
            fake_api,
        )
        service.save_session("ndus=private-session-value-123456789")
        self.context.terabox_share_service = service

        auth = self.login(42)

        def reject_with_rate_limit(worker, payload):
            del worker, payload
            raise JsonHttpError(429, "Worker rejected the batch")

        self.dispatcher.aria2_pikpak_enqueue = reject_with_rate_limit
        with self.assertRaises(DomainError) as raised:
            _dispatch_worker_pikpak(
                self.context, "local", "aria2_pikpak_enqueue", {}
            )
        self.assertTrue(raised.exception.dispatch_rejected)
        self.assertEqual(raised.exception.details, {})

        for status in (409, 403, 429):
            def reject_enqueue(worker, payload, *, response_status=status):
                del worker, payload
                raise JsonHttpError(response_status, "Worker rejected the batch")

            self.dispatcher.aria2_pikpak_enqueue = reject_enqueue
            response = self.client.post(
                "/api/v1/pikpak/shares/terabox/downloads",
                headers=auth,
                json={
                    "share_id": "1ShareKey",
                    "pass_code": "private-passcode-123",
                    "selections": [{
                        "id": "file-1", "kind": "drive#file", "name": "clip.bin",
                        "size": 64, "path": "/clip.bin",
                    }],
                    "worker": "local",
                    "directory": "/workspace/downloads",
                },
            )
            self.assertEqual(response.status_code, 202, response.text)
            batch_id = response.json()["batch_id"]
            job_id = response.json()["job_id"]

            deadline = time.time() + 3
            job = self.jobs.get(job_id)
            while time.time() < deadline and job.status != JobStatus.FAILED:
                time.sleep(0.01)
                job = self.jobs.get(job_id)

            self.assertEqual(job.status, JobStatus.FAILED)
            self.assertIsNone(service.store.get_download_context(batch_id))

    def test_management_gateway_origin_update_requires_management_auth_and_records_ack(self):
        self.workers.values["remote-1"] = {
            "url": "https://remote-1.example.test",
            "token": "remote-worker-token",
            "enabled": True,
        }
        payload = {
            "origin": "https://gateway-new.example.test",
            "workers": ["remote-1"],
        }

        denied = self.client.post(
            "/internal/v1/management/gateway/origin", json=payload
        )
        self.assertEqual(denied.status_code, 401)

        updated = self.client.post(
            "/internal/v1/management/gateway/origin",
            headers={"Authorization": "Bearer management"},
            json=payload,
        )

        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(
            updated.json()["items"][0]["status"], "acknowledged"
        )
        self.assertEqual(
            self.dispatcher.gateway_origin_updates,
            [("remote-1", "https://gateway-new.example.test")],
        )
        self.assertEqual(
            self.workers.values["remote-1"]["gateway_origin_update"]["status"],
            "acknowledged",
        )

    def test_worker_listing_accepts_and_returns_canonical_fqdn_identity(self):
        self.workers.values["worker3-api.example.test"] = {
            "url": "https://worker3-api.example.test",
            "token": "remote-worker-token",
            "enabled": True,
        }

        response = self.client.get(
            "/api/v1/workers", headers=self.login(42)
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(
            "worker3-api.example.test",
            [item["name"] for item in response.json()["items"]],
        )

    def test_management_worker_identity_migration_drops_old_alias(self):
        from tme3bot.worker_registry import WorkerRegistry

        registry = WorkerRegistry(Path(self.temp.name) / "managed-workers.json")
        registry.upsert(
            "remote-1", "https://worker-api.example.test", "worker-token"
        )
        self.context.worker_registry = registry
        profile_manager = ProfileManager(
            type(
                "Config",
                (),
                {
                    "state_file": Path(self.temp.name) / "profile-state.json",
                    "default_profile": "default",
                    "app_role": "backend",
                    "worker_routes": {},
                },
            )(),
            worker_registry=registry,
        )
        profile_manager.set_worker_route("default", "remote-1")
        self.context.profile_manager = profile_manager

        denied = self.client.put(
            "/internal/v1/management/workers/remote-1/identity",
            json={"fqdn": "worker-api.example.test"},
        )
        self.assertEqual(denied.status_code, 401)

        migrated = self.client.put(
            "/internal/v1/management/workers/remote-1/identity",
            headers={"Authorization": "Bearer management"},
            json={
                "fqdn": "new-worker-api.example.test",
                "endpoint_url": "https://new-worker-api.example.test",
            },
        )

        self.assertEqual(migrated.status_code, 200, migrated.text)
        self.assertEqual(migrated.json(), {"name": "new-worker-api.example.test"})
        self.assertEqual(registry.names(), ["new-worker-api.example.test"])
        self.assertIsNone(registry.get("remote-1"))
        self.assertEqual(registry.get("new-worker-api.example.test")["url"], "https://new-worker-api.example.test")
        self.assertEqual(registry.get("new-worker-api.example.test")["token"], "worker-token")
        self.assertEqual(
            profile_manager.worker_route("default"), "new-worker-api.example.test"
        )
        self.assertEqual(
            json.loads(profile_manager.worker_routes_path.read_text(encoding="utf-8")),
            {"profiles": {"default": "new-worker-api.example.test"}},
        )

    def test_management_worker_identity_migration_supports_fresh_worker3_tunnel(self):
        from tme3bot.worker_registry import WorkerRegistry

        registry_path = Path(self.temp.name) / "fresh-workers.json"
        registry = WorkerRegistry(registry_path)
        registry.upsert(
            "worker3-api.naufix.space",
            "https://worker3-api.naufix.space",
            "worker-token",
        )
        registry_payload = json.loads(registry_path.read_text(encoding="utf-8"))
        registry_payload["workers"]["worker3-api.naufix.space"]["aliases"] = [
            "bot.worker3.naufix.space"
        ]
        registry_path.write_text(json.dumps(registry_payload), encoding="utf-8")
        self.context.worker_registry = registry
        profile_manager = ProfileManager(
            type(
                "Config",
                (),
                {
                    "state_file": Path(self.temp.name) / "worker3-profile-state.json",
                    "default_profile": "default",
                    "app_role": "backend",
                    "worker_routes": {},
                },
            )(),
            worker_registry=registry,
        )
        profile_manager.set_worker_route("default", "worker3-api.naufix.space")
        self.context.profile_manager = profile_manager

        migrated = self.client.put(
            "/internal/v1/management/workers/worker3-api.naufix.space/identity",
            headers={"Authorization": "Bearer management"},
            json={
                "fqdn": "bot.worker3.naufix.space",
                "endpoint_url": "https://worker3-api.naufix.space",
            },
        )

        self.assertEqual(migrated.status_code, 200, migrated.text)
        self.assertEqual(registry.names(), ["bot.worker3.naufix.space"])
        self.assertEqual(
            registry.get("bot.worker3.naufix.space")["url"],
            "https://worker3-api.naufix.space",
        )
        self.assertEqual(registry.list()["bot.worker3.naufix.space"]["aliases"], [])
        self.assertIsNone(registry.get("worker3-api.naufix.space"))
        self.assertEqual(
            profile_manager.worker_route("default"), "bot.worker3.naufix.space"
        )

    def test_runtime_mode_is_public_and_reports_only_mode(self):
        response = self.client.get("/api/v1/runtime/mode")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"mode": "full"})

        self.context.config.gateway_mode = "lite"
        lite_response = self.client.get("/api/v1/runtime/mode")

        self.assertEqual(lite_response.json(), {"mode": "lite"})

    def test_manual_active_refresh_updates_compact_progress_and_marks_unreachable_worker_stale(self):
        headers = self.login(42)
        now = datetime.now(timezone.utc)
        fresh_job = self.jobs.create(Job(
            id="refresh-fresh", kind="utility", profile="default", actor_user_id=42,
            worker="remote-1", status=JobStatus.RUNNING,
            payload={"utility": "extract"}, progress={"retained": "gateway-metadata"},
        ))
        fallback_job = self.jobs.create(Job(
            id="refresh-fallback", kind="utility", profile="default", actor_user_id=42,
            worker="remote-1", status=JobStatus.RUNNING,
            payload={"utility": "extract"}, progress={},
        ))
        stale_job = self.jobs.create(Job(
            id="refresh-stale", kind="storage_upload", profile="default", actor_user_id=42,
            worker="remote-2", status=JobStatus.RUNNING,
            payload={"provider": "telegram"}, progress={
                "phase": "uploading",
                "lite_worker_refresh": {
                    "state": "fresh", "processed": 4, "total": 6,
                    "processed_from_counters": True,
                    "succeeded": 2, "failed": 1, "skipped": 1,
                    "ambiguous": 0, "cancelled": 0, "retryable": 2,
                },
            },
        ))
        queued_job = self.jobs.create(Job(
            id="refresh-queued", kind="export", profile="default", actor_user_id=42,
            worker="remote-2", status=JobStatus.QUEUED,
            payload={}, progress={"phase": "queued"},
        ))
        terminal_job = self.jobs.create(Job(
            id="refresh-terminal", kind="utility", profile="default", actor_user_id=42,
            worker="remote-1", status=JobStatus.SUCCEEDED,
            payload={}, progress={"phase": "completed"},
        ))
        self.dispatcher.progress_snapshots["remote-1"] = {
            fresh_job.id: {
                "job_id": fresh_job.id,
                "status": "running",
                "phase": "extracting",
                "updated_at": now.isoformat(),
                "progress": {
                    "phase": "extracting",
                    "item": {"name": "episode.rar", "index": 2, "total": 5, "percent": 40},
                    "overall": {"current": 0.4, "total": 1, "unit": "folders", "percent": 40},
                    "counters": {"succeeded": 1, "failed": 1, "skipped": 1},
                    "message": "private raw worker message must not be copied",
                },
            },
            fallback_job.id: {
                "job_id": fallback_job.id,
                "status": "running",
                "phase": "processing",
                "updated_at": now.isoformat(),
                "progress": {
                    "overall": {"current": 2, "total": 4, "unit": "files", "percent": 50},
                },
            },
        }
        self.dispatcher.progress_snapshot_errors["remote-2"] = RuntimeError("worker offline")

        response = self.client.post("/api/v1/jobs/refresh-active", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        items = {item["id"]: item for item in response.json()["items"]}
        self.assertEqual(set(items), {fresh_job.id, fallback_job.id, stale_job.id, queued_job.id})
        fresh = items[fresh_job.id]
        self.assertEqual(fresh["status"], "running")
        self.assertEqual(fresh["progress"]["retained"], "gateway-metadata")
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["state"], "fresh")
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["active_file"], "episode.rar")
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["stage"], "extracting")
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["completed"], 0)
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["processed"], 3)
        self.assertTrue(fresh["progress"]["lite_worker_refresh"]["processed_from_counters"])
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["total"], 1)
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["unit"], "folders")
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["succeeded"], 1)
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["failed"], 1)
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["skipped"], 1)
        self.assertEqual(fresh["progress"]["lite_worker_refresh"]["percent"], 40)
        self.assertNotIn("private raw worker message", str(fresh["progress"]["lite_worker_refresh"]))

        fallback = items[fallback_job.id]["progress"]["lite_worker_refresh"]
        self.assertEqual(fallback["completed"], 2)
        self.assertEqual(fallback["processed"], 2)
        self.assertFalse(fallback["processed_from_counters"])
        self.assertEqual(fallback["percent"], 50)

        stale = items[stale_job.id]
        self.assertEqual(stale["status"], "running")
        self.assertTrue(stale["progress"]["lite_worker_refresh"]["stale"])
        self.assertEqual(stale["progress"]["lite_worker_refresh"]["state"], "stale")
        self.assertEqual(stale["progress"]["phase"], "uploading")
        self.assertEqual(stale["progress"]["lite_worker_refresh"]["processed"], 4)
        self.assertTrue(stale["progress"]["lite_worker_refresh"]["processed_from_counters"])
        self.assertEqual(stale["progress"]["lite_worker_refresh"]["failed"], 1)
        self.assertEqual(stale["progress"]["lite_worker_refresh"]["skipped"], 1)
        self.assertEqual(stale["progress"]["lite_worker_refresh"]["retryable"], 2)
        self.assertEqual(items[queued_job.id]["status"], "queued")
        self.assertEqual(items[queued_job.id]["progress"]["lite_worker_refresh"]["state"], "waiting_worker")
        calls_by_worker = dict(self.dispatcher.progress_snapshot_calls)
        self.assertEqual({worker: set(job_ids) for worker, job_ids in calls_by_worker.items()}, {
            "remote-1": {fresh_job.id, fallback_job.id},
            "remote-2": {stale_job.id},
        })
        self.assertEqual(self.jobs.get(terminal_job.id).status, JobStatus.SUCCEEDED)

    def test_lite_worker_options_hide_local_targets_but_keep_remote_workers(self):
        headers = self.login(42)
        self.context.config.gateway_mode = "lite"
        self.control.gateway_mode = "lite"
        self.context.config.worker_local_url = "http://worker-local:8080"
        self.context.config.worker_endpoints = {"local-alias": "http://worker-local:8080/"}
        self.profiles.base_config = type("Config", (), {
            "worker_local_url": "http://worker-local:8080",
            "worker_endpoints": {"local-alias": "http://worker-local:8080/"},
        })()
        self.workers.values["local"]["url"] = "http://worker-local:8080"
        self.workers.values["worker-local"] = {
            "url": "http://worker-local:8080", "token": "secret", "enabled": True,
            "public_url": "",
        }
        self.workers.values["local-alias"] = {
            "url": "http://worker-local:8080/", "token": "secret", "enabled": True,
            "public_url": "",
        }
        self.workers.values["remote-1"] = {
            "url": "https://worker1.example.test", "token": "secret", "enabled": True,
            "public_url": "",
        }

        worker_list = self.client.get("/api/v1/workers", headers=headers)
        self.assertEqual(worker_list.status_code, 200, worker_list.text)
        self.assertEqual([item["name"] for item in worker_list.json()["items"]], ["remote-1"])

        rejected_local_alias = self.client.post(
            "/api/v1/context/verify",
            headers=headers,
            json={"purpose": "export", "profile": "default", "worker": "local-alias"},
        )
        self.assertEqual(rejected_local_alias.status_code, 409)
        self.assertEqual(
            rejected_local_alias.json()["error"]["code"], "LITE_REMOTE_WORKER_REQUIRED"
        )

        self.context.profile_provisioner = FakeProfileProvisioner()
        profile_management = self.client.get("/api/v1/profiles/management", headers=headers)
        self.assertEqual(profile_management.status_code, 200, profile_management.text)
        self.assertEqual(
            [item["name"] for item in profile_management.json()["workers"]], ["remote-1"]
        )

        tts_workers = self.client.get("/api/v1/tts/workers", headers=headers)
        self.assertEqual(tts_workers.status_code, 200, tts_workers.text)
        self.assertEqual([item["name"] for item in tts_workers.json()["items"]], ["remote-1"])
        self.assertTrue(tts_workers.json()["worker_selection_required"])

    def test_lite_exposes_and_accepts_external_worker_named_local(self):
        headers = self.login(42)
        self.context.config.gateway_mode = "lite"
        self.context.config.gateway_lite_local_stack_enabled = False
        self.context.config.worker_local_url = ""
        self.context.config.worker_endpoints = {}
        self.control.gateway_mode = "lite"
        self.control.gateway_lite_local_stack_enabled = False
        self.profiles.base_config = self.context.config
        self.workers.values["local"] = {
            "url": "https://bot.utama.naufix.space", "token": "secret",
            "enabled": True, "public_url": "",
        }
        self.workers.values["remote-1"] = {
            "url": "https://worker1.example.test", "token": "secret",
            "enabled": True, "public_url": "",
        }

        class Health:
            def snapshot(self, worker):
                return {"worker": worker, "status": "ready", "healthy": True}

        self.control.worker_health_cache = Health()

        worker_list = self.client.get("/api/v1/workers", headers=headers)
        self.assertEqual(worker_list.status_code, 200, worker_list.text)
        self.assertEqual(
            [item["name"] for item in worker_list.json()["items"]],
            ["local", "remote-1"],
        )

        tts_workers = self.client.get("/api/v1/tts/workers", headers=headers)
        self.assertEqual(tts_workers.status_code, 200, tts_workers.text)
        self.assertEqual(
            [item["name"] for item in tts_workers.json()["items"]],
            ["local", "remote-1"],
        )

        self.context.profile_provisioner = FakeProfileProvisioner()
        profile_management = self.client.get(
            "/api/v1/profiles/management", headers=headers
        )
        self.assertEqual(profile_management.status_code, 200, profile_management.text)
        self.assertEqual(
            [item["name"] for item in profile_management.json()["workers"]],
            ["local", "remote-1"],
        )

        verified = self.client.post(
            "/api/v1/context/verify",
            headers=headers,
            json={"purpose": "utility", "worker": "local"},
        )
        self.assertEqual(verified.status_code, 200, verified.text)
        self.assertEqual(verified.json()["worker"], "local")

    def test_lite_explorer_and_job_admission_ignore_unconfirmed_cancel_when_worker_is_healthy(self):
        headers = self.login(42)
        self.context.config.gateway_mode = "lite"
        self.context.config.gateway_lite_local_stack_enabled = False
        self.context.config.worker_local_url = ""
        self.context.config.worker_endpoints = {}
        self.control.gateway_mode = "lite"
        self.control.gateway_lite_local_stack_enabled = False
        self.profiles.base_config = self.context.config

        monitor = WorkerHealthMonitor(
            self.workers,
            lambda worker: {"healthy": worker == "local"},
        )
        monitor.refresh_once()
        monitor.mark_unresponsive("local", reason="operator_stop_cancel_unconfirmed")
        self.control.worker_health_cache = monitor

        tree_calls = []
        self.dispatcher.workspace_tree = lambda worker, path: (
            tree_calls.append((worker, path))
            or {"path": path, "items": [{"name": "ready-folder", "type": "directory"}]}
        )

        tree = self.client.get(
            "/api/v1/utility/tree",
            headers=headers,
            params={"worker": "local", "path": "/workspace"},
        )

        self.assertEqual(tree.status_code, 200, tree.text)
        self.assertEqual(tree.json()["items"][0]["name"], "ready-folder")
        self.assertEqual(tree_calls, [("local", "/workspace")])

        submitted = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={"utility": "compress", "folders": ["/workspace/archive"], "worker": "local"},
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(submitted.json()["worker"], "local")
        self.assertEqual(submitted.json()["status"], "dispatched")

    def test_lite_blocks_worker_requests_after_two_fresh_health_probes_fail(self):
        headers = self.login(42)
        self.context.config.gateway_mode = "lite"
        self.context.config.gateway_lite_local_stack_enabled = False
        self.context.config.worker_local_url = ""
        self.context.config.worker_endpoints = {}
        self.control.gateway_mode = "lite"
        self.control.gateway_lite_local_stack_enabled = False
        self.profiles.base_config = self.context.config

        probe_calls = []
        monitor = WorkerHealthMonitor(
            self.workers,
            lambda worker: probe_calls.append(worker) or {"healthy": False},
        )
        monitor.refresh_once()
        monitor.mark_unresponsive("local", reason="operator_stop_cancel_unconfirmed")
        self.control.worker_health_cache = monitor
        tree_calls = []
        self.dispatcher.workspace_tree = lambda worker, path: (
            tree_calls.append((worker, path)) or {"path": path, "items": []}
        )

        response = self.client.get(
            "/api/v1/utility/tree",
            headers=headers,
            params={"worker": "local", "path": "/workspace"},
        )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "WORKER_UNRESPONSIVE")
        self.assertEqual(probe_calls.count("local"), 3)  # one background + two fresh probes
        self.assertEqual(tree_calls, [])

    def test_lite_blocks_offline_worker_without_cancel_marker(self):
        headers = self.login(42)
        self.context.config.gateway_mode = "lite"
        self.context.config.gateway_lite_local_stack_enabled = False
        self.context.config.worker_local_url = ""
        self.context.config.worker_endpoints = {}
        self.control.gateway_mode = "lite"
        self.control.gateway_lite_local_stack_enabled = False
        self.profiles.base_config = self.context.config

        probe_calls = []
        monitor = WorkerHealthMonitor(
            self.workers,
            lambda worker: probe_calls.append(worker) or {"healthy": False},
        )
        monitor.refresh_once()
        self.control.worker_health_cache = monitor
        tree_calls = []
        self.dispatcher.workspace_tree = lambda worker, path: (
            tree_calls.append((worker, path)) or {"path": path, "items": []}
        )

        response = self.client.get(
            "/api/v1/utility/tree",
            headers=headers,
            params={"worker": "local", "path": "/workspace"},
        )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "WORKER_OFFLINE")
        self.assertEqual(probe_calls.count("local"), 3)
        self.assertEqual(tree_calls, [])

    def test_lite_unknown_health_snapshot_does_not_block_worker_request(self):
        headers = self.login(42)
        self.context.config.gateway_mode = "lite"
        self.context.config.gateway_lite_local_stack_enabled = False
        self.context.config.worker_local_url = ""
        self.context.config.worker_endpoints = {}
        self.control.gateway_mode = "lite"
        self.control.gateway_lite_local_stack_enabled = False
        self.profiles.base_config = self.context.config

        class UnknownHealth:
            status = "unknown"

            def snapshot(self, worker):
                return {"worker": worker, "status": self.status, "healthy": False}

            def probe_worker(self, worker):
                return {"worker": worker, "status": self.status, "healthy": False}

        health = UnknownHealth()
        self.control.worker_health_cache = health
        self.dispatcher.check_worker_fast = None
        tree_calls = []
        self.dispatcher.workspace_tree = lambda worker, path: (
            tree_calls.append((worker, path))
            or {"path": path, "items": [{"name": "reachable", "type": "directory"}]}
        )

        for status in ("unknown", "stale"):
            health.status = status
            response = self.client.get(
                "/api/v1/utility/tree",
                headers=headers,
                params={"worker": "local", "path": "/workspace"},
            )

            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["items"][0]["name"], "reachable")

        self.assertEqual(tree_calls, [("local", "/workspace")] * 2)

    def test_lite_fresh_success_overrides_one_failed_background_probe(self):
        headers = self.login(42)
        self.context.config.gateway_mode = "lite"
        self.context.config.gateway_lite_local_stack_enabled = False
        self.context.config.worker_local_url = ""
        self.context.config.worker_endpoints = {}
        self.control.gateway_mode = "lite"
        self.control.gateway_lite_local_stack_enabled = False
        self.profiles.base_config = self.context.config

        probe_results = iter([False, True])
        probe_calls = []

        def check_worker(worker):
            probe_calls.append(worker)
            return {"healthy": next(probe_results)}

        health = WorkerHealthMonitor(self.workers, check_worker)
        health.refresh_once()  # One failed background probe is only a hint.
        self.control.worker_health_cache = health
        tree_calls = []
        self.dispatcher.workspace_tree = lambda worker, path: (
            tree_calls.append((worker, path))
            or {"path": path, "items": [{"name": "reachable", "type": "directory"}]}
        )

        response = self.client.get(
            "/api/v1/utility/tree",
            headers=headers,
            params={"worker": "local", "path": "/workspace"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["items"][0]["name"], "reachable")
        self.assertEqual(probe_calls, ["local", "local"])
        self.assertEqual(tree_calls, [("local", "/workspace")])

    def test_lite_local_package_exposes_local_worker_as_explicit_target(self):
        headers = self.login(42)
        self.context.config.gateway_mode = "lite"
        self.context.config.gateway_lite_local_stack_enabled = True
        self.context.config.worker_local_url = "http://worker"
        self.context.config.worker_endpoints = {"local": "http://worker"}
        self.control.gateway_mode = "lite"
        self.control.gateway_lite_local_stack_enabled = True
        self.profiles.base_config = self.context.config
        self.workers.values["remote-1"] = {
            "url": "https://worker1.example.test", "token": "secret",
            "enabled": True, "public_url": "",
        }

        class Health:
            def snapshot(self, worker):
                return {"worker": worker, "status": "ready", "healthy": True}

        self.control.worker_health_cache = Health()

        response = self.client.get("/api/v1/workers", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [item["name"] for item in response.json()["items"]],
            ["local", "remote-1"],
        )
        self.assertEqual(
            self.control.resolve_target(
                Actor(42, "default"), profile="default", worker="local"
            ),
            ("default", "local"),
        )

    def test_lite_rejects_direct_scan_and_worker_operations_for_local_aliases(self):
        self.context.config.gateway_mode = "lite"
        self.control.gateway_mode = "lite"
        self.context.config.worker_local_url = "http://worker-local:8080"
        self.context.config.worker_endpoints = {"local-alias": "http://worker-local:8080/"}
        self.workers.values["local"]["url"] = "http://worker-local:8080"
        self.workers.values["local-alias"] = {
            "url": "http://worker-local:8080/", "token": "secret", "enabled": True,
            "public_url": "",
        }
        scan_calls = []
        self.dispatcher.scan_local_profiles = lambda worker: scan_calls.append(worker) or {"items": []}
        self.dispatcher.profile_local_inventory = lambda worker: scan_calls.append(worker) or {"items": []}
        auth = self.login(42)

        for worker in ("local", "local-alias"):
            with self.subTest(worker=worker):
                targeted_scan = self.client.post(
                    "/api/v1/profiles/local/scan/worker",
                    headers=auth,
                    json={"worker": worker},
                )
                self.assertEqual(targeted_scan.status_code, 409, targeted_scan.text)
                self.assertEqual(
                    targeted_scan.json()["error"]["code"], "LITE_REMOTE_WORKER_REQUIRED"
                )

                direct_scan = self.client.post(
                    f"/api/v1/workers/{worker}/profiles/scan", headers=auth
                )
                self.assertEqual(direct_scan.status_code, 409, direct_scan.text)
                inventory = self.client.get(
                    f"/api/v1/workers/{worker}/profiles/local", headers=auth
                )
                self.assertEqual(inventory.status_code, 409, inventory.text)

        aria2 = self.client.get("/api/v1/workers/local/aria2/health", headers=auth)
        self.assertEqual(aria2.status_code, 409, aria2.text)
        self.assertEqual(scan_calls, [])
        self.assertEqual(self.dispatcher.aria2_health_calls, [])

    def test_lite_hides_saved_local_profile_catalog_and_scan_results(self):
        self.context.config.gateway_mode = "lite"
        self.control.gateway_mode = "lite"
        self.context.config.worker_local_url = "http://worker"
        self.workers.values["remote-1"] = {
            "url": "https://remote-1.example.test", "token": "remote-secret",
            "enabled": True, "public_url": "",
        }
        self.local_profile_catalog.replace_scan(
            checked_at="2026-11-22T00:00:00Z",
            workers=[
                {"name": "local", "status": "success", "checked_at": "local-scan"},
                {"name": "remote-1", "status": "success", "checked_at": "remote-scan"},
            ],
            inventories=[
                {"worker": "local", "checked_at": "local-scan", "items": [{
                    "name": "local-profile", "ready": True, "reason_codes": [], "checks": [
                        {"name": "identity", "ready": True, "code": "OK"},
                        {"name": "root_session", "ready": True, "code": "OK"},
                        {"name": "user1_session", "ready": True, "code": "OK"},
                    ],
                }]},
                {"worker": "remote-1", "checked_at": "remote-scan", "items": [{
                    "name": "remote-profile", "ready": True, "reason_codes": [], "checks": [
                        {"name": "identity", "ready": True, "code": "OK"},
                        {"name": "root_session", "ready": True, "code": "OK"},
                        {"name": "user1_session", "ready": True, "code": "OK"},
                    ],
                }]},
            ],
        )
        auth = self.login(42)

        catalog = self.client.get("/api/v1/profiles/local", headers=auth)
        self.assertEqual(catalog.status_code, 200, catalog.text)
        self.assertEqual([item["name"] for item in catalog.json()["workers"]], ["remote-1"])
        self.assertEqual([item["worker"] for item in catalog.json()["inventories"]], ["remote-1"])
        self.assertNotIn("local-profile", catalog.text)

        self.runtime_readiness_store.apply_export_scan(
            checked_at="2026-11-22T00:01:00Z",
            workers=[
                {"worker": "local", "status": "success"},
                {"worker": "remote-1", "status": "success"},
            ],
            profiles={
                "local": [{"profile": "local-profile", "ready": True}],
                "remote-1": [{"profile": "remote-profile", "ready": True}],
            },
        )
        catalog = self.client.get("/api/v1/profiles/local", headers=auth)
        readiness = catalog.json()["runtime_readiness"]
        self.assertEqual([item["name"] for item in readiness["workers"]], ["remote-1"])
        self.assertEqual([item["worker"] for item in readiness["cells"]], ["remote-1"])
        self.assertNotIn("local-profile", catalog.text)

        global_operation, _ = self.profile_scan_store.create(42)
        self.profile_scan_store.report_worker(
            global_operation["id"], "local", "succeeded", profiles=["local-profile"]
        )
        self.profile_scan_store.report_worker(
            global_operation["id"], "remote-1", "succeeded", profiles=["remote-profile"]
        )
        self.profile_scan_store.set_status(global_operation["id"], "succeeded")
        self.profile_scan_store.append_log(
            global_operation["id"], worker="local", runtime="download", kind="output",
            stream="stdout", text="local-only scan output",
        )
        self.profile_scan_store.append_log(
            global_operation["id"], worker="remote-1", runtime="download", kind="output",
            stream="stdout", text="remote scan output",
        )

        operation = self.client.get(
            f"/api/v1/profiles/local/scan/{global_operation['id']}", headers=auth
        )
        self.assertEqual(operation.status_code, 200, operation.text)
        self.assertEqual(
            [item["name"] for item in operation.json()["progress"]["workers"]], ["remote-1"]
        )
        self.assertNotIn("local-profile", operation.text)
        self.assertNotIn("local-only scan output", operation.text)
        local_logs = self.client.get(
            f"/api/v1/profiles/local/scan/{global_operation['id']}/logs?worker=local",
            headers=auth,
        )
        self.assertEqual(local_logs.status_code, 409, local_logs.text)
        remote_logs = self.client.get(
            f"/api/v1/profiles/local/scan/{global_operation['id']}/logs?worker=remote-1",
            headers=auth,
        )
        self.assertEqual(remote_logs.status_code, 200, remote_logs.text)
        self.assertEqual([event["text"] for event in remote_logs.json()["events"]], ["remote scan output"])

        local_operation, _ = self.profile_scan_store.create(
            42, target={"kind": "worker", "worker": "local"}
        )
        local_target = self.client.get(
            f"/api/v1/profiles/local/scan/{local_operation['id']}", headers=auth
        )
        self.assertEqual(local_target.status_code, 404, local_target.text)

    def test_full_hides_runtime_readiness_for_workers_removed_from_registry(self):
        self.workers.values["bot.worker1.naufix.space"] = {
            "url": "https://bot.worker1.naufix.space",
            "token": "worker-token",
            "enabled": True,
        }
        self.runtime_readiness_store.apply_export_scan(
            checked_at="2026-12-01T00:00:00Z",
            workers=[
                {"worker": "bot.worker1.naufix.space", "status": "success"},
                {"worker": "worker3-api.naufix.space", "status": "failed"},
            ],
            profiles={
                "bot.worker1.naufix.space": [
                    {"profile": "default", "ready": True}
                ]
            },
        )

        response = self.client.get(
            "/api/v1/profiles/local", headers=self.login(42)
        )

        self.assertEqual(response.status_code, 200, response.text)
        readiness = response.json()["runtime_readiness"]
        self.assertEqual(
            [item["name"] for item in readiness["workers"]],
            ["bot.worker1.naufix.space"],
        )
        self.assertEqual(
            {item["worker"] for item in readiness["cells"]},
            {"bot.worker1.naufix.space"},
        )

    def test_lite_tts_submit_uses_fresh_offline_probe_before_capability_probe(self):
        self.context.config.gateway_mode = "lite"
        self.control.gateway_mode = "lite"
        self.context.config.worker_local_url = "http://worker"
        self.workers.values["remote-1"] = {
            "url": "https://remote-1.example.test", "token": "remote-secret",
            "enabled": True, "public_url": "",
        }

        class Health:
            def snapshot(self, worker):
                return {"worker": worker, "status": "offline", "healthy": False}

        self.control.worker_health_cache = Health()
        self.dispatcher.check_worker_fast = lambda _worker: {"healthy": False}
        capability_calls = []
        original_capabilities = self.dispatcher.capabilities
        self.dispatcher.capabilities = lambda worker: capability_calls.append(worker) or original_capabilities(worker)
        response = self.client.post(
            "/api/v1/tts/jobs",
            headers=self.login(42),
            json={"worker": "remote-1", "title": "Bab", "text": "contoh"},
        )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "WORKER_OFFLINE")
        self.assertEqual(capability_calls, [])
        self.assertEqual(self.jobs.count(), 0)

    def test_lite_tts_submit_to_healthy_worker_does_not_probe_capabilities(self):
        self.context.config.gateway_mode = "lite"
        self.control.gateway_mode = "lite"
        self.context.config.worker_local_url = "http://worker"
        self.workers.values["remote-1"] = {
            "url": "https://remote-1.example.test", "token": "remote-secret",
            "enabled": True, "public_url": "",
        }

        class Health:
            def snapshot(self, worker):
                return {"worker": worker, "status": "ready", "healthy": True}

        self.control.worker_health_cache = Health()
        capability_calls = []
        original_capabilities = self.dispatcher.capabilities
        self.dispatcher.capabilities = lambda worker: capability_calls.append(worker) or original_capabilities(worker)
        response = self.client.post(
            "/api/v1/tts/jobs",
            headers=self.login(42),
            json={"worker": "remote-1", "title": "Bab", "text": "contoh"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(capability_calls, [])
        self.assertEqual(self.jobs.count(), 1)
        self.assertTrue(self.dispatcher.commands)
        command = self.dispatcher.commands[-1][1]
        self.assertTrue(command["payload"]["_tdl_sender_profiles_use_worker_inventory"])

    def test_database_compaction_diagnostics_are_authenticated_and_hide_paths(self):
        self.context.database_compaction_service = DatabaseCompactionService(
            self.jobs, min_free_bytes=12345, interval_seconds=3600
        )

        denied = self.client.get("/api/v1/diagnostics/database-compaction")
        allowed = self.client.get(
            "/api/v1/diagnostics/database-compaction", headers=self.login()
        )

        self.assertEqual(denied.status_code, 401)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["threshold_bytes"], 12345)
        self.assertEqual(allowed.json()["last_result"]["outcome"], "not_run")
        self.assertNotIn(str(self.temp.name), allowed.text)
        self.assertNotIn("database_path", allowed.json())

    def test_internal_worker_event_interrupts_compaction_before_repository_write(self):
        job_id = str(uuid.uuid4())
        self.jobs.create(
            Job(
                id=job_id,
                kind="export",
                profile="default",
                actor_user_id=42,
                worker="local",
                status=JobStatus.SUCCEEDED,
                payload={},
            )
        )
        with sqlite3.connect(str(self.jobs.path)) as db:
            db.execute("CREATE TABLE disposable_payload (value BLOB)")
            db.execute("INSERT INTO disposable_payload VALUES(?)", (b"x" * 16_000_000,))
            db.execute("DELETE FROM disposable_payload")

        request_seen = threading.Event()

        class TrackingCompactionService(DatabaseCompactionService):
            def begin_database_activity(inner_self):
                super().begin_database_activity()
                request_seen.set()

        service = TrackingCompactionService(self.jobs, min_free_bytes=1)
        self.context.database_compaction_service = service
        compaction_preflight = threading.Event()
        continue_compaction = threading.Event()
        database_space = self.jobs._database_space

        def wait_before_vacuum(connection):
            stats = database_space(connection)
            if not compaction_preflight.is_set():
                compaction_preflight.set()
                continue_compaction.wait(2)
            return stats

        self.jobs._database_space = wait_before_vacuum
        results = []
        thread = threading.Thread(target=lambda: results.append(service.tick()))
        thread.start()
        responses = []
        try:
            self.assertTrue(compaction_preflight.wait(2))
            request_thread = threading.Thread(
                target=lambda: responses.append(
                    self.client.post(
                        f"/internal/v1/jobs/{job_id}/events",
                        headers={"Authorization": "Bearer internal"},
                        json={
                            "sequence": 1,
                            "status": "succeeded",
                            "event_type": "completed",
                            "worker": "local",
                        },
                    )
                )
            )
            request_thread.start()
            self.assertTrue(request_seen.wait(2))
            continue_compaction.set()
            request_thread.join(timeout=2)
        finally:
            continue_compaction.set()
            thread.join(timeout=2)

        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0].status_code, 200, responses[0].text)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0]["outcome"], "deferred_activity")

    def seed_tdl_access(self, worker="local", purpose="tts", profiles=None):
        capabilities = self.dispatcher.capabilities(worker)
        if purpose == "storage":
            profiles = list(profiles if profiles is not None else capabilities.get("available_storage_profiles", []))
        else:
            profiles = list(profiles if profiles is not None else capabilities.get("export_profiles", []))
        session_fingerprints = {}
        store = self.control.tdl_access_store
        destination = "123456789" if purpose == "tts" else "123"
        inventory_hash = store.inventory_fingerprint(profiles)
        store.replace_results(
            worker,
            purpose,
            store.destination_fingerprint(destination),
            inventory_hash,
            [{"profile": profile, "ready": True} for profile in profiles],
            session_fingerprints=None,
        )
        if purpose == "tts":
            self.runtime_readiness_store.apply_export_scan(
                checked_at="2026-10-23T00:00:00Z",
                workers=[{"worker": worker, "status": "success"}],
                profiles={worker: [
                    {
                        "profile": profile,
                        "ready": True,
                        "fingerprint": "",
                    }
                    for profile in profiles
                ]},
            )
            self.runtime_readiness_store.apply_tts_scan(
                checked_at="2026-10-23T00:00:00Z",
                profiles={worker: [
                    {
                        "profile": profile,
                        "ready": bool(capabilities.get("tts")),
                        "reason_code": "TTS_HELPER_UNAVAILABLE",
                        "fingerprint": "c" * 64,
                        "session_fingerprint": "",
                        "destination_fingerprint": store.destination_fingerprint(destination),
                    }
                    for profile in profiles
                ]},
            )
            helper_ready = capabilities.get("tts") is True
            self.runtime_readiness_store.upsert_cell(
                worker=worker,
                profile=None,
                runtime="tts_helper",
                ready=helper_ready,
                fingerprint="b" * 64 if helper_ready else "",
                reason_code="" if helper_ready else "TTS_HELPER_UNAVAILABLE",
                checked_at="2026-10-23T00:00:00Z",
            )
            self.control.runtime_readiness_gate = RuntimeReadinessGate(
                self.runtime_readiness_store
            )

    def run_profile_catalog_scan(self, headers):
        response = self.client.post("/api/v1/profiles/local/scan", headers=headers)
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            operation = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=headers
            )
            self.assertEqual(operation.status_code, 200, operation.text)
            if operation.json()["status"] in {"succeeded", "failed"}:
                self.assertEqual(operation.json()["status"], "succeeded")
                return self.client.get("/api/v1/profiles/local", headers=headers)
            time.sleep(0.01)
        self.fail("profile scan did not finish before the test deadline")

    def seed_resolver_readiness(self, workers=None):
        workers = workers or {"local": {"ready": True, "fingerprint": "d" * 64}}
        self.runtime_readiness_store.apply_export_scan(
            checked_at="2026-10-23T00:00:00Z",
            workers=[{"worker": name, "status": "success"} for name in workers],
            profiles={},
        )
        self.runtime_readiness_store.apply_resolver_scan(
            checked_at="2026-10-23T00:00:00Z",
            workers=workers,
        )
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            self.runtime_readiness_store
        )

    def local_profile_delete_client(self, inventories):
        self.dispatcher.local_profile_deletes = []
        self.dispatcher.profile_local_inventory = lambda worker: dict(inventories[worker])

        def delete_local_profile(worker, profile):
            self.dispatcher.local_profile_deletes = getattr(
                self.dispatcher, "local_profile_deletes", []
            )
            self.dispatcher.local_profile_deletes.append((worker, profile))
            inventory = inventories[worker]
            inventory["items"] = [
                item for item in inventory.get("items", [])
                if item.get("name") != profile
            ]
            return {"profile": profile, "deleted": True, "already_absent": False}

        self.dispatcher.delete_local_profile = delete_local_profile
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        return TestClient(create_backend_app(self.context))

    def tearDown(self):
        self.client.close()
        self.temp.cleanup()

    def login(self, user_id=42):
        challenge = self.client.post(
            "/api/v1/auth/telegram/challenges"
        ).json()
        code = challenge["verification_uri"].split("login_", 1)[1]
        approved = self.client.post(
            f"/internal/v1/auth/telegram/challenges/{code}/approve",
            headers={"Authorization": "Bearer frontend"},
            json={"telegram_user_id": user_id},
        )
        self.assertEqual(approved.status_code, 200)
        token = self.client.post(
            f"/api/v1/auth/telegram/challenges/{challenge['challenge_id']}/token",
            json={"poll_token": challenge["poll_token"]},
        ).json()["access_token"]
        return {"Authorization": f"Bearer {token}"}

    def browser_login(self, user_id=42, csrf="csrf-device-test"):
        pair = self.auth._new_web_session(user_id)
        self.client.cookies.set("tme3_access", pair.access_token)
        self.client.cookies.set("tme3_refresh", pair.refresh_token)
        self.client.cookies.set("tme3_csrf", csrf)
        return {"Origin": "http://testserver", "X-CSRF-Token": csrf}

    def test_multi_status_job_list_queries_repository_once_and_paginates(self):
        repository = Mock()
        repository.list.return_value = [
            Job(
                id="running-b",
                kind="export",
                profile="default",
                actor_user_id=42,
                worker="local",
                status=JobStatus.RUNNING,
                payload={},
            )
        ]
        repository.count.return_value = 3
        original_repository = self.control.jobs
        self.control.jobs = repository
        try:
            response = self.client.get(
                "/api/v1/jobs?scope=global&status=%20QUEUED%20,,running,queued&limit=1",
                headers=self.login(),
            )
        finally:
            self.control.jobs = original_repository

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(repository.list.call_count, 1)
        self.assertEqual(repository.count.call_count, 1)
        self.assertEqual(
            repository.list.call_args.kwargs["statuses"],
            ("queued", "running"),
        )
        self.assertEqual(
            repository.count.call_args.kwargs["statuses"],
            ("queued", "running"),
        )
        self.assertEqual(response.json()["items"][0]["id"], "running-b")
        self.assertEqual(response.json()["total"], 3)
        self.assertEqual(response.json()["next_offset"], 1)

    def test_operations_api_is_idempotent_private_and_actor_scoped(self):
        def prepare(actor, target, input_data):
            return PreparedOperation(
                profile=actor.profile,
                target={"worker": "local"},
                private_payload={"text": input_data["text"]},
            )

        self.operation_service.register_handler("test.echo", prepare)
        auth = self.login(42)
        operation_request_id = str(uuid.uuid4())
        submitted = self.client.post(
            "/api/v1/operations",
            headers={
                **auth,
                "Idempotency-Key": "operation-submit-1",
                "X-Request-ID": operation_request_id,
            },
            json={"kind": "test.echo", "target": {"worker": "ignored"}, "input": {"text": "private-operation-text"}},
        )
        self.assertEqual(submitted.status_code, 202)
        operation_id = submitted.json()["operation_id"]
        self.assertEqual(submitted.headers["location"], f"/api/v1/operations/{operation_id}")
        self.assertNotIn("private-operation-text", submitted.text)
        self.assertNotIn("input", submitted.json())
        self.assertEqual(submitted.json()["status"], "queued")
        self.assertEqual(submitted.json()["revision"], 1)
        poll_request_id = str(uuid.uuid4())
        poll = self.client.get(
            f"/api/v1/operations/{operation_id}",
            headers={**auth, "X-Request-ID": poll_request_id},
        )
        self.assertEqual(poll.status_code, 200)
        with sqlite3.connect(self.activity_journal.path) as db:
            poll_rows = db.execute(
                "SELECT COUNT(*) FROM api_activity WHERE request_id = ? "
                "AND activity_type = 'request'",
                (poll_request_id,),
            ).fetchone()[0]
        self.assertEqual(poll_rows, 0)
        correlated = self.client.get(
            f"/api/v1/activity?request_id={operation_request_id}", headers=auth
        )
        self.assertEqual(correlated.status_code, 200, correlated.text)
        correlated_items = correlated.json()["items"]
        self.assertEqual(
            {item["activity_type"] for item in correlated_items}, {"operation"}
        )
        lifecycle = next(
            item for item in correlated_items if item["activity_type"] == "operation"
        )
        self.assertEqual(lifecycle["operation_id"], operation_id)
        self.assertEqual(lifecycle["operation_kind"], "test.echo")
        self.assertEqual(lifecycle["operation_status"], "queued")
        repeated = self.client.post(
            "/api/v1/operations",
            headers={**auth, "Idempotency-Key": "operation-submit-1"},
            json={"kind": "test.echo", "target": {"worker": "ignored"}, "input": {"text": "private-operation-text"}},
        )
        self.assertEqual(repeated.status_code, 202)
        self.assertEqual(repeated.json()["operation_id"], operation_id)
        collision = self.client.post(
            "/api/v1/operations",
            headers={**auth, "Idempotency-Key": "operation-submit-1"},
            json={"kind": "test.echo", "target": {"worker": "ignored"}, "input": {"text": "different-private-text"}},
        )
        self.assertEqual(collision.status_code, 409)
        self.assertNotIn("different-private-text", collision.text)
        self.assertEqual(self.client.get(f"/api/v1/operations/{operation_id}", headers=self.login(43)).status_code, 404)
        listed = self.client.get("/api/v1/operations", headers=auth)
        self.assertEqual([item["operation_id"] for item in listed.json()["items"]], [operation_id])
        private = self.operation_service.store.get_private_payload(operation_id)
        self.assertEqual(private, {"text": "private-operation-text"})

    def test_operations_validation_redacts_rejected_input_and_kind_is_allowlisted(self):
        auth = self.login(42)
        malformed = self.client.post(
            "/api/v1/operations",
            headers={**auth, "Idempotency-Key": "operation-invalid-1"},
            json={"kind": "test.echo", "target": {}, "input": "do-not-echo-this-value"},
        )
        self.assertEqual(malformed.status_code, 422)
        self.assertNotIn("do-not-echo-this-value", malformed.text)
        unavailable = self.client.post(
            "/api/v1/operations",
            headers={**auth, "Idempotency-Key": "operation-unavailable-1"},
            json={"kind": "arbitrary.command", "target": {}, "input": {}},
        )
        self.assertEqual(unavailable.status_code, 422)
        self.assertEqual(unavailable.json()["error"]["code"], "OPERATION_KIND_UNAVAILABLE")
        capability = self.client.get("/api/v1/capabilities")
        self.assertIn("operations_v1", capability.json()["capabilities"])

    def test_background_job_submit_is_accepted_without_worker_dispatch(self):
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        request_id = str(uuid.uuid4())

        response = client.post(
            "/api/v1/operations",
            headers={
                **auth,
                "Idempotency-Key": "background-job-1",
                "X-Request-ID": request_id,
            },
            json={
                "kind": "job.submit",
                "target": {"profile": "default", "worker": "local"},
                "input": {
                    "job_kind": "export",
                    "payload": {"url": "https://t.me/c/100/42"},
                },
            },
        )

        self.assertEqual(response.status_code, 202)
        self.assertIn("job.submit", client.get("/api/v1/capabilities").json()["operations"]["supported_kinds"])
        self.assertEqual(self.dispatcher.commands, [])
        operation = self.operation_service.get(self.control.actor(42), response.json()["operation_id"])
        job = self.jobs.get(operation.job_id)
        self.assertEqual(operation.status.value, "queued")
        self.assertEqual(job.status.value, "queued")
        self.assertEqual(job.worker, "local")
        self.assertEqual(self.jobs.command_payload(job.id)["dispatch_mode"], "durable")
        with sqlite3.connect(self.activity_journal.path) as db:
            audit = db.execute(
                "SELECT job_id, operation_id FROM api_activity "
                "WHERE request_id = ? AND activity_type = 'request'",
                (request_id,),
            ).fetchone()
        self.assertEqual(audit, (job.id, operation.id))
        self.jobs.append_event(JobEvent(
            job_id=job.id,
            sequence=1,
            status=JobStatus.RUNNING,
            event_type="started",
        ))
        self.jobs.append_event(JobEvent(
            job_id=job.id,
            sequence=2,
            status=JobStatus.SUCCEEDED,
            event_type="succeeded",
        ))
        self.jobs.prune_terminal_history(retain=0)
        with sqlite3.connect(self.activity_journal.path) as db:
            audit_count = db.execute(
                "SELECT COUNT(*) FROM api_activity WHERE request_id = ?",
                (request_id,),
            ).fetchone()[0]
        self.assertEqual(audit_count, 0)

    def test_backup_verification_submit_accepts_private_archive_password_snapshot(self):
        self.catalog.start_backup_run("backup-run-1", "local")
        self.catalog.finish_backup_run("backup-run-1", "local")
        self.control.utility_settings = self.context.utility_settings
        self.context.utility_settings.set("compress_password", "test-archive-password")
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        client = TestClient(create_backend_app(self.context))

        response = client.post(
            "/api/v1/backups/verify",
            headers={**self.login(42), "Idempotency-Key": "backup-verify-secret-snapshot"},
            json={"worker": "local", "profile": "default", "run_id": "backup-run-1"},
        )

        self.assertEqual(response.status_code, 202, response.text)
        job = self.jobs.get(response.json()["id"])
        self.assertIsNotNone(job)
        self.assertNotIn("test-archive-password", response.text)
        ciphertext = self.jobs.private_value(job.id, "backup_archive_password")
        self.assertIsNotNone(ciphertext)
        self.assertEqual(
            self.context.runtime_settings_store.decrypt_job_secret(
                job.id, "backup_archive_password", ciphertext
            ),
            "test-archive-password",
        )

    def test_background_job_submit_is_not_advertised_without_queue(self):
        capabilities = self.client.get("/api/v1/capabilities").json()
        self.assertNotIn("job.submit", capabilities["operations"]["supported_kinds"])

    def test_retired_profile_sync_api_is_absent_and_vault_status_is_store_only(self):
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        client = TestClient(create_backend_app(self.context))
        capabilities = client.get("/api/v1/capabilities").json()
        self.assertNotIn("profile.sync", capabilities["operations"]["supported_kinds"])
        self.assertEqual(
            client.post(
                "/internal/v1/profiles/sync",
                headers={"Authorization": "Bearer internal"},
                json={"profiles": []},
            ).status_code,
            404,
        )
        self.assertEqual(
            client.get("/internal/v1/profile-sync").status_code,
            404,
        )

        provisioner = FakeProfileProvisioner()
        provisioner.profiles = lambda actor_user_id=None: [{
            "name": "default",
            "active": True,
            "status": "active",
            "vault": True,
            "workers": [{
                "worker": "local",
                "status": "waiting",
                "desired_revision": 4,
                "installed_revision": None,
            }],
        }]
        self.context.profile_provisioner = provisioner
        self.dispatcher.profile_sync_status = lambda _worker: self.fail(
            "Vault management must not poll worker sync state"
        )
        response = client.get("/api/v1/profiles/management", headers=self.login())
        self.assertEqual(response.status_code, 200, response.text)
        worker_state = response.json()["items"][0]["workers"][0]
        self.assertEqual(worker_state["status"], "waiting")
        self.assertNotIn("runtime_status", worker_state)
        self.assertNotIn("vault_ack_status", worker_state)
        client.close()
    def test_local_profile_scan_requires_actor_and_returns_selected_worker_snapshot(self):
        calls = []
        self.dispatcher.scan_local_profiles = lambda worker: calls.append(worker) or {
            "items": [
                {
                    "name": "irang",
                    "ready": True,
                    "reason_codes": [],
                    "checks": [
                        {"name": "identity", "ready": True, "code": "OK"},
                        {"name": "root_session", "ready": True, "code": "OK"},
                        {"name": "user1_session", "ready": True, "code": "OK"},
                    ],
                    "upload_lane": {
                        "status": "running",
                        "phase": "validating_upload",
                        "progress": 70,
                        "code": "OK",
                        "updated_at": "2026-10-14T00:00:00+00:00",
                    },
                }
            ]
        }

        denied = self.client.post("/api/v1/workers/local/profiles/scan")
        self.assertEqual(denied.status_code, 401)

        response = self.client.post(
            "/api/v1/workers/local/profiles/scan", headers=self.login(42)
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(calls, ["local"])
        self.assertEqual(body["worker"], "local")
        self.assertTrue(body["checked_at"])
        self.assertEqual(body["items"][0]["name"], "irang")
        self.assertTrue(body["items"][0]["ready"])
        self.assertEqual(body["items"][0]["upload_lane"]["phase"], "validating_upload")
        self.assertEqual(body["items"][0]["upload_lane"]["progress"], 70)
        self.assertNotIn("/data", response.text)
        self.assertNotIn("telegram_user_id", response.text)

        self.dispatcher.profile_local_inventory = lambda worker: calls.append(f"snapshot:{worker}") or {
            "items": [{
                "name": "irang",
                "ready": True,
                "reason_codes": [],
                "checks": [
                    {"name": "identity", "ready": True, "code": "OK"},
                    {"name": "root_session", "ready": True, "code": "OK"},
                    {"name": "user1_session", "ready": True, "code": "OK"},
                ],
                "upload_lane": {
                    "status": "ready", "phase": "ready", "progress": 100,
                    "code": "OK", "updated_at": "2026-10-14T00:00:00+00:00"
                },
            }]
        }
        status_response = self.client.get(
            "/api/v1/workers/local/profiles/local", headers=self.login(42)
        )
        self.assertEqual(status_response.status_code, 200, status_response.text)
        self.assertEqual(status_response.json()["items"][0]["upload_lane"]["status"], "ready")
        self.assertEqual(calls[-1], "snapshot:local")

        missing = self.client.post(
            "/api/v1/workers/not-registered/profiles/scan", headers=self.login(42)
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(calls, ["local", "snapshot:local"])

    def test_profile_catalog_scan_returns_async_operation_with_worker_profile_progress(self):
        entered = threading.Event()
        release = threading.Event()
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": [{
            "name": "default",
            "ready": True,
            "reason_codes": [],
            "checks": [
                {"name": "identity", "ready": True, "code": "OK"},
                {"name": "root_session", "ready": True, "code": "OK"},
                {"name": "user1_session", "ready": True, "code": "OK"},
            ],
        }]}

        original_canary = self.dispatcher.start_profile_readiness_canary

        def slow_canary(*args, **kwargs):
            entered.set()
            release.wait(timeout=3)
            return original_canary(*args, **kwargs)

        self.dispatcher.profile_tdl_diagnostics = lambda *_args: self.fail(
            "profile scan must not run a second diagnostic TDL probe"
        )
        self.dispatcher.start_profile_readiness_canary = slow_canary
        try:
            response = self.client.post(
                "/api/v1/profiles/local/scan", headers=self.login(42)
            )
            self.assertEqual(response.status_code, 202, response.text)
            operation_id = response.json()["id"]
            self.assertTrue(entered.wait(timeout=1), "scan must run outside the HTTP request")

            progress = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=self.login(42)
            )
            self.assertEqual(progress.status_code, 200, progress.text)
            self.assertEqual(progress.json()["status"], "running")
            worker = progress.json()["progress"]["workers"][0]
            self.assertEqual(worker["name"], "local")
            self.assertEqual(worker["status"], "running")
            self.assertEqual(worker["profiles"][0]["name"], "default")
            self.assertEqual(worker["profiles"][0]["status"], "running")
        finally:
            release.set()

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            completed = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=self.login(42)
            )
            if completed.status_code == 200 and completed.json()["status"] in {
                "succeeded", "failed"
            }:
                break
            time.sleep(0.01)
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["status"], "succeeded")
        self.assertEqual(
            completed.json()["progress"]["workers"][0]["profiles"][0]["status"],
            "succeeded",
        )
        cells = {
            (cell["worker"], cell["profile"], cell["runtime"]): cell
            for cell in self.runtime_readiness_store.public_snapshot()["cells"]
        }
        for runtime in ("export", "download", "upload", "storage", "tts", "quick_mode"):
            with self.subTest(runtime=runtime):
                self.assertIn(("local", "default", runtime), cells)
                self.assertIn("last_attempt", cells[("local", "default", runtime)])
                self.assertEqual(
                    cells[("local", "default", runtime)]["last_attempt"]["target"],
                    {"worker": "local", "profile": "default", "runtime": runtime},
                )
        storage_attempt = cells[("local", "default", "storage")]["last_attempt"]
        self.assertEqual(storage_attempt["dependencies"], ["upload"])
        self.assertEqual(
            {check["name"] for check in storage_attempt["checks"]},
            {"upload", "storage"},
        )
        quick_attempt = cells[("local", "default", "quick_mode")]["last_attempt"]
        self.assertEqual(quick_attempt["phase"], "derived_readiness")
        self.assertEqual(
            quick_attempt["dependencies"],
            ["quick_mode_runtime", "rclone_storage", "export", "download", "upload", "storage"],
        )

    def test_profile_scan_isolates_a_busy_profile_and_scans_other_profiles(self):
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": [
            {
                "name": "default",
                "ready": False,
                "reason_codes": ["PROFILE_SESSION_BUSY"],
                "checks": [
                    {"name": "identity", "ready": False, "code": "PROFILE_SESSION_BUSY"},
                    {"name": "root_session", "ready": True, "code": "OK"},
                    {"name": "user1_session", "ready": True, "code": "OK"},
                ],
            },
            {
                "name": "archive",
                "ready": False,
                "reason_codes": ["PROFILE_SESSION_IDENTITY_MISMATCH"],
                "checks": [
                    {"name": "identity", "ready": False, "code": "PROFILE_SESSION_IDENTITY_MISMATCH"},
                    {"name": "root_session", "ready": True, "code": "OK"},
                    {"name": "user1_session", "ready": True, "code": "OK"},
                ],
            },
        ]}
        self.dispatcher.tts_health_result = {
            "ready": True,
            "helpers_ready": True,
            "helpers": [{"slot": slot, "status": "ready"} for slot in range(1, 4)],
        }

        response = self.run_profile_catalog_scan(self.login(42))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [(worker, profile) for worker, profile, *_ in self.dispatcher.profile_readiness_canary_calls],
            [("local", "archive")],
        )
        self.assertEqual(
            self.runtime_readiness_store.cell("local", "default", "export")["reason_code"],
            "PROFILE_SESSION_BUSY",
        )
        self.assertEqual(
            self.runtime_readiness_store.cell("local", "archive", "export")["status"],
            "ready",
        )

    def test_single_worker_profile_scan_preserves_other_workers_and_skips_resolver(self):
        auth = self.login(42)
        self.workers.values["remote-1"] = {
            "url": "https://remote-1.example.test",
            "token": "remote-secret",
            "enabled": True,
        }
        self.local_profile_catalog.replace_scan(
            checked_at="t1",
            workers=[
                {"name": "local", "status": "success", "checked_at": "local-old", "error_code": ""},
                {"name": "remote-1", "status": "success", "checked_at": "remote-old", "error_code": ""},
            ],
            inventories=[
                {"worker": "local", "checked_at": "local-old", "items": [{
                    "name": "default", "ready": True, "reason_codes": [],
                    "checks": [
                        {"name": "identity", "ready": True, "code": "OK"},
                        {"name": "root_session", "ready": True, "code": "OK"},
                        {"name": "user1_session", "ready": True, "code": "OK"},
                    ],
                }]},
                {"worker": "remote-1", "checked_at": "remote-old", "items": [{
                    "name": "stale", "ready": True, "reason_codes": [],
                    "checks": [
                        {"name": "identity", "ready": True, "code": "OK"},
                        {"name": "root_session", "ready": True, "code": "OK"},
                        {"name": "user1_session", "ready": True, "code": "OK"},
                    ],
                }]},
            ],
        )
        self.runtime_readiness_store.upsert_cell(
            worker="local", profile="default", runtime="export", ready=True,
            fingerprint="b" * 64, checked_at="local-readiness-old",
        )
        inventory_calls = []
        resolver_calls = []
        self.dispatcher.profile_local_inventory = lambda worker: inventory_calls.append(worker) or {
            "items": [{
                "name": "default",
                "ready": True,
                "reason_codes": [],
                "checks": [
                    {"name": "identity", "ready": True, "code": "OK"},
                    {"name": "root_session", "ready": True, "code": "OK"},
                    {"name": "user1_session", "ready": True, "code": "OK"},
                ],
            }],
        }
        self.dispatcher.profile_tdl_diagnostics = lambda worker, profile: {
            "ready": True, "reason_codes": [], "fingerprint": "a" * 64,
        }
        self.dispatcher.safelink_runtime_readiness = lambda worker: resolver_calls.append(worker) or self.fail(
            "Profile worker scan must not probe disabled Resolver"
        )

        response = self.client.post(
            "/api/v1/profiles/local/scan/worker",
            headers=auth,
            json={"worker": "remote-1"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["id"]
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            operation = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=auth
            )
            if operation.status_code == 200 and operation.json()["status"] in {
                "succeeded", "failed"
            }:
                break
            time.sleep(0.01)
        self.assertEqual(operation.json()["status"], "succeeded", operation.text)
        self.assertEqual(operation.json()["target"], {"kind": "worker", "worker": "remote-1"})
        self.assertEqual(inventory_calls, ["remote-1"])
        self.assertEqual(resolver_calls, [])

        catalog = self.client.get("/api/v1/profiles/local", headers=auth).json()
        worker_times = {item["name"]: item["checked_at"] for item in catalog["workers"]}
        inventory_times = {item["worker"]: item["checked_at"] for item in catalog["inventories"]}
        self.assertEqual(worker_times["local"], "local-old")
        self.assertEqual(inventory_times["local"], "local-old")
        self.assertNotEqual(worker_times["remote-1"], "remote-old")
        self.assertEqual(
            next(item for item in catalog["inventories"] if item["worker"] == "remote-1")["items"][0]["name"],
            "default",
        )
        local_cell = self.runtime_readiness_store.cell("local", "default", "export")
        self.assertEqual(local_cell["checked_at"], "local-readiness-old")

    def test_single_worker_scan_operation_fails_when_worker_inventory_fails(self):
        auth = self.login(42)
        worker = "remote-1"
        self.workers.values[worker] = {
            "url": "https://remote-1.example.test",
            "token": "remote-secret",
            "enabled": True,
        }

        def unavailable(_worker):
            raise RuntimeError("worker unavailable")

        self.dispatcher.profile_local_inventory = unavailable
        response = self.client.post(
            "/api/v1/profiles/local/scan/worker",
            headers=auth,
            json={"worker": worker},
        )
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["id"]
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            operation = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=auth
            ).json()
            if operation["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.01)

        self.assertEqual(operation["status"], "failed")
        self.assertEqual(operation["error_code"], "WORKER_SCAN_FAILED")
        worker_progress = operation["progress"]["workers"][0]
        self.assertEqual(worker_progress["name"], worker)
        self.assertEqual(worker_progress["status"], "failed")

    def test_profile_scan_log_endpoint_is_authenticated_and_returns_worker_cursor_page(self):
        operation, created = self.profile_scan_store.create(
            42, target={"kind": "worker", "worker": "remote-1"}
        )
        self.assertTrue(created)
        self.profile_scan_store.report_worker(
            operation["id"], "remote-1", "running", phase="profile_probe",
            profiles=["default"],
        )
        self.profile_scan_store.append_log(
            operation["id"], worker="remote-1", profile="default",
            runtime="export", kind="output", stream="stdout",
            text="raw \x1b[32mline\x1b[0m\r\n",
        )

        path = f"/api/v1/profiles/local/scan/{operation['id']}/logs"
        self.assertEqual(self.client.get(path, params={"worker": "remote-1"}).status_code, 401)
        response = self.client.get(
            path,
            headers=self.login(42),
            params={"worker": "remote-1", "after_sequence": 0, "limit": 10},
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["events"][0]["text"], "raw \x1b[32mline\x1b[0m\r\n")
        self.assertEqual(payload["next_sequence"], payload["events"][0]["sequence"])
        self.assertFalse(payload["has_more"])

    def test_worker_scan_persists_canary_logs_while_the_scan_is_running(self):
        from uuid import uuid4

        auth = self.login(42)
        worker = "remote-1"
        self.workers.values[worker] = {
            "url": "https://remote-1.example.test", "token": "remote-secret",
            "enabled": True,
        }
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": [{
            "name": "default", "ready": True, "reason_codes": [],
            "checks": [
                {"name": "identity", "ready": True, "code": "OK"},
                {"name": "root_session", "ready": True, "code": "OK"},
                {"name": "user1_session", "ready": True, "code": "OK"},
            ],
        }]}
        self.dispatcher.profile_tdl_diagnostics = lambda _worker, _profile: {
            "ready": True, "reason_codes": [], "fingerprint": "a" * 64,
        }
        canary_id = str(uuid4())
        command_log = {
            "sequence": 1, "runtime": "export", "type": "command",
            "stream": "system", "text": "$ tdl chat export -c -1001234567890",
            "exit_code": None,
        }
        output_log = {
            "sequence": 2, "runtime": "export", "type": "output",
            "stream": "stdout", "text": "\x1b[32mExported 1\x1b[0m\r\n",
            "exit_code": None,
        }
        terminal_canary = {
            "id": canary_id, "profile": "default", "status": "succeeded",
            "phase": "complete", "checks": {
                name: {"ready": True, "reason_code": ""}
                for name in ("export", "download", "upload", "storage", "tts")
            },
            "messages": [], "session_fingerprint": "a" * 64,
            "upload_session_fingerprint": "b" * 64,
            "logs": [command_log, output_log], "error_code": "",
        }
        self.dispatcher.start_profile_readiness_canary = lambda *_args, **_kwargs: {
            **terminal_canary, "status": "running", "phase": "export_canary",
            "logs": [command_log],
        }
        self.dispatcher.profile_readiness_canary = lambda _worker, _id: terminal_canary

        response = self.client.post(
            "/api/v1/profiles/local/scan/worker", headers=auth,
            json={"worker": worker},
        )
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["id"]
        logs_path = f"/api/v1/profiles/local/scan/{operation_id}/logs"
        first_event = None
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            operation = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=auth
            ).json()
            page = self.client.get(
                logs_path, headers=auth,
                params={"worker": worker, "after_sequence": 0},
            ).json()
            if page["events"]:
                first_event = page["events"][0]
                self.assertEqual(operation["status"], "running")
                break
            time.sleep(0.02)
        self.assertIsNotNone(first_event, "worker command log should arrive before scan terminal")
        self.assertEqual(first_event["text"], command_log["text"])

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            operation = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=auth
            ).json()
            if operation["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.02)
        self.assertEqual(operation["status"], "succeeded", operation)
        later = self.client.get(
            logs_path, headers=auth,
            params={"worker": worker, "after_sequence": first_event["sequence"]},
        ).json()
        self.assertEqual(later["events"][0]["text"], output_log["text"])
        self.assertEqual(later["events"][0]["stream"], "stdout")

    def test_targeted_worker_runtime_scan_updates_only_selected_cell(self):
        auth = self.login(42)
        checked_at = "2026-10-31T10:00:00Z"
        self.runtime_readiness_store.apply_export_scan(
            checked_at=checked_at,
            workers=[{"worker": "local", "status": "success"}],
            profiles={},
        )
        self.runtime_readiness_store.upsert_cell(
            worker="local", profile=None, runtime="tts_helper", ready=True,
            fingerprint="a" * 64, checked_at=checked_at,
        )
        self.runtime_readiness_store.upsert_cell(
            worker="local", profile=None, runtime="rclone_storage", ready=True,
            fingerprint="b" * 64, checked_at=checked_at,
        )
        calls = []

        def resolver_probe(worker):
            calls.append(("resolver", worker))
            return {
                "ready": True,
                "fingerprint": "c" * 64,
                "reason_code": "",
                "stdout": "must-not-be-stored",
                "session": "must-not-be-stored",
            }

        self.dispatcher.safelink_runtime_readiness = resolver_probe
        self.dispatcher.profile_local_inventory = lambda worker: calls.append(("inventory", worker))
        self.dispatcher.tts_health = lambda worker: calls.append(("tts_helper", worker))
        self.dispatcher.quickmode_runtime_readiness = lambda worker, _destination: calls.append(("quick_mode_runtime", worker))
        self.dispatcher.rclone_storage_runtime_readiness = lambda worker, _destination: calls.append(("rclone_storage", worker))

        response = self.client.post(
            "/api/v1/profiles/local/scan/runtime",
            headers=auth,
            json={"worker": "local", "runtime": "resolver"},
        )

        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["id"]
        self.assertEqual(response.json()["target"], {
            "kind": "worker_runtime", "worker": "local", "runtime": "resolver",
        })
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            completed = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=auth
            )
            if completed.json()["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.01)

        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["status"], "succeeded")
        self.assertEqual(calls, [("resolver", "local")])
        resolver = self.runtime_readiness_store.cell("local", None, "resolver")
        helper = self.runtime_readiness_store.cell("local", None, "tts_helper")
        rclone = self.runtime_readiness_store.cell("local", None, "rclone_storage")
        self.assertEqual(resolver["status"], "ready")
        self.assertEqual(resolver["last_attempt"]["target"]["runtime"], "resolver")
        self.assertEqual(helper["checked_at"], checked_at)
        self.assertEqual(rclone["checked_at"], checked_at)
        public = self.client.get("/api/v1/profiles/local", headers=auth)
        self.assertEqual(public.status_code, 200, public.text)
        self.assertIn("last_attempt", public.text)
        self.assertNotIn("must-not-be-stored", public.text)
        self.assertNotIn("c" * 64, public.text)

    def test_targeted_worker_runtime_scan_rejects_unknown_runtime(self):
        response = self.client.post(
            "/api/v1/profiles/local/scan/runtime",
            headers=self.login(42),
            json={"worker": "local", "runtime": "utility"},
        )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["error"]["code"], "PROFILE_SCAN_TARGET_INVALID")
        self.assertEqual(self.dispatcher.tts_health_calls, [])

    def test_targeted_storage_profile_scan_updates_upload_and_storage_only(self):
        auth = self.login(42)
        checked_at = "2026-10-31T10:00:00Z"
        self.local_profile_catalog.replace_scan(
            checked_at=checked_at,
            workers=[{"name": "local", "status": "success", "checked_at": checked_at}],
            inventories=[{
                "worker": "local",
                "checked_at": checked_at,
                "items": [{
                    "name": "default",
                    "ready": True,
                    "reason_codes": [],
                    "checks": [
                        {"name": name, "ready": True, "code": "OK"}
                        for name in ("identity", "root_session", "user1_session")
                    ],
                }],
            }],
        )
        self.dispatcher.profile_local_inventory = lambda _worker: self.fail(
            "targeted Storage scan must not read the worker's full profile inventory"
        )
        self.dispatcher.profile_tdl_diagnostic_result["fingerprint"] = "a" * 64
        for runtime in ("export", "download", "tts"):
            self.runtime_readiness_store.upsert_cell(
                worker="local", profile="default", runtime=runtime, ready=True,
                fingerprint=("b" if runtime == "export" else "c" if runtime == "download" else "d") * 64,
                checked_at=checked_at,
            )

        response = self.client.post(
            "/api/v1/profiles/local/scan/service",
            headers=auth,
            json={"worker": "local", "profile": "default", "runtime": "storage"},
        )

        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["id"]
        self.assertEqual(response.json()["target"], {
            "kind": "profile_runtime", "worker": "local", "profile": "default", "runtime": "storage",
        })
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            completed = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=auth
            )
            if completed.json()["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.01)

        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["status"], "succeeded")
        self.assertEqual(self.dispatcher.profile_readiness_canary_scopes[-1], ("storage",))
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "upload")["status"], "ready")
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "storage")["status"], "ready")
        storage_attempt = self.runtime_readiness_store.cell("local", "default", "storage")["last_attempt"]
        self.assertEqual(storage_attempt["dependencies"], ["upload"])
        self.assertEqual({check["name"] for check in storage_attempt["checks"]}, {"upload", "storage"})
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "export")["checked_at"], checked_at)
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "download")["checked_at"], checked_at)
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "tts")["checked_at"], checked_at)
        public = self.client.get("/api/v1/profiles/local", headers=auth)
        self.assertEqual(public.status_code, 200, public.text)
        self.assertNotIn("a" * 64, public.text)

    def test_targeted_quick_mode_profile_scan_uses_saved_cells_without_worker_probe(self):
        auth = self.login(42)
        checked_at = "2026-10-31T10:00:00Z"
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": [{
            "name": "default",
            "ready": True,
            "reason_codes": [],
            "checks": [
                {"name": "identity", "ready": True, "code": "OK"},
                {"name": "root_session", "ready": True, "code": "OK"},
                {"name": "user1_session", "ready": True, "code": "OK"},
            ],
        }]}
        self.local_profile_catalog.replace_scan(
            checked_at=checked_at,
            workers=[{"name": "local", "status": "success", "checked_at": checked_at}],
            inventories=[{"worker": "local", "checked_at": checked_at, "items": [{"name": "default", "ready": True}]}],
        )
        store = self.runtime_readiness_store
        store.upsert_cell(worker="local", profile=None, runtime="quick_mode_runtime", ready=True, fingerprint="a" * 64, checked_at=checked_at)
        store.upsert_cell(worker="local", profile=None, runtime="rclone_storage", ready=True, fingerprint="b" * 64, destination_fingerprint=hashlib.sha256(b"googledrive:backup").hexdigest(), checked_at=checked_at)
        upload_session_fingerprint = self.dispatcher.capabilities("local")["storage_upload_fingerprints"]["default"]
        for runtime, fingerprint in (("export", "c"), ("download", "d"), ("upload", "e"), ("storage", "f")):
            store.upsert_cell(
                worker="local", profile="default", runtime=runtime, ready=True,
                fingerprint=fingerprint * 64,
                session_fingerprint="c" * 64 if runtime == "download" else upload_session_fingerprint if runtime in {"upload", "storage"} else "",
                destination_fingerprint=self.control.tdl_access_store.destination_fingerprint("123") if runtime == "storage" else "",
                checked_at=checked_at,
            )
        # Storage and Upload must refer to the same Upload lane session.
        store.upsert_cell(worker="local", profile="default", runtime="storage", ready=True, fingerprint="f" * 64, session_fingerprint=upload_session_fingerprint, destination_fingerprint=self.control.tdl_access_store.destination_fingerprint("123"), checked_at=checked_at)
        store.upsert_cell(worker="local", profile="default", runtime="upload", ready=True, fingerprint="e" * 64, session_fingerprint=upload_session_fingerprint, checked_at=checked_at)
        self.dispatcher.quickmode_runtime_readiness = lambda *_args: self.fail("Quick Mode profile calculation must not probe workers")
        self.dispatcher.rclone_storage_runtime_readiness = lambda *_args: self.fail("Quick Mode profile calculation must not probe rclone")
        self.dispatcher.start_profile_readiness_canary = lambda *_args, **_kwargs: self.fail("Quick Mode profile calculation must not start a canary")

        response = self.client.post(
            "/api/v1/profiles/local/scan/service",
            headers=auth,
            json={"worker": "local", "profile": "default", "runtime": "quick_mode"},
        )

        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["id"]
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            completed = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=auth
            )
            if completed.json()["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.01)
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["status"], "succeeded")
        quick_mode = store.cell("local", "default", "quick_mode")
        self.assertEqual(quick_mode["status"], "ready", quick_mode)

    def test_targeted_tts_profile_scan_updates_helper_dependency_and_only_selected_profile(self):
        auth = self.login(42)
        checked_at = "2026-10-31T10:00:00Z"
        self.local_profile_catalog.replace_scan(
            checked_at=checked_at,
            workers=[{"name": "local", "status": "success", "checked_at": checked_at}],
            inventories=[{"worker": "local", "checked_at": checked_at, "items": [{"name": "default"}]}],
        )
        self.dispatcher.profile_local_inventory = lambda _worker: self.fail(
            "targeted TTS scan must not read the worker's full profile inventory"
        )
        self.dispatcher.profile_tdl_diagnostic_result["fingerprint"] = "a" * 64
        self.dispatcher.tts_health_result = {
            "helpers_ready": True,
            "available_profiles": ["default"],
            "helpers": [
                {"slot": slot, "status": "ready", "bootstrap_percent": 100, "checked_at": checked_at}
                for slot in range(1, 4)
            ],
        }
        self.runtime_readiness_store.upsert_cell(
            worker="local", profile="default", runtime="export", ready=True,
            fingerprint="b" * 64, checked_at=checked_at,
        )
        self.runtime_readiness_store.upsert_cell(
            worker="local", profile="archive", runtime="tts", ready=True,
            fingerprint="c" * 64, checked_at=checked_at,
        )

        response = self.client.post(
            "/api/v1/profiles/local/scan/service",
            headers=auth,
            json={"worker": "local", "profile": "default", "runtime": "tts"},
        )

        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["id"]
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            completed = self.client.get(
                f"/api/v1/profiles/local/scan/{operation_id}", headers=auth
            )
            if completed.json()["status"] in {"succeeded", "failed"}:
                break
            time.sleep(0.01)
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["status"], "succeeded")
        self.assertEqual(self.dispatcher.profile_readiness_canary_scopes[-1], ("tts",))
        self.assertEqual(self.dispatcher.tts_health_calls, ["local"])
        self.assertEqual(self.runtime_readiness_store.cell("local", None, "tts_helper")["status"], "ready")
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "tts")["status"], "ready")
        tts_attempt = self.runtime_readiness_store.cell("local", "default", "tts")["last_attempt"]
        self.assertEqual(tts_attempt["dependencies"], ["tts_helper"])
        self.assertEqual({check["name"] for check in tts_attempt["checks"]}, {"tts", "tts_helper"})
        self.assertEqual(self.runtime_readiness_store.cell("local", "archive", "tts")["checked_at"], checked_at)
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "export")["checked_at"], checked_at)

    def test_local_profile_scan_distinguishes_timeout_offline_and_worker_api_failure(self):
        from tme3bot.infrastructure.http_client import JsonHttpError

        auth = self.login(42)
        client = TestClient(create_backend_app(self.context))
        cases = (
            (JsonHttpError(504, "timeout", kind="timeout"), 504, "WORKER_TIMEOUT"),
            (JsonHttpError(503, "unavailable", kind="network"), 503, "WORKER_UNAVAILABLE"),
            (JsonHttpError(500, "private worker detail", kind="response"), 502, "WORKER_SCAN_FAILED"),
        )
        for error, expected_status, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                def fail(_worker, current=error):
                    raise current

                self.dispatcher.scan_local_profiles = fail
                response = client.post("/api/v1/workers/local/profiles/scan", headers=auth)
                self.assertEqual(response.status_code, expected_status, response.text)
                self.assertEqual(response.json()["error"]["code"], expected_code)
                self.assertNotIn("private worker detail", response.text)

    def test_cross_worker_profile_scan_persists_successful_workers_and_drops_failed_inventory(self):
        from tme3bot.infrastructure.http_client import JsonHttpError

        self.workers.values["remote-1"] = {
            "url": "https://remote-1.example.test",
            "token": "remote-secret",
            "enabled": True,
        }
        self.workers.values["remote-2"] = {
            "url": "https://remote-2.example.test",
            "token": "remote-secret-2",
            "enabled": False,
        }
        self.local_profile_catalog.replace_scan(
            checked_at="2026-10-15T00:00:00+00:00",
            workers=[{"name": "remote-1", "status": "success", "checked_at": "old"}],
            inventories=[{
                "worker": "remote-1", "checked_at": "old", "items": [{"name": "stale"}]
            }],
        )
        calls = []

        def inventory(worker):
            calls.append(worker)
            if worker == "remote-1":
                raise JsonHttpError(503, "private worker detail", kind="network")
            return {"items": [
                {
                    "name": "default",
                    "ready": True,
                    "reason_codes": [],
                    "checks": [
                        {"name": "identity", "ready": True, "code": "OK"},
                        {"name": "root_session", "ready": True, "code": "OK"},
                        {"name": "user1_session", "ready": True, "code": "OK"},
                    ],
                    "upload_lane": {"status": "ready", "phase": "ready", "progress": 100, "code": "OK"},
                    "telegram_user_id": 42,
                    "path": "/data/private",
                    "secret": "must-not-leak",
                },
                {
                    "name": "incomplete",
                    "ready": False,
                    "reason_codes": ["PROFILE_USER1_SESSION_MISSING"],
                    "checks": [
                        {"name": "identity", "ready": True, "code": "OK"},
                        {"name": "root_session", "ready": True, "code": "OK"},
                        {"name": "user1_session", "ready": False, "code": "PROFILE_USER1_SESSION_MISSING"},
                    ],
                },
            ]}

        self.dispatcher.profile_local_inventory = inventory
        self.dispatcher.profile_tdl_diagnostics = lambda worker, profile: {
            "ready": True,
            "reason_codes": [],
            "fingerprint": hashlib.sha256(f"{worker}:{profile}".encode()).hexdigest(),
        }
        utility_probe_calls = []
        self.dispatcher.utility_runtime_readiness = lambda worker: utility_probe_calls.append(worker) or {
            "ready": True, "reason_code": "", "fingerprint": "c" * 64,
        }
        resolver_probe_calls = []
        self.dispatcher.safelink_runtime_readiness = lambda worker: (
            resolver_probe_calls.append(worker)
            or {"ready": True, "reason_code": "", "fingerprint": "e" * 64}
        )
        self.dispatcher.scan_local_profiles = lambda _worker: self.fail(
            "cross-worker scan must not start Upload lane preparation"
        )
        auth = self.login(42)
        denied = self.client.post("/api/v1/profiles/local/scan")
        self.assertEqual(denied.status_code, 401)

        response = self.run_profile_catalog_scan(auth)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertCountEqual(calls, ["local", "remote-1"])
        self.assertEqual(
            [(item["name"], item["status"]) for item in body["workers"]],
            [("local", "success"), ("remote-1", "failed"), ("remote-2", "disabled")],
        )
        self.assertEqual(body["workers"][1]["error_code"], "WORKER_UNAVAILABLE")
        self.assertEqual([item["worker"] for item in body["inventories"]], ["local"])
        self.assertEqual(
            [item["name"] for item in body["inventories"][0]["items"]],
            ["default", "incomplete"],
        )
        self.assertEqual(body["profiles"], [
            {"name": "default", "workers": ["local"], "exclusive_worker": "local"},
        ])
        self.assertNotIn("telegram_user_id", response.text)
        self.assertNotIn("/data", response.text)
        self.assertNotIn("must-not-leak", response.text)
        self.assertNotIn("fingerprint", response.text)
        self.assertEqual(resolver_probe_calls, [])
        utility_cells = [
            item for item in body["runtime_readiness"]["cells"]
            if item["runtime"] == "utility"
        ]
        self.assertEqual(utility_cells, [])
        self.assertEqual(utility_probe_calls, [])
        self.assertIsNone(self.runtime_readiness_store.cell("local", None, "utility"))
        self.assertEqual(
            self.runtime_readiness_store.cell("local", "default", "export")["fingerprint"],
            "",
        )
        self.assertEqual(
            self.runtime_readiness_store.cell("local", "incomplete", "export")["status"],
            "ready",
        )
        self.assertIsNone(self.runtime_readiness_store.cell("local", None, "resolver"))
        resolver_cells = [
            item for item in body["runtime_readiness"]["cells"]
            if item["runtime"] == "resolver"
        ]
        self.assertEqual(resolver_cells, [])
        self.assertEqual(body["runtime_readiness"]["workers"][1]["status"], "failed")

        before_read = list(calls)
        read = self.client.get("/api/v1/profiles/local", headers=auth)
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(read.json(), body)
        self.assertEqual(calls, before_read)
        self.assertEqual(resolver_probe_calls, [])
        self.assertNotIn("stale", read.text)

    def test_profile_scan_trusts_successful_canary_despite_identity_diagnostic_mismatch(self):
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            self.runtime_readiness_store
        )
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": [{
            "name": "default",
            "ready": False,
            "reason_codes": ["PROFILE_SESSION_IDENTITY_MISMATCH"],
            "checks": [
                {"name": "identity", "ready": False, "code": "PROFILE_SESSION_IDENTITY_MISMATCH"},
                {"name": "root_session", "ready": True, "code": "OK"},
                {"name": "user1_session", "ready": True, "code": "OK"},
            ],
            "upload_lane": {
                "status": "ready", "phase": "ready", "progress": 100,
                "code": "OK", "updated_at": "2026-10-23T00:00:00Z",
            },
        }]}

        def diagnose_profile(worker, profile):
            self.dispatcher.profile_tdl_diagnostic_calls.append((worker, profile))
            return {
                "ready": True,
                "reason_codes": [],
                "fingerprint": "a" * 64,
            }

        self.dispatcher.profile_tdl_diagnostics = diagnose_profile
        self.dispatcher.tts_health_result = {
            "ready": True,
            "helpers_ready": True,
            "helpers": [
                {"slot": slot, "status": "ready", "bootstrap_percent": 100}
                for slot in range(1, 4)
            ],
        }
        response = self.run_profile_catalog_scan(self.login(42))

        self.assertEqual(response.status_code, 200, response.text)
        cell = self.runtime_readiness_store.cell("local", "default", "tts")
        self.assertEqual(cell["status"], "ready")
        self.assertEqual(cell["session_fingerprint"], "")
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "export")["status"], "ready")
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "download")["status"], "ready")
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "storage")["status"], "ready")
        tts_worker = self.runtime_readiness_store.cell("local", None, "tts_helper")
        self.assertEqual(tts_worker["status"], "ready")
        self.assertEqual(self.dispatcher.tts_health_calls, ["local"])
        self.assertEqual(self.dispatcher.profile_tdl_diagnostic_calls, [])
        self.assertEqual(len(self.dispatcher.profile_readiness_canary_calls), 1)
        self.assertEqual(self.dispatcher.commands, [])
        self.assertEqual(self.jobs.list(profile="default", limit=20), [])

    def test_profile_scan_reports_cleanup_failure_without_revoking_ready_lanes(self):
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": [{
            "name": "default", "ready": True, "reason_codes": [],
            "checks": [
                {"name": "identity", "ready": True, "code": "OK"},
                {"name": "root_session", "ready": True, "code": "OK"},
                {"name": "user1_session", "ready": True, "code": "OK"},
            ],
        }]}
        self.dispatcher.profile_tdl_diagnostics = lambda _worker, _profile: {
            "ready": True, "reason_codes": [], "fingerprint": "a" * 64,
        }
        self.dispatcher.profile_readiness_canary_messages = [
            {"target": "storage", "message_id": 801},
            {"target": "tts", "message_id": 802},
        ]
        self.bot.delete_error = True

        response = self.run_profile_catalog_scan(self.login(42))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "upload")["status"], "ready")
        self.assertEqual(self.runtime_readiness_store.cell("local", "default", "storage")["status"], "ready")
        self.assertEqual(len(self.bot.delete_calls), 2)
        operation = self.profile_scan_store.latest()
        progress_profile = operation["progress"]["workers"][0]["profiles"][0]
        self.assertEqual(progress_profile["cleanup"]["status"], "failed")
        self.assertEqual(
            [item["message_id"] for item in progress_profile["cleanup"]["items"]],
            [801, 802],
        )
        self.assertTrue(all(
            item["error_code"] == "CANARY_CLEANUP_FAILED"
            for item in progress_profile["cleanup"]["items"]
        ))

    def test_profile_scan_persists_rclone_storage_readiness_for_configured_root(self):
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            self.runtime_readiness_store
        )
        self.context.utility_settings.set("rclone_destination", "googledrive:storage")
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": [{
            "name": "default",
            "ready": True,
            "reason_codes": [],
            "checks": [
                {"name": "identity", "ready": True, "code": "OK"},
                {"name": "root_session", "ready": True, "code": "OK"},
                {"name": "user1_session", "ready": True, "code": "OK"},
            ],
            "upload_lane": {
                "status": "ready", "phase": "ready", "progress": 100,
                "code": "OK", "updated_at": "2026-10-23T00:00:00Z",
            },
        }]}
        self.dispatcher.profile_tdl_diagnostics = lambda _worker, _profile: {
            "ready": True, "reason_codes": [], "fingerprint": "a" * 64,
        }
        probe_calls = []
        self.dispatcher.rclone_storage_runtime_readiness = lambda worker, destination: (
            probe_calls.append((worker, destination))
            or {"ready": True, "reason_code": "", "fingerprint": "f" * 64}
        )

        response = self.run_profile_catalog_scan(self.login(42))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(probe_calls, [("local", "googledrive:storage")])
        cell = self.runtime_readiness_store.cell("local", None, "rclone_storage")
        self.assertEqual(cell["status"], "ready")
        self.assertEqual(
            cell["destination_fingerprint"],
            hashlib.sha256(b"googledrive:storage").hexdigest(),
        )
        public_cell = next(
            item for item in response.json()["runtime_readiness"]["cells"]
            if item["runtime"] == "rclone_storage"
        )
        self.assertIsNone(public_cell["profile"])
        self.assertNotIn("fingerprint", public_cell)
        self.assertNotIn("destination_fingerprint", public_cell)
        self.assertNotIn("rclone.conf", response.text)

        self.assertEqual(
            self.control.runtime_readiness_gate.require_rclone_storage(
                "local", "googledrive:storage"
            )["status"],
            "ready",
        )

    def test_profile_scan_stores_separate_quick_mode_cell_and_private_upload_snapshot(self):
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            self.runtime_readiness_store
        )
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": [{
            "name": "default",
            "ready": True,
            "reason_codes": [],
            "checks": [
                {"name": "identity", "ready": True, "code": "OK"},
                {"name": "root_session", "ready": True, "code": "OK"},
                {"name": "user1_session", "ready": True, "code": "OK"},
            ],
            "upload_lane": {
                "status": "ready", "phase": "ready", "progress": 100,
                "code": "OK", "updated_at": "2026-10-23T00:00:00Z",
            },
        }]}
        self.dispatcher.profile_tdl_diagnostics = lambda _worker, _profile: {
            "ready": True, "reason_codes": [], "fingerprint": "a" * 64,
        }
        self.dispatcher.quickmode_runtime_readiness = lambda _worker, _destination: {
            "ready": True, "reason_code": "", "fingerprint": "b" * 64,
        }
        self.dispatcher.rclone_storage_runtime_readiness = lambda _worker, _destination: {
            "ready": True, "reason_code": "", "fingerprint": "c" * 64,
        }
        access_store = self.control.tdl_access_store
        destination = self.control._tdl_access_target("storage")
        destination_hash = access_store.destination_fingerprint(destination)

        response = self.run_profile_catalog_scan(self.login(42))

        self.assertEqual(response.status_code, 200, response.text)
        quick = self.runtime_readiness_store.cell("local", "default", "quick_mode")
        quick_worker = self.runtime_readiness_store.cell("local", None, "quick_mode_runtime")
        storage = self.runtime_readiness_store.cell("local", "default", "storage")
        export = self.runtime_readiness_store.cell("local", "default", "export")
        self.assertEqual(export["status"], "ready")
        self.assertEqual(quick["status"], "ready")
        self.assertEqual(quick_worker["status"], "ready")
        self.assertEqual(storage["status"], "ready")
        self.assertEqual(storage["session_fingerprint"], "")
        self.assertEqual(storage["destination_fingerprint"], destination_hash)
        self.assertEqual(quick["session_fingerprint"], "")
        self.assertEqual(quick["destination_fingerprint"], destination_hash)
        self.assertEqual(quick["sender_profiles"], ["default"])
        self.assertEqual(quick["sender_session_fingerprints"], {})
        body = response.json()
        public_quick = next(
            cell for cell in body["runtime_readiness"]["cells"]
            if cell["runtime"] == "quick_mode"
        )
        self.assertEqual(public_quick["status"], "ready")
        self.assertNotIn("fingerprint", str(body["runtime_readiness"]))
        self.assertNotIn("sender_session_fingerprints", response.text)
        self.assertNotIn("_storage_readiness", response.text)
        self.assertEqual(self.dispatcher.commands, [])
        self.assertEqual(self.jobs.list(profile="default", limit=20), [])

    def test_profile_scan_replaces_stale_tts_marker_with_canary_evidence(self):
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": [{
            "name": "default", "ready": True, "reason_codes": [],
            "checks": [
                {"name": "identity", "ready": True, "code": "OK"},
                {"name": "root_session", "ready": True, "code": "OK"},
                {"name": "user1_session", "ready": True, "code": "OK"},
            ],
        }]}
        self.dispatcher.profile_tdl_diagnostics = lambda _worker, _profile: {
            "ready": True, "reason_codes": [], "fingerprint": "b" * 64,
        }
        self.dispatcher.tts_health_result = {
            "ready": True, "helpers_ready": True,
            "helpers": [{"slot": slot, "status": "ready"} for slot in range(1, 4)],
        }
        access_store = self.control.tdl_access_store
        destination_hash = access_store.destination_fingerprint("123456789")
        stale_fingerprints = {"default": "a" * 64}
        access_store.replace_results(
            "local", "tts", destination_hash,
            access_store.inventory_fingerprint(["default"], stale_fingerprints),
            [{"profile": "default", "ready": True}],
            session_fingerprints=stale_fingerprints,
        )

        response = self.run_profile_catalog_scan(self.login(42))

        self.assertEqual(response.status_code, 200, response.text)
        cell = self.runtime_readiness_store.cell("local", "default", "tts")
        self.assertEqual(cell["status"], "ready")
        self.assertEqual(cell["session_fingerprint"], "")

    def test_successful_tts_proof_event_persists_access_without_session_fingerprint(self):
        store = self.control.tdl_access_store
        destination_hash = store.destination_fingerprint("123456789")
        inventory_hash = store.inventory_fingerprint(["default"])
        job = Job(
            id="verify-tts-proof",
            kind="tdl_access_verify",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.QUEUED,
            payload={"purpose": "tts"},
        )
        self.jobs.create_with_private_values(
            job,
            {},
            execution_plan={},
            command_payload={
                "payload": {
                    "purpose": "tts",
                    "destination_hash": destination_hash,
                }
            },
        )

        self.control._apply_event_side_effects(job, JobEvent(
            job_id=job.id,
            sequence=1,
            status=JobStatus.SUCCEEDED,
            event_type="succeeded",
            result={"value": {
                "purpose": "tts",
                "inventory_hash": inventory_hash,
                "session_fingerprints": {"default": "a" * 64},
                "profiles": [{"profile": "default", "ready": True}],
            }},
        ))

        self.assertEqual(
            store.verified_profiles(
                "local",
                "tts",
                destination_hash,
                inventory_hash,
                session_fingerprints=None,
            ),
            ["default"],
        )

    def test_local_profile_delete_rejects_default_and_any_active_profile_job(self):
        inventories = {"local": {"worker": "local", "items": [
            {"name": "default"}, {"name": "archive"}
        ]}}
        client = self.local_profile_delete_client(inventories)
        auth = self.login(42)

        default = client.delete(
            "/api/v1/workers/local/profiles/local/default",
            headers={**auth, "Idempotency-Key": "delete-default-profile"},
        )
        self.assertEqual(default.status_code, 409, default.text)
        self.assertEqual(default.json()["error"]["code"], "PROFILE_DEFAULT_PROTECTED")
        self.assertEqual(self.dispatcher.local_profile_deletes, [])

        self.control.submit_job(
            self.control.actor(42), "export", {"url": "https://t.me/c/1/2"},
            profile="archive", worker="local",
        )
        active = client.delete(
            "/api/v1/workers/local/profiles/local/archive",
            headers={**auth, "Idempotency-Key": "delete-active-profile"},
        )
        self.assertEqual(active.status_code, 409, active.text)
        self.assertEqual(active.json()["error"]["code"], "PROFILE_JOB_ACTIVE")
        self.assertEqual(self.dispatcher.local_profile_deletes, [])

    def test_local_profile_delete_accepts_raw_inventory_and_removes_identity_after_last_copy(self):
        from tme3bot.api.routes.profile_local_delete import advance_profile_local_delete_command

        # WorkerHttpDispatcher returns the worker's raw contract, which carries
        # items but does not echo the backend's selected worker name.
        inventories = {"local": {"items": [
            {"name": "default"}, {"name": "archive"}
        ]}}
        self.profiles.profile_registry.register("archive", 900)
        client = self.local_profile_delete_client(inventories)
        auth = self.login(42)

        response = client.delete(
            "/api/v1/workers/local/profiles/local/archive",
            headers={**auth, "Idempotency-Key": "delete-archive-last-copy"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        body = response.json()
        self.assertEqual(body["kind"], "profile.local_delete")
        self.assertEqual(body["status"], "queued")
        self.assertTrue(self.profiles.profile_registry.local_deletion_active("archive", "local"))

        with self.assertRaises(DomainError) as blocked:
            self.control.submit_job(
                self.control.actor(42), "export", {"url": "https://t.me/c/1/2"},
                profile="archive", worker="local",
            )
        self.assertEqual(getattr(blocked.exception, "code", ""), "PROFILE_DELETION_IN_PROGRESS")

        operation_id = body["operation_id"]
        private = self.operation_service.store.get_private_payload(operation_id)
        result = advance_profile_local_delete_command(
            {"operation_id": operation_id, "kind": "profile.local_delete", "private_payload": private},
            self.context,
        )
        self.assertEqual(result["status"], "accepted")
        completed = self.operation_service.get(self.control.actor(42), operation_id)
        self.assertEqual(completed.status.value, "succeeded")
        self.assertEqual(completed.progress["identity_mapping_status"], "removed")
        self.assertFalse(self.profiles.profile_registry.local_deletion_active("archive", "local"))
        self.assertIsNone(self.profiles.profile_registry.profile_for_user(900))
        self.assertIn("archive", self.profiles.profile_registry.names())
        self.assertEqual(self.dispatcher.local_profile_deletes, [("local", "archive")])

    def test_local_profile_delete_rejects_inventory_echo_from_another_worker(self):
        inventories = {"local": {"worker": "remote-1", "items": [
            {"name": "archive"}
        ]}}
        client = self.local_profile_delete_client(inventories)

        response = client.delete(
            "/api/v1/workers/local/profiles/local/archive",
            headers={**self.login(42), "Idempotency-Key": "delete-wrong-worker-inventory"},
        )

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "WORKER_UNAVAILABLE")
        self.assertEqual(self.dispatcher.local_profile_deletes, [])

    def test_local_profile_delete_keeps_mapping_when_other_worker_inventory_is_stale_then_rechecks(self):
        from tme3bot.api.routes.profile_local_delete import (
            advance_profile_local_delete_command,
            reconcile_pending_identity_cleanups,
        )
        from tme3bot.infrastructure.http_client import JsonHttpError

        inventories = {
            "local": {"worker": "local", "items": [{"name": "archive"}]},
            "remote-1": {"worker": "remote-1", "items": []},
        }
        self.workers.upsert("remote-1", "https://worker.example", "remote-token")
        self.profiles.profile_registry.register("archive", 901)
        client = self.local_profile_delete_client(inventories)

        def inventory(worker):
            if worker == "remote-1":
                raise JsonHttpError(503, "worker unavailable", kind="network")
            return dict(inventories[worker])

        self.dispatcher.profile_local_inventory = inventory
        response = client.delete(
            "/api/v1/workers/local/profiles/local/archive",
            headers={**self.login(42), "Idempotency-Key": "delete-stale-inventory"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["operation_id"]
        private = self.operation_service.store.get_private_payload(operation_id)
        advance_profile_local_delete_command(
            {"operation_id": operation_id, "private_payload": private}, self.context
        )

        completed = self.operation_service.get(self.control.actor(42), operation_id)
        self.assertEqual(completed.status.value, "succeeded")
        self.assertEqual(completed.progress["identity_mapping_status"], "pending_recheck")
        self.assertEqual(self.profiles.profile_registry.profile_for_user(901), "archive")
        self.assertEqual(
            self.profiles.profile_registry.pending_identity_cleanups()[0]["profile"],
            "archive",
        )

        self.dispatcher.profile_local_inventory = lambda worker: dict(inventories[worker])
        reconciled = reconcile_pending_identity_cleanups(self.context)
        self.assertEqual(reconciled, [])
        self.assertIsNone(self.profiles.profile_registry.profile_for_user(901))

    def test_local_profile_delete_keeps_identity_while_another_worker_has_a_copy(self):
        from tme3bot.api.routes.profile_local_delete import advance_profile_local_delete_command

        inventories = {
            "local": {"worker": "local", "items": [{"name": "archive"}]},
            "remote-1": {"worker": "remote-1", "items": [{"name": "archive"}]},
        }
        self.workers.upsert("remote-1", "https://worker.example", "remote-token")
        self.profiles.profile_registry.register("archive", 902)
        client = self.local_profile_delete_client(inventories)
        response = client.delete(
            "/api/v1/workers/local/profiles/local/archive",
            headers={**self.login(42), "Idempotency-Key": "delete-with-remote-copy"},
        )
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["operation_id"]
        private = self.operation_service.store.get_private_payload(operation_id)
        advance_profile_local_delete_command(
            {"operation_id": operation_id, "private_payload": private}, self.context
        )

        completed = self.operation_service.get(self.control.actor(42), operation_id)
        self.assertEqual(completed.status.value, "succeeded")
        self.assertEqual(completed.progress["identity_mapping_status"], "local_copy_remaining")
        self.assertEqual(self.profiles.profile_registry.profile_for_user(902), "archive")
        self.assertEqual(self.profiles.profile_registry.pending_identity_cleanups(), [])

    def test_safelink_disabled_gate_blocks_direct_and_durable_submissions(self):
        self.context.config.safelink_resolver_enabled = False
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        before = self.jobs.list(profile="default", limit=20)

        status = client.get("/api/v1/safelink/status", headers=auth)
        workers = client.get("/api/v1/safelink/workers", headers=auth)
        direct = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-disabled-direct"},
            json={"url": "https://pndk.to/private-disabled-link"},
        )
        durable = client.post(
            "/api/v1/operations",
            headers={**auth, "Idempotency-Key": "safelink-disabled-operation"},
            json={
                "kind": "job.submit",
                "target": {"profile": "default", "worker": "local"},
                "input": {
                    "job_kind": "safelink_resolve",
                    "payload": {"url": "https://pndk.to/private-disabled-operation"},
                },
            },
        )

        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json(), {"enabled": False})
        self.assertEqual(workers.status_code, 200)
        self.assertEqual(workers.json(), {"items": []})
        for response in (direct, durable):
            self.assertEqual(response.status_code, 503, response.text)
            self.assertEqual(response.json()["error"]["code"], "SAFELINK_RESOLVER_DISABLED")
            self.assertNotIn("private-disabled", response.text)
        self.assertEqual(self.jobs.list(profile="default", limit=20), before)

    def test_safelink_operation_retry_is_blocked_when_disabled(self):
        self.context.config.safelink_resolver_enabled = True
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        self.seed_resolver_readiness()
        self.control.add_event_observer(self.operation_service.on_job_event)
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)

        submitted = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-retry-gate-submit"},
            json={"url": "https://pndk.to/retry-after-disable"},
        )
        self.assertEqual(submitted.status_code, 202, submitted.text)
        job_id = submitted.json()["id"]
        failed = JobEvent(
            job_id=job_id,
            sequence=1,
            status=JobStatus.FAILED,
            event_type="failed",
            error={"code": "RESOLVER_FAILED", "message": "Resolver gagal."},
        )
        self.jobs.append_event(failed)
        self.operation_service.on_job_event(failed)
        operation = self.operation_service.store.get_by_job_id(job_id)
        self.assertEqual(operation.status.value, "failed")

        self.context.config.safelink_resolver_enabled = False
        retry = client.post(
            f"/api/v1/operations/{operation.id}/retry",
            headers={**auth, "Idempotency-Key": "safelink-retry-gate-disabled"},
        )

        self.assertEqual(retry.status_code, 503, retry.text)
        self.assertEqual(retry.json()["error"]["code"], "SAFELINK_RESOLVER_DISABLED")
        self.assertEqual(self.operation_service.store.get_by_job_id(job_id).status.value, "failed")

    def test_safelink_submit_is_persisted_and_does_not_echo_input_url(self):
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        self.seed_resolver_readiness()
        self.dispatcher.capabilities = lambda _worker: self.fail(
            "job submission must use the persisted Resolver snapshot"
        )
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        private_url = "https://pndk.to/private-short-token"

        options = client.get("/api/v1/safelink/workers", headers=auth)
        self.assertEqual(options.status_code, 200, options.text)
        self.assertEqual(options.json()["items"], [{
            "name": "local", "enabled": True, "status": "ready",
            "reason_code": "", "queued_jobs": 0,
        }])

        response = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-submit-1"},
            json={"url": private_url, "worker": "local"},
        )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["kind"], "safelink_resolve")
        self.assertEqual(response.json()["status"], "queued")
        self.assertEqual(response.json()["payload"], {"submitted": True})
        self.assertNotIn(private_url, response.text)
        job = self.jobs.get(response.json()["id"])
        self.assertEqual(
            self.jobs.command_payload(job.id)["payload"],
            {"url": private_url},
        )
        self.assertEqual(job.worker, "local")

    def test_decrypt_history_is_persisted_encrypted_and_scoped_to_actor(self):
        client = TestClient(create_backend_app(self.context))
        result = "https://files.example.test/private-result.zip"

        saved = client.post(
            "/api/v1/decrypt/history",
            headers=self.login(42),
            json={"result": result},
        )

        self.assertEqual(saved.status_code, 201, saved.text)
        self.assertEqual(saved.json()["item"]["result"], result)
        row = sqlite3.connect(self.jobs.path).execute(
            "SELECT result_ciphertext FROM decrypt_history WHERE id=?",
            (saved.json()["item"]["id"],),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertNotIn(result.encode(), bytes(row[0]))

        own_history = client.get("/api/v1/decrypt/history", headers=self.login(42))
        other_history = client.get("/api/v1/decrypt/history", headers=self.login(43))
        self.assertEqual(own_history.status_code, 200)
        self.assertEqual(own_history.json()["items"][0]["result"], result)
        self.assertEqual(own_history.json()["total"], 1)
        self.assertEqual(other_history.status_code, 200)
        self.assertEqual(other_history.json(), {"items": [], "total": 0, "next_offset": None})

    def test_pikpak_accounts_add_and_list_never_expose_token(self):
        client = TestClient(create_backend_app(self.context))
        token = make_jwt("pp-api-1")

        self.assertEqual(client.get("/api/v1/pikpak/accounts").status_code, 401)
        created = client.post(
            "/api/v1/pikpak/accounts",
            headers=self.login(42),
            json={"token": token, "label": "Utama"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["item"]["id"], "pp-api-1")
        self.assertNotIn(token, created.text)
        listed = client.get("/api/v1/pikpak/accounts", headers=self.login(43))
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([i["id"] for i in listed.json()["items"]], ["pp-api-1"])
        self.assertNotIn(token, listed.text)

    def test_pikpak_accounts_requires_csrf_for_cookie_sessions(self):
        headers = self.browser_login()
        body = {"token": make_jwt("pp-api-2"), "label": "X"}
        rejected = self.client.post("/api/v1/pikpak/accounts", json=body)
        self.assertEqual(rejected.status_code, 403)
        accepted = self.client.post("/api/v1/pikpak/accounts", headers=headers, json=body)
        self.assertEqual(accepted.status_code, 201, accepted.text)

    def test_pikpak_accounts_error_codes_and_no_token_echo(self):
        client = TestClient(create_backend_app(self.context))
        token = make_jwt("pp-api-3")
        self.fake_pikpak.about_response = (401, {"error_code": 16})
        rejected = client.post(
            "/api/v1/pikpak/accounts", headers=self.login(42),
            json={"token": token, "label": "X"},
        )
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(rejected.json()["error"]["code"], "PIKPAK_TOKEN_REJECTED")
        self.assertNotIn(token, rejected.text)
        self.fake_pikpak.about_response = (429, {})
        busy = client.post(
            "/api/v1/pikpak/accounts", headers=self.login(42),
            json={"token": token, "label": "X"},
        )
        self.assertEqual(busy.status_code, 502)
        self.assertEqual(busy.json()["error"]["code"], "PIKPAK_UNAVAILABLE")
        invalid = client.post(
            "/api/v1/pikpak/accounts", headers=self.login(42),
            json={"token": "garbage-secret", "label": "X"},
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("garbage-secret", invalid.text)

    def test_pikpak_accounts_switch_rename_replace_delete_and_cookie_reject(self):
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        t1 = make_jwt("pp-m1")
        t2 = make_jwt("pp-m2")
        self.assertEqual(
            client.post("/api/v1/pikpak/accounts", headers=auth, json={"token": t1, "label": "Satu"}).status_code,
            201,
        )
        self.assertEqual(
            client.post("/api/v1/pikpak/accounts", headers=auth, json={"token": t2, "label": "Dua"}).status_code,
            201,
        )
        switched = client.post("/api/v1/pikpak/accounts/pp-m2/activate", headers=auth)
        self.assertEqual(switched.status_code, 200)
        self.assertEqual(switched.json()["active_account_id"], "pp-m2")

        renamed = client.patch("/api/v1/pikpak/accounts/pp-m1", headers=auth, json={"label": "Utama"})
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.json()["item"]["label"], "Utama")

        fresh = make_jwt("pp-m2", exp_in=172800)
        replaced = client.put("/api/v1/pikpak/accounts/pp-m2/token", headers=auth, json={"token": fresh})
        self.assertEqual(replaced.status_code, 200)
        self.assertNotIn(fresh, replaced.text)

        cookie_resp = client.post(
            "/api/v1/pikpak/accounts",
            headers=auth,
            json={"token": "# Netscape HTTP Cookie File\n.mypikpak.com\tTRUE\t/\tTRUE\t1900000000\ta\tsecret-c\n", "label": "C"},
        )
        self.assertEqual(cookie_resp.status_code, 422)
        self.assertEqual(cookie_resp.json()["error"]["code"], "PIKPAK_COOKIE_NOT_SUPPORTED")
        self.assertNotIn("secret-c", cookie_resp.text)

        deleted = client.delete("/api/v1/pikpak/accounts/pp-m2", headers=auth)
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json()["active_account_id"], "pp-m1")

    def test_pikpak_explorer_lists_folder_pages_and_filters_incomplete(self):
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        self.assertEqual(
            client.post("/api/v1/pikpak/accounts", headers=auth, json={"token": make_jwt("pp-ex1"), "label": "Ex"}).status_code,
            201,
        )
        self.fake_pikpak.files_pages[("", "")] = (
            200,
            {
                "next_page_token": "p2",
                "files": [
                    {"id": "d1", "kind": "drive#folder", "name": "Movies", "size": "0", "trashed": False},
                    {"id": "f_bad", "kind": "drive#file", "name": "Pending.mp4", "size": "10", "trashed": False, "phase": "PHASE_TYPE_PENDING"},
                ],
            },
        )
        self.fake_pikpak.files_pages[("", "p2")] = (
            200,
            {
                "next_page_token": "",
                "files": [
                    {"id": "f1", "kind": "drive#file", "name": "Clip.mp4", "size": "2048", "trashed": False, "phase": "PHASE_TYPE_COMPLETE"},
                ],
            },
        )
        resp = client.get("/api/v1/pikpak/accounts/pp-ex1/files?parent_id=root", headers=auth)
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["parent_id"], "")
        self.assertEqual([item["id"] for item in payload["items"]], ["d1", "f1"])

    def test_pikpak_download_submit_internal_link_and_disabled_worker_guard(self):
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        token = make_jwt("pp-dl1", scope="files:read files:write files:manage")
        self.assertEqual(
            client.post("/api/v1/pikpak/accounts", headers=auth, json={"token": token, "label": "DL"}).status_code,
            201,
        )
        token_write_only = make_jwt("pp-write-only", scope="files:read files:write share")
        self.assertEqual(
            client.post(
                "/api/v1/pikpak/accounts",
                headers=auth,
                json={"token": token_write_only, "label": "WO"},
            ).status_code,
            201,
        )
        # Internal link endpoint requires internal worker auth and never leaks personal token
        unauth = client.post("/internal/v1/pikpak/accounts/pp-dl1/files/f1/link")
        self.assertEqual(unauth.status_code, 401)
        self.fake_pikpak.file_details["f1"] = (
            200,
            {
                "id": "f1",
                "name": "Clip.mp4",
                "size": "4096",
                "links": {"application/octet-stream": {"url": "https://dl.example.test/raw/Clip.mp4?sign=s1", "expire": "2026-12-06T00:00:00Z"}},
            },
        )
        minted = client.post(
            "/internal/v1/pikpak/accounts/pp-dl1/files/f1/link",
            headers={"Authorization": f"Bearer {self.context.config.backend_internal_token}"},
        )
        self.assertEqual(minted.status_code, 200, minted.text)
        self.assertEqual(minted.json()["url"], "https://dl.example.test/raw/Clip.mp4?sign=s1")
        self.assertNotIn(token, minted.text)

        # Downloads require files:manage upfront (files:write alone must fail before queuing)
        scope_err = client.post(
            "/api/v1/pikpak/accounts/pp-write-only/downloads",
            headers=auth,
            json={
                "worker": "local",
                "directory": "/workspace/biasa",
                "items": [{"id": "f1", "kind": "drive#file", "name": "Clip.mp4", "size": 4096}],
            },
        )
        self.assertEqual(scope_err.status_code, 403, scope_err.text)
        self.assertEqual(scope_err.json()["error"]["code"], "PIKPAK_SCOPE_INSUFFICIENT")

        # Invalid/reserved workspace directories are rejected cleanly (422)
        for bad_dir in ("   ", "/tmp/evil", "/workspace/../etc", "/workspace/tme3bot"):
            bad_resp = client.post(
                "/api/v1/pikpak/accounts/pp-dl1/downloads",
                headers=auth,
                json={
                    "worker": "local",
                    "directory": bad_dir,
                    "items": [{"id": "f1", "kind": "drive#file", "name": "Clip.mp4", "size": 4096}],
                },
            )
            self.assertEqual(bad_resp.status_code, 422, f"{bad_dir}: {bad_resp.text}")
            self.assertEqual(bad_resp.json()["error"]["code"], "PIKPAK_DIRECTORY_INVALID")

        # Submit folder + file download to active worker — returns 202 immediately, forwards exact dir + bottom-up folder ids
        self.fake_pikpak.files_pages[("dir-top", "")] = (
            200,
            {
                "files": [
                    {
                        "id": "f-in-dir",
                        "kind": "drive#file",
                        "name": "Nested.mp4",
                        "size": "1024",
                        "phase": "PHASE_TYPE_COMPLETE",
                    }
                ]
            },
        )
        submitted = client.post(
            "/api/v1/pikpak/accounts/pp-dl1/downloads",
            headers=auth,
            json={
                "worker": "local",
                "directory": "/workspace/berlabel/Film/",
                "items": [
                    {"id": "dir-top", "kind": "drive#folder", "name": "Season1", "size": 0},
                    {"id": "f1", "kind": "drive#file", "name": "Clip.mp4", "size": 4096},
                ],
            },
        )
        self.assertEqual(submitted.status_code, 202, submitted.text)
        body = submitted.json()
        self.assertTrue(body["accepted"])
        self.assertTrue(body["job_id"])
        self.assertTrue(body["batch_id"])
        self.assertEqual(body["account_label"], "DL")

        deadline = time.monotonic() + 3.0
        enqueue_calls = []
        while time.monotonic() < deadline:
            enqueue_calls = [c for c in self.dispatcher.aria2_links_calls if c[0] == "pikpak_enqueue"]
            if enqueue_calls:
                break
            time.sleep(0.05)
        self.assertEqual(len(enqueue_calls), 1)
        self.assertNotIn(token, repr(enqueue_calls[0]))
        enqueued_payload = enqueue_calls[0][2]
        self.assertEqual(enqueued_payload["directory"], "/workspace/berlabel/Film")
        self.assertEqual(enqueued_payload["cleanup_mode"], "empty_folders_bottom_up")
        self.assertEqual(enqueued_payload["cleanup_folder_ids"], ["dir-top"])

        # Job appears in Activity (/api/v1/jobs) with kind=pikpak_download and account_label
        jobs_resp = client.get("/api/v1/jobs?kind=pikpak_download", headers=auth)
        self.assertEqual(jobs_resp.status_code, 200)
        pk_jobs = [j for j in jobs_resp.json()["items"] if j["id"] == body["job_id"]]
        self.assertEqual(len(pk_jobs), 1)
        self.assertEqual(pk_jobs[0]["payload"]["account_label"], "DL")

        # Internal trash endpoint: requires internal auth, supports direct trash & only_if_empty=True
        self.assertEqual(
            client.post("/internal/v1/pikpak/accounts/pp-dl1/files/trash", json={"ids": ["f1"]}).status_code,
            401,
        )
        direct_trash = client.post(
            "/internal/v1/pikpak/accounts/pp-dl1/files/trash",
            headers={"Authorization": f"Bearer {self.context.config.backend_internal_token}"},
            json={"ids": ["f1"], "only_if_empty": False},
        )
        self.assertEqual(direct_trash.status_code, 200, direct_trash.text)
        self.assertEqual(direct_trash.json()["status"], "complete")
        self.assertEqual(direct_trash.json()["ids"], ["f1"])

        self.fake_pikpak.files_pages[("dir-empty", "")] = (200, {"files": []})
        self.fake_pikpak.files_pages[("dir-nonempty", "")] = (
            200,
            {"files": [{"id": "still-here", "kind": "drive#file", "name": "Keep.bin", "size": "1", "phase": "PHASE_TYPE_RUNNING"}]},
        )
        cond_trash = client.post(
            "/internal/v1/pikpak/accounts/pp-dl1/files/trash",
            headers={"Authorization": f"Bearer {self.context.config.backend_internal_token}"},
            json={"ids": ["dir-nonempty", "dir-empty"], "only_if_empty": True},
        )
        self.assertEqual(cond_trash.status_code, 200, cond_trash.text)
        self.assertEqual(cond_trash.json()["trashed_ids"], ["dir-empty"])
        self.assertEqual(cond_trash.json()["skipped_non_empty_ids"], ["dir-nonempty"])

        # Tasks proxy works
        tasks = client.get("/api/v1/pikpak/workers/local/tasks", headers=auth)
        self.assertEqual(tasks.status_code, 200)
        self.assertEqual(tasks.json()["items"][0]["task_key"], "pk-1")

        # Disabled worker must be rejected with 409 WORKER_DISABLED
        self.context.worker_registry.set_enabled("local", False)
        blocked = client.post(
            "/api/v1/pikpak/accounts/pp-dl1/downloads",
            headers=auth,
            json={
                "worker": "local",
                "directory": "/workspace/biasa",
                "items": [{"id": "f1", "kind": "drive#file", "name": "Clip.mp4", "size": 4096}],
            },
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()["error"]["code"], "WORKER_DISABLED")

    def test_pikpak_task_controls_and_internal_captcha_url_surface(self):
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        self.assertEqual(
            client.post("/api/v1/pikpak/accounts", headers=auth, json={"token": make_jwt("pp-c1"), "label": "C1"}).status_code,
            201,
        )
        self.fake_pikpak.file_details["f-cap"] = (
            400,
            {"error_code": 9, "error": "captcha_required", "url": "https://mypikpak.com/verify/123"},
        )
        cap_resp = client.post(
            "/internal/v1/pikpak/accounts/pp-c1/files/f-cap/link",
            headers={"Authorization": f"Bearer {self.context.config.backend_internal_token}"},
        )
        self.assertEqual(cap_resp.status_code, 409)
        self.assertEqual(cap_resp.json()["error"]["code"], "PIKPAK_CAPTCHA_REQUIRED")
        self.assertEqual(
            cap_resp.json()["error"]["details"]["captcha_url"],
            "https://mypikpak.com/verify/123",
        )

        paused = client.post("/api/v1/pikpak/workers/local/tasks/pk-1/pause", headers=auth)
        self.assertEqual(paused.status_code, 200)
        self.assertEqual(paused.json()["item"]["status"], "paused")

        cancelled = client.post("/api/v1/pikpak/workers/local/tasks/pk-1/cancel", headers=auth)
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["item"]["status"], "cancelled")

        unknown = client.post("/api/v1/pikpak/workers/local/tasks/pk-1/explode", headers=auth)
        self.assertEqual(unknown.status_code, 404)

    def test_pikpak_manage_files_and_share_import_routes(self):
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        self.context.pikpak_service.task_wait_timeout = 0.05
        self.context.pikpak_service.task_poll_interval = 0.01

        self.assertEqual(
            client.post(
                "/api/v1/pikpak/accounts",
                headers=auth,
                json={
                    "token": make_jwt(
                        "pp-full", scope="files:read files:write files:manage share"
                    ),
                    "label": "Full",
                },
            ).status_code,
            201,
        )
        self.assertEqual(
            client.post(
                "/api/v1/pikpak/accounts",
                headers=auth,
                json={"token": make_jwt("pp-ro", scope="files:read"), "label": "RO"},
            ).status_code,
            201,
        )

        # Unauthenticated rejected
        self.assertEqual(
            client.post(
                "/api/v1/pikpak/shares/inspect",
                json={"url": "https://mypikpak.com/s/SH1"},
            ).status_code,
            401,
        )

        # Create folder
        self.fake_pikpak.create_folder_response = (
            200,
            {
                "file": {
                    "id": "dir-new-1",
                    "kind": "drive#folder",
                    "name": "Baru",
                    "parent_id": "",
                    "size": "0",
                }
            },
        )
        created = client.post(
            "/api/v1/pikpak/accounts/pp-full/folders",
            headers=auth,
            json={"parent_id": "", "name": "Baru"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["item"]["id"], "dir-new-1")

        # Rename
        renamed = client.patch(
            "/api/v1/pikpak/accounts/pp-full/files/f1",
            headers=auth,
            json={"name": "Renamed.mkv"},
        )
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual(renamed.json()["item"]["name"], "Renamed.mkv")

        # Move
        moved = client.post(
            "/api/v1/pikpak/accounts/pp-full/files/move",
            headers=auth,
            json={"ids": ["f1"], "parent_id": "dir-new-1"},
        )
        self.assertEqual(moved.status_code, 200, moved.text)
        self.assertEqual(moved.json()["status"], "complete")
        self.assertEqual(moved.json()["parent_id"], "dir-new-1")

        # Trash (and read-only rejected with 403)
        ro_trash = client.post(
            "/api/v1/pikpak/accounts/pp-ro/files/trash",
            headers=auth,
            json={"ids": ["f1"]},
        )
        self.assertEqual(ro_trash.status_code, 403)
        self.assertEqual(ro_trash.json()["error"]["code"], "PIKPAK_SCOPE_INSUFFICIENT")

        trashed = client.post(
            "/api/v1/pikpak/accounts/pp-full/files/trash",
            headers=auth,
            json={"ids": ["f1", "f2"]},
        )
        self.assertEqual(trashed.status_code, 200, trashed.text)
        self.assertEqual(trashed.json()["status"], "complete")

        # Share inspect & import
        self.fake_pikpak.share_pages[("SH1", "", "")] = (
            200,
            {
                "share_id": "SH1",
                "share_status": "OK",
                "title": "Share Satu",
                "pass_code_token": "pct-1",
                "files": [
                    {"id": "sf-1", "kind": "drive#file", "name": "Video.mp4", "size": "2048"}
                ],
            },
        )
        inspected = client.post(
            "/api/v1/pikpak/shares/inspect",
            headers=auth,
            json={"url": "https://mypikpak.com/s/SH1"},
        )
        self.assertEqual(inspected.status_code, 200, inspected.text)
        self.assertEqual(inspected.json()["share_id"], "SH1")
        self.assertEqual(inspected.json()["items"][0]["id"], "sf-1")

        # Share import requires files:manage (not just files:write share) and valid workspace dir
        self.assertEqual(
            client.post(
                "/api/v1/pikpak/accounts",
                headers=auth,
                json={
                    "token": make_jwt("pp-share-no-manage", scope="files:read files:write share"),
                    "label": "NoManage",
                },
            ).status_code,
            201,
        )
        no_manage_import = client.post(
            "/api/v1/pikpak/accounts/pp-share-no-manage/shares/import",
            headers=auth,
            json={
                "share_id": "SH1",
                "pass_code_token": "pct-1",
                "file_ids": ["sf-1"],
                "worker": "local",
                "directory": "/workspace/biasa/HasilShare",
            },
        )
        self.assertEqual(no_manage_import.status_code, 403, no_manage_import.text)
        self.assertEqual(no_manage_import.json()["error"]["code"], "PIKPAK_SCOPE_INSUFFICIENT")

        bad_dir_import = client.post(
            "/api/v1/pikpak/accounts/pp-full/shares/import",
            headers=auth,
            json={
                "share_id": "SH1",
                "pass_code_token": "pct-1",
                "file_ids": ["sf-1"],
                "worker": "local",
                "directory": "/tmp/not-workspace",
            },
        )
        self.assertEqual(bad_dir_import.status_code, 422, bad_dir_import.text)
        self.assertEqual(bad_dir_import.json()["error"]["code"], "PIKPAK_DIRECTORY_INVALID")

        # Share import stages into _tme3bot_import/imp-<id> and immediately downloads to chosen worker/folder
        self.fake_pikpak.create_folder_by_key[("", "_tme3bot_import")] = (
            200,
            {"file": {"id": "dir-import-root", "kind": "drive#folder", "name": "_tme3bot_import"}},
        )
        self.fake_pikpak.create_folder_response = (
            200,
            {"file": {"id": "dir-imp-stage-1", "kind": "drive#folder", "name": "imp-stage"}},
        )
        self.fake_pikpak.files_pages[("dir-imp-stage-1", "")] = (
            200,
            {
                "files": [
                    {
                        "id": "sf-staged-1",
                        "kind": "drive#file",
                        "name": "Video.mp4",
                        "size": "2048",
                        "phase": "PHASE_TYPE_COMPLETE",
                    }
                ]
            },
        )
        before_calls = len([c for c in self.dispatcher.aria2_links_calls if c[0] == "pikpak_enqueue"])
        imported = client.post(
            "/api/v1/pikpak/accounts/pp-full/shares/import",
            headers=auth,
            json={
                "share_id": "SH1",
                "pass_code_token": "pct-1",
                "file_ids": ["sf-1"],
                "selected_names": ["Video.mp4"],
                "worker": "local",
                "directory": "/workspace/biasa/HasilShare",
            },
        )
        self.assertEqual(imported.status_code, 202, imported.text)
        imp_body = imported.json()
        self.assertTrue(imp_body["accepted"])
        self.assertEqual(imp_body["worker"], "local")
        self.assertEqual(imp_body["directory"], "/workspace/biasa/HasilShare")

        deadline = time.monotonic() + 3.0
        enqueue_calls = []
        while time.monotonic() < deadline:
            enqueue_calls = [c for c in self.dispatcher.aria2_links_calls if c[0] == "pikpak_enqueue"]
            if len(enqueue_calls) > before_calls:
                break
            time.sleep(0.05)
        self.assertEqual(len(enqueue_calls), before_calls + 1)
        payload = enqueue_calls[-1][2]
        self.assertEqual(payload["directory"], "/workspace/biasa/HasilShare")
        self.assertEqual(payload["cleanup_mode"], "staging_folder")
        self.assertEqual(payload["cleanup_folder_ids"], ["dir-imp-stage-1"])
        self.assertEqual([item["file_id"] for item in payload["items"]], ["sf-staged-1"])

        stored_job = self.context.control_plane.jobs.get(imp_body["job_id"])
        self.assertIsNotNone(stored_job)
        self.assertEqual(stored_job.payload["file_ids"], ["sf-1"])
        self.assertEqual(stored_job.payload["selected_names"], ["Video.mp4"])

        # Mark succeeded and add a legacy share_import job (without file_ids) past page-1 limit (>200)
        self.context.control_plane.jobs.append_event(
            JobEvent(
                job_id=imp_body["job_id"],
                sequence=int(stored_job.progress_sequence) + 1,
                event_type="job.succeeded",
                status=JobStatus.SUCCEEDED,
            )
        )
        legacy_job = Job(
            id="legacy-share-imp-1",
            kind="pikpak_download",
            profile="default",
            actor_user_id=1,
            worker="local",
            status=JobStatus.SUCCEEDED,
            payload={
                "source": "share_import",
                "share_id": "SH1",
                "selected_names": ["Folder Lama"],
            },
        )
        self.context.control_plane.jobs.create(legacy_job)
        for idx in range(205):
            self.context.control_plane.jobs.create(
                Job(
                    id=f"pad-share-imp-{idx}",
                    kind="pikpak_download",
                    profile="default",
                    actor_user_id=1,
                    worker="local",
                    status=JobStatus.SUCCEEDED,
                    payload={
                        "source": "share_import",
                        "share_id": "OTHER",
                        "file_ids": [f"other-{idx}"],
                    },
                )
            )

        import_status = client.get("/api/v1/pikpak/shares/SH1/import-status", headers=auth)
        self.assertEqual(import_status.status_code, 200, import_status.text)
        status_json = import_status.json()
        self.assertEqual(status_json["share_id"], "SH1")
        self.assertEqual(status_json["imported_file_ids"], ["sf-1"])
        # Jobs that already carry file_ids (e.g. Video.mp4) must not populate imported_names
        self.assertEqual(status_json["imported_names"], ["Folder Lama"])


    def test_decrypt_history_rejects_oversized_result_without_echoing_it(self):
        oversized = "private-" + ("x" * 65536)
        response = self.client.post(
            "/api/v1/decrypt/history",
            headers=self.login(42),
            json={"result": oversized},
        )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "DECRYPT_HISTORY_INVALID")
        self.assertNotIn("private-", response.text)

    def test_safelink_submit_errors_are_clear_without_echoing_shortlink(self):
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        auth = self.login(42)
        client = TestClient(create_backend_app(self.context))
        private_url = "https://pndk.to/do-not-echo-this"

        unavailable = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-no-worker"},
            json={"url": private_url},
        )
        self.assertEqual(unavailable.status_code, 503, unavailable.text)
        self.assertEqual(unavailable.json()["error"]["code"], "SAFELINK_WORKER_UNAVAILABLE")
        self.assertNotIn(private_url, unavailable.text)

        self.seed_resolver_readiness()
        invalid = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-invalid-host"},
            json={"url": "https://example.com/do-not-echo-this"},
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["error"]["code"], "SAFELINK_URL_INVALID")
        self.assertNotIn("do-not-echo-this", invalid.text)

        oversized_url = "https://pndk.to/" + ("x" * 2050)
        oversized = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-oversized"},
            json={"url": oversized_url},
        )
        self.assertEqual(oversized.status_code, 422)
        self.assertEqual(oversized.json()["error"]["code"], "SAFELINK_URL_INVALID")
        self.assertNotIn(oversized_url, oversized.text)
        self.assertEqual(
            self.runtime_readiness_store.cell("local", None, "resolver")["status"],
            "ready",
        )

    def test_safelink_jobs_use_persisted_cancel_and_retry_operations(self):
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        self.seed_resolver_readiness()
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        self.control.add_event_observer(self.operation_service.on_job_event)

        submitted = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-cancel-submit"},
            json={"url": "https://pndk.to/cancel-me"},
        )
        cancel = client.post(
            f"/api/v1/safelink/jobs/{submitted.json()['id']}/cancel",
            headers={**auth, "Idempotency-Key": "safelink-cancel-1"},
        )
        self.assertEqual(cancel.status_code, 202)
        cancel_operation = self.operation_service.store.get_by_job_id(submitted.json()["id"])
        self.assertEqual(cancel_operation.status.value, "cancelling")
        self.assertEqual(
            self.runtime_readiness_store.cell("local", None, "resolver")["status"],
            "ready",
        )

        retriable = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-retry-submit"},
            json={"url": "https://go.fakta.id/retry-me"},
        )
        job_id = retriable.json()["id"]
        failed = JobEvent(
            job_id=job_id,
            sequence=1,
            status=JobStatus.FAILED,
            event_type="failed",
            error={"code": "RESOLVER_FAILED", "message": "Resolver gagal."},
        )
        self.jobs.append_event(failed)
        self.operation_service.on_job_event(failed)
        self.assertEqual(
            self.runtime_readiness_store.cell("local", None, "resolver")["status"],
            "ready",
        )
        retry = client.post(
            f"/api/v1/safelink/jobs/{job_id}/retry",
            headers={**auth, "Idempotency-Key": "safelink-retry-1"},
        )
        self.assertEqual(retry.status_code, 202)
        self.assertEqual(retry.json()["status"], "queued")
        self.assertEqual(self.operation_service.store.get_by_job_id(job_id).status.value, "queued")
        self.assertEqual(self.jobs.command_payload(job_id)["payload"], {"url": "https://go.fakta.id/retry-me"})

    def test_safelink_manual_worker_gate_rejects_disabled_and_unready_before_creating_job(self):
        self.workers.upsert("remote", "http://remote-worker", "remote-secret")
        self.seed_resolver_readiness({
            "local": {"ready": True, "fingerprint": "d" * 64},
            "remote": {"ready": False, "reason_code": "RESOLVER_RUNTIME_UNAVAILABLE"},
        })
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        client = TestClient(create_backend_app(self.context))
        auth = self.login(42)
        before = len(self.jobs.list(profile="default", limit=20))

        unready = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-manual-unready"},
            json={"url": "https://pndk.to/not-ready", "worker": "remote"},
        )
        self.assertEqual(unready.status_code, 409, unready.text)
        self.assertEqual(unready.json()["error"]["code"], "RUNTIME_NOT_READY")
        self.assertEqual(len(self.jobs.list(profile="default", limit=20)), before)

        self.workers.set_enabled("remote", False)
        disabled = client.post(
            "/api/v1/safelink/jobs",
            headers={**auth, "Idempotency-Key": "safelink-manual-disabled"},
            json={"url": "https://pndk.to/disabled", "worker": "remote"},
        )
        self.assertEqual(disabled.status_code, 409, disabled.text)
        self.assertEqual(disabled.json()["error"]["code"], "WORKER_DISABLED")
        self.assertEqual(len(self.jobs.list(profile="default", limit=20)), before)

    def test_trusted_device_routes_require_browser_csrf_and_hide_keys(self):
        private = Ed25519PrivateKey.generate()
        public = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        device_id = "fd9f67f1-bba8-4011-9ed3-0f819ac8df10"
        document = {
            "device_id": device_id,
            "name": "Agent laptop",
            "algorithm": "Ed25519",
            "public_key": base64.urlsafe_b64encode(public).decode().rstrip("="),
            "origin": "https://ui.example.test",
        }
        headers = self.browser_login()

        rejected = self.client.post("/api/v1/auth/devices", json=document)
        self.assertEqual(rejected.status_code, 403)
        registered = self.client.post("/api/v1/auth/devices", headers=headers, json=document)
        self.assertEqual(registered.status_code, 201)
        self.assertTrue(registered.json()["created"])
        self.assertNotIn("public_key", registered.text)
        self.assertNotIn("private_key", registered.text)

        listing = self.client.get("/api/v1/auth/devices")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()["items"][0]["fingerprint"], registered.json()["device"]["fingerprint"])
        self.assertNotIn("public_key", listing.text)

        denied = self.client.post(
            "/api/v1/auth/device/challenge",
            headers={"Origin": "https://attacker.example"},
            json={"device_id": device_id},
        )
        self.assertEqual(denied.status_code, 403)
        challenge_response = self.client.post(
            "/api/v1/auth/device/challenge",
            headers={"Origin": "https://ui.example.test"},
            json={"device_id": device_id},
        )
        self.assertEqual(challenge_response.status_code, 200)
        challenge = challenge_response.json()
        signature = base64.urlsafe_b64encode(
            private.sign(
                challenge_payload(
                    origin=challenge["origin"],
                    device_id=device_id,
                    challenge_id=challenge["challenge_id"],
                    nonce=challenge["nonce"],
                    expires_unix=challenge["expires_unix"],
                )
            )
        ).decode().rstrip("=")
        self.client.cookies.clear()
        exchanged = self.client.post(
            "/api/v1/auth/device/exchange",
            headers={"Origin": "https://ui.example.test"},
            json={"device_id": device_id, "challenge_id": challenge["challenge_id"], "signature": signature},
        )
        self.assertEqual(exchanged.status_code, 200, exchanged.text)
        self.assertNotIn("access_token", exchanged.text)
        self.assertNotIn("refresh_token", exchanged.text)
        set_cookie = "\n".join(exchanged.headers.get_list("set-cookie"))
        self.assertIn("tme3_access=", set_cookie)
        self.assertIn("tme3_refresh=", set_cookie)
        self.assertEqual(self.client.get("/api/v1/auth/browser/session").status_code, 200)
        headers["X-CSRF-Token"] = exchanged.cookies.get("tme3_csrf")

        # A new Telegram login retains the separate device session.
        self.auth._new_web_session(42)
        self.assertEqual(self.client.get("/api/v1/auth/browser/session").status_code, 200)
        revoked = self.client.delete(
            f"/api/v1/auth/devices/{device_id}", headers=headers
        )
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(self.client.get("/api/v1/auth/browser/session").status_code, 401)

    def test_trusted_device_list_and_mutations_are_actor_scoped(self):
        headers = self.browser_login(42)
        private = Ed25519PrivateKey.generate()
        public = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        device_id = "fd9f67f1-bba8-4011-9ed3-0f819ac8df10"
        body = {
            "device_id": device_id,
            "name": "Owner laptop",
            "algorithm": "Ed25519",
            "public_key": base64.urlsafe_b64encode(public).decode().rstrip("="),
            "origin": "https://ui.example.test",
        }
        self.assertEqual(self.client.post("/api/v1/auth/devices", headers=headers, json=body).status_code, 201)

        actor_headers = self.browser_login(43, "csrf-other-actor")
        self.assertEqual(self.client.get("/api/v1/auth/devices").json()["items"], [])
        renamed = self.client.patch(
            f"/api/v1/auth/devices/{device_id}", headers=actor_headers, json={"name": "stolen"}
        )
        self.assertEqual(renamed.status_code, 404)

    def test_worker_profile_discovery_sync_route_is_removed(self):
        response = self.client.post(
            "/internal/v1/profiles/sync",
            headers={"Authorization": "Bearer internal"},
            json={"profiles": [{"name": "remote-1", "telegram_user_id": 42}]},
        )

        self.assertEqual(response.status_code, 404)
        self.assertIsNone(self.profiles.profile_registry.profile_for_user(42))
    def test_web_profile_upload_and_stepwise_login_keep_private_input_out_of_response(self):
        headers = self.login()
        provisioner = FakeProfileProvisioner()
        self.context.profile_provisioner = provisioner

        denied = self.client.post(
            "/api/v1/profiles/provisionings/upload?name=novel&worker=local",
            content=b"zip",
            headers={"content-type": "application/zip"},
        )
        self.assertEqual(denied.status_code, 401)

        uploaded = self.client.post(
            "/api/v1/profiles/provisionings/upload?name=novel&worker=local&local_only=true",
            content=b"session-zip",
            headers={**headers, "content-type": "application/zip"},
        )
        self.assertEqual(uploaded.status_code, 200)
        self.assertEqual(uploaded.json(), {"id": "operation-upload", "status": "distributing"})
        self.assertEqual(provisioner.uploaded[:3], ("novel", "local", b"session-zip"))
        self.assertTrue(provisioner.uploaded[4])

        vault_uploaded = self.client.post(
            "/api/v1/profiles/provisionings/upload?name=shared&worker=local",
            content=b"session-zip",
            headers={**headers, "content-type": "application/zip"},
        )
        self.assertEqual(vault_uploaded.status_code, 200)
        self.assertEqual(vault_uploaded.json(), {"id": "operation-upload", "status": "active"})
        self.assertFalse(provisioner.uploaded[4])

        secret_phone = "+62 812 0000 9999"
        started = self.client.post(
            "/api/v1/profiles/provisionings/login",
            headers=headers,
            json={"name": "novel", "worker": "local", "method": "code", "phone": secret_phone, "local_only": True},
        )
        self.assertEqual(started.status_code, 200)
        self.assertNotIn(secret_phone, started.text)
        self.assertEqual(provisioner.login[3], secret_phone)
        self.assertTrue(provisioner.login[5])

        state = self.client.get(
            "/api/v1/profiles/provisionings/operation-login", headers=headers
        )
        self.assertEqual(state.json()["login"]["step"], "qr")
        self.assertNotIn("actor_user_id", state.text)

    def test_profile_adoption_runs_as_a_background_operation_and_exposes_json_logs(self):
        headers = self.login()
        provisioner = FakeProfileProvisioner()
        self.context.profile_provisioner = provisioner

        denied = self.client.post(
            "/api/v1/profiles/default/adoption-diagnostics", json={"worker": "local"}
        )
        self.assertEqual(denied.status_code, 401)
        checked = self.client.post(
            "/api/v1/profiles/default/adoption-diagnostics",
            headers=headers,
            json={"worker": "local"},
        )
        self.assertEqual(checked.status_code, 200, checked.text)
        self.assertTrue(checked.json()["ready"])

        adopted = self.client.post(
            "/api/v1/profiles/default/adopt",
            headers=headers,
            json={"worker": "local"},
        )
        self.assertEqual(adopted.status_code, 200, adopted.text)
        self.assertEqual(adopted.json(), {"id": "operation-adopt", "status": "validating"})
        self.assertEqual(provisioner.adopt_call, ("default", "local", 42))

        logs = self.client.get(
            "/api/v1/diagnostics/profile-exports/logs?limit=50", headers=headers
        )
        self.assertEqual(logs.status_code, 200, logs.text)
        self.assertEqual(logs.json()["items"][0]["worker"], "local")
        self.assertEqual(logs.json()["items"][0]["code"], "PROFILE_SOURCE_READY")

    def test_vault_bundle_delete_requires_authentication_and_preserves_local_copy_contract(self):
        headers = self.login()
        provisioner = FakeProfileProvisioner()
        self.context.profile_provisioner = provisioner

        denied = self.client.delete("/api/v1/profiles/default/vault")
        self.assertEqual(denied.status_code, 401)

        response = self.client.delete("/api/v1/profiles/default/vault", headers=headers)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "deleted": True,
            "profile": "default",
            "local_copies_unchanged": True,
        })
        self.assertEqual(provisioner.delete_vault_call, ("default", 42))

    def test_manual_vault_distribution_pins_workers_revision_and_accepts_durable_worker_events(self):
        headers = self.login()
        worker4 = "bot.worker4.naufix.space"
        worker5 = "bot.worker5.naufix.space"
        self.workers.values[worker4] = {
            "url": f"https://{worker4}", "token": "worker4-token-long-enough", "enabled": False,
        }
        self.workers.values[worker5] = {
            "url": f"https://{worker5}", "token": "worker5-token-long-enough", "enabled": False,
        }
        vault = ProfileProvisioningStore(self.jobs.path, Path(self.temp.name) / "vault")
        provision = vault.begin(
            profile="default", actor_user_id=42, bootstrap_worker="local",
            source="adoption", target_workers=["local"],
        )
        bundle = build_profile_bundle({"data/session": b"synthetic-session"}, 42)
        vault.store_bundle(provision, 42, bundle)
        distribution_store = ProfileDistributionStore(self.jobs.path)
        wake = []
        self.context.profile_provisioner = type("Provisioner", (), {"store": vault})()
        self.context.profile_distribution_store = distribution_store
        self.context.profile_distribution_service = type(
            "DistributionService", (), {"wake": lambda _self: wake.append(True)}
        )()
        self.context.bot.send_document = lambda **_kwargs: None

        response = self.client.post(
            "/api/v1/profiles/default/distributions",
            headers={**headers, "Idempotency-Key": "vault-distribution-once"},
            json={"workers": [worker5, worker4]},
        )
        self.assertEqual(response.status_code, 202, response.text)
        operation = response.json()
        self.assertEqual(operation["revision"], 1)
        self.assertEqual(operation["target_workers"], [worker4, worker5])
        self.assertEqual(operation["status"], "queued")
        self.assertEqual(wake, [True])

        duplicate = self.client.post(
            "/api/v1/profiles/default/distributions",
            headers={**headers, "Idempotency-Key": "vault-distribution-once"},
            json={"workers": [worker4, worker5]},
        )
        self.assertEqual(duplicate.status_code, 202, duplicate.text)
        self.assertEqual(duplicate.json()["id"], operation["id"])
        self.assertEqual(duplicate.json()["target_workers"], [worker4, worker5])
        self.assertEqual(wake, [True])

        internal_headers = {
            "Authorization": "Bearer internal",
            "X-Worker-Name": worker4,
            "X-Worker-Token": "worker4-token-long-enough",
        }
        event = {
            "profile": "default", "revision": 1, "sequence": 1,
            "phase": "archive_download", "status": "running",
        }
        reported = self.client.post(
            f"/internal/v1/profile-distributions/{operation['id']}/events",
            headers=internal_headers,
            json=event,
        )
        self.assertEqual(reported.status_code, 200, reported.text)
        self.assertTrue(reported.json()["accepted"])
        repeated = self.client.post(
            f"/internal/v1/profile-distributions/{operation['id']}/events",
            headers=internal_headers,
            json=event,
        )
        self.assertTrue(repeated.json()["duplicate"])
        install_started = self.client.post(
            f"/internal/v1/profile-distributions/{operation['id']}/events",
            headers=internal_headers,
            json={
                "profile": "default", "revision": 1, "sequence": 2,
                "phase": "session_install", "status": "running",
            },
        )
        self.assertEqual(install_started.status_code, 200, install_started.text)
        progress = self.client.get(
            f"/api/v1/profile-distributions/{operation['id']}/events", headers=headers
        )
        self.assertEqual(progress.status_code, 200, progress.text)
        self.assertEqual(
            [item["phase"] for item in progress.json()["items"]],
            ["queued", "queued", "archive_download", "session_install"],
        )
        self.assertNotIn("synthetic-session", progress.text)

    def test_vault_distribution_requires_explicit_secure_registered_workers(self):
        headers = self.login()
        vault = ProfileProvisioningStore(self.jobs.path, Path(self.temp.name) / "vault")
        provision = vault.begin(
            profile="default", actor_user_id=42, bootstrap_worker="local",
            source="adoption", target_workers=["local"],
        )
        bundle = build_profile_bundle({"data/session": b"synthetic-session"}, 42)
        vault.store_bundle(provision, 42, bundle)
        self.context.profile_provisioner = type("Provisioner", (), {"store": vault})()
        self.context.profile_distribution_store = ProfileDistributionStore(self.jobs.path)

        missing = self.client.post(
            "/api/v1/profiles/default/distributions",
            headers={**headers, "Idempotency-Key": "vault-distribution-missing-targets"},
            json={},
        )
        self.assertEqual(missing.status_code, 422)
        self.assertEqual(missing.json()["error"]["code"], "PROFILE_DISTRIBUTION_TARGETS_REQUIRED")

        unknown = self.client.post(
            "/api/v1/profiles/default/distributions",
            headers={**headers, "Idempotency-Key": "vault-distribution-unknown-target"},
            json={"workers": ["not-registered.example.test"]},
        )
        self.assertEqual(unknown.status_code, 422)
        self.assertEqual(unknown.json()["error"]["code"], "PROFILE_DISTRIBUTION_TARGET_INVALID")

        insecure = self.client.post(
            "/api/v1/profiles/default/distributions",
            headers={**headers, "Idempotency-Key": "vault-distribution-insecure-target"},
            json={"workers": ["local"]},
        )
        self.assertEqual(insecure.status_code, 409)
        self.assertEqual(insecure.json()["error"]["code"], "PROFILE_DISTRIBUTION_REQUIRES_HTTPS")

        self.workers.values["untokened.example.test"] = {
            "url": "https://untokened.example.test", "token": "", "enabled": False,
        }
        missing_token = self.client.post(
            "/api/v1/profiles/default/distributions",
            headers={**headers, "Idempotency-Key": "vault-distribution-missing-token"},
            json={"workers": ["untokened.example.test"]},
        )
        self.assertEqual(missing_token.status_code, 409)
        self.assertEqual(missing_token.json()["error"]["code"], "PROFILE_DISTRIBUTION_TARGET_UNAVAILABLE")

    def test_profile_management_uses_fast_worker_health_check(self):
        headers = self.login()
        self.context.profile_provisioner = FakeProfileProvisioner()

        response = self.client.get("/api/v1/profiles/management", headers=headers)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.dispatcher.fast_worker_checks, ["local"])
        self.assertTrue(response.json()["workers"][0]["online"])
        self.assertNotIn("secret", response.text)

    def test_worker_can_be_enabled_or_disabled_from_web_api(self):
        headers = self.login()

        disabled = self.client.patch(
            "/api/v1/workers/local",
            headers=headers,
            json={"enabled": False},
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertFalse(disabled.json()["enabled"])
        listed = self.client.get("/api/v1/workers", headers=headers)
        self.assertEqual(listed.status_code, 200)
        self.assertFalse(listed.json()["items"][0]["enabled"])

        rejected_route = self.client.put(
            "/api/v1/me/worker-route",
            headers=headers,
            json={"route": "local"},
        )
        self.assertEqual(rejected_route.status_code, 409)
        self.assertEqual(rejected_route.json()["error"]["code"], "WORKER_DISABLED")

        enabled = self.client.patch(
            "/api/v1/workers/local",
            headers=headers,
            json={"enabled": True},
        )
        self.assertEqual(enabled.status_code, 200)
        self.assertTrue(enabled.json()["enabled"])

    def test_worker_restart_uses_two_fresh_probes_and_supervisor_scoped_token(self):
        headers = self.login(42)
        store = SqliteWorkerRestartStore(Path(self.temp.name) / "worker-restart.sqlite3")
        store.record_supervisor_heartbeat("local")
        health = WorkerHealthMonitor(
            self.workers,
            lambda worker: {"healthy": False},
        )
        health.refresh_once()
        service = WorkerRestartCoordinator(
            store,
            self.workers,
            health,
            self.jobs,
            self.control,
            dispatcher=self.dispatcher,
        )
        self.context.worker_health_monitor = health
        self.context.worker_restart_service = service
        self.control.worker_health_cache = health

        preflight = self.client.post(
            "/api/v1/workers/local/restart/preflight", headers=headers
        )
        self.assertEqual(preflight.status_code, 200, preflight.text)
        self.assertTrue(preflight.json()["restart_available"])
        self.assertEqual(preflight.json()["health_probe_failures"], 2)

        supervisor_token = derive_supervisor_token("local", "secret")
        denied = self.client.get(
            "/internal/v1/worker-supervisors/local/commands/next",
            headers={"X-Worker-Token": "secret"},
        )
        self.assertEqual(denied.status_code, 401)
        command_poll = self.client.get(
            "/internal/v1/worker-supervisors/local/commands/next",
            headers={"X-Worker-Token": supervisor_token},
        )
        self.assertEqual(command_poll.status_code, 200, command_poll.text)
        self.assertIsNone(command_poll.json()["command"])

        requested = self.client.post(
            "/api/v1/workers/local/restart", headers=headers, json={}
        )
        self.assertEqual(requested.status_code, 200, requested.text)
        self.assertEqual(requested.json()["status"], "queued")
        command_poll = self.client.get(
            "/internal/v1/worker-supervisors/local/commands/next",
            headers={"X-Worker-Token": supervisor_token},
        )
        self.assertEqual(command_poll.json()["command"]["action"], "restart_worker")

    def test_confirmed_restart_cancels_active_jobs_not_in_initial_snapshot(self):
        job = Job(
            id="restart-race-job",
            kind="utility",
            profile="default",
            actor_user_id=42,
            worker="local",
            payload={},
            status=JobStatus.RUNNING,
        )
        self.jobs.create(job)

        cancelled = self.control.cancel_worker_jobs_after_restart(
            "local", [], operation_id="restart-op"
        )

        current = self.jobs.get(job.id)
        self.assertEqual(cancelled, [job.id])
        self.assertEqual(current.status, JobStatus.CANCELLED)
        self.assertEqual(current.error["code"], "WORKER_RESTARTED")

    def test_worker_tts_health_is_manual_authenticated_and_profile_scoped(self):
        denied = self.client.get("/api/v1/workers/local/tts/health")
        self.assertEqual(denied.status_code, 401)
        headers = self.login()
        self.dispatcher.tts_health_result = {
            "helpers_ready": True,
            "available_profiles": ["default"],
            "helpers": [
                {"slot": slot, "status": "ready", "bootstrap_percent": 100, "checked_at": "now", "url": "http://private-helper"}
                for slot in range(1, 4)
            ],
        }
        self.dispatcher.tts_ready = True
        self.seed_tdl_access(worker="local", purpose="tts", profiles=["default"])
        ready = self.client.get("/api/v1/workers/local/tts/health", headers=headers)
        self.assertEqual(ready.status_code, 200, ready.text)
        self.assertTrue(ready.json()["ready"])
        self.assertTrue(ready.json()["profile_session_ready"])
        self.assertNotIn("available_profiles", ready.json())
        self.assertNotIn("private-helper", ready.text)

        self.profiles.set_worker_route("default", "local")
        self.dispatcher.tts_health_result["available_profiles"] = []
        no_session = self.client.get("/api/v1/workers/local/tts/health", headers=headers)
        self.assertFalse(no_session.json()["ready"])
        self.assertTrue(no_session.json()["helpers_ready"])
        self.assertFalse(no_session.json()["profile_session_ready"])

    def test_worker_aria2_health_is_authenticated_and_redacted(self):
        denied = self.client.get("/api/v1/workers/local/aria2/health")
        self.assertEqual(denied.status_code, 401)
        headers = self.login()
        response = self.client.get(
            "/api/v1/workers/local/aria2/health", headers=headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ready"])
        self.assertEqual(payload["worker"], "local")
        self.assertEqual(payload["hook"]["last_result"], "retry-resumed")
        self.assertNotIn("secret", response.text.lower())
        self.assertEqual(self.dispatcher.aria2_health_calls, ["local"])

    def test_aria2_recovery_settings_are_authenticated_worker_scoped_and_bounded(self):
        denied = self.client.get("/api/v1/workers/local/aria2/recovery-settings")
        self.assertEqual(denied.status_code, 401)
        headers = self.login()
        loaded = self.client.get(
            "/api/v1/workers/local/aria2/recovery-settings", headers=headers
        )
        self.assertEqual(loaded.status_code, 200)
        self.assertEqual(loaded.json(), {"speed_threshold_bytes_per_second": 100000})
        saved = self.client.put(
            "/api/v1/workers/local/aria2/recovery-settings",
            headers=headers,
            json={"speed_threshold_bytes_per_second": 0},
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json(), {"speed_threshold_bytes_per_second": 0})
        invalid = self.client.put(
            "/api/v1/workers/local/aria2/recovery-settings",
            headers=headers,
            json={"speed_threshold_bytes_per_second": 1_073_741_825},
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(self.dispatcher.aria2_recovery_settings_calls[-1], (
            "local", {"speed_threshold_bytes_per_second": 0}
        ))

    def test_aria2_bridge_is_authenticated_worker_scoped_and_hides_rpc_secret(self):
        denied = self.client.post(
            "/api/v1/aria2-rpc-local",
            json={"jsonrpc": "2.0", "id": "one", "method": "aria2.addUri", "params": []},
        )
        self.assertEqual(denied.status_code, 401)
        headers = self.login()
        request = {"jsonrpc": "2.0", "id": "one", "method": "aria2.addUri", "params": []}
        response = self.client.post("/api/v1/aria2-rpc-local", headers=headers, json=request)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["result"], "gid-123")
        self.assertEqual(self.dispatcher.aria2_rpc_calls, [("local", request)])
        self.assertNotIn("rpc-secret", response.text.lower())

        page = self.client.get("/api/v1/aria2-ui/local/index.html", headers=headers)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertIn("/api/v1/aria2-ui/local/rpc-setup.js", page.text)
        self.assertEqual(self.dispatcher.aria2_asset_calls, [("local", "index.html")])

        setup = self.client.get("/api/v1/aria2-ui/local/rpc-setup.js", headers=headers)
        self.assertEqual(setup.status_code, 200)
        self.assertIn("X-CSRF-Token", setup.text)
        self.assertIn("allow-overwrite", setup.text)
        self.assertIn("/workspace/aria2", setup.text)
        self.assertIn('form[name="newTaskForm"]', setup.text)
        self.assertIn("changeTab('links')", setup.text)
        self.assertIn("tme3-new-task-route-control", setup.text)
        self.assertIn("tme3-edit-task-route-control", setup.text)

    def test_aria2_cookie_upload_is_task_scoped_and_returns_only_rpc_result(self):
        headers = self.login()
        uploaded = []
        self.dispatcher.aria2_rpc_with_cookie = lambda worker, payload, cookie_bytes: (
            uploaded.append((worker, payload, cookie_bytes))
            or {"jsonrpc": "2.0", "id": payload.get("id"), "result": "cookie-gid"}
        )
        request = {
            "jsonrpc": "2.0",
            "id": "cookie-add",
            "method": "aria2.addUri",
            "params": [["https://files.example.test/archive.zip"], {}],
            "tme3_route": "non",
        }
        cookie_bytes = (
            b"# Netscape HTTP Cookie File\n"
            b".example.test\tTRUE\t/\tTRUE\t2000000000\tsid\tsuper-secret-cookie\n"
        )

        response = self.client.post(
            "/api/v1/aria2-cookie-rpc-local",
            headers=headers,
            data={"request": json.dumps(request)},
            files={"cookies": ("cookies.txt", cookie_bytes, "text/plain")},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "jsonrpc": "2.0", "id": "cookie-add", "result": "cookie-gid"
        })
        self.assertEqual(uploaded, [("local", request, cookie_bytes)])
        self.assertNotIn("super-secret-cookie", response.text)

        setup = self.client.get("/api/v1/aria2-ui/local/rpc-setup.js", headers=headers)
        self.assertEqual(setup.status_code, 200)
        self.assertIn("tme3-cookie-file", setup.text)
        self.assertIn("aria2-cookie-rpc-local", setup.text)
        self.assertIn("aria2.changeOption", setup.text)
        self.assertNotIn("tme3-aria2-route:local", setup.text)
        self.assertNotIn(".main-header .navbar-toolbar .navbar-nav", setup.text)
        self.assertIn("tme3_route", setup.text)
        self.assertNotIn("data-tme3-links-panel", setup.text)
        self.assertNotIn("token:", setup.text)

    def test_aria2_cookie_submission_crosses_backend_dispatcher_worker_runtime_and_relay(self):
        worker_token = "integration-worker-token"
        rpc_secret = "integration-aria2-secret"
        root = Path(self.temp.name)
        state_root = root / "cookie-worker-db" / "aria2"
        workspace = root / "workspace"
        runtime = Aria2Runtime(
            state_root=state_root,
            workspace_root=workspace,
            rpc_url="http://127.0.0.1:1/jsonrpc",
            cookie_relay_url="http://127.0.0.1:1",
        )
        runtime.ensure()
        runtime.secret_file.write_text(rpc_secret + "\n", encoding="utf-8")

        class FakeAria2:
            def __init__(self):
                self.calls = []
                self.gid = "0123456789abcdef"
                self.uris = []
                self.options = {}

            def __call__(self, method, *params):
                self.calls.append((method, params))
                if method == "addUri":
                    self.uris, self.options = params
                    return self.gid
                if method == "tellActive":
                    return [{"gid": self.gid, "status": "active", "files": []}]
                if method in {"tellWaiting", "tellStopped"}:
                    return []
                return "OK"

        aria2 = FakeAria2()
        relay = Aria2CookieRelayServer(
            state_root=state_root,
            rpc=aria2,
            rpc_secret=lambda: rpc_secret,
            tor_proxy_url=lambda: "",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        relay.start()
        runtime.cookie_relay_url = relay.base_url

        class RuntimeExecutor:
            def aria2_rpc_with_cookie(self, request_payload, cookie_file):
                return runtime.rpc(request_payload, cookie_file=cookie_file)

        class OriginHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.cookies.append(self.headers.get("Cookie", ""))
                body = b"archive bytes"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *_args):
                pass

        origin = ThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
        origin.cookies = []
        origin_thread = threading.Thread(target=origin.serve_forever, daemon=True)
        origin_thread.start()
        worker_app = create_worker_app(
            WorkerContext(
                type("Config", (), {"worker_api_token": worker_token})(),
                RuntimeExecutor(),
            )
        )

        try:
            with TestClient(worker_app) as worker_client:
                class WorkerForwarder(BaseHTTPRequestHandler):
                    def do_POST(self):
                        length = int(self.headers.get("Content-Length", "0"))
                        body = self.rfile.read(length)
                        response = worker_client.post(
                            self.path,
                            content=body,
                            headers={
                                "Authorization": self.headers.get("Authorization", ""),
                                "Content-Type": self.headers.get("Content-Type", "application/json"),
                            },
                        )
                        content = response.content
                        self.send_response(response.status_code)
                        self.send_header(
                            "Content-Type", response.headers.get("content-type", "application/json")
                        )
                        self.send_header("Content-Length", str(len(content)))
                        self.end_headers()
                        self.wfile.write(content)

                    def log_message(self, _format, *_args):
                        pass

                worker_http = ThreadingHTTPServer(("127.0.0.1", 0), WorkerForwarder)
                worker_thread = threading.Thread(target=worker_http.serve_forever, daemon=True)
                worker_thread.start()
                try:
                    self.workers.values["local"] = {
                        "url": f"http://127.0.0.1:{worker_http.server_port}",
                        "token": worker_token,
                        "enabled": True,
                    }
                    self.context.worker_dispatcher = WorkerHttpDispatcher(self.workers)
                    source_url = f"http://127.0.0.1:{origin.server_port}/archive.zip"
                    cookie_bytes = (
                        b"# Netscape HTTP Cookie File\n"
                        b"127.0.0.1\tFALSE\t/\tFALSE\t2000000000\tsid\tprivate-cookie-fixture\n"
                    )
                    request_payload = {
                        "jsonrpc": "2.0",
                        "id": "cross-layer-cookie",
                        "method": "aria2.addUri",
                        "params": [[source_url], {"out": "archive.zip"}],
                        "tme3_route": "non",
                    }
                    response = self.client.post(
                        "/api/v1/aria2-cookie-rpc-local",
                        headers=self.login(),
                        data={"request": json.dumps(request_payload)},
                        files={"cookies": ("cookies.txt", cookie_bytes, "text/plain")},
                    )

                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), {
                        "jsonrpc": "2.0", "id": "cross-layer-cookie", "result": aria2.gid,
                    })
                    self.assertEqual([call[0] for call in aria2.calls], ["addUri"])
                    self.assertNotIn(source_url, aria2.uris)
                    self.assertEqual(len(aria2.uris), 1)
                    self.assertNotIn("private-cookie-fixture", response.text)
                    self.assertNotIn("private-cookie-fixture", json.dumps(aria2.uris))

                    from urllib.request import urlopen

                    with urlopen(aria2.uris[0], timeout=5) as download:
                        self.assertEqual(download.read(), b"archive bytes")
                    self.assertEqual(origin.cookies, ["sid=private-cookie-fixture"])
                finally:
                    worker_http.shutdown()
                    worker_http.server_close()
                    worker_thread.join(timeout=2)
        finally:
            relay.close()
            origin.shutdown()
            origin.server_close()
            origin_thread.join(timeout=2)

    def test_aria2_links_proxy_is_authenticated_worker_scoped_and_returns_no_signed_urls(self):
        denied = self.client.post(
            "/api/v1/workers/local/aria2/links/preview",
            json={"sources": ["https://bunkr.cr/a/album"]},
        )
        self.assertEqual(denied.status_code, 401)
        headers = self.login()
        preview_body = {"sources": ["https://bunkr.cr/a/album"]}
        preview = self.client.post(
            "/api/v1/workers/local/aria2/links/preview", headers=headers, json=preview_body
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["items"][0]["files"][0]["file_name"], "one.bin")
        self.assertNotIn("signed", preview.text.lower())
        enqueue_body = {
            "sources": ["https://bunkr.cr/a/album"], "selections": {"0": ["one"]},
            "directory": "/workspace/aria2", "route": "tor",
        }
        queued = self.client.post(
            "/api/v1/workers/local/aria2/links/enqueue", headers=headers, json=enqueue_body
        )
        self.assertEqual(queued.status_code, 200, queued.text)
        self.assertEqual(queued.json()["items"][0]["route"], "tor")
        tasks = self.client.get("/api/v1/workers/local/aria2/links/tasks", headers=headers)
        self.assertEqual(tasks.status_code, 200)
        changed = self.client.post(
            "/api/v1/workers/local/aria2/links/tasks/0000000000000001/route",
            headers=headers, json={"route": "non"},
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["route"], "non")
        self.assertEqual([call[0] for call in self.dispatcher.aria2_links_calls], ["preview", "enqueue", "tasks", "route"])
        invalid_gid = self.client.post(
            "/api/v1/workers/local/aria2/links/tasks/not-a-gid/pause", headers=headers, json={}
        )
        self.assertEqual(invalid_gid.status_code, 422)

        # Seam 2: cancel, remove, retry proxy actions + global /api/v1/aria2/links/tasks aggregator
        for action in ("cancel", "remove", "retry"):
            resp = self.client.post(
                f"/api/v1/workers/local/aria2/links/tasks/0000000000000001/{action}",
                headers=headers,
                json={},
            )
            self.assertEqual(resp.status_code, 200, resp.text)

        orig_tasks = self.dispatcher.aria2_links_tasks

        def _fake_agg_tasks(worker_name: str):
            if worker_name == "local":
                return {
                    "items": [
                        {"gid": "0000000000000002", "status": "active", "updated_at": 200},
                        {"gid": "0000000000000003", "status": "complete", "updated_at": 300},
                    ]
                }
            raise RuntimeError("worker offline")

        self.dispatcher.aria2_links_tasks = _fake_agg_tasks
        try:
            agg = self.client.get("/api/v1/aria2/links/tasks", headers=headers)
            self.assertEqual(agg.status_code, 200, agg.text)
            data = agg.json()
            self.assertEqual([item["gid"] for item in data["items"]], ["0000000000000002", "0000000000000003"])
            self.assertEqual(data["items"][0]["worker"], "local")
            self.assertIsInstance(data["unavailable"], list)
        finally:
            self.dispatcher.aria2_links_tasks = orig_tasks

    def test_aria2_rpc_recovers_browser_session_without_access_cookie_or_page_reload(self):
        headers = self.browser_login()
        self.client.cookies.set("tme3_access", "", path="/")
        request = {
            "jsonrpc": "2.0",
            "id": "session-recovery",
            "method": "aria2.getVersion",
            "params": [],
        }

        response = self.client.post(
            "/api/v1/aria2-rpc-local",
            headers=headers,
            json=request,
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["result"], "gid-123")
        self.assertIn("tme3_access", response.headers.get("set-cookie", ""))
        self.assertEqual(self.dispatcher.aria2_rpc_calls[-1], ("local", request))

    def test_aria2_rpc_session_recovery_still_requires_valid_browser_csrf(self):
        headers = self.browser_login()
        self.client.cookies.set("tme3_access", "", path="/")
        headers["X-CSRF-Token"] = "wrong-csrf-token"

        response = self.client.post(
            "/api/v1/aria2-rpc-local",
            headers=headers,
            json={"jsonrpc": "2.0", "id": "blocked", "method": "aria2.getVersion", "params": []},
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "CSRF_INVALID")
        self.assertEqual(self.dispatcher.aria2_rpc_calls, [])

    def test_aria2_rpc_parallel_session_recovery_reuses_rotated_pair_briefly(self):
        csrf = "csrf-parallel-recovery"
        self.browser_login(csrf=csrf)
        refresh = self.client.cookies.get("tme3_refresh")
        cookie = f"tme3_refresh={refresh}; tme3_csrf={csrf}"
        start = threading.Barrier(2)

        def send_rpc(request_id):
            client = TestClient(self.app)
            start.wait(timeout=2)
            return client.post(
                "/api/v1/aria2-rpc-local",
                headers={
                    "Origin": "http://testserver",
                    "X-CSRF-Token": csrf,
                    "Cookie": cookie,
                },
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "aria2.getVersion",
                    "params": [],
                },
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(send_rpc, ("parallel-a", "parallel-b")))

        self.assertEqual([response.status_code for response in responses], [200, 200])
        self.assertEqual(len(self.dispatcher.aria2_rpc_calls), 2)

    def test_aria2_rpc_recovery_shares_refresh_with_parallel_browser_refresh(self):
        csrf = "csrf-shared-recovery"
        self.browser_login(csrf=csrf)
        refresh = self.client.cookies.get("tme3_refresh")
        cookie = f"tme3_refresh={refresh}; tme3_csrf={csrf}"
        start = threading.Barrier(2)

        def request(path, body=None):
            client = TestClient(self.app)
            start.wait(timeout=2)
            return client.post(
                path,
                headers={
                    "Origin": "http://testserver",
                    "X-CSRF-Token": csrf,
                    "Cookie": cookie,
                },
                json=body,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            refresh_future = executor.submit(request, "/api/v1/auth/browser/refresh")
            rpc_future = executor.submit(
                request,
                "/api/v1/aria2-rpc-local",
                {"jsonrpc": "2.0", "id": "mixed", "method": "aria2.getVersion", "params": []},
            )
            responses = (refresh_future.result(), rpc_future.result())

        self.assertEqual([response.status_code for response in responses], [200, 200])
        self.assertEqual(len(self.dispatcher.aria2_rpc_calls), 1)

    def test_aria2_rpc_recovery_does_not_restore_an_older_refresh_cookie(self):
        old_csrf = "csrf-old-recovery"
        self.browser_login(csrf=old_csrf)
        old_refresh = self.client.cookies.get("tme3_refresh")
        self.client.cookies.set("tme3_access", "", path="/")

        def response_cookie(response, name):
            prefix = f"{name}="
            for header in response.headers.get_list("set-cookie"):
                if header.startswith(prefix):
                    return header.split(";", 1)[0][len(prefix):]
            raise AssertionError(f"response did not set {name}")

        recovered = self.client.post(
            "/api/v1/aria2-rpc-local",
            headers={"Origin": "http://testserver", "X-CSRF-Token": old_csrf},
            json={"jsonrpc": "2.0", "id": "first", "method": "aria2.getVersion", "params": []},
        )
        self.assertEqual(recovered.status_code, 200, recovered.text)
        current_refresh = response_cookie(recovered, "tme3_refresh")
        current_csrf = response_cookie(recovered, "tme3_csrf")
        refresh_client = TestClient(self.app)
        advanced = refresh_client.post(
            "/api/v1/auth/browser/refresh",
            headers={
                "Origin": "http://testserver",
                "X-CSRF-Token": current_csrf,
                "Cookie": f"tme3_refresh={current_refresh}; tme3_csrf={current_csrf}",
            },
        )
        self.assertEqual(advanced.status_code, 200, advanced.text)

        stale_client = TestClient(self.app)
        stale = stale_client.post(
            "/api/v1/aria2-rpc-local",
            headers={
                "Origin": "http://testserver",
                "X-CSRF-Token": old_csrf,
                "Cookie": f"tme3_refresh={old_refresh}; tme3_csrf={old_csrf}",
            },
            json={"jsonrpc": "2.0", "id": "late", "method": "aria2.getVersion", "params": []},
        )

        self.assertEqual(stale.status_code, 200, stale.text)
        self.assertIn("tme3_access=", stale.headers.get("set-cookie", ""))
        self.assertNotIn("tme3_refresh=", stale.headers.get("set-cookie", ""))
        self.assertNotIn("tme3_csrf=", stale.headers.get("set-cookie", ""))

    def test_worker_tts_helper_recovery_is_explicit_and_slot_limited(self):
        headers = self.login()
        denied = self.client.post("/api/v1/workers/local/tts/helpers/1/recover")
        self.assertEqual(denied.status_code, 401)
        accepted = self.client.post(
            "/api/v1/workers/local/tts/helpers/2/recover", headers=headers
        )
        self.assertEqual(accepted.status_code, 202)
        self.assertEqual(accepted.json(), {
            "worker": "local", "slot": 2, "accepted": True, "status": "restarting",
        })
        self.assertEqual(self.dispatcher.tts_recoveries, [("local", 2)])
        invalid = self.client.post(
            "/api/v1/workers/local/tts/helpers/4/recover", headers=headers
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(self.dispatcher.tts_recoveries, [("local", 2)])

    def test_worker_tts_recovery_forwards_helper_busy_without_internal_details(self):
        from tme3bot.infrastructure.http_client import JsonHttpError

        headers = self.login()
        self.dispatcher.recover_tts_helper = lambda worker, slot: (_ for _ in ()).throw(
            JsonHttpError(409, "Helper busy", {"error": {
                "code": "TTS_HELPER_BUSY", "message": "Helper sedang memproses sintesis.",
                "details": {"active_requests": 3, "worker_path": "/private/path"},
            }})
        )
        response = self.client.post(
            "/api/v1/workers/local/tts/helpers/1/recover", headers=headers
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "TTS_HELPER_BUSY")
        self.assertNotIn("private/path", response.text)
        self.assertNotIn("active_requests", response.text)

    def test_worker_storage_profile_can_be_read_and_updated_from_web(self):
        headers = self.login()

        current = self.client.get("/api/v1/workers/local/settings", headers=headers)
        self.assertEqual(current.status_code, 200)
        self.assertEqual(current.json()["storage_profile"], "storage")
        self.assertNotIn("token", current.json())
        self.assertGreaterEqual(current.json()["desired_version"], 1)
        self.assertEqual(current.json()["settings_status"], "applied")

        updated = self.client.put(
            "/api/v1/workers/local/settings",
            headers=headers,
            json={"storage_profile": "archive"},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["storage_profile"], "archive")
        self.assertEqual(updated.json()["settings_status"], "applied")

        rejected = self.client.put(
            "/api/v1/workers/local/settings",
            headers=headers,
            json={"storage_profile": "missing"},
        )
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["error"]["code"], "STORAGE_PROFILE_UNAVAILABLE")

    def test_backup_runtime_settings_are_persisted_and_applied_immediately(self):
        headers = self.login()
        response = self.client.put(
            "/api/v1/backups/settings",
            headers=headers,
            json={
                "enabled": False,
                "schedule": "04:15",
                "timezone": "Asia/Jakarta",
                "retention": 12,
                "volume_size": "2g",
                "channel": "789",
                "storage_trash_retention_days": 45,
                "job_stall_timeout_seconds": 900,
                "job_cancel_grace_seconds": 60,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["enabled"])
        self.assertEqual(response.json()["channel"], "789")
        self.assertEqual(self.client.get("/api/v1/backups/status", headers=headers).json()["schedule"], "04:15")
        self.assertEqual(self.context.config.backup_channel_id, -100789)
        self.assertEqual(self.context.control_plane.job_stall_timeout_seconds, 900)

    def test_backup_without_gateway_coordinator_never_dispatches_worker_jobs(self):
        self.context.backup_coordinator = None
        response = self.client.post("/api/v1/backups", headers=self.login())

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "BACKUP_UNAVAILABLE")
        self.assertEqual(self.jobs.list(), [])
        self.assertEqual(self.dispatcher.commands, [])

    def test_lite_keeps_manual_backup_and_worker_diagnostics_available(self):
        self.context.config.gateway_mode = "lite"
        self.control.gateway_mode = "lite"
        self.context.backup_scheduler = type("Scheduler", (), {"scheduling_enabled": False})()
        self.workers.values["remote-1"] = {
            "url": "https://remote-1.example.test",
            "token": "remote-secret",
            "enabled": True,
        }
        self.dispatcher.profile_tdl_diagnostic_result["worker"] = "remote-1"

        class Health:
            @staticmethod
            def snapshot(worker):
                return {"worker": worker, "status": "ready", "healthy": True}

        self.control.worker_health_cache = Health()
        self.catalog.start_backup_run("manual-lite-run", "remote-1")
        self.catalog.finish_backup_run("manual-lite-run", "remote-1")
        self.control.utility_settings = self.context.utility_settings
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        client = TestClient(create_backend_app(self.context))

        class ManualBackup:
            def start_now(self):
                return "manual-lite-run"

        self.context.backup_coordinator = ManualBackup()
        headers = self.login()

        status = client.get("/api/v1/backups/status", headers=headers)
        manual = client.post("/api/v1/backups", headers=headers)
        diagnostic = client.post(
            "/api/v1/backups/tdl-diagnostics",
            headers=headers,
            json={"worker": "remote-1", "profile": "default"},
        )
        verification = client.post(
            "/api/v1/backups/verify",
            headers={**headers, "Idempotency-Key": "manual-lite-verify"},
            json={"worker": "remote-1", "profile": "default", "run_id": "manual-lite-run"},
        )

        self.assertFalse(status.json()["scheduled_enabled"])
        self.assertEqual(manual.status_code, 200)
        self.assertEqual(manual.json(), {"run_id": "manual-lite-run"})
        self.assertEqual(diagnostic.status_code, 200, diagnostic.text)
        self.assertEqual(verification.status_code, 202, verification.text)
        self.assertEqual(self.jobs.get(verification.json()["id"]).kind, "backup_verify")

    def test_backup_tdl_diagnostics_requires_auth_and_returns_worker_profile_pair(self):
        denied = self.client.post(
            "/api/v1/backups/tdl-diagnostics",
            json={"worker": "local", "profile": "default"},
        )
        self.assertEqual(denied.status_code, 401)

        response = self.client.post(
            "/api/v1/backups/tdl-diagnostics",
            headers=self.login(),
            json={"worker": "local", "profile": "default"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.dispatcher.profile_tdl_diagnostic_calls, [("local", "default")])
        self.assertEqual(response.json()["worker"], "local")
        self.assertEqual(response.json()["profile"], "default")
        self.assertEqual([item["name"] for item in response.json()["sessions"]], ["root", "user1"])
        self.assertNotIn("path", response.text.lower())

    def test_backup_tdl_diagnostics_rejects_worker_label_mismatch(self):
        self.dispatcher.profile_tdl_diagnostic_result["worker"] = "gateway"
        response = self.client.post(
            "/api/v1/backups/tdl-diagnostics",
            headers=self.login(),
            json={"worker": "local", "profile": "default"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "BACKUP_DIAGNOSTIC_WORKER_MISMATCH")
        self.assertEqual(response.json()["error"]["details"]["reported_worker"], "gateway")

    def test_backup_tdl_diagnostics_rejects_invalid_profile_before_worker_rpc(self):
        response = self.client.post(
            "/api/v1/backups/tdl-diagnostics",
            headers=self.login(),
            json={"worker": "local", "profile": "!!!"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "PROFILE_NAME_INVALID")
        self.assertEqual(self.dispatcher.profile_tdl_diagnostic_calls, [])

    def test_desired_worker_settings_are_persisted_without_worker_rpc_then_acked(self):
        headers = self.login()
        response = self.client.put(
            "/api/v1/runtime/settings?scope=worker&worker=local",
            headers=headers,
            json={
                "expected_version": 0,
                "values": {
                    "tts_helper_urls": [
                        "http://tts-1:8090",
                        "http://tts-2:8090",
                        "http://tts-3:8090",
                    ]
                },
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "pending")
        self.assertEqual(response.json()["desired_version"], 1)
        self.assertEqual(response.json()["applied_version"], 0)
        self.assertEqual(
            self.client.get(
                "/api/v1/runtime/settings?scope=worker&worker=local", headers=headers
            ).json()["settings"]["tts_helper_urls"],
            ["http://tts-1:8090", "http://tts-2:8090", "http://tts-3:8090"],
        )
        stale = self.client.put(
            "/api/v1/runtime/settings?scope=worker&worker=local",
            headers=headers,
            json={"expected_version": 0, "values": {"tts_part_retries": 4}},
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["details"]["current_version"], 1)

        internal = {"Authorization": "Bearer internal"}
        denied_manifest = self.client.get(
            "/internal/v1/runtime/settings?worker=local", headers=internal
        )
        self.assertEqual(denied_manifest.status_code, 401)
        internal["X-Worker-Token"] = "secret"
        manifest = self.client.get(
            "/internal/v1/runtime/settings?worker=local", headers=internal
        )
        self.assertEqual(manifest.status_code, 200)
        self.assertEqual(manifest.json()["desired_version"], 1)
        wrong_scope = self.client.post(
            "/internal/v1/runtime/settings/ack",
            headers=internal,
            json={"worker": "local", "scope": "backend", "applied_version": 1},
        )
        self.assertEqual(wrong_scope.status_code, 422)
        ack = self.client.post(
            "/internal/v1/runtime/settings/ack",
            headers=internal,
            json={"worker": "local", "scope": "worker", "applied_version": 1},
        )
        self.assertEqual(ack.status_code, 200)
        self.assertEqual(ack.json()["status"], "applied")

    def test_desired_worker_settings_accept_canonical_fqdn_identity(self):
        worker = "bot.utama.naufix.space"
        self.workers.values[worker] = {
            "url": f"https://{worker}",
            "token": "worker-fqdn-secret",
            "enabled": True,
        }
        headers = self.login()
        updated = self.client.put(
            f"/api/v1/runtime/settings?scope=worker&worker={worker}",
            headers=headers,
            json={
                "expected_version": 0,
                "values": {"tts_part_retries": 4},
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["settings"]["tts_part_retries"], 4)

        manifest = self.client.get(
            f"/internal/v1/runtime/settings?worker={worker}",
            headers={
                "Authorization": "Bearer internal",
                "X-Worker-Token": "worker-fqdn-secret",
            },
        )
        self.assertEqual(manifest.status_code, 200, manifest.text)
        self.assertEqual(manifest.json()["worker"], worker)
        self.assertEqual(manifest.json()["settings"]["tts_part_retries"], 4)

    def test_desired_settings_api_requires_actor_and_redacts_secrets(self):
        denied = self.client.get("/api/v1/runtime/settings?scope=telegram")
        self.assertEqual(denied.status_code, 401)
        headers = self.login()
        response = self.client.get(
            "/api/v1/runtime/settings?scope=telegram", headers=headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("bot_token", response.json()["settings"])
        self.assertTrue(response.json()["secret_status"]["bot_token"])
        schema = self.client.get(
            "/api/v1/runtime/settings/schema?scope=backend", headers=headers
        )
        self.assertEqual(schema.status_code, 200)
        self.assertTrue(any(item["scope"] == "deployment" for item in schema.json()["items"]))

    def test_backup_runtime_settings_reject_invalid_timezone_without_applying(self):
        headers = self.login()
        response = self.client.put(
            "/api/v1/backups/settings",
            headers=headers,
            json={
                "enabled": True,
                "schedule": "04:15",
                "timezone": "Not/A_Timezone",
                "retention": 12,
                "volume_size": "2g",
                "channel": "789",
                "storage_trash_retention_days": 45,
                "job_stall_timeout_seconds": 900,
                "job_cancel_grace_seconds": 60,
            },
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.context.config.backup_schedule, "03:00")

    def test_backup_settings_accept_public_tme_link_and_resolve_bot_api_id(self):
        headers = self.login()
        response = self.client.put(
            "/api/v1/backups/settings",
            headers=headers,
            json={
                "enabled": False,
                "schedule": "04:15",
                "timezone": "Asia/Jakarta",
                "retention": 12,
                "volume_size": "2g",
                "channel": "https://t.me/BackupChannel",
                "storage_trash_retention_days": 45,
                "job_stall_timeout_seconds": 900,
                "job_cancel_grace_seconds": 60,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["channel"], "backupchannel")
        self.assertEqual(self.bot.chat_lookups, ["@backupchannel"])
        self.assertEqual(self.context.config.backup_channel_id, -100987654321)
        self.assertEqual(self.context.config.backup_channel_ref, "backupchannel")

    def test_web_managed_telegram_credentials_are_write_only_and_bootstrap_is_service_only(self):
        headers = self.login()
        secret = "987654:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk"
        status = self.client.get("/api/v1/runtime/secrets", headers=headers)
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.json()["telegram_bot_token_configured"])

        updated = self.client.put(
            "/api/v1/runtime/secrets",
            headers=headers,
            json={"bot_token": secret, "telegram_tts_chat_id": "-100123456789"},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertNotIn(secret, updated.text)
        self.assertEqual(updated.json()["restart_required_services"], ["backend", "telegram"])

        denied = self.client.get("/internal/v1/telegram/bootstrap")
        self.assertEqual(denied.status_code, 401)
        bootstrap = self.client.get(
            "/internal/v1/telegram/bootstrap",
            headers={"Authorization": "Bearer frontend"},
        )
        self.assertEqual(bootstrap.status_code, 200)
        self.assertEqual(bootstrap.json()["bot_token"], secret)
        self.assertEqual(bootstrap.json()["telegram_tts_chat_id"], "-100123456789")
        public_status = self.client.get("/api/v1/runtime/secrets", headers=headers)
        self.assertTrue(public_status.json()["telegram_tts_chat_configured"])
        self.assertNotIn("-100123456789", public_status.text)
        chat_update = self.client.put(
            "/api/v1/runtime/secrets",
            headers=headers,
            json={"telegram_tts_chat_id": "-100987654321"},
        )
        self.assertEqual(chat_update.status_code, 200)
        self.assertEqual(chat_update.json()["restart_required_services"], [])

        rejected_secret = "short-secret"
        rejected = self.client.put(
            "/api/v1/runtime/secrets",
            headers=headers,
            json={"bot_token": rejected_secret},
        )
        self.assertEqual(rejected.status_code, 422)
        self.assertNotIn(rejected_secret, rejected.text)

        invalid_chat = self.client.put(
            "/api/v1/runtime/secrets",
            headers=headers,
            json={"telegram_tts_chat_id": "@not-a-numeric-id"},
        )
        self.assertEqual(invalid_chat.status_code, 422)
        self.assertNotIn("@not-a-numeric-id", invalid_chat.text)

        public_username = self.client.put(
            "/api/v1/runtime/secrets",
            headers=headers,
            json={"telegram_tts_chat_id": "https://t.me/IYear"},
        )
        self.assertEqual(public_username.status_code, 200)
        self.assertEqual(
            self.context.runtime_settings.get()["telegram_tts_chat_id"], "iyear"
        )
        self.assertEqual(public_username.json()["restart_required_services"], [])

        phone_target = self.client.put(
            "/api/v1/runtime/secrets",
            headers=headers,
            json={"telegram_tts_chat_id": "+1 123456789"},
        )
        self.assertEqual(phone_target.status_code, 200)

    def test_tts_tor_secret_is_not_required_or_stored(self):
        headers = self.login()
        secret = "tor-password-is-write-only"
        updated = self.client.put(
            "/api/v1/workers/local/settings",
            headers=headers,
            json={
                "tts_tor_control_password": secret,
                "tts_part_retries": 6,
            },
        )
        self.assertEqual(updated.status_code, 200)
        self.assertNotIn(secret, updated.text)
        self.assertNotIn("tts_tor_control_password_configured", updated.json())

    def test_worker_api_token_rotation_updates_worker_then_gateway_registry(self):
        headers = self.login()
        secret = "new-worker-token-long-enough-123"
        response = self.client.put(
            "/api/v1/workers/local",
            headers=headers,
            json={"url": "http://worker", "token": secret},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(secret, response.text)
        self.assertEqual(self.workers.get("local")["token"], secret)
        self.assertTrue(self.dispatcher.runtime_settings["worker_api_token_configured"])

    def test_worker_api_token_rotation_rejects_token_used_by_another_worker(self):
        headers = self.login()
        duplicate = "another-worker-token-long-enough"
        self.workers.upsert("remote-1", "http://remote-worker", duplicate)

        response = self.client.put(
            "/api/v1/workers/local",
            headers=headers,
            json={"url": "http://worker", "token": duplicate},
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "WORKER_TOKEN_DUPLICATE")
        self.assertNotEqual(self.workers.get("local")["token"], duplicate)

    def insert_storage_item(self):
        return self.catalog.insert_item(
            upload_id="upload-1",
            owner_user_id=42,
            owner_profile="default",
            channel_id=-100123,
            channel_message_id=9,
            original_name="original.txt",
            display_name="Original",
            folder="old",
            keywords="alpha",
            caption="caption",
            file_size=10,
            mime_type="text/plain",
            sha256="abc",
            status="active",
        )

    def test_login_and_openapi_hide_internal_routes(self):
        headers = self.login()
        me = self.client.get("/api/v1/me", headers=headers)
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["telegram_user_id"], 42)
        paths = self.client.get("/api/v1/openapi.json").json()["paths"]
        self.assertIn("/api/v1/me", paths)
        self.assertFalse(any(path.startswith("/internal/") for path in paths))
        job_schema = paths["/api/v1/jobs"]["get"]["responses"]["200"][
            "content"
        ]["application/json"]["schema"]
        self.assertEqual(
            job_schema["$ref"], "#/components/schemas/JobListResponse"
        )

    def test_authorized_browser_can_select_any_existing_profile_by_header(self):
        headers = self.login()
        headers["X-Profile"] = "archive"
        me = self.client.get("/api/v1/me", headers=headers)
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["profile"], "archive")
        missing = dict(headers)
        missing["X-Profile"] = "missing"
        self.assertEqual(
            self.client.get("/api/v1/me", headers=missing).status_code, 404
        )

    def test_download_rejects_unavailable_and_pins_artifact_origin(self):
        headers = self.login()
        unavailable = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="missing.json",
            artifact_key="missing.json",
            status="pending",
            available=False,
        )
        response = self.client.post(
            "/api/v1/downloads",
            headers=headers,
            json={"artifact_ids": [unavailable["id"]]},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "ARTIFACT_UNAVAILABLE")

        remote = self.export_catalog.upsert(
            profile="default",
            worker="remote-1",
            filename="remote.json",
            artifact_key="remote.json",
            status="pending",
        )
        self.workers.values["remote-1"] = {"url": "http://remote", "token": "secret"}
        response = self.client.post(
            "/api/v1/downloads",
            headers=headers,
            json={"artifact_ids": [remote["id"]]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["worker"], "remote-1")
        self.assertEqual(response.json()["profile"], "default")

    def test_artifact_delete_keeps_catalog_until_worker_confirms_file_outcome(self):
        headers = self.login()
        artifact = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="pending-delete.json",
            artifact_key="pending-delete.json",
            status="pending",
        )

        response = self.client.post(
            f"/api/v1/downloads/artifacts/{artifact['id']}/delete-file",
            headers=headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.export_catalog.get(artifact["id"])["status"], "pending")
        delete_job = self.jobs.get(response.json()["id"])
        self.control._apply_event_side_effects(
            delete_job,
            JobEvent(
                job_id=delete_job.id,
                sequence=1,
                status=JobStatus.RUNNING,
                event_type="artifact.delete.failed",
                result={"artifact_key": "pending-delete.json"},
            ),
        )
        self.assertEqual(self.export_catalog.get(artifact["id"])["status"], "pending")

        self.control._apply_event_side_effects(
            delete_job,
            JobEvent(
                job_id=delete_job.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="artifact.delete.completed",
                result={"artifact_key": "pending-delete.json"},
            ),
        )
        deleted = self.export_catalog.get(artifact["id"])
        self.assertEqual(deleted["status"], "deleted")
        self.assertFalse(deleted["available"])

    def test_duplicate_persisted_worker_event_replays_catalog_side_effect(self):
        headers = self.login()
        artifact = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="replay-delete.json",
            artifact_key="replay-delete.json",
            status="pending",
        )
        response = self.client.post(
            f"/api/v1/downloads/artifacts/{artifact['id']}/delete-file",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        job = self.jobs.get(response.json()["id"])
        self.jobs.append_event(
            JobEvent(
                job_id=job.id,
                sequence=job.progress_sequence + 1,
                status=JobStatus.RUNNING,
                event_type="running",
            )
        )
        job = self.jobs.get(job.id)
        event = JobEvent(
            job_id=job.id,
            sequence=job.progress_sequence + 1,
            status=JobStatus.RUNNING,
            event_type="artifact.delete.completed",
            result={"artifact_key": "replay-delete.json"},
        )

        # Simulate the API process stopping after its event transaction commits
        # but before catalog effects are applied.
        self.jobs.append_event(event)
        self.assertEqual(self.export_catalog.get(artifact["id"])["status"], "pending")

        self.control.append_worker_event(event)

        deleted = self.export_catalog.get(artifact["id"])
        self.assertEqual(deleted["status"], "deleted")
        self.assertFalse(deleted["available"])

    def test_duplicate_persisted_terminal_event_replays_catalog_side_effect(self):
        headers = self.login()
        artifact = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="terminal-replay-delete.json",
            artifact_key="terminal-replay-delete.json",
            status="pending",
        )
        response = self.client.post(
            f"/api/v1/downloads/artifacts/{artifact['id']}/delete-file",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        job = self.jobs.get(response.json()["id"])
        self.jobs.append_event(
            JobEvent(
                job_id=job.id,
                sequence=job.progress_sequence + 1,
                status=JobStatus.RUNNING,
                event_type="running",
            )
        )
        job = self.jobs.get(job.id)
        event = JobEvent(
            job_id=job.id,
            sequence=job.progress_sequence + 1,
            status=JobStatus.SUCCEEDED,
            event_type="completed",
            result={"value": {"deleted": ["terminal-replay-delete.json"]}},
        )

        # Simulate a crash after the terminal event commits but before its
        # outcome reaches the catalog.
        self.jobs.append_event(event)
        self.assertEqual(self.export_catalog.get(artifact["id"])["status"], "pending")

        replayed = self.control.append_worker_event(event)

        self.assertEqual(replayed.status, JobStatus.SUCCEEDED)
        deleted = self.export_catalog.get(artifact["id"])
        self.assertEqual(deleted["status"], "deleted")
        self.assertFalse(deleted["available"])

    def test_late_worker_outcomes_after_stall_update_catalog_and_are_retained(self):
        headers = self.login()
        artifact = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="late-delete.json",
            artifact_key="late-delete.json",
            status="pending",
        )
        summary_only_artifact = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="late-summary-delete.json",
            artifact_key="late-summary-delete.json",
            status="pending",
        )
        response = self.client.post(
            f"/api/v1/downloads/artifacts/{artifact['id']}/delete-file",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        job = self.jobs.get(response.json()["id"])
        self.jobs.append_event(
            JobEvent(
                job_id=job.id,
                sequence=job.progress_sequence + 1,
                status=JobStatus.FAILED,
                event_type="backend_stall_unconfirmed",
                progress={"outcome_uncertain": True, "reconciliation_required": True},
                error={"code": "JOB_STALLED", "message": "Worker tidak merespons."},
            )
        )
        late_outcome = JobEvent(
            job_id=job.id,
            sequence=job.progress_sequence + 10,
            status=JobStatus.RUNNING,
            event_type="artifact.delete.completed",
            result={"artifact_key": "late-delete.json", "password": "secret"},
        )

        late = self.control.append_worker_event(late_outcome)
        deleted = self.export_catalog.get(artifact["id"])
        self.assertEqual(late.status, JobStatus.FAILED)
        self.assertEqual(deleted["status"], "deleted")
        self.assertFalse(deleted["available"])
        self.assertEqual(len(late.result["late_worker_events"]), 1)
        self.assertEqual(
            late.result["late_worker_events"][0]["result"]["password"], "***"
        )

        # An outbox retry replays the idempotent catalog effect without
        # duplicating the saved reconciliation evidence.
        retried = self.control.append_worker_event(late_outcome)
        self.assertEqual(len(retried.result["late_worker_events"]), 1)

        terminal = self.control.append_worker_event(
            JobEvent(
                job_id=job.id,
                sequence=job.progress_sequence + 11,
                status=JobStatus.SUCCEEDED,
                event_type="completed",
                result={
                    "value": {
                        "deleted": ["late-delete.json", "late-summary-delete.json"]
                    }
                },
            )
        )
        self.assertEqual(terminal.status, JobStatus.FAILED)
        self.assertEqual(
            self.export_catalog.get(summary_only_artifact["id"])["status"],
            "deleted",
        )
        self.assertEqual(
            terminal.result["late_worker_terminal"]["result"]["value"]["deleted"],
            ["late-delete.json", "late-summary-delete.json"],
        )

    def test_clear_failed_artifact_events_update_catalog(self):
        deleted = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="failed-deleted.json",
            artifact_key="failed-deleted.json",
            status="failed",
        )
        missing = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="failed-missing.json",
            artifact_key="failed-missing.json",
            status="failed",
        )
        job = Job(
            id="clear-failed-catalog-job",
            kind="download_clear_failed",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.RUNNING,
            payload={},
        )
        self.jobs.create(job)

        self.control._apply_event_side_effects(
            job,
            JobEvent(
                job_id=job.id,
                sequence=1,
                status=JobStatus.RUNNING,
                event_type="artifact.clear_failed.deleted",
                result={"artifact_key": "failed-deleted.json"},
            ),
        )
        self.control._apply_event_side_effects(
            job,
            JobEvent(
                job_id=job.id,
                sequence=2,
                status=JobStatus.RUNNING,
                event_type="artifact.clear_failed.missing",
                result={"artifact_key": "failed-missing.json"},
            ),
        )

        self.assertEqual(self.export_catalog.get(deleted["id"])["status"], "deleted")
        self.assertFalse(self.export_catalog.get(deleted["id"])["available"])
        self.assertEqual(self.export_catalog.get(missing["id"])["status"], "deleted")
        self.assertFalse(self.export_catalog.get(missing["id"])["available"])

    def test_download_artifact_list_can_filter_worker_and_availability(self):
        headers = self.login()
        self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="available.json",
            artifact_key="available.json",
            status="pending",
        )
        self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="missing.json",
            artifact_key="missing.json",
            status="pending",
            available=False,
        )
        self.export_catalog.upsert(
            profile="default",
            worker="remote-1",
            filename="remote.json",
            artifact_key="remote.json",
            status="pending",
        )
        response = self.client.get(
            "/api/v1/downloads/artifacts?worker=local&available=true",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 1)
        self.assertEqual(
            response.json()["items"][0]["artifact_key"], "available.json"
        )

    def test_download_artifact_list_can_filter_label_and_chat_ref(self):
        headers = self.login()
        self.export_catalog.upsert(
            profile="default", worker="local", filename="labelled.json",
            artifact_key="labelled.json", status="pending",
            label="Archive JS", chat_ref="@ExampleChannel",
        )
        self.export_catalog.upsert(
            profile="default", worker="local", filename="other.json",
            artifact_key="other.json", status="pending",
            label="Other", chat_ref="987654321",
        )
        response = self.client.get(
            "/api/v1/downloads/artifacts?scope=global&label=archive&chat_ref=examplechannel",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 1)
        self.assertEqual(response.json()["items"][0]["artifact_key"], "labelled.json")

    def test_download_artifacts_filters_by_exact_export_job_id_respecting_scope(self):
        headers = self.login()
        self.export_catalog.upsert(
            profile="default", worker="local", filename="e1.json",
            artifact_key="e1.json", export_job_id="exp-abc", status="pending",
        )
        self.export_catalog.upsert(
            profile="default", worker="local", filename="e2.json",
            artifact_key="e2.json", export_job_id="exp-abcdef", status="pending",
        )
        self.export_catalog.upsert(
            profile="archive", worker="local", filename="e3.json",
            artifact_key="e3.json", export_job_id="exp-abc", status="pending",
        )
        current_res = self.client.get(
            "/api/v1/downloads/artifacts?scope=current&export_job_id=exp-abc",
            headers=headers,
        )
        self.assertEqual(current_res.status_code, 200)
        self.assertEqual(current_res.json()["total"], 1)
        self.assertEqual(current_res.json()["items"][0]["artifact_key"], "e1.json")

        global_res = self.client.get(
            "/api/v1/downloads/artifacts?scope=global&export_job_id=exp-abc",
            headers=headers,
        )
        self.assertEqual(global_res.status_code, 200)
        self.assertEqual(global_res.json()["total"], 2)

    def test_global_artifact_scope_and_batch_pin_each_origin(self):
        headers = self.login()
        self.workers.values["remote-1"] = {"url": "http://remote", "token": "secret"}
        first = self.export_catalog.upsert(
            profile="default", worker="local", filename="local.json",
            artifact_key="local.json", status="pending"
        )
        second = self.export_catalog.upsert(
            profile="archive", worker="remote-1", filename="remote.json",
            artifact_key="remote.json", status="pending"
        )
        listing = self.client.get(
            "/api/v1/downloads/artifacts?scope=global", headers=headers
        )
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()["total"], 2)
        response = self.client.post(
            "/api/v1/downloads/batch", headers=headers,
            json={"artifact_ids": [first["id"], second["id"]]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["groups"]), 2)
        self.assertEqual(
            {(item["profile"], item["worker"]) for item in response.json()["groups"]},
            {("default", "local"), ("archive", "remote-1")},
        )

    def test_download_submission_includes_total_expected_media_bytes_in_job_payload(self):
        headers = self.login()
        first = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="day1.json",
            artifact_key="day1.json",
            status="pending",
            media_count=2,
            expected_media_bytes=1_500_000,
        )
        second = self.export_catalog.upsert(
            profile="default",
            worker="local",
            filename="day2.json",
            artifact_key="day2.json",
            status="pending",
            media_count=3,
            expected_media_bytes=2_500_000,
        )

        batch_resp = self.client.post(
            "/api/v1/downloads/batch",
            headers=headers,
            json={"artifact_ids": [first["id"], second["id"]]},
        )
        self.assertEqual(batch_resp.status_code, 200, batch_resp.text)
        batch_job = batch_resp.json()["jobs"][0]
        self.assertEqual(batch_job["payload"].get("expected_media_bytes"), 4_000_000)
        self.assertEqual(batch_job["payload"].get("media_count"), 5)

        single_resp = self.client.post(
            "/api/v1/downloads",
            headers=headers,
            json={"artifact_ids": [first["id"]]},
        )
        self.assertEqual(single_resp.status_code, 200, single_resp.text)
        single_job = single_resp.json()
        self.assertEqual(single_job["payload"].get("expected_media_bytes"), 1_500_000)
        self.assertEqual(single_job["payload"].get("media_count"), 2)

    def test_global_artifact_reconcile_uses_all_unarchived_origins_and_filters(self):
        headers = self.login()
        self.workers.values["remote-1"] = {"url": "http://remote-1", "token": "secret"}
        self.workers.values["remote-2"] = {"url": "http://remote-2", "token": "secret"}
        self.export_catalog.upsert(
            profile="default", worker="local", filename="available.json",
            artifact_key="available.json", status="pending", available=True,
        )
        self.export_catalog.upsert(
            profile="archive", worker="remote-1", filename="missing.json",
            artifact_key="missing.json", status="deleted", available=False,
        )
        self.export_catalog.upsert(
            profile="default", worker="remote-1", filename="remote-one.json",
            artifact_key="remote-one.json", status="pending", available=True,
        )
        self.export_catalog.upsert(
            profile="archive", worker="remote-2", filename="remote-two.json",
            artifact_key="remote-two.json", status="pending", available=True,
        )
        self.export_catalog.upsert(
            profile="archive", worker="remote-2", filename="archived.json",
            artifact_key="archived.json", status="archived",
            archived_at="2026-11-01T00:00:00+00:00",
        )

        global_result = self.client.post(
            "/api/v1/downloads/artifacts/reconcile?scope=global", headers=headers
        )

        self.assertEqual(global_result.status_code, 200, global_result.text)
        global_jobs = global_result.json()["jobs"]
        self.assertEqual(
            {(job["profile"], job["worker"]) for job in global_jobs},
            {
                ("default", "local"),
                ("archive", "remote-1"),
                ("default", "remote-1"),
                ("archive", "remote-2"),
            },
        )

        filtered_result = self.client.post(
            "/api/v1/downloads/artifacts/reconcile?scope=global&profile=archive&worker=remote-1",
            headers=headers,
        )

        self.assertEqual(filtered_result.status_code, 200, filtered_result.text)
        self.assertEqual(
            {(job["profile"], job["worker"]) for job in filtered_result.json()["jobs"]},
            {("archive", "remote-1")},
        )

        profile_filtered_result = self.client.post(
            "/api/v1/downloads/artifacts/reconcile?scope=global&profile=archive",
            headers=headers,
        )
        self.assertEqual(profile_filtered_result.status_code, 200, profile_filtered_result.text)
        self.assertEqual(
            {(job["profile"], job["worker"]) for job in profile_filtered_result.json()["jobs"]},
            {("archive", "remote-1"), ("archive", "remote-2")},
        )

        worker_filtered_result = self.client.post(
            "/api/v1/downloads/artifacts/reconcile?scope=global&worker=remote-1",
            headers=headers,
        )
        self.assertEqual(worker_filtered_result.status_code, 200, worker_filtered_result.text)
        self.assertEqual(
            {(job["profile"], job["worker"]) for job in worker_filtered_result.json()["jobs"]},
            {("default", "remote-1"), ("archive", "remote-1")},
        )

    def test_context_checker_returns_verified_target(self):
        headers = self.login()
        response = self.client.post(
            "/api/v1/context/verify", headers=headers,
            json={"purpose": "export", "profile": "archive", "worker": "local"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["verified"])
        self.assertEqual(response.json()["profile"], "archive")
        self.assertEqual(response.json()["worker"], "local")

    def test_export_submit_ignores_missing_readiness_without_worker_probe(self):
        store = RuntimeReadinessStore(Path(self.temp.name) / "runtime-readiness.json")
        self.control.runtime_readiness_gate = RuntimeReadinessGate(store)
        calls = []

        def forbidden_probe(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("Export submit must not probe the worker")

        self.dispatcher.check_worker = forbidden_probe
        self.dispatcher.profile_tdl_diagnostics = forbidden_probe

        accepted_without_scan = self.client.post(
            "/api/v1/exports",
            headers=self.login(),
            json={"url": "https://t.me/c/123/456"},
        )
        self.assertEqual(accepted_without_scan.status_code, 200, accepted_without_scan.text)
        self.assertEqual(accepted_without_scan.json()["status"], "dispatched")
        self.assertEqual(len(self.jobs.list(actor_user_id=42)), 1)
        self.assertEqual(calls, [])

        store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [{"profile": "default", "ready": True, "fingerprint": "a" * 64}]},
        )
        response = self.client.post(
            "/api/v1/exports",
            headers=self.login(),
            json={"url": "https://t.me/c/123/457"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "queued")
        self.assertEqual(calls, [])

    def test_quick_export_ignores_stale_storage_evidence_and_uses_profile_inventory(self):
        store = self.runtime_readiness_store
        self.control.runtime_readiness_gate = RuntimeReadinessGate(store)
        self.dispatcher.profile_local_inventory = lambda _worker: {"items": []}
        destination = self.control._tdl_access_target("storage")
        capabilities = self.dispatcher.capabilities("local")
        senders = capabilities["storage_upload_fingerprints"]
        destination_hash = self.control.tdl_access_store.destination_fingerprint(destination)
        inventory_hash = self.control.tdl_access_store.inventory_fingerprint(
            capabilities["available_storage_profiles"], senders
        )
        self.control.tdl_access_store.replace_results(
            "local", "storage", destination_hash, inventory_hash,
            [{"profile": profile, "ready": True} for profile in senders],
            session_fingerprints=senders,
        )
        rclone_destination_fingerprint = hashlib.sha256(
            b"googledrive:backup"
        ).hexdigest()
        store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [{"profile": "default", "ready": True, "fingerprint": "a" * 64}]},
        )
        store.apply_quickmode_scan(
            checked_at="2026-10-23T10:05:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [{
                "profile": "default", "ready": True, "fingerprint": "b" * 64,
                "session_fingerprint": "a" * 64,
                "destination_fingerprint": destination_hash,
                "rclone_destination_fingerprint": rclone_destination_fingerprint,
                "sender_profiles": list(senders),
                "sender_session_fingerprints": senders,
            }]},
        )
        store.upsert_cell(
            worker="local",
            profile=None,
            runtime="quick_mode_runtime",
            ready=True,
            fingerprint=hashlib.sha256(b"quick-mode-runtime").hexdigest(),
        )
        store.apply_profile_lane_scan(
            runtime="download",
            checked_at="2026-10-23T10:05:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [{
                "profile": "default",
                "ready": True,
                "fingerprint": hashlib.sha256(b"download-lane").hexdigest(),
                "session_fingerprint": "a" * 64,
            }]},
        )
        store.apply_profile_lane_scan(
            runtime="upload",
            checked_at="2026-10-23T10:05:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": [{
                "profile": profile,
                "ready": True,
                "fingerprint": hashlib.sha256(f"upload:{profile}".encode()).hexdigest(),
                "session_fingerprint": senders[profile],
            } for profile in senders]},
        )
        store.apply_storage_scan(
            checked_at="2026-10-23T10:05:00Z",
            profiles={"local": [{
                "profile": profile,
                "ready": True,
                "fingerprint": hashlib.sha256(f"storage:{profile}".encode()).hexdigest(),
                "session_fingerprint": senders[profile],
                "destination_fingerprint": destination_hash,
            } for profile in senders]},
        )

        response = self.client.post(
            "/api/v1/exports",
            headers=self.login(),
            json={
                "url": "https://t.me/c/123/458",
                "quick_mode": True,
                "profile": "default",
                "worker": "local",
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["payload"]["quick_mode"], True)
        self.assertNotIn("tdl_storage_chat_ref", str(response.json()["payload"]))
        self.assertNotIn("sender_session_fingerprints", str(response.json()["payload"]))
        worker_payload = self.dispatcher.commands[-1][1]["payload"]
        self.assertEqual(worker_payload["_quick_storage_tdl_access_target"], "123")
        self.assertEqual(worker_payload["_quick_storage_sender_profiles"], sorted(senders))
        self.assertNotIn("_quick_storage_sender_session_fingerprints", worker_payload)

        jobs_before_stale_submit = len(self.jobs.list(actor_user_id=42))
        self.control.tdl_access_store.invalidate_profile(
            "local",
            destination_hash,
            "default",
            senders["default"],
            "TDL_SESSION_UNAUTHORIZED",
            purpose="storage",
        )
        stale = self.client.post(
            "/api/v1/exports",
            headers=self.login(),
            json={
                "url": "https://t.me/c/123/459",
                "quick_mode": True,
                "profile": "default",
                "worker": "local",
            },
        )
        self.assertEqual(stale.status_code, 200, stale.text)
        self.assertEqual(stale.json()["status"], "queued")
        self.assertEqual(len(self.jobs.list(actor_user_id=42)), jobs_before_stale_submit + 1)

    def test_utility_submit_uses_worker_snapshot_and_preserves_workspace_guard(self):
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            self.runtime_readiness_store
        )
        self.runtime_readiness_store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": []},
        )
        checker_calls = []

        def forbidden_probe(worker):
            checker_calls.append(worker)
            raise AssertionError("Utility submit must use the saved runtime snapshot")

        self.dispatcher.check_worker = forbidden_probe
        headers = self.login()
        invalid_path = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={"utility": "compress", "folders": ["/etc"], "worker": "local"},
        )
        self.assertEqual(invalid_path.status_code, 422, invalid_path.text)
        self.assertEqual(invalid_path.json()["error"]["code"], "UTILITY_PATH_INVALID")

        accepted = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={"utility": "compress", "folders": ["/workspace/archive"], "worker": "local"},
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["kind"], "utility")
        self.assertEqual(accepted.json()["status"], "dispatched")
        with sqlite3.connect(self.activity_journal.path) as db:
            audit = db.execute(
                "SELECT job_id, profile, worker FROM api_activity "
                "WHERE route='/api/v1/utility/jobs' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(audit, (accepted.json()["id"], "default", "local"))
        self.assertIsNone(self.runtime_readiness_store.cell("local", None, "utility"))
        self.assertEqual(checker_calls, [])

    def test_utility_activity_preserves_canonical_worker_fqdn(self):
        worker = "bot.utama.naufix.space"
        self.workers.values[worker] = {
            "url": f"https://{worker}",
            "token": "worker-token",
            "enabled": True,
        }
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            self.runtime_readiness_store
        )
        self.runtime_readiness_store.apply_export_scan(
            checked_at="2026-11-30T10:00:00Z",
            workers=[{"worker": worker, "status": "success"}],
            profiles={worker: []},
        )

        accepted = self.client.post(
            "/api/v1/utility/jobs",
            headers=self.login(),
            json={
                "utility": "compress",
                "folders": ["/workspace/archive"],
                "worker": worker,
            },
        )

        self.assertEqual(accepted.status_code, 200, accepted.text)
        with sqlite3.connect(self.activity_journal.path) as db:
            audit = db.execute(
                "SELECT job_id, profile, worker FROM api_activity "
                "WHERE route='/api/v1/utility/jobs' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(audit, (accepted.json()["id"], "default", worker))

    def test_utility_video_options_are_normalized_and_persisted_per_job(self):
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            self.runtime_readiness_store
        )
        self.runtime_readiness_store.apply_export_scan(
            checked_at="2026-10-23T10:00:00Z",
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": []},
        )
        headers = self.login()
        accepted = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={
                "utility": "media_pipeline",
                "folders": ["/workspace/video"],
                "worker": "local",
                "video_options": {
                    "codec": "h264",
                    "resolution": "720p",
                    "crf": 24,
                    "speed": "slow",
                },
            },
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        worker_payload = self.dispatcher.commands[-1][1]["payload"]
        self.assertEqual(
            worker_payload["video_options"],
            {"codec": "h264", "resolution": "720p", "crf": 24, "speed": "slow", "cpu_mode": "safe"},
        )

        invalid = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={
                "utility": "video_convert",
                "folders": ["/workspace/video"],
                "worker": "local",
                "video_options": {"codec": "h265", "crf": 52},
            },
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertEqual(invalid.json()["error"]["code"], "UTILITY_VIDEO_OPTIONS_INVALID")

        invalid_cpu = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={
                "utility": "video_convert",
                "folders": ["/workspace/video"],
                "worker": "local",
                "video_options": {"codec": "h265", "cpu_mode": "turbo"},
            },
        )
        self.assertEqual(invalid_cpu.status_code, 422, invalid_cpu.text)
        self.assertEqual(invalid_cpu.json()["error"]["code"], "UTILITY_VIDEO_OPTIONS_INVALID")

    def test_utility_per_job_size_and_compress_password_overrides(self):
        self.control.utility_settings = self.context.utility_settings
        self.context.utility_settings.set("move_size", "4g")
        self.context.utility_settings.set("compress_size", "4g")
        self.context.utility_settings.set("compress_password", "saved-default-pass")
        headers = self.login()

        # 1. Pindah with move_size override does not mutate saved defaults.
        pindah_override = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={
                "utility": "pindah",
                "folders": ["/workspace/biasa-1"],
                "worker": "local",
                "move_size": "750m",
            },
        )
        self.assertEqual(pindah_override.status_code, 200, pindah_override.text)
        worker_payload = self.dispatcher.commands[-1][1]["payload"]
        self.assertEqual(worker_payload["settings"]["move_size"], "750m")
        self.assertEqual(self.context.utility_settings.get()["move_size"], "4g")

        # 2. Pindah with blank move_size falls back to saved default.
        pindah_default = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={
                "utility": "pindah",
                "folders": ["/workspace/biasa-2"],
                "worker": "local",
                "move_size": "   ",
            },
        )
        self.assertEqual(pindah_default.status_code, 200, pindah_default.text)
        worker_payload = self.dispatcher.commands[-1][1]["payload"]
        self.assertEqual(worker_payload["settings"]["move_size"], "4g")

        # 3. Compress with compress_size + compress_password overrides; secrets redacted in public job.
        compress_override = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={
                "utility": "compress",
                "folders": ["/workspace/biasa-3"],
                "worker": "local",
                "compress_size": "1.5g",
                "compress_password": "override-secret-99",
            },
        )
        self.assertEqual(compress_override.status_code, 200, compress_override.text)
        worker_payload = self.dispatcher.commands[-1][1]["payload"]
        self.assertEqual(worker_payload["settings"]["compress_size"], "1.5g")
        self.assertEqual(worker_payload["settings"]["compress_password"], "override-secret-99")
        self.assertEqual(self.context.utility_settings.get()["compress_size"], "4g")
        self.assertEqual(self.context.utility_settings.get()["compress_password"], "saved-default-pass")
        self.assertNotIn("override-secret-99", compress_override.text)
        self.assertNotIn("saved-default-pass", compress_override.text)
        self.assertEqual(
            compress_override.json()["payload"]["settings"]["compress_password"], "***"
        )
        detail = self.client.get(
            f"/api/v1/jobs/{compress_override.json()['id']}", headers=headers
        )
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertNotIn("override-secret-99", detail.text)
        self.assertEqual(detail.json()["payload"]["settings"]["compress_password"], "***")

        # 4. Compress with blank overrides falls back to saved defaults (no way to disable default password).
        compress_default = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={
                "utility": "compress",
                "folders": ["/workspace/biasa-4"],
                "worker": "local",
                "compress_size": "",
                "compress_password": "   ",
            },
        )
        self.assertEqual(compress_default.status_code, 200, compress_default.text)
        worker_payload = self.dispatcher.commands[-1][1]["payload"]
        self.assertEqual(worker_payload["settings"]["compress_size"], "4g")
        self.assertEqual(worker_payload["settings"]["compress_password"], "saved-default-pass")
        self.assertNotIn("saved-default-pass", compress_default.text)

        # 5. Extract keeps existing optional password behavior and redacts it.
        extract_pw = self.client.post(
            "/api/v1/utility/jobs",
            headers=headers,
            json={
                "utility": "extract",
                "folders": ["/workspace/biasa-5"],
                "worker": "local",
                "password": "extract-only-pw",
            },
        )
        self.assertEqual(extract_pw.status_code, 200, extract_pw.text)
        self.assertEqual(
            self.dispatcher.commands[-1][1]["payload"]["password"], "extract-only-pw"
        )
        self.assertNotIn("extract-only-pw", extract_pw.text)
        self.assertEqual(extract_pw.json()["payload"]["password"], "***")

        # 6. Validation constraints and utility-type scoping.
        invalid_cases = [
            {"utility": "pindah", "move_size": "not-a-size"},
            {"utility": "compress", "compress_size": "4"},
            {"utility": "compress", "compress_password": "short"},
            {"utility": "compress", "compress_password": "x" * 129},
            {"utility": "pindah", "compress_size": "500m"},
            {"utility": "pindah", "compress_password": "valid-pass-123"},
            {"utility": "compress", "move_size": "500m"},
            {"utility": "extract", "move_size": "500m"},
            {"utility": "extract", "compress_size": "500m"},
            {"utility": "extract", "compress_password": "valid-pass-123"},
        ]
        for case in invalid_cases:
            response = self.client.post(
                "/api/v1/utility/jobs",
                headers=headers,
                json={"folders": ["/workspace/biasa"], "worker": "local", **case},
            )
            self.assertEqual(response.status_code, 422, f"{case}: {response.text}")
            if "compress_password" in case:
                self.assertNotIn(case["compress_password"], response.text)


    def test_context_checker_does_not_use_catalog_as_a_profile_worker_gate(self):
        headers = self.login()
        self.workers.values["remote-1"] = {"url": "http://remote", "token": "secret"}
        self.local_profile_catalog.replace_scan(
            checked_at="2026-10-16T00:00:00Z",
            workers=[
                {"name": "local", "status": "success"},
                {"name": "remote-1", "status": "success"},
            ],
            inventories=[
                {"worker": "local", "items": [{"name": "default", "ready": True}]},
                {"worker": "remote-1", "items": [{"name": "archive", "ready": True}]},
            ],
        )
        self.control.local_profile_catalog = self.local_profile_catalog
        self.dispatcher.check_worker = Mock(
            side_effect=AssertionError("target verification must not probe runtime readiness")
        )

        response = self.client.post(
            "/api/v1/context/verify", headers=headers,
            json={"purpose": "export", "profile": "archive", "worker": "local"},
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["verified"])
        self.assertEqual(response.json()["worker"], "local")

    def test_job_metrics_include_worker_activity_and_queue_wait(self):
        headers = self.login()
        for message_id in (20, 21):
            self.client.post(
                "/api/v1/exports",
                headers=headers,
                json={"url": f"https://t.me/c/123/{message_id}"},
            )

        response = self.client.get("/api/v1/jobs/metrics", headers=headers)

        self.assertEqual(response.status_code, 200)
        metrics = response.json()
        self.assertEqual(metrics["active_jobs"], 1)
        self.assertEqual(metrics["queued_jobs"], 1)
        self.assertEqual(metrics["workers"][0]["worker"], "local")
        self.assertEqual(metrics["workers"][0]["status"], "busy")
        self.assertEqual(metrics["workers"][0]["quickmode_limit"], 2)
        self.assertEqual(metrics["workers"][0]["quickmode_slots"], 0)
        self.assertEqual(metrics["workers"][0]["quickmode_queued"], 0)
        self.assertIsNotNone(metrics["average_queue_wait_seconds"])

    def test_unconfirmed_cancel_marker_does_not_mislabel_worker_as_unresponsive(self):
        headers = self.login()

        class Health:
            def snapshot(self, worker):
                return {
                    "worker": worker,
                    "status": "offline",
                    "healthy": False,
                    "reason": "event_backlog_cancel_unconfirmed",
                    "cancellation_unconfirmed": True,
                }

        self.context.worker_health_monitor = Health()

        worker_response = self.client.get("/api/v1/workers", headers=headers)
        metrics_response = self.client.get("/api/v1/jobs/metrics", headers=headers)

        self.assertEqual(worker_response.status_code, 200, worker_response.text)
        self.assertEqual(metrics_response.status_code, 200, metrics_response.text)
        local_worker = next(
            item for item in worker_response.json()["items"]
            if item["name"] == "local"
        )
        local_metrics = next(
            item for item in metrics_response.json()["workers"]
            if item["worker"] == "local"
        )
        self.assertEqual(local_worker["health_status"], "offline")
        self.assertNotEqual(local_metrics["status"], "unresponsive")

    def test_worker_event_latency_and_phase_timing_are_scoped_to_owner_job(self):
        headers = self.login()
        job = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={"url": "https://t.me/c/123/22"},
        ).json()
        event_headers = {"Authorization": "Bearer internal"}
        sent_at = (datetime.now(timezone.utc) - timedelta(milliseconds=250)).isoformat()

        wrong_worker = self.client.post(
            f"/internal/v1/jobs/{job['id']}/events",
            headers=event_headers,
            json={
                "sequence": 2,
                "status": "running",
                "event_type": "started",
                "worker": "remote-1",
                "progress": {"phase": "downloading", "item": {"percent": 10}},
            },
        )
        self.assertEqual(wrong_worker.status_code, 403)
        self.assertEqual(wrong_worker.json()["error"]["code"], "JOB_WORKER_MISMATCH")
        self.assertNotIn("item", self.control.jobs.get(job["id"]).progress)

        started = self.client.post(
            f"/internal/v1/jobs/{job['id']}/events",
            headers=event_headers,
            json={
                "sequence": 2,
                "status": "running",
                "event_type": "started",
                "worker": "local",
                "sent_at": sent_at,
                "progress": {"phase": "downloading"},
            },
        )
        self.assertEqual(started.status_code, 200)
        observability = started.json()["job"]["progress"]["observability"]
        self.assertEqual(observability["event_latency"]["count"], 1)
        self.assertGreaterEqual(observability["event_latency"]["average_ms"], 200)
        self.assertEqual(observability["phase"], "downloading")
        self.assertIsNotNone(observability["phase_started_at"])

        changed_phase = self.client.post(
            f"/internal/v1/jobs/{job['id']}/events",
            headers=event_headers,
            json={
                "sequence": 3,
                "status": "running",
                "event_type": "progress.snapshot",
                "worker": "local",
                "transient": True,
                "progress": {"phase": "compressing"},
            },
        )
        self.assertEqual(changed_phase.status_code, 200)
        observability = changed_phase.json()["job"]["progress"]["observability"]
        self.assertIn("downloading", observability["phase_durations_seconds"])
        self.assertEqual(observability["phase"], "compressing")

    def test_browser_cookie_login_refresh_profile_and_logout_keep_tokens_out_of_json(self):
        challenge = self.client.post("/api/v1/auth/browser/challenge")
        self.assertEqual(challenge.status_code, 200)
        body = challenge.json()
        self.assertNotIn("poll_token", body)
        self.assertIn("tme3_poll", self.client.cookies)
        code = body["verification_uri"].split("login_", 1)[1]
        approved = self.client.post(
            f"/internal/v1/auth/telegram/challenges/{code}/approve",
            headers={"Authorization": "Bearer frontend"},
            json={"telegram_user_id": 42},
        )
        self.assertEqual(approved.status_code, 200)
        session = self.client.get("/api/v1/auth/browser/challenge")
        self.assertEqual(session.status_code, 200)
        self.assertTrue(session.json()["authenticated"])
        self.assertNotIn("access_token", session.text)
        self.assertIn("tme3_access", self.client.cookies)
        self.assertEqual(self.client.get("/api/v1/me").status_code, 200)

        csrf = self.client.cookies.get("tme3_csrf")
        profile = self.client.put(
            "/api/v1/auth/browser/profile",
            headers={"X-CSRF-Token": csrf},
            json={"profile": "archive"},
        )
        self.assertEqual(profile.status_code, 200)
        self.assertEqual(profile.json()["actor"]["profile"], "archive")
        self.assertEqual(
            self.client.post("/api/v1/auth/browser/refresh").status_code, 403
        )
        refreshed = self.client.post(
            "/api/v1/auth/browser/refresh", headers={"X-CSRF-Token": csrf}
        )
        self.assertEqual(refreshed.status_code, 200)
        logged_out = self.client.post(
            "/api/v1/auth/browser/logout", headers={"X-CSRF-Token": self.client.cookies.get("tme3_csrf")}
        )
        self.assertEqual(logged_out.status_code, 200)
        self.assertEqual(self.client.get("/api/v1/me").status_code, 401)

    def test_browser_remember_me_persists_cookie_and_session_until_logout(self):
        challenge = self.client.post(
            "/api/v1/auth/browser/challenge", json={"remember_me": True}
        )
        self.assertEqual(challenge.status_code, 200)
        body = challenge.json()
        stored_challenge = self.auth_repository.challenge_by_id(body["challenge_id"])
        self.assertEqual(stored_challenge["remember_me"], 1)
        code = body["verification_uri"].split("login_", 1)[1]
        approved = self.client.post(
            f"/internal/v1/auth/telegram/challenges/{code}/approve",
            headers={"Authorization": "Bearer frontend"},
            json={"telegram_user_id": 42},
        )
        self.assertEqual(approved.status_code, 200)

        session = self.client.get("/api/v1/auth/browser/challenge")
        self.assertEqual(session.status_code, 200)
        self.assertTrue(session.json()["authenticated"])
        refresh_cookie = next(
            value for value in session.headers.get_list("set-cookie")
            if value.startswith("tme3_refresh=")
        )
        self.assertIn("Max-Age=2147483647", refresh_cookie)
        self.assertNotIn("refresh_token", session.text)

        claims = self.auth.decode_access(self.client.cookies.get("tme3_access"))
        with self.auth_repository._db() as db:
            db.execute(
                "UPDATE auth_sessions SET expires_at = ? WHERE id = ?",
                ("2000-01-01T00:00:00+00:00", claims["sid"]),
            )
        csrf = self.client.cookies.get("tme3_csrf")
        refreshed = self.client.post(
            "/api/v1/auth/browser/refresh", headers={"X-CSRF-Token": csrf}
        )
        self.assertEqual(refreshed.status_code, 200)
        self.assertTrue(any(
            value.startswith("tme3_refresh=") and "Max-Age=2147483647" in value
            for value in refreshed.headers.get_list("set-cookie")
        ))

        csrf = self.client.cookies.get("tme3_csrf")
        logged_out = self.client.post(
            "/api/v1/auth/browser/logout", headers={"X-CSRF-Token": csrf}
        )
        self.assertEqual(logged_out.status_code, 200)
        self.assertTrue(logged_out.json()["revoked"])
        self.assertEqual(self.client.get("/api/v1/me").status_code, 401)

    def test_submit_job_and_worker_events_are_json_only(self):
        headers = self.login()
        response = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={
                "url": "https://t.me/c/123/4",
                "use_url_message_id": True,
            },
        )
        self.assertEqual(response.status_code, 200)
        job = response.json()
        command = self.dispatcher.commands[0][1]
        self.assertEqual(command["job_id"], job["id"])
        self.assertFalse(
            {"chat_id", "message_id", "panel_view_token"} & set(command)
        )

        stale = self.client.post(
            f"/internal/v1/jobs/{job['id']}/events",
            headers={"Authorization": "Bearer internal"},
            json={
                "sequence": 1,
                "status": "running",
                "event_type": "stale_worker_event",
            },
        )
        self.assertEqual(stale.status_code, 200)
        self.assertFalse(stale.json()["accepted"])

        running = self.client.post(
            f"/internal/v1/jobs/{job['id']}/events",
            headers={"Authorization": "Bearer internal"},
            json={
                "sequence": 2,
                "status": "running",
                "event_type": "progress",
                "progress": {"current": 1, "total": 2},
            },
        )
        self.assertEqual(running.status_code, 200)
        transient = self.client.post(
            f"/internal/v1/jobs/{job['id']}/events",
            headers={"Authorization": "Bearer internal"},
            json={
                "sequence": 3,
                "status": "running",
                "event_type": "progress.snapshot",
                "transient": True,
                "progress": {
                    "phase": "exporting",
                    "item": {"percent": 50},
                },
            },
        )
        self.assertEqual(transient.status_code, 200)
        self.assertEqual(
            transient.json()["job"]["progress"]["item"]["percent"], 50
        )
        log_snapshot = self.client.get(
            f"/api/v1/jobs/{job['id']}/log-snapshot",
            headers=headers,
        )
        self.assertEqual(log_snapshot.status_code, 200)
        self.assertEqual(log_snapshot.json()["source"], "worker")
        self.assertEqual(log_snapshot.json()["log"]["line_count"], 1)
        self.assertEqual(log_snapshot.json()["log"]["order"], "newest_first")
        completed = self.client.post(
            f"/internal/v1/jobs/{job['id']}/events",
            headers={"Authorization": "Bearer internal"},
            json={
                "sequence": 4,
                "status": "succeeded",
                "event_type": "completed",
                "result": {"ok": True},
            },
        )
        self.assertEqual(completed.status_code, 200)
        fetched = self.client.get(
            f"/api/v1/jobs/{job['id']}", headers=headers
        ).json()
        self.assertEqual(fetched["status"], "succeeded")
        self.assertEqual(fetched["result"], {"ok": True})
        events = self.client.get(
            f"/api/v1/jobs/{job['id']}/events", headers=headers
        ).json()["items"]
        self.assertNotIn("progress.snapshot", [event["event_type"] for event in events])

    def test_export_chat_ref_is_normalized_to_tdl_peer_selector(self):
        headers = self.login()
        for raw, expected in (
            ("@IYear", "iyear"),
            ("iyear", "iyear"),
            ("123456789", "123456789"),
            ("https://t.me/IYear", "iyear"),
            ("+1 123456789", "+1123456789"),
        ):
            with self.subTest(raw=raw):
                response = self.client.post(
                    "/api/v1/exports",
                    headers=headers,
                    json={"chat_ref": raw},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["payload"]["chat_ref"], expected)

        invalid = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={"chat_ref": "https://example.com/IYear"},
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["error"]["code"], "INVALID_CHAT_REF")

    def test_telegram_job_notification_is_service_authenticated_and_idempotent(self):
        headers = self.login()
        created = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={"url": "https://t.me/c/1/2", "use_url_message_id": True},
        )
        self.assertEqual(created.status_code, 200)
        job_id = created.json()["id"]
        service_headers = {"Authorization": "Bearer frontend"}
        first = self.client.post(
            f"/internal/v1/jobs/{job_id}/telegram-notifications",
            headers=service_headers,
            json={"telegram_user_id": 42, "telegram_chat_id": 42},
        )
        duplicate = self.client.post(
            f"/internal/v1/jobs/{job_id}/telegram-notifications",
            headers=service_headers,
            json={"telegram_user_id": 42, "telegram_chat_id": 42},
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(
            first.json()["notification"]["id"], duplicate.json()["notification"]["id"]
        )
        pending = self.client.get(
            "/internal/v1/telegram-notifications/pending",
            headers=service_headers,
        )
        self.assertEqual(len(pending.json()["items"]), 1)
        notification_id = first.json()["notification"]["id"]
        updated = self.client.patch(
            f"/internal/v1/telegram-notifications/{notification_id}",
            headers=service_headers,
            json={
                "message_id": 999,
                "status": "terminal",
                "terminal_notified_at": "2026-01-01T00:00:00+00:00",
            },
        )
        self.assertEqual(updated.status_code, 200)
        pending_again = self.client.get(
            "/internal/v1/telegram-notifications/pending",
            headers=service_headers,
        )
        self.assertEqual(pending_again.json()["items"], [])

    def test_error_envelope_is_stable(self):
        response = self.client.get("/api/v1/me")
        self.assertEqual(response.status_code, 401)
        payload = response.json()["error"]
        self.assertEqual(payload["code"], "TOKEN_REQUIRED")
        self.assertTrue(payload["request_id"])

    def test_activity_journal_omits_unlinked_request_noise(self):
        async def echo_body(body: dict):
            return {"echo": body}

        def fail_with_private_detail():
            raise DomainError(
                "ACTIVITY_TEST_FAILURE", "Detail internal yang tidak dicatat.", status_code=503
            )

        self.app.add_api_route(
            "/api/v1/test/activity-echo", echo_body, methods=["POST"], include_in_schema=False
        )
        self.app.add_api_route(
            "/api/v1/test/activity-fail", fail_with_private_detail, methods=["GET"], include_in_schema=False
        )
        headers = self.login()
        sentinels = [
            "ACTIVITY_BODY_SENTINEL",
            "ACTIVITY_HEADER_SENTINEL",
            "ACTIVITY_COOKIE_SENTINEL",
            "ACTIVITY_QUERY_SENTINEL",
            "ACTIVITY_REQUEST_ID_SENTINEL",
        ]
        self.client.cookies.set("sensitive-cookie", "ACTIVITY_COOKIE_SENTINEL")
        echoed = self.client.post(
            "/api/v1/test/activity-echo?unused=ACTIVITY_QUERY_SENTINEL",
            headers={
                **headers,
                "X-Sensitive": "ACTIVITY_HEADER_SENTINEL",
                "X-Request-ID": "ACTIVITY_REQUEST_ID_SENTINEL",
            },
            json={"value": "ACTIVITY_BODY_SENTINEL"},
        )
        self.assertEqual(echoed.status_code, 200)
        self.assertEqual(echoed.json()["echo"]["value"], sentinels[0])

        success = self.client.get("/api/v1/workers", headers=headers)
        denied = self.client.get("/api/v1/me")
        invalid = self.client.get(
            "/api/v1/diagnostics/tts/logs?limit=not-an-integer", headers=headers
        )
        try:
            failed = self.client.get("/api/v1/test/activity-fail", headers=headers)
        except BaseException:
            failed = None
        health = self.client.get("/healthz")
        internal = self.client.get(
            "/internal/v1/capabilities",
            headers={"Authorization": "Bearer internal"},
        )
        self.assertEqual(success.status_code, 200)
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(invalid.status_code, 422)
        self.assertIsNotNone(failed)
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(health.status_code, 200)
        self.assertNotIn(internal.status_code, {500})

        response = self.client.get("/api/v1/activity?limit=200", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        entries = response.json()["items"]
        self.assertEqual(entries, [])
        self.assertEqual(response.json()["retention_days"], 90)
        self.assertFalse(any("/internal/v1/" in item["route"] for item in entries))
        self.assertFalse(any(item["route"] == "/healthz" for item in entries))
        for item in entries:
            self.assertNotIn("body", item)
            self.assertNotIn("response", item)
            self.assertNotIn("headers", item)
            self.assertNotIn("cookies", item)

        page = self.client.get("/api/v1/activity?limit=1&method=POST", headers=headers)
        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.json()["next_cursor"])
        filtered = self.client.get(
            "/api/v1/activity?method=GET&status_code=401&route=%2Fapi%2Fv1%2Fme",
            headers=headers,
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()["items"], [])

        with sqlite3.connect(self.activity_journal.path) as db:
            stored = repr(db.execute("SELECT * FROM api_activity").fetchall())
        activity_response = self.client.get("/api/v1/activity?limit=200", headers=headers)
        journal_payload = activity_response.text + stored
        for sentinel in sentinels:
            self.assertNotIn(sentinel, journal_payload)

    def test_cancelled_activity_journal_write_releases_compaction_lease(self):
        service = DatabaseCompactionService(self.jobs, min_free_bytes=1)
        self.context.database_compaction_service = service
        job_id = str(uuid.uuid4())

        async def linked_request(request: Request):
            request.state.activity_jobs = [{
                "job_id": job_id, "profile": "default", "worker": "remote-1"
            }]
            return {"accepted": True}

        self.app.add_api_route(
            "/api/v1/test/cancelled-audit",
            linked_request,
            methods=["POST"],
            include_in_schema=False,
        )

        async def cancel_audit_write(*_args, **_kwargs):
            raise asyncio.CancelledError()

        with patch("tme3bot.api.backend.run_in_threadpool", new=cancel_audit_write):
            try:
                self.client.post("/api/v1/test/cancelled-audit", headers=self.login())
            except BaseException:
                pass

        self.assertEqual(service.status()["active_database_activities"], 0)

    def test_utility_settings_explain_allowed_values_without_exposing_password(self):
        headers = self.login()
        settings = self.client.get("/api/v1/utility/settings", headers=headers)
        self.assertEqual(settings.status_code, 200)
        self.assertNotIn("compress_password", settings.json())
        self.assertTrue(settings.json()["compress_password_configured"])
        self.assertEqual(settings.json()["rclone_destination"], "googledrive:backup")

        metadata = self.client.get("/api/v1/utility/settings/meta", headers=headers)
        self.assertEqual(metadata.status_code, 200)
        move = next(item for item in metadata.json()["items"] if item["key"] == "move_size")
        self.assertIn("500m", move["examples"])

        invalid = self.client.put(
            "/api/v1/utility/settings/compress_size",
            headers=headers,
            json={"value": "4"},
        )
        self.assertEqual(invalid.status_code, 400)

    def test_quick_export_dispatches_without_saved_storage_proof_and_redacts_settings(self):
        headers = self.login()
        self.dispatcher.storage_available = False
        created = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={
                "url": "https://t.me/c/1/2", "quick_mode": True,
                "quick_rclone_path": "reports/november",
                "quick_rclone_create": True,
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        job = self.client.get(f"/api/v1/jobs/{created.json()['id']}", headers=headers).json()
        self.assertEqual(job["payload"]["quick_mode"], True)
        self.assertEqual(job["payload"]["quick_rclone_path"], "reports/november")
        self.assertTrue(job["payload"]["quick_rclone_create"])
        self.assertEqual(job["payload"]["quick_settings"]["compress_password"], "***")
        self.assertEqual(
            job["payload"]["quick_settings"]["rclone_destination"],
            "googledrive:backup",
        )
        command = self.dispatcher.commands[-1][1]
        self.assertEqual(command["payload"]["quick_rclone_path"], "reports/november")
        self.assertTrue(command["payload"]["quick_rclone_create"])
        self.assertNotEqual(command["payload"]["quick_settings"]["compress_password"], "***")
        self.assertTrue(command["payload"]["quick_settings"]["compress_password"])
        self.assertEqual(self.context.utility_settings.get()["rclone_destination"], "googledrive:backup")

        invalid = self.client.post(
            "/api/v1/exports", headers=headers,
            json={"url": "https://t.me/c/1/2", "quick_mode": True,
                  "quick_rclone_path": "../escape"},
        )
        self.assertEqual(invalid.status_code, 422)
        rejected_non_quick = self.client.post(
            "/api/v1/exports", headers=headers,
            json={"url": "https://t.me/c/1/2", "quick_rclone_path": "reports"},
        )
        self.assertEqual(rejected_non_quick.status_code, 422)

    def test_storage_upload_selects_exactly_one_rclone_destination(self):
        headers = self.login()
        self.control.runtime_readiness_gate = RuntimeReadinessGate(self.runtime_readiness_store)
        self.runtime_readiness_store.apply_export_scan(
            checked_at="2026-10-29T00:00:00Z",
            workers=[{"worker": "local", "status": "success"}], profiles={"local": []},
        )
        self.runtime_readiness_store.upsert_cell(
            worker="local", profile=None, runtime="rclone_storage", ready=True,
            fingerprint="f" * 64,
            destination_fingerprint=hashlib.sha256(b"googledrive:backup").hexdigest(),
            checked_at="2026-10-29T00:00:00Z",
        )
        created = self.client.post(
            "/api/v1/storage/uploads",
            headers=headers,
            json={
                "folder_path": "/workspace/biasa",
                "worker": "local",
                "provider": "rclone",
                "rclone_path": r"archive:2026\backup",
                "transfer_mode": "copy",
            },
        )
        self.assertEqual(created.status_code, 200)
        command = self.dispatcher.commands[-1][1]
        self.assertEqual(command["payload"]["provider"], "rclone")
        self.assertEqual(command["payload"]["rclone_path"], r"archive:2026\backup")
        self.assertEqual(
            command["payload"]["rclone_destination"], "googledrive:backup"
        )
        self.assertNotIn("rclone_upload", command["payload"])

    def test_telegram_storage_download_ignores_readiness_but_requires_public_domain_for_links(self):
        headers = self.login()
        now = "2026-10-31T00:00:00Z"
        self.local_profile_catalog.replace_scan(
            checked_at=now,
            workers=[{"name": "local", "status": "success", "checked_at": now}],
            inventories=[{
                "worker": "local", "checked_at": now,
                "items": [{"name": "default", "ready": True}],
            }],
        )
        item = self.catalog.insert_item(
            upload_id="download-api-item",
            owner_user_id=42,
            owner_profile="default",
            channel_id=-100123,
            channel_message_id=9007,
            original_name="report.pdf",
            display_name="report.pdf",
            folder="Reports",
            keywords="",
            caption="Storage file",
            file_size=128,
            mime_type="application/pdf",
            sha256="",
        )
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            self.runtime_readiness_store
        )
        self.runtime_readiness_store.apply_export_scan(
            checked_at=now,
            workers=[{"worker": "local", "status": "success"}],
            profiles={"local": []},
        )
        body = {
            "provider": "telegram",
            "worker": "local",
            "profile": "default",
            "item_ids": [item.id],
            "destination_path": "/workspace/destination",
        }

        created_without_scan = self.client.post(
            "/api/v1/storage/downloads", headers=headers, json=body,
        )
        self.assertEqual(created_without_scan.status_code, 200, created_without_scan.text)
        command_without_scan = self.dispatcher.commands[-1][1]
        self.assertEqual(command_without_scan["kind"], "storage_download")
        self.assertEqual(command_without_scan["payload"]["files"][0]["channel_message_id"], 9007)
        first_job_id = created_without_scan.json()["id"]
        next_sequence = max(
            (event.sequence for event in self.jobs.events(first_job_id)), default=0
        ) + 1
        self.control.append_worker_event(JobEvent(
            job_id=first_job_id,
            sequence=next_sequence,
            status=JobStatus.RUNNING,
            event_type="started",
        ))
        self.control.append_worker_event(JobEvent(
            job_id=first_job_id,
            sequence=next_sequence + 1,
            status=JobStatus.SUCCEEDED,
            event_type="storage.download_completed",
        ))

        self.runtime_readiness_store.upsert_cell(
            worker="local", profile="default", runtime="download", ready=True,
            fingerprint="d" * 64, checked_at=now,
        )
        missing_domain = self.client.post(
            "/api/v1/storage/downloads",
            headers=headers,
            json={**body, "publish_public_links": True},
        )
        self.assertEqual(missing_domain.status_code, 409)
        self.assertEqual(
            missing_domain.json()["error"]["code"],
            "PUBLIC_DOWNLOAD_ORIGIN_UNAVAILABLE",
        )

        self.workers.values["local"]["public_url"] = "https://worker.example.test/"
        created = self.client.post(
            "/api/v1/storage/downloads",
            headers=headers,
            json={**body, "publish_public_links": True},
        )
        self.assertEqual(created.status_code, 200, created.text)
        command = self.dispatcher.commands[-1][1]
        self.assertEqual(command["kind"], "storage_download")
        self.assertEqual(command["profile"], "default")
        self.assertEqual(command["worker"], "local")
        self.assertEqual(command["payload"]["tdl_access_target"], "123")
        self.assertEqual(command["payload"]["public_base_url"], "https://worker.example.test")
        self.assertEqual(command["payload"]["files"][0]["channel_message_id"], 9007)
        public_job = self.client.get(
            f"/api/v1/jobs/{created.json()['id']}", headers=headers,
        ).json()
        self.assertEqual(public_job["payload"]["selection_count"], 1)
        self.assertNotIn("public_base_url", public_job["payload"])
        self.assertNotIn("channel_message_id", str(public_job["payload"]))

    def test_rclone_storage_download_ignores_readiness_snapshot_and_telegram_profile(self):
        headers = self.login()
        destination = "drive:archive"
        self.control.utility_settings = self.context.utility_settings
        self.context.utility_settings.set("rclone_destination", destination)
        self.control.runtime_readiness_gate = RuntimeReadinessGate(
            self.runtime_readiness_store
        )

        created = self.client.post(
            "/api/v1/storage/downloads",
            headers=headers,
            json={
                "provider": "rclone",
                "worker": "local",
                "rclone_sources": [{"path": "archive/2026", "is_dir": True}],
                "destination_path": "/workspace/destination",
            },
        )

        self.assertEqual(created.status_code, 200, created.text)
        command = self.dispatcher.commands[-1][1]
        self.assertEqual(command["kind"], "storage_download")
        self.assertEqual(command["payload"]["provider"], "rclone")
        self.assertEqual(command["payload"]["rclone_destination"], destination)
        self.assertEqual(command["payload"]["rclone_sources"], [{"path": "archive/2026", "is_dir": True}])
        self.assertNotIn("tdl_access_target", command["payload"])

    def test_public_download_link_list_and_revoke_are_worker_scoped_and_confirmed(self):
        headers = self.login()
        self.workers.values["local"]["enabled"] = False
        self.dispatcher.public_download_links_result = {"items": [{
            "id": "7d844860-0de4-4ef2-9f20-503b43cd9942",
            "token": "a" * 43,
            "relative_path": "archive/share.zip",
            "file_name": "share.zip",
            "public_base_url": "https://worker.example.test",
            "job_id": "download-job",
            "provider": "rclone",
            "created_at": "2026-10-31T00:00:00Z",
        }, {
            "id": "bad-token",
            "token": "not-a-valid-public-token",
            "file_name": "ignored.zip",
            "public_base_url": "https://worker.example.test",
            "job_id": "download-job",
            "provider": "rclone",
            "created_at": "2026-10-31T00:00:00Z",
        }]}

        listed = self.client.get(
            "/api/v1/storage/download-links?worker=local", headers=headers,
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(
            listed.json()["items"][0]["url"],
            "https://worker.example.test/public/download/" + "a" * 43,
        )
        self.assertEqual(len(listed.json()["items"]), 1)
        self.assertEqual(listed.json()["items"][0]["relative_path"], "archive/share.zip")
        link_id = self.dispatcher.public_download_links_result["items"][0]["id"]
        unconfirmed = self.client.post(
            f"/api/v1/storage/download-links/{link_id}/revoke?worker=local",
            headers=headers,
            json={"confirmed": False},
        )
        self.assertEqual(unconfirmed.status_code, 422)
        self.assertEqual(self.dispatcher.public_download_link_revocations, [])
        revoked = self.client.post(
            f"/api/v1/storage/download-links/{link_id}/revoke?worker=local",
            headers=headers,
            json={"confirmed": True},
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(revoked.json()["cleanup_status"], "deleted")
        self.assertEqual(self.dispatcher.public_download_link_revocations, [("local", link_id)])

    def test_rclone_storage_upload_ignores_missing_readiness_snapshot(self):
        headers = self.login()
        self.control.runtime_readiness_gate = RuntimeReadinessGate(self.runtime_readiness_store)
        self.dispatcher.storage_fingerprint_overrides["default"] = ""
        submitted = self.client.post(
            "/api/v1/storage/uploads", headers=headers,
            json={"folder_path": "/workspace/biasa", "worker": "local",
                  "provider": "rclone", "rclone_path": "archive"},
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(self.dispatcher.commands[-1][1]["payload"]["provider"], "rclone")

    def test_rclone_storage_admission_does_not_require_profile_worker_assignment(self):
        verify_profile_worker = Mock(side_effect=AssertionError("unexpected TDL profile gate"))
        self.control.assert_profile_worker_verified = verify_profile_worker
        self.control._assert_profile_admission(
            "storage_upload", "default", "local", {"provider": "rclone"}
        )
        verify_profile_worker.assert_not_called()

    def test_storage_move_requires_explicit_confirmation(self):
        headers = self.login()
        response = self.client.post(
            "/api/v1/storage/uploads", headers=headers,
            json={"folder_path": "/workspace/biasa", "worker": "local",
                  "provider": "telegram", "transfer_mode": "move"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "STORAGE_MOVE_CONFIRMATION_REQUIRED")

    def test_rclone_browser_runs_without_matching_readiness_root(self):
        headers = self.login()
        self.context.utility_settings.set("rclone_destination", "remote:archive")
        self.control.runtime_readiness_gate = RuntimeReadinessGate(self.runtime_readiness_store)
        unscanned = self.client.get(
            "/api/v1/storage/rclone/browser?worker=local&path=docs", headers=headers,
        )
        self.assertEqual(unscanned.status_code, 200, unscanned.text)
        self.assertEqual(self.dispatcher.rclone_browse_calls[0][0:2], ("local", "remote:archive"))
        self.runtime_readiness_store.apply_export_scan(
            checked_at="2026-10-29T00:00:00Z",
            workers=[{"worker": "local", "status": "success"}], profiles={"local": []},
        )
        self.runtime_readiness_store.upsert_cell(
            worker="local", profile=None, runtime="rclone_storage", ready=True,
            fingerprint="a" * 64,
            destination_fingerprint=hashlib.sha256(b"remote:archive").hexdigest(),
            checked_at="2026-10-29T00:00:00Z",
        )
        response = self.client.get(
            "/api/v1/storage/rclone/browser?worker=local&path=docs&limit=25&offset=50",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.dispatcher.rclone_browse_calls[1][0:2], ("local", "remote:archive"))
        self.assertEqual(self.dispatcher.rclone_browse_calls[1][2]["path"], "docs")
        self.assertEqual(self.dispatcher.rclone_browse_calls[1][2]["offset"], 50)
        special_name = self.client.get(
            "/api/v1/storage/rclone/browser?worker=local&path=colon%3Asegment%5Cpart",
            headers=headers,
        )
        self.assertEqual(special_name.status_code, 200, special_name.text)
        self.assertEqual(
            self.dispatcher.rclone_browse_calls[2][2]["path"],
            r"colon:segment\part",
        )
        traversal = self.client.get(
            "/api/v1/storage/rclone/browser?worker=local&path=..%2Foutside", headers=headers,
        )
        self.assertEqual(traversal.status_code, 422)
        absolute = self.client.get(
            "/api/v1/storage/rclone/browser?worker=local&path=%2Foutside", headers=headers,
        )
        self.assertEqual(absolute.status_code, 422)
        self.assertEqual(len(self.dispatcher.rclone_browse_calls), 3)

    def test_rclone_folder_summary_uses_saved_worker_readiness_and_one_dispatch(self):
        headers = self.login()
        self.context.utility_settings.set("rclone_destination", "remote:archive")
        self.control.runtime_readiness_gate = RuntimeReadinessGate(self.runtime_readiness_store)
        self.runtime_readiness_store.apply_export_scan(
            checked_at="2026-10-29T00:00:00Z",
            workers=[{"worker": "local", "status": "success"}], profiles={"local": []},
        )
        self.runtime_readiness_store.upsert_cell(
            worker="local", profile=None, runtime="rclone_storage", ready=True,
            fingerprint="a" * 64,
            destination_fingerprint=hashlib.sha256(b"remote:archive").hexdigest(),
            checked_at="2026-10-29T00:00:00Z",
        )
        response = self.client.get(
            "/api/v1/storage/rclone/folder-summaries?worker=local&path=docs",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.dispatcher.rclone_summary_calls, [("local", "remote:archive", "docs")])
        invalid = self.client.get(
            "/api/v1/storage/rclone/folder-summaries?worker=local&path=..%2Foutside",
            headers=headers,
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(len(self.dispatcher.rclone_summary_calls), 1)

    def test_rclone_create_folder_and_rename_dispatch_inside_configured_root(self):
        headers = self.login()
        self.context.utility_settings.set("rclone_destination", "remote:archive")
        self.control.runtime_readiness_gate = RuntimeReadinessGate(self.runtime_readiness_store)
        created = self.client.post(
            "/api/v1/storage/rclone/actions",
            headers=headers,
            json={"worker":"local","action":"create_folder","path":"docs","name":r"2026:Q1\raw"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["path"], r"docs/2026:Q1\raw")
        renamed = self.client.post(
            "/api/v1/storage/rclone/actions",
            headers=headers,
            json={"worker":"local","action":"rename","path":"docs/report.txt","name":"report-old.txt"},
        )
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual(
            self.dispatcher.rclone_mutation_calls,
            [
                ("local","remote:archive","create_folder","docs",r"2026:Q1\raw"),
                ("local","remote:archive","rename","docs/report.txt","report-old.txt"),
            ],
        )
        self.assertEqual(self.runtime_readiness_store.cell("local", None, "rclone_storage")["status"], "ready")
        traversal = self.client.post(
            "/api/v1/storage/rclone/actions",
            headers=headers,
            json={"worker":"local","action":"rename","path":"../outside","name":"renamed"},
        )
        self.assertEqual(traversal.status_code, 422)
        self.assertEqual(len(self.dispatcher.rclone_mutation_calls), 2)

    def test_rclone_manage_jobs_are_worker_scoped_and_root_bounded(self):
        headers = self.login()
        self.context.utility_settings.set("rclone_destination", "remote:archive")
        trash = self.client.get(
            "/api/v1/storage/rclone/trash?worker=local&limit=25&offset=50",
            headers=headers,
        )
        self.assertEqual(trash.status_code, 200, trash.text)
        self.assertEqual(self.dispatcher.rclone_trash_calls, [("local", "remote:archive", 25, 50)])

        created = self.client.post(
            "/api/v1/storage/rclone/jobs",
            headers=headers,
            json={
                "worker": "local", "action": "move",
                "sources": [{"path": "docs/report.zip", "is_dir": False}],
                "destination_path": "archive/2026",
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        command = self.dispatcher.commands[-1][1]
        self.assertEqual(command["kind"], "storage_rclone_manage")
        self.assertEqual(command["worker"], "local")
        self.assertEqual(command["payload"]["rclone_destination"], "remote:archive")
        self.assertEqual(command["payload"]["sources"], [{"path": "docs/report.zip", "is_dir": False}])

        unconfirmed_purge = self.client.post(
            "/api/v1/storage/rclone/jobs",
            headers=headers,
            json={
                "worker": "local", "action": "purge",
                "sources": [{"path": "docs/report.zip", "is_dir": False}],
            },
        )
        self.assertEqual(unconfirmed_purge.status_code, 422)
        self.assertEqual(
            unconfirmed_purge.json()["error"]["code"],
            "RCLONE_PURGE_CONFIRMATION_REQUIRED",
        )

    def test_rclone_remotes_listing_and_remote_override_across_storage_endpoints(self):
        headers = self.login()
        self.context.utility_settings.set("rclone_destination", "googledrive:backup")

        remotes = self.client.get("/api/v1/storage/rclone/remotes?worker=local", headers=headers)
        self.assertEqual(remotes.status_code, 200, remotes.text)
        body = remotes.json()
        self.assertEqual(body["worker"], "local")
        self.assertEqual(body["default_remote"], "googledrive")
        self.assertEqual(
            body["items"],
            [
                {"name": "googledrive", "type": "drive"},
                {"name": "pikpak", "type": "webdav"},
                {"name": "drive", "type": "drive"},
            ],
        )

        browse = self.client.get(
            "/api/v1/storage/rclone/browser?worker=local&remote=pikpak&path=movies",
            headers=headers,
        )
        self.assertEqual(browse.status_code, 200, browse.text)
        self.assertEqual(self.dispatcher.rclone_browse_calls[-1][0:2], ("local", "pikpak:"))

        summary = self.client.get(
            "/api/v1/storage/rclone/folder-summaries?worker=local&remote=pikpak&path=movies",
            headers=headers,
        )
        self.assertEqual(summary.status_code, 200, summary.text)
        self.assertEqual(self.dispatcher.rclone_summary_calls[-1], ("local", "pikpak:", "movies"))

        action = self.client.post(
            "/api/v1/storage/rclone/actions",
            headers=headers,
            json={"worker": "local", "remote": "pikpak", "action": "create_folder", "path": "", "name": "clips"},
        )
        self.assertEqual(action.status_code, 200, action.text)
        self.assertEqual(self.dispatcher.rclone_mutation_calls[-1][0:2], ("local", "pikpak:"))

        trash = self.client.get(
            "/api/v1/storage/rclone/trash?worker=local&remote=googledrive",
            headers=headers,
        )
        self.assertEqual(trash.status_code, 200, trash.text)
        self.assertEqual(self.dispatcher.rclone_trash_calls[-1][0:2], ("local", "googledrive:"))

        manage = self.client.post(
            "/api/v1/storage/rclone/jobs",
            headers=headers,
            json={
                "worker": "local",
                "remote": "pikpak",
                "action": "copy",
                "sources": [{"path": "movies/a.mp4", "is_dir": False}],
                "destination_path": "clips",
            },
        )
        self.assertEqual(manage.status_code, 200, manage.text)
        self.assertEqual(self.dispatcher.commands[-1][1]["payload"]["rclone_destination"], "pikpak:")

        upload = self.client.post(
            "/api/v1/storage/uploads",
            headers=headers,
            json={
                "folder_path": "/workspace/biasa",
                "worker": "local",
                "provider": "rclone",
                "rclone_remote": "drive",
                "rclone_path": "inbox",
            },
        )
        self.assertEqual(upload.status_code, 200, upload.text)
        upload_payload = self.jobs.command_payload(upload.json()["id"])
        self.assertEqual(upload_payload["rclone_destination"], "drive:")

        download = self.client.post(
            "/api/v1/storage/downloads",
            headers=headers,
            json={
                "provider": "rclone",
                "worker": "local",
                "rclone_remote": "pikpak",
                "rclone_sources": [{"path": "movies/a.mp4", "is_dir": False}],
                "destination_path": "/workspace/downloads",
            },
        )
        self.assertEqual(download.status_code, 200, download.text)
        download_payload = self.jobs.command_payload(download.json()["id"])
        self.assertEqual(download_payload["rclone_destination"], "pikpak:")

        invalid = self.client.get(
            "/api/v1/storage/rclone/browser?worker=local&remote=../bad",
            headers=headers,
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(len(self.dispatcher.commands), 1)

        confirmed_purge = self.client.post(
            "/api/v1/storage/rclone/jobs",
            headers=headers,
            json={
                "worker": "local", "action": "purge", "confirmed": True,
                "trashed": True,
                "sources": [{"path": "docs/report.zip", "is_dir": False, "id": "file-1"}],
            },
        )
        self.assertEqual(confirmed_purge.status_code, 200, confirmed_purge.text)
        purge_job_id = confirmed_purge.json()["id"]
        purge_payload = self.jobs.command_payload(purge_job_id)
        self.assertTrue(purge_payload["trashed"])
        self.assertEqual(purge_payload["sources"], [
            {"path": "docs/report.zip", "is_dir": False, "id": "file-1"},
        ])

        invalid = self.client.post(
            "/api/v1/storage/rclone/jobs",
            headers=headers,
            json={
                "worker": "local", "action": "copy",
                "sources": [{"path": "../outside", "is_dir": True}],
                "destination_path": "archive",
            },
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(len(self.dispatcher.commands), 1)

    def test_storage_reconciliation_endpoint_uses_original_private_destination(self):
        headers = self.login()
        created_at = datetime.now(timezone.utc) - timedelta(minutes=3)
        source = Job(
            id="api-storage-reconcile-source",
            kind="storage_upload",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={"folder_path": "/workspace/biasa"},
            result={"value": {"items": [
                {
                    "path": "ambiguous.txt", "name": "ambiguous.txt",
                    "status": "needs_reconciliation", "attempt": 1,
                    "profile": "default", "retryable": False,
                }
            ]}},
            created_at=created_at,
        )
        fingerprints = self.dispatcher.capabilities("local")["storage_upload_fingerprints"]
        private_values = {
            "tdl_storage_chat_ref": self.context.runtime_settings_store.encrypt_job_secret(
                source.id, "tdl_storage_chat_ref", "-1009876543210"
            ),
            "tdl_sender_session_fingerprints": self.context.runtime_settings_store.encrypt_job_secret(
                source.id,
                "tdl_sender_session_fingerprints",
                json.dumps({"default": fingerprints["default"]}),
            ),
        }
        self.jobs.create_with_private_values(source, private_values)

        response = self.client.post(
            f"/api/v1/jobs/{source.id}/reconcile?item_index=0",
            headers=headers,
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["kind"], "storage_reconcile")
        self.assertEqual(response.json()["payload"], {
            "source_job_id": source.id,
            "item_index": 0,
        })
        self.assertNotIn("-1009876543210", response.text)
        command = self.dispatcher.commands[-1][1]
        self.assertEqual(command["payload"]["_storage_reconcile_items"], [{
            "index": 0,
            "path": "ambiguous.txt",
            "name": "ambiguous.txt",
            "profile": "default",
        }])
        self.assertEqual(command["payload"]["tdl_access_target"], "-1009876543210")
        self.assertEqual(command["payload"]["start_timestamp"], int(created_at.timestamp()))

    def test_terminate_all_active_jobs_endpoint_reports_unconfirmed_worker(self):
        headers = self.login()
        created = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={"url": "https://t.me/c/123/4", "use_url_message_id": True},
        )
        self.assertEqual(created.status_code, 200)
        self.dispatcher.cancel = lambda worker, job_id: False

        terminated = self.client.post(
            "/api/v1/jobs/terminate-active", headers=headers
        )

        self.assertEqual(terminated.status_code, 200)
        self.assertEqual(terminated.json()["not_confirmed"], 1)
        self.assertEqual(terminated.json()["cancel_requested"], 0)
        self.assertEqual(
            self.client.get(f"/api/v1/jobs/{created.json()['id']}", headers=headers).json()["status"],
            "dispatched",
        )

    def test_jobs_metrics_summary_and_terminate_default_to_global_across_profiles(self):
        headers = self.login()
        j_default = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={"url": "https://t.me/c/123/4", "profile": "default"},
        )
        self.assertEqual(j_default.status_code, 200, j_default.text)
        j_archive = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={"url": "https://t.me/c/456/5", "profile": "archive"},
        )
        self.assertEqual(j_archive.status_code, 200, j_archive.text)
        self.export_catalog.upsert(
            profile="default", worker="local", filename="a.json", artifact_key="a.json", status="pending"
        )
        self.export_catalog.upsert(
            profile="archive", worker="local", filename="b.json", artifact_key="b.json", status="pending"
        )

        jobs_resp = self.client.get("/api/v1/jobs", headers=headers)
        self.assertEqual(jobs_resp.status_code, 200)
        profiles_seen = {item["profile"] for item in jobs_resp.json()["items"]}
        self.assertEqual(profiles_seen, {"default", "archive"})

        metrics_resp = self.client.get("/api/v1/jobs/metrics", headers=headers)
        self.assertEqual(metrics_resp.status_code, 200)
        self.assertEqual(metrics_resp.json()["active_jobs"], 2)

        summary_resp = self.client.get("/api/v1/dashboard/summary", headers=headers)
        self.assertEqual(summary_resp.status_code, 200)
        self.assertEqual(summary_resp.json()["jobs"]["active"], 2)
        self.assertEqual(summary_resp.json()["artifacts"].get("pending"), 2)

        term_resp = self.client.post("/api/v1/jobs/terminate-active", headers=headers)
        self.assertEqual(term_resp.status_code, 200)
        body = term_resp.json()
        self.assertEqual(body["total"], 2)

    def test_quick_manager_filters_terminate_and_retries_without_exposing_password(self):
        headers = self.login()
        self.seed_tdl_access(worker="local", purpose="storage")
        quick = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={"url": "https://t.me/c/123/5", "quick_mode": True},
        ).json()
        quick_id = quick["id"]
        self.control.append_worker_event(
            JobEvent(quick_id, 2, JobStatus.RUNNING, "progress", {"phase": "compressing"})
        )
        self.control.append_worker_event(
            JobEvent(quick_id, 3, JobStatus.FAILED, "failed", error={"message": "compress failed"})
        )
        normal = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={"url": "https://t.me/c/123/4"},
        ).json()

        listed = self.client.get(
            "/api/v1/jobs?scope=global&kind=export&quick_mode=true",
            headers=headers,
        )
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([item["id"] for item in listed.json()["items"]], [quick_id])

        retried = self.client.post(f"/api/v1/jobs/{quick_id}/retry", headers=headers)
        self.assertEqual(retried.status_code, 200)
        retry_id = retried.json()["id"]
        self.assertEqual(retry_id, quick_id)
        active_listed = self.client.get(
            "/api/v1/jobs?scope=global&kind=export&quick_mode=true&status=queued,dispatched,running",
            headers=headers,
        )
        self.assertEqual(active_listed.status_code, 200)
        self.assertEqual([item["id"] for item in active_listed.json()["items"]], [quick_id])
        retry_job = self.client.get(f"/api/v1/jobs/{retry_id}", headers=headers).json()
        self.assertEqual(retry_job["worker"], quick["worker"])
        self.assertNotIn("secret", str(retry_job))
        self.assertEqual(self.jobs.command_payload(retry_id)["quick_retry"]["retry_phase"], "compressing")

        self.dispatcher.cancel = lambda worker, job_id: False
        terminated = self.client.post(
            "/api/v1/jobs/terminate-active?scope=global&kind=export&quick_mode=true",
            headers=headers,
        )
        self.assertEqual(terminated.status_code, 200)
        self.assertEqual(terminated.json()["total"], 1)
        self.assertEqual(
            self.client.get(f"/api/v1/jobs/{normal['id']}", headers=headers).json()["status"],
            "dispatched",
        )

    def test_quick_staging_scan_merges_orphan_and_recovery_creates_job_on_origin_worker(self):
        headers = self.login()
        self.seed_tdl_access(worker="local", purpose="storage")
        self.dispatcher.quick_scan["local"] = {
            "worker": "local",
            "items": [{
                "stage_job_id": "orphan-1",
                "quick_operation_id": "op-1",
                "profile": "default",
                "worker": "local",
                "folder_name": "batch",
                "phase": "downloading",
                "resume_phase": "downloading",
                "json_present": True,
                "expected_media_count": 2,
                "actual_media_count": 1,
                "archive_parts": 0,
                "thumbnail_present": False,
                "tdl_export_present": True,
                "tdl_download_present": True,
                "staging_path": "/workspace/quickmode/orphan-1",
            }],
        }
        scanned = self.client.get("/api/v1/quick-mode/staging", headers=headers)
        self.assertEqual(scanned.status_code, 200)
        self.assertTrue(scanned.json()["items"][0]["orphan"])
        recovered = self.client.post(
            "/api/v1/quick-mode/recover",
            headers=headers,
            json={"worker": "local", "stage_job_id": "orphan-1", "profile": "default"},
        )
        self.assertEqual(recovered.status_code, 200)
        command = self.dispatcher.commands[-1][1]
        self.assertEqual(command["worker"], "local")
        self.assertEqual(command["payload"]["quick_retry"]["stage_job_id"], "orphan-1")
        self.assertNotIn("A1031@bokep@1031A", str(recovered.json()))

    def test_quick_staging_delete_removes_worker_folder_and_keeps_job_history(self):
        headers = self.login()

        deleted = self.client.delete(
            "/api/v1/quick-mode/staging/local/orphan-1",
            headers=headers,
        )

        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json()["stage_job_id"], "orphan-1")
        self.assertTrue(deleted.json()["deleted"])
        self.assertEqual(self.dispatcher.quick_deletions, [("local", "orphan-1")])
        self.assertEqual(self.jobs.list(kind="export", quick_mode=True), [])

    def test_quick_staging_delete_rejects_stage_with_active_backend_job(self):
        headers = self.login()
        self.seed_tdl_access(worker="local", purpose="storage")
        active = self.control.submit_job(
            Actor(42, "default"),
            "export",
            {"url": "https://t.me/c/1/44", "quick_mode": True},
            worker="local",
        )

        deleted = self.client.delete(
            f"/api/v1/quick-mode/staging/local/{active.id}",
            headers=headers,
        )

        self.assertEqual(deleted.status_code, 409)
        self.assertEqual(deleted.json()["error"]["code"], "QUICKMODE_STAGE_BUSY")
        self.assertEqual(self.dispatcher.quick_deletions, [])

    def test_quick_staging_scan_verifies_inactive_uploading_folder(self):
        headers = self.login()
        self.dispatcher.quick_scan["local"] = {
            "worker": "local",
            "items": [{
                "stage_job_id": "uploaded-1",
                "folder_name": "batch",
                "phase": "uploading",
                "archive_parts": 2,
                "thumbnail_present": True,
                "staging_path": "/workspace/quickmode/uploaded-1",
            }],
        }

        response = self.client.get("/api/v1/quick-mode/staging", headers=headers)

        self.assertEqual(response.status_code, 200)
        item = response.json()["items"][0]
        self.assertEqual(item["cleanup_verification"]["status"], "verified")
        self.assertTrue(item["staging_cleaned"])
        self.assertEqual(
            self.dispatcher.quick_verifications,
            [("local", "uploaded-1", "uploading")],
        )

    def test_quick_mode_limit_pause_and_resume_api_preserve_worker_fifo(self):
        headers = self.login()
        self.seed_tdl_access(worker="local", purpose="storage")
        saved = self.client.put(
            "/api/v1/quick-mode/limits/local",
            headers=headers,
            json={"max_concurrent": 1},
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["max_concurrent"], 1)

        first = self.control.submit_job(
            Actor(42, "default"),
            "export",
            {"url": "https://t.me/c/1/41", "quick_mode": True},
        )
        second = self.control.submit_job(
            Actor(42, "default"),
            "export",
            {"url": "https://t.me/c/1/42", "quick_mode": True},
            profile="archive",
        )
        self.assertEqual(first.status.value, "dispatched")
        self.assertEqual(second.status.value, "queued")

        limits = self.client.get("/api/v1/quick-mode/limits", headers=headers)
        self.assertEqual(limits.status_code, 200)
        self.assertEqual(limits.json()["items"][0]["active"], 1)
        self.assertEqual(limits.json()["items"][0]["queued"], 1)

        paused = self.client.post(f"/api/v1/jobs/{second.id}/pause", headers=headers)
        self.assertEqual(paused.status_code, 200)
        self.assertEqual(paused.json()["status"], "paused")
        resumed = self.client.post(f"/api/v1/jobs/{second.id}/resume", headers=headers)
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual(resumed.json()["status"], "queued")

        self.control.append_worker_event(JobEvent(first.id, 2, JobStatus.RUNNING, "started"))
        self.control.append_worker_event(JobEvent(first.id, 3, JobStatus.SUCCEEDED, "completed"))
        self.assertEqual(self.jobs.get(second.id).status, JobStatus.DISPATCHED)

    def test_quick_staging_scan_verifies_inactive_cleanup_folder(self):
        headers = self.login()
        self.dispatcher.quick_scan["local"] = {
            "worker": "local",
            "items": [{
                "stage_job_id": "cleanup-1",
                "folder_name": "batch",
                "phase": "cleanup",
                "archive_parts": 2,
                "thumbnail_present": True,
                "staging_path": "/workspace/quickmode/cleanup-1",
            }],
        }

        response = self.client.get("/api/v1/quick-mode/staging", headers=headers)

        self.assertEqual(response.status_code, 200)
        item = response.json()["items"][0]
        self.assertEqual(item["cleanup_verification"]["status"], "verified")
        self.assertTrue(item["staging_cleaned"])
        self.assertEqual(
            self.dispatcher.quick_verifications,
            [("local", "cleanup-1", "cleanup")],
        )

    def test_quickmode_staging_excludes_backend_jobs_without_physical_folder(self):
        headers = self.login()
        self.seed_tdl_access(worker="local", purpose="storage")
        # Create a quick mode export job in the database
        job_res = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={
                "chat_ref": "@past_channel",
                "profile": "default",
                "worker": "local",
                "quick_mode": True,
            },
        )
        self.assertEqual(job_res.status_code, 200)
        # Scanner reports empty items (meaning no physical folders on disk)
        self.dispatcher.quick_scan["local"] = {"worker": "local", "items": []}
        scanned = self.client.get("/api/v1/quick-mode/staging", headers=headers)
        self.assertEqual(scanned.status_code, 200)
        # Verify no items are returned since physical folder does not exist
        self.assertEqual(len(scanned.json()["items"]), 0)

    def test_quickmode_recover_honors_resume_phase_and_blocks_active_job(self):
        headers = self.login()
        self.seed_tdl_access(worker="local", purpose="storage")
        # 1. Create a job that is active
        active_res = self.client.post(
            "/api/v1/exports",
            headers=headers,
            json={
                "chat_ref": "@stage_chan",
                "profile": "default",
                "worker": "local",
                "quick_mode": True,
            },
        )
        self.assertEqual(active_res.status_code, 200)
        active_job = active_res.json()

        # Trying to recover while job is active must return 409
        busy_res = self.client.post(
            "/api/v1/quick-mode/recover",
            headers=headers,
            json={
                "worker": "local",
                "stage_job_id": active_job["id"],
                "profile": "default",
                "resume_phase": "uploading",
            },
        )
        self.assertEqual(busy_res.status_code, 409)
        self.assertEqual(busy_res.json()["error"]["code"], "JOB_NOT_TERMINAL")

        # 2. Mark the job as failed (terminal)
        self.client.post(
            f"/internal/v1/jobs/{active_job['id']}/events",
            headers={"Authorization": "Bearer internal"},
            json={
                "sequence": 2,
                "status": "failed",
                "event_type": "failed",
                "progress": {"phase": "downloading"},
                "error": {"code": "DOWNLOAD_FAILED", "message": "network drop"},
            },
        )

        # 3. Recover with resume_phase="uploading"
        recovered = self.client.post(
            "/api/v1/quick-mode/recover",
            headers=headers,
            json={
                "worker": "local",
                "stage_job_id": active_job["id"],
                "profile": "default",
                "resume_phase": "uploading",
                "single_phase": True,
            },
        )
        self.assertEqual(recovered.status_code, 200)
        retried_job = recovered.json()["job"]
        command = self.dispatcher.commands[-1][1]
        self.assertEqual(command["job_id"], retried_job["id"])
        self.assertEqual(command["payload"]["quick_retry"]["resume_phase"], "uploading")
        self.assertEqual(command["payload"]["quick_retry"]["retry_phase"], "uploading")
        self.assertTrue(command["payload"]["quick_retry"]["single_phase"])
        self.assertEqual(command["payload"]["quick_phase"], "uploading")
        self.assertEqual(command["payload"]["quick_retry"]["stage_job_id"], active_job["id"])

    def test_storage_metadata_is_shared_for_all_authorized_users(self):
        item = self.insert_storage_item()
        headers = self.login(43)

        renamed = self.client.patch(
            f"/api/v1/storage/items/{item.id}",
            headers=headers,
            json={"display_name": "Shared rename"},
        )
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.json()["display_name"], "Shared rename")

        updated = self.client.patch(
            f"/api/v1/storage/items/{item.id}",
            headers=headers,
            json={"display_name": "Shared metadata", "folder": "shared-folder"},
        )
        self.assertEqual(updated.status_code, 200)
        current = self.catalog.get(item.id)
        self.assertEqual(current.display_name, "Shared metadata")
        self.assertEqual(current.folder, "shared-folder")

    def test_storage_capability_link_delivers_to_user_without_identity(self):
        item = self.insert_storage_item()
        token = sign_storage_item(item.id, "a" * 48)

        code_response = self.client.get(
            f"/api/v1/storage/items/{item.id}/deep-link",
            headers=self.login(42),
        )
        self.assertEqual(code_response.status_code, 200)
        self.assertEqual(code_response.json()["code"], token)

        delivered = self.client.post(
            f"/internal/v1/storage/deep-links/{token}/deliver",
            headers={"Authorization": "Bearer frontend"},
            json={"telegram_user_id": 99},
        )

        self.assertEqual(delivered.status_code, 200)
        self.assertEqual(delivered.json()["destination"], 99)
        self.assertEqual(self.bot.copy_calls[-1]["chat_id"], 99)
        denied = self.client.post(
            "/internal/v1/auth/telegram/exchange",
            headers={"Authorization": "Bearer frontend"},
            json={"telegram_user_id": 99},
        )
        self.assertEqual(denied.status_code, 403)

    def test_storage_capability_link_rejects_tampering_and_trash(self):
        item = self.insert_storage_item()
        token = sign_storage_item(item.id, "a" * 48)
        invalid = self.client.post(
            f"/internal/v1/storage/deep-links/{token}x/deliver",
            headers={"Authorization": "Bearer frontend"},
            json={"telegram_user_id": 99},
        )
        self.assertEqual(invalid.status_code, 400)

        self.catalog.trash_items([item.id], 42)
        unavailable = self.client.post(
            f"/internal/v1/storage/deep-links/{token}/deliver",
            headers={"Authorization": "Bearer frontend"},
            json={"telegram_user_id": 99},
        )
        self.assertEqual(unavailable.status_code, 410)
        self.assertEqual(
            unavailable.json()["error"]["code"], "STORAGE_ITEM_UNAVAILABLE"
        )

    def test_storage_browser_folder_and_trash_flow(self):
        item = self.insert_storage_item()
        headers = self.login()
        created = self.client.post(
            "/api/v1/storage/folders",
            headers=headers,
            json={"name": "Shared", "parent_id": None},
        )
        self.assertEqual(created.status_code, 200)
        folder_id = created.json()["id"]
        moved = self.client.post(
            "/api/v1/storage/actions/move",
            headers=headers,
            json={"item_ids": [item.id], "folder_ids": [], "destination_folder_id": folder_id},
        )
        self.assertEqual(moved.status_code, 200)
        browser = self.client.get(
            f"/api/v1/storage/browser?folder_id={folder_id}", headers=headers
        )
        self.assertEqual(browser.status_code, 200)
        self.assertEqual(browser.json()["items"][0]["folder"], "Shared")
        trashed = self.client.delete(
            f"/api/v1/storage/items/{item.id}", headers=headers
        )
        self.assertEqual(trashed.json()["status"], "trashed")

    def test_tts_submission_and_delivery_metadata_hide_text_and_artifact_refs(self):
        self.dispatcher.tts_ready = True
        self.jobs.set_tts_telegram_ready(True)
        headers = self.login()
        self.seed_tdl_access(worker="local", purpose="tts")
        secret_text = "Teks rahasia untuk audio ini"
        marker = "PRIVATE-NOVEL-TEXT-"
        too_long = marker * 5_556
        invalid_length = self.client.post(
            "/api/v1/tts/jobs",
            headers=headers,
            json={"title": "Bab", "text": too_long},
        )
        self.assertEqual(invalid_length.status_code, 422)
        self.assertNotIn(marker, invalid_length.text)
        invalid_type = self.client.post(
            "/api/v1/tts/jobs",
            headers=headers,
            json={"title": "Bab", "text": {"private": marker}},
        )
        self.assertEqual(invalid_type.status_code, 422)
        self.assertNotIn(marker, invalid_type.text)

        unauthorized = self.client.post(
            "/api/v1/tts/jobs",
            json={"title": "Bab rahasia", "text": secret_text},
        )
        self.assertEqual(unauthorized.status_code, 401)

        created = self.client.post(
            "/api/v1/tts/jobs",
            headers=headers,
            json={"title": "Bab rahasia", "text": secret_text},
        )
        self.assertEqual(created.status_code, 200, created.text)
        job = created.json()
        self.assertEqual(job["kind"], "tts")
        self.assertEqual(job["payload"], {
            "title": "Bab rahasia",
            "character_count": len(secret_text),
            "sender_profile": "default",
        })
        self.assertEqual(job["settings_version"], 0)
        self.assertNotIn(secret_text, created.text)
        internal_command = self.dispatcher.commands[-1][1]
        self.assertEqual(internal_command["payload"]["text"], secret_text)
        encrypted_chat_ref = self.jobs.private_value(job["id"], "telegram_tts_chat_id")
        self.assertIsNotNone(encrypted_chat_ref)
        self.assertNotIn(b"123456789", encrypted_chat_ref)
        self.context.runtime_settings.update({"telegram_tts_chat_id": "987654321"})

        artifact_ref = "a" * 48
        registered = self.client.post(
            "/internal/v1/tts/artifacts/ready",
            headers={"Authorization": "Bearer internal"},
            json={
                "job_id": job["id"],
                "worker": "local",
                "parts": [{
                    "artifact_ref": artifact_ref,
                    "part_index": 1,
                    "total_parts": 1,
                    "byte_size": 512,
                }],
            },
        )
        self.assertEqual(registered.status_code, 200, registered.text)
        self.assertNotIn(artifact_ref, registered.text)
        self.assertEqual(registered.json()["chat_ref"], "123456789")
        self.assertEqual(
            self.client.post(
                "/internal/v1/tts/artifacts/ready",
                json={"job_id": job["id"], "worker": "local", "parts": []},
            ).status_code,
            401,
        )

        service_headers = {"Authorization": "Bearer frontend"}
        pending = self.client.get(
            "/internal/v1/tts/deliveries/pending", headers=service_headers
        )
        self.assertEqual(pending.status_code, 200, pending.text)
        pending_json = pending.json()
        self.assertEqual(len(pending_json["items"]), 1)
        self.assertNotIn(artifact_ref, pending.text)
        self.assertNotIn(secret_text, pending.text)
        self.assertNotIn("chat_id", pending.text.lower())

        public_job = self.client.get(
            f"/api/v1/jobs/{job['id']}", headers=headers
        )
        public_events = self.client.get(
            f"/api/v1/jobs/{job['id']}/events", headers=headers
        )
        self.assertNotIn(secret_text, public_job.text + public_events.text)
        self.assertNotIn(artifact_ref, public_job.text + public_events.text)
        self.assertNotIn("chat_id", (public_job.text + public_events.text).lower())

    def test_tts_retry_dispatches_unconfirmed_delivery_for_worker_reconciliation(self):
        self.dispatcher.tts_ready = True
        self.jobs.set_tts_telegram_ready(True)
        headers = self.login()
        self.seed_tdl_access(worker="local", purpose="tts")
        created = self.client.post(
            "/api/v1/tts/jobs",
            headers=headers,
            json={"title": "Bab", "text": "Isi audio"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        job_id = created.json()["id"]
        self.jobs.create_tts_deliveries(
            job_id,
            "local",
            "Bab",
            [{"artifact_ref": "c" * 48, "part_index": 1, "total_parts": 1, "byte_size": 512}],
        )
        claimed = self.jobs.claim_tts_deliveries(
            limit=1, worker="local", job_id=job_id, include_artifact_ref=True
        )
        self.assertEqual(len(claimed), 1)
        current = self.jobs.get(job_id)
        sequence = max(
            current.progress_sequence,
            max((event.sequence for event in self.jobs.events(job_id)), default=0),
        ) + 1
        self.jobs.append_event(JobEvent(
            job_id=job_id,
            sequence=sequence,
            status=JobStatus.FAILED,
            event_type="backend_stall_unconfirmed",
            progress={
                "phase": "telegram_delivery",
                "outcome_uncertain": True,
                "reconciliation_required": True,
            },
            error={"code": "JOB_STALLED", "message": "Worker tidak merespons."},
        ))
        self.dispatcher.tts_health_result["available_profiles"] = ["irang"]
        dispatch_count = len(self.dispatcher.commands)

        response = self.client.post(
            f"/api/v1/tts/jobs/{job_id}/retry", headers=headers
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self.dispatcher.commands), dispatch_count + 1)
        retried_command = self.dispatcher.commands[-1][1]
        self.assertEqual(retried_command["job_id"], job_id)
        self.assertTrue(retried_command["payload"]["_tts_reconcile_delivery"])
        self.assertEqual(retried_command["payload"]["_tdl_sender_profiles"], ["irang"])
        self.assertEqual(
            self.jobs.get_tts_delivery(claimed[0]["id"])["status"], "claimed"
        )

    def test_tts_requires_chat_but_does_not_gate_on_scan_readiness(self):
        headers = self.login()
        self.context.runtime_settings.update({"telegram_tts_chat_id": ""})
        not_ready = self.client.post(
            "/api/v1/tts/jobs",
            headers=headers,
            json={"title": "Bab", "text": "Teks"},
        )
        self.assertEqual(not_ready.status_code, 503)
        self.context.runtime_settings.update({"telegram_tts_chat_id": "123456789"})
        without_ready_scan = self.client.post(
            "/api/v1/tts/jobs",
            headers=headers,
            json={"title": "Bab", "text": "Teks"},
        )
        self.assertEqual(without_ready_scan.status_code, 200, without_ready_scan.text)
        self.assertEqual(without_ready_scan.json()["worker"], "local")

    def test_tts_worker_delivery_claim_is_scoped_and_exposes_ref_only_internal(self):
        self.dispatcher.tts_ready = True
        headers = self.login()
        self.seed_tdl_access(worker="local", purpose="tts")
        created = self.client.post(
            "/api/v1/tts/jobs",
            headers=headers,
            json={"title": "Bab", "text": "Isi"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        job_id = created.json()["id"]
        artifact_ref = "b" * 48
        registered = self.client.post(
            "/internal/v1/tts/artifacts/ready",
            headers={"Authorization": "Bearer internal"},
            json={
                "job_id": job_id,
                "worker": "local",
                "parts": [{
                    "artifact_ref": artifact_ref,
                    "part_index": 1,
                    "total_parts": 1,
                    "byte_size": 512,
                }],
            },
        )
        self.assertEqual(registered.status_code, 200, registered.text)
        self.assertEqual(registered.json()["chat_ref"], "123456789")

        pending_path = f"/internal/v1/tts/deliveries/worker-pending?worker=local&job_id={job_id}"
        self.assertEqual(self.client.get(pending_path).status_code, 401)
        wrong_worker = self.client.get(
            pending_path.replace("worker=local", "worker=remote"),
            headers={"Authorization": "Bearer internal"},
        )
        self.assertEqual(wrong_worker.status_code, 403)
        pending = self.client.get(
            pending_path,
            headers={"Authorization": "Bearer internal"},
        )
        self.assertEqual(pending.status_code, 200, pending.text)
        item = pending.json()["items"][0]
        self.assertEqual(item["artifact_ref"], artifact_ref)
        self.assertTrue(item["created_at"])
        delivery_id = item["id"]
        denied = self.client.patch(
            f"/internal/v1/tts/deliveries/{delivery_id}/worker-result",
            headers={"Authorization": "Bearer internal"},
            json={"worker": "remote", "delivered": True},
        )
        self.assertEqual(denied.status_code, 403)

        held = self.client.patch(
            f"/internal/v1/tts/deliveries/{delivery_id}/worker-result",
            headers={"Authorization": "Bearer internal"},
            json={
                "worker": "local",
                "delivered": False,
                "reconciliation_required": True,
            },
        )
        self.assertEqual(held.status_code, 200, held.text)
        self.assertEqual(held.json()["status"], "reconciliation_required")
        self.jobs.create_tts_deliveries(
            job_id,
            "local",
            "Bab",
            [{"artifact_ref": artifact_ref, "part_index": 1, "total_parts": 1, "byte_size": 512}],
        )
        pending = self.client.get(
            pending_path,
            headers={"Authorization": "Bearer internal"},
        )
        self.assertEqual(pending.status_code, 200, pending.text)
        delivery_id = pending.json()["items"][0]["id"]
        completed = self.client.patch(
            f"/internal/v1/tts/deliveries/{delivery_id}/worker-result",
            headers={"Authorization": "Bearer internal"},
            json={"worker": "local", "delivered": True},
        )
        self.assertEqual(completed.status_code, 200, completed.text)

    def test_tts_worker_options_are_informational_and_explicit_worker_can_be_tried(self):
        self.dispatcher.tts_ready = False
        self.jobs.set_tts_telegram_ready(True)
        self.workers.upsert("remote-tts", "http://remote-tts", "remote-token")
        headers = self.login()

        self.dispatcher.tts_health_result["available_profiles"] = ["default"]
        self.dispatcher.capabilities = lambda _worker: self.fail(
            "TTS status must not probe; submit may use the actor-owned profile directly"
        )
        self.dispatcher.tts_health = lambda _worker: self.fail(
            "TTS status and submission must not probe helper health"
        )

        options = self.client.get("/api/v1/tts/workers", headers=headers)
        self.assertEqual(options.status_code, 200, options.text)
        self.assertFalse(options.json()["worker_selection_required"])
        self.assertEqual(
            {item["name"] for item in options.json()["items"]},
            {"local", "remote-tts"},
        )
        self.assertTrue(all(item["queued_jobs"] == 0 for item in options.json()["items"]))
        self.assertTrue(all(not item["ready"] for item in options.json()["items"]))

        created = self.client.post(
            "/api/v1/tts/jobs",
            headers=headers,
            json={"title": "Bab", "text": "Isi", "worker": "remote-tts"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["worker"], "remote-tts")
        self.assertEqual(created.json()["profile"], "default")
        self.assertEqual(created.json()["payload"]["sender_profile"], "default")
        self.assertEqual(self.dispatcher.commands[-1][0], "remote-tts")

    def test_tts_access_denial_invalidates_only_matching_tts_proof_and_readiness_cell(self):
        self.dispatcher.tts_ready = True
        self.seed_tdl_access("local", "tts", ["default"])
        self.seed_tdl_access("local", "storage", ["default"])
        headers = self.login(42)
        submitted = self.client.post(
            "/api/v1/tts/jobs",
            headers=headers,
            json={"title": "Bab", "text": "Isi"},
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        job = self.jobs.get(submitted.json()["id"])

        self.control._apply_event_side_effects(job, JobEvent(
            job_id=job.id,
            sequence=1,
            status=JobStatus.RUNNING,
            event_type="tdl_access.profile_denied",
            result={"profile": "default", "error_code": "CHAT_WRITE_FORBIDDEN"},
        ))

        store = self.control.tdl_access_store
        tts_destination = store.destination_fingerprint("123456789")
        storage_destination = store.destination_fingerprint("123")
        session_fingerprints = {"default": "a" * 64}
        self.assertEqual(
            store.verified_profiles(
                "local", "tts", tts_destination,
                store.inventory_fingerprint(["default"]),
                session_fingerprints=None,
            ),
            [],
        )
        self.assertEqual(
            store.verified_profiles(
                "local", "storage", storage_destination,
                store.inventory_fingerprint(["default"]),
                session_fingerprints=None,
            ),
            ["default"],
        )
        self.assertEqual(
            self.runtime_readiness_store.cell("local", "default", "tts")["status"],
            "not_ready",
        )

    def test_tdl_access_verification_is_durable_and_target_is_private_to_owner_worker(self):
        self.context.queue_publisher = object()
        self.context.queue_command_service = object()
        client = TestClient(create_backend_app(self.context))
        headers = self.login(42)
        submitted = client.post(
            "/api/v1/tdl-access/verification",
            headers={**headers, "Idempotency-Key": "tdl-access-test-1"},
            json={"purpose": "storage", "worker": "local"},
        )
        self.assertEqual(submitted.status_code, 202, submitted.text)
        self.assertEqual(submitted.json()["status"], "queued")
        self.assertEqual(submitted.json()["target"]["job_kind"], "tdl_access_verify")
        self.assertNotIn("123", submitted.text)
        job_id = submitted.json()["job_id"]
        target_path = f"/internal/v1/tdl-access/jobs/{job_id}/target?worker=local"
        unauthorized = client.get(target_path)
        self.assertEqual(unauthorized.status_code, 401)
        wrong_worker = client.get(
            target_path.replace("worker=local", "worker=remote"),
            headers={"Authorization": "Bearer internal"},
        )
        self.assertEqual(wrong_worker.status_code, 403)
        target = client.get(target_path, headers={"Authorization": "Bearer internal"})
        self.assertEqual(target.status_code, 200, target.text)
        self.assertEqual(target.json(), {"purpose": "storage", "target": "123"})

    def test_lite_tdl_access_submit_does_not_probe_remote_profile_inventory(self):
        self.context.config.gateway_mode = "lite"
        self.control.gateway_mode = "lite"
        self.context.config.worker_local_url = "http://worker-local:8080"
        self.workers.values["remote-1"] = {
            "url": "https://remote-1.example.test", "token": "remote-secret",
            "enabled": True, "public_url": "",
        }

        class Health:
            def snapshot(self, worker):
                return {"worker": worker, "status": "ready", "healthy": True}

        self.control.worker_health_cache = Health()
        capability_calls = []
        self.dispatcher.capabilities = lambda worker: capability_calls.append(worker) or {}
        prepared = self.control.prepare_durable_job(
            self.control.actor(42),
            {"profile": "default", "worker": "remote-1"},
            {"job_kind": "tdl_access_verify", "payload": {"purpose": "storage"}},
        )

        self.assertEqual(capability_calls, [])
        self.assertEqual(
            prepared.command_payload["payload"]["candidate_profiles"], []
        )
        self.assertEqual(prepared.job.worker, "remote-1")

    def test_lite_tdl_access_status_hides_local_and_uses_saved_remote_inventory(self):
        self.context.config.gateway_mode = "lite"
        self.control.gateway_mode = "lite"
        self.context.config.worker_local_url = "http://worker-local:8080"
        self.context.config.worker_endpoints = {
            "local-alias": "http://worker-local:8080/"
        }
        self.profiles.base_config = type("Config", (), {
            "worker_local_url": "http://worker-local:8080",
            "worker_endpoints": {"local-alias": "http://worker-local:8080/"},
        })()
        self.control.local_profile_catalog = self.local_profile_catalog
        self.workers.values["local-alias"] = {
            "url": "http://worker-local:8080/", "token": "secret",
            "enabled": True, "public_url": "",
        }
        self.workers.values["remote-1"] = {
            "url": "https://remote-1.example.test", "token": "remote-secret",
            "enabled": True, "public_url": "",
        }
        self.local_profile_catalog.replace_scan(
            checked_at="2026-11-22T00:00:00Z",
            workers=[{"name": "remote-1", "status": "success"}],
            inventories=[{
                "worker": "remote-1",
                "items": [{"name": "remote-profile", "ready": True}],
            }],
        )
        store = self.control.tdl_access_store
        destination_hash = store.destination_fingerprint("123")
        inventory_hash = store.inventory_fingerprint(["remote-profile"])
        store.replace_results(
            "remote-1", "storage", destination_hash, inventory_hash,
            [{"profile": "remote-profile", "ready": True}],
        )
        capability_calls = []
        self.dispatcher.capabilities = lambda worker: capability_calls.append(worker) or {}
        headers = self.login(42)

        local = self.client.get(
            "/api/v1/tdl-access/verification?purpose=storage&worker=local-alias",
            headers=headers,
        )
        remote = self.client.get(
            "/api/v1/tdl-access/verification?purpose=storage&worker=remote-1",
            headers=headers,
        )

        self.assertEqual(local.status_code, 409, local.text)
        self.assertEqual(local.json()["error"]["code"], "LITE_REMOTE_WORKER_REQUIRED")
        self.assertEqual(remote.status_code, 200, remote.text)
        self.assertTrue(remote.json()["ready"])
        self.assertEqual(remote.json()["verified_profiles"], ["remote-profile"])
        self.assertEqual(capability_calls, [])

    def test_tdl_access_status_invalidates_when_worker_inventory_changes(self):
        self.dispatcher.tts_ready = True
        self.dispatcher.tts_health_result["available_profiles"] = ["default"]
        self.seed_tdl_access("local", "storage", ["default"])
        headers = self.login(42)
        initial = self.client.get(
            "/api/v1/tdl-access/verification?purpose=storage&worker=local",
            headers=headers,
        )
        self.assertTrue(initial.json()["ready"])
        self.dispatcher.tts_health_result["available_profiles"] = ["archive"]
        stale = self.client.get(
            "/api/v1/tdl-access/verification?purpose=storage&worker=local",
            headers=headers,
        )
        self.assertFalse(stale.json()["ready"])
        self.assertEqual(stale.json()["verified_profiles"], [])

    def test_storage_status_keeps_access_when_upload_session_fingerprint_changes(self):
        self.dispatcher.tts_health_result["available_profiles"] = ["default", "archive"]
        self.seed_tdl_access("local", "storage", ["default", "archive"])
        self.dispatcher.storage_fingerprint_overrides["default"] = "f" * 64

        status = self.client.get(
            "/api/v1/tdl-access/verification?purpose=storage&worker=local",
            headers=self.login(42),
        )

        self.assertEqual(status.status_code, 200, status.text)
        self.assertTrue(status.json()["ready"])
        self.assertEqual(status.json()["session"], "upload")
        self.assertEqual(status.json()["verified_profiles"], ["archive", "default"])

    def test_tts_worker_list_reads_snapshot_and_diagnostics_logs_remain_authenticated(self):
        headers = self.login()
        store = ProfileProvisioningStore(
            Path(self.temp.name) / "diagnostic.db", Path(self.temp.name) / "diagnostic-vault"
        )
        self.context.profile_provisioner = type("Provisioner", (), {"store": store})()
        self.dispatcher.tts_health_result = {
            "helpers_ready": False,
            "available_profiles": ["default"],
            "helpers": [
                {"slot": slot, "status": "tor_unreachable", "bootstrap_percent": None}
                for slot in range(1, 4)
            ],
        }
        response = self.client.get("/api/v1/tts/workers", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["items"]), 1)
        self.assertFalse(response.json()["items"][0]["ready"])
        self.assertEqual(response.json()["items"][0]["reason_code"], "tts_helper_not_scanned")
        self.assertEqual(store.diagnostic_logs(42, "tts", 20), [])

        self.client.get("/api/v1/workers/local/tts/health", headers=headers)

        denied = self.client.get("/api/v1/diagnostics/tts/logs")
        self.assertEqual(denied.status_code, 401)
        logs = self.client.get("/api/v1/diagnostics/tts/logs?limit=20", headers=headers)
        self.assertEqual(logs.status_code, 200, logs.text)
        self.assertEqual(logs.json()["items"][0]["worker"], "local")
        self.assertEqual(logs.json()["items"][0]["event"], "worker_health_check")

    def test_jobs_list_supports_multi_kind_batch_ids_summary_view_and_etag_304(self):
        headers_42 = self.login(42)
        headers_43 = self.login(43)
        now = datetime.now(timezone.utc) - timedelta(seconds=10)
        upload_job = Job(
            id="upload-summary-1",
            kind="storage_upload",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.FAILED,
            payload={"provider": "telegram"},
            result={
                "value": {
                    "outcome": "partial_failure",
                    "items": [
                        {"path": "a.zip", "status": "failed", "retryable": True},
                        {"path": "b.zip", "status": "needs_reconciliation", "retryable": False},
                    ],
                }
            },
            created_at=now,
            updated_at=now,
        )
        reconcile_job = Job(
            id="reconcile-summary-1",
            kind="storage_reconcile",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.RUNNING,
            payload={"source_job_id": "upload-summary-1"},
            result={"value": {"items": [{"name": "b.zip", "status": "succeeded"}]}},
            created_at=now + timedelta(seconds=1),
            updated_at=now + timedelta(seconds=1),
        )
        active_download = Job(
            id="storage-dl-active-1",
            kind="storage_download",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.RUNNING,
            payload={},
            result={
                "value": {
                    "items": [{"name": "ready.mp4", "public_url": "https://example.test/ready.mp4"}]
                }
            },
            created_at=now + timedelta(seconds=2),
            updated_at=now + timedelta(seconds=2),
        )
        other_user_export = Job(
            id="export-other-actor-1",
            kind="export",
            profile="default",
            actor_user_id=43,
            worker="local",
            status=JobStatus.SUCCEEDED,
            payload={"chat_ref": "@secret"},
            result={"value": {"message_count": 5, "media_count": 2}},
            created_at=now + timedelta(seconds=3),
            updated_at=now + timedelta(seconds=3),
        )
        for job in (upload_job, reconcile_job, active_download, other_user_export):
            self.control.jobs.create(job)

        # 1. Multi-kind + view=summary returns both storage_upload and storage_reconcile in 1 call,
        #    stripping result.items while preserving retryable and storage_needs_reconciliation.
        combined = self.client.get(
            "/api/v1/jobs?kind=storage_upload,storage_reconcile&view=summary",
            headers=headers_42,
        )
        self.assertEqual(combined.status_code, 200, combined.text)
        etag = combined.headers.get("etag")
        self.assertTrue(etag)
        by_id = {item["id"]: item for item in combined.json()["items"]}
        self.assertEqual(set(by_id), {"upload-summary-1", "reconcile-summary-1"})
        self.assertNotIn("items", by_id["upload-summary-1"]["result"]["value"])
        self.assertTrue(by_id["upload-summary-1"]["retryable"])
        self.assertTrue(by_id["upload-summary-1"]["storage_needs_reconciliation"])
        self.assertNotIn("items", by_id["reconcile-summary-1"]["result"]["value"])

        # 2. Full detail endpoint still returns full items list.
        full_detail = self.client.get("/api/v1/jobs/upload-summary-1", headers=headers_42)
        self.assertEqual(full_detail.status_code, 200, full_detail.text)
        self.assertEqual(len(full_detail.json()["result"]["value"]["items"]), 2)

        # 3. Active storage_download keeps items even in view=summary so live download links stay visible.
        active_dl = self.client.get(
            "/api/v1/jobs?kind=storage_download&view=summary",
            headers=headers_42,
        )
        self.assertEqual(active_dl.status_code, 200, active_dl.text)
        self.assertEqual(
            active_dl.json()["items"][0]["result"]["value"]["items"][0]["public_url"],
            "https://example.test/ready.mp4",
        )

        # 4. ETag / If-None-Match returns 304 Not Modified until a job mutates.
        not_modified = self.client.get(
            "/api/v1/jobs?kind=storage_upload,storage_reconcile&view=summary",
            headers={**headers_42, "If-None-Match": etag},
        )
        self.assertEqual(not_modified.status_code, 304)

        self.control.jobs.append_event(
            JobEvent(
                reconcile_job.id,
                1,
                JobStatus.SUCCEEDED,
                "completed",
                progress={"message": "updated"},
            )
        )
        refreshed = self.client.get(
            "/api/v1/jobs?kind=storage_upload,storage_reconcile&view=summary",
            headers={**headers_42, "If-None-Match": etag},
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertNotEqual(refreshed.headers.get("etag"), etag)

        # 5. Batch ids query is strictly actor-scoped.
        batch_42 = self.client.get(
            "/api/v1/jobs?ids=upload-summary-1,export-other-actor-1&scope=global&view=summary",
            headers=headers_42,
        )
        self.assertEqual(batch_42.status_code, 200, batch_42.text)
        self.assertEqual([item["id"] for item in batch_42.json()["items"]], ["upload-summary-1"])
        batch_43 = self.client.get(
            "/api/v1/jobs?ids=upload-summary-1,export-other-actor-1&scope=global&view=summary",
            headers=headers_43,
        )
        self.assertEqual(batch_43.status_code, 200, batch_43.text)
        self.assertEqual([item["id"] for item in batch_43.json()["items"]], ["export-other-actor-1"])

    def test_jobs_metrics_supports_etag_304_and_invalidates_on_state_change(self):
        headers = self.login(42)
        first = self.client.get("/api/v1/jobs/metrics?scope=global", headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        etag = first.headers.get("etag")
        self.assertTrue(etag)

        cached = self.client.get(
            "/api/v1/jobs/metrics?scope=global",
            headers={**headers, "If-None-Match": etag},
        )
        self.assertEqual(cached.status_code, 304)

        self.control.jobs.set_quickmode_limit("local", 4)
        after_limit_change = self.client.get(
            "/api/v1/jobs/metrics?scope=global",
            headers={**headers, "If-None-Match": etag},
        )
        self.assertEqual(after_limit_change.status_code, 200, after_limit_change.text)
        self.assertNotEqual(after_limit_change.headers.get("etag"), etag)

    def test_terminal_succeeded_event_reports_accepted_true_and_compacts_logs_and_result(self):
        headers = self.login(42)
        job = Job(
            id="compact-accept-1",
            kind="utility",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.RUNNING,
            payload={"utility": "extract", "folders": ["/workspace/a"]},
        )
        self.jobs.create(job)
        for seq, ev_type, res in (
            (1, "started", None),
            (2, "command.started", {"command": ["python3", "extract.py"]}),
            (3, "log.snapshot", {"log": {"lines": ["ok 1", "ok 2"], "line_count": 2, "truncated": False, "order": "newest_first"}}),
            (4, "command.completed", {"command": ["python3", "extract.py"], "returncode": 0, "output_tail": ["done"]}),
        ):
            r = self.client.post(
                f"/internal/v1/jobs/{job.id}/events",
                headers={"Authorization": "Bearer internal"},
                json={"sequence": seq, "status": "running", "event_type": ev_type, "result": res},
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["accepted"])

        completed = self.client.post(
            f"/internal/v1/jobs/{job.id}/events",
            headers={"Authorization": "Bearer internal"},
            json={
                "sequence": 5,
                "status": "succeeded",
                "event_type": "completed",
                "result": {
                    "value": {
                        "utility": "extract",
                        "outcome": "succeeded",
                        "succeeded": ["/workspace/a"],
                        "details": [{"folder": "/workspace/a", "archive_results": [{"name": "ok.7z", "status": "succeeded"}]}],
                        "summary": {"archives_succeeded": 1, "archives_failed": 0, "failed_archives": []},
                        "archive_results": [{"name": "ok.7z", "status": "succeeded"}],
                    }
                },
            },
        )
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertTrue(completed.json()["accepted"])
        stored_job = self.jobs.get(job.id)
        self.assertNotIn("archive_results", stored_job.result["value"])
        self.assertNotIn("details", stored_job.result["value"])
        events = self.client.get(f"/api/v1/jobs/{job.id}/events", headers=headers).json()["items"]
        self.assertEqual([e["event_type"] for e in events], ["started", "completed"])
        snap = self.client.get(f"/api/v1/jobs/{job.id}/log-snapshot", headers=headers).json()
        self.assertEqual(snap["log"]["lines"], [])

    def test_job_download_archive_link_authz_validation_and_error_mapping(self):
        from tme3bot.infrastructure.http_client import JsonHttpError

        job_ok = Job(
            id="dl-archive-ok",
            kind="download",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.SUCCEEDED,
            payload={"artifact_keys": ["My Album_3552.json"]},
        )
        job_running = Job(
            id="dl-archive-running",
            kind="download",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.RUNNING,
            payload={"artifact_keys": ["My Album_3552.json"]},
        )
        job_batch = Job(
            id="dl-archive-batch",
            kind="download",
            profile="default",
            actor_user_id=42,
            worker="local",
            status=JobStatus.SUCCEEDED,
            payload={"artifact_keys": ["a.json", "b.json"]},
        )
        job_unknown_profile = Job(
            id="dl-archive-other-profile",
            kind="download",
            profile="ghost-profile",
            actor_user_id=999,
            worker="local",
            status=JobStatus.SUCCEEDED,
            payload={"artifact_keys": ["x.json"]},
        )
        for j in (job_ok, job_running, job_batch, job_unknown_profile):
            self.jobs.create(j)

        # Unauthenticated requests rejected
        self.assertEqual(self.client.get("/api/v1/jobs/dl-archive-ok/download-link").status_code, 401)
        self.assertEqual(self.client.post("/api/v1/jobs/dl-archive-ok/download-link").status_code, 401)

        headers = self.login(42)

        # Profile access enforcement via _owned_job (no AttributeError: get_job)
        forbidden_profile = self.client.get(
            "/api/v1/jobs/dl-archive-other-profile/download-link", headers=headers
        )
        self.assertEqual(forbidden_profile.status_code, 404)

        # Non-succeeded & batch jobs rejected
        not_done = self.client.post("/api/v1/jobs/dl-archive-running/download-link", headers=headers)
        self.assertEqual(not_done.status_code, 409)
        self.assertEqual(not_done.json()["error"]["code"], "JOB_NOT_SUCCEEDED")

        batch_err = self.client.post("/api/v1/jobs/dl-archive-batch/download-link", headers=headers)
        self.assertEqual(batch_err.status_code, 400)
        self.assertEqual(batch_err.json()["error"]["code"], "JOB_IS_BATCH")

        # Worker with HTTP internal URL and missing public_url fails closed with 409
        self.workers.values["local"]["url"] = "http://worker-local:8080"
        self.workers.values["local"]["public_url"] = ""
        no_origin = self.client.post("/api/v1/jobs/dl-archive-ok/download-link", headers=headers)
        self.assertEqual(no_origin.status_code, 409)
        self.assertEqual(no_origin.json()["error"]["code"], "PUBLIC_DOWNLOAD_ORIGIN_UNAVAILABLE")

        # Configure HTTPS public_url on worker -> happy path GET/POST/DELETE
        self.workers.values["local"]["public_url"] = "https://files.worker.test/"
        status_resp = self.client.get("/api/v1/jobs/dl-archive-ok/download-link", headers=headers)
        self.assertEqual(status_resp.status_code, 200, status_resp.text)
        self.assertEqual(
            self.dispatcher.download_archive_link_status_calls[-1],
            ("local", "dl-archive-ok", "My Album_3552.json", "default"),
        )

        created = self.client.post("/api/v1/jobs/dl-archive-ok/download-link", headers=headers)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(
            self.dispatcher.download_archive_link_create_calls[-1],
            ("local", "dl-archive-ok", "My Album_3552.json", "https://files.worker.test", "default"),
        )
        self.assertEqual(
            created.json()["data"]["link"]["url"],
            "https://files.worker.test/public/download/" + "b" * 43,
        )

        link_id = created.json()["data"]["link"]["id"]
        # Invalid UUID rejected cleanly before hitting dispatcher
        self.assertEqual(
            self.client.delete(
                "/api/v1/jobs/dl-archive-ok/download-link/not-a-uuid", headers=headers
            ).status_code,
            404,
        )
        deleted = self.client.delete(
            f"/api/v1/jobs/dl-archive-ok/download-link/{link_id}", headers=headers
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(
            self.dispatcher.download_archive_link_revocations,
            [("local", "dl-archive-ok", link_id)],
        )
        self.assertEqual(self.dispatcher.public_download_link_revocations, [])

        # Structured 404 error mapping (without relying on substring)
        self.dispatcher.download_archive_link_error = JsonHttpError(
            404,
            "Artifact directory gone",
            {"error": {"code": "DOWNLOAD_ARCHIVE_UNAVAILABLE", "message": "Artifact directory gone"}},
        )
        missing = self.client.post("/api/v1/jobs/dl-archive-ok/download-link", headers=headers)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"]["code"], "DOWNLOAD_ARCHIVE_UNAVAILABLE")

        # Cookie session requires CSRF on POST and DELETE
        self.dispatcher.download_archive_link_error = None
        csrf_headers = self.browser_login(42)
        csrf_denied = self.client.post(
            "/api/v1/jobs/dl-archive-ok/download-link",
            headers={"Origin": csrf_headers["Origin"]},
        )
        self.assertEqual(csrf_denied.status_code, 403)
        csrf_del_denied = self.client.delete(
            f"/api/v1/jobs/dl-archive-ok/download-link/{link_id}",
            headers={"Origin": csrf_headers["Origin"]},
        )
        self.assertEqual(csrf_del_denied.status_code, 403)

    def test_decrypt_getlink_streams_sanitized_logs_and_validates_url(self):
        from unittest.mock import patch

        # Unauthenticated rejected
        unauth = self.client.post("/api/v1/decrypt/getlink", json={"url": "https://example.com/a"})
        self.assertEqual(unauth.status_code, 401)

        headers = self.browser_login(42)

        # Invalid URL rejected
        invalid = self.client.post(
            "/api/v1/decrypt/getlink",
            headers=headers,
            json={"url": "ftp://user:pass@example.com/file"},
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["error"]["code"], "GETLINK_URL_INVALID")

        class _FakeUpstreamResponse:
            def __init__(self, chunks: list[bytes]) -> None:
                self._chunks = list(chunks)

            def readline(self, _size: int = 4096) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

            def read(self, _size: int = 1024) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

            def close(self) -> None:
                return None

        captured_urls: list[str] = []

        def fake_urlopen(req, timeout=120):
            captured_urls.append(req.full_url)
            return _FakeUpstreamResponse([
                b"<p>Resolving...</p>\n",
                b"<br>Final: <a href='https://cdn.example.com/out.mp4'>https://cdn.example.com/out.mp4</a>\n",
            ])

        with patch("tme3bot.api.routes.decrypt_history.urllib.request.urlopen", side_effect=fake_urlopen):
            resp = self.client.post(
                "/api/v1/decrypt/getlink",
                headers=headers,
                json={"url": "https://safelink.example/item?id=1"},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers.get("x-accel-buffering"), "no")
        self.assertEqual(resp.headers.get("cache-control"), "no-cache")
        self.assertEqual(
            captured_urls,
            ["http://getlink.naufix.space/?url=https%3A%2F%2Fsafelink.example%2Fitem%3Fid%3D1"],
        )
        self.assertIn("Resolving...", resp.text)
        self.assertIn("https://cdn.example.com/out.mp4", resp.text)
        self.assertNotIn("<p>", resp.text)
        self.assertNotIn("<a ", resp.text)


if __name__ == "__main__":
    unittest.main()
