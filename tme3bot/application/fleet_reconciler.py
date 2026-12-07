from __future__ import annotations

import base64
import hashlib
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from tme3bot.version import current_build_sha, is_valid_build_sha

LOGGER = logging.getLogger(__name__)


class FleetReconciler:
    """Inspect reachable workers for image, profile, and rclone drift and remediate safely."""

    def __init__(
        self,
        *,
        worker_registry: Any,
        worker_dispatcher: Any,
        profile_provisioner: Any = None,
        profile_distribution_store: Any = None,
        profile_distribution_service: Any = None,
        rclone_config_path: Path | None = None,
        desired_build_sha_fn: Callable[[], str] = current_build_sha,
        auto_enabled: bool | None = None,
        interval_seconds: int | None = None,
        upgrade_cooldown_seconds: int = 600,
        default_actor_user_id: int = 0,
    ) -> None:
        self.worker_registry = worker_registry
        self.worker_dispatcher = worker_dispatcher
        self.profile_provisioner = profile_provisioner
        self.profile_distribution_store = profile_distribution_store
        self.profile_distribution_service = profile_distribution_service
        self.rclone_config_path = (
            Path(rclone_config_path).resolve()
            if rclone_config_path is not None
            else Path("/data/.config/rclone.conf")
        )
        self._desired_build_sha_fn = desired_build_sha_fn
        if auto_enabled is None:
            raw_enabled = str(os.environ.get("FLEET_AUTO_RECONCILE_ENABLED", "true")).strip().lower()
            auto_enabled = raw_enabled not in {"0", "false", "no", "off"}
        self.auto_enabled = bool(auto_enabled)
        if interval_seconds is None:
            try:
                interval_seconds = int(os.environ.get("FLEET_AUTO_RECONCILE_INTERVAL_SECONDS", "600"))
            except ValueError:
                interval_seconds = 600
        self.interval_seconds = max(60, int(interval_seconds))
        self.upgrade_cooldown_seconds = max(60, int(upgrade_cooldown_seconds))
        self.default_actor_user_id = int(default_actor_user_id or 0)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_upgrade_requested_at: dict[tuple[str, str], float] = {}
        self._last_auto_run_at: str = ""

    def start(self) -> None:
        if not self.auto_enabled:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="fleet-reconciler",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def _run_loop(self) -> None:
        # Short warmup so workers and gateway finish startup before first sweep.
        if self._stop_event.wait(45.0):
            return
        while not self._stop_event.is_set():
            try:
                self.reconcile_all(
                    apply_image=True,
                    apply_profiles=True,
                    apply_rclone=True,
                    force=False,
                    respect_cooldown=True,
                )
                self._last_auto_run_at = datetime.now(timezone.utc).isoformat()
            except Exception:
                LOGGER.exception("Fleet auto-reconcile sweep failed")
            if self._stop_event.wait(float(self.interval_seconds)):
                break

    def _desired_build_sha(self) -> str:
        raw = str(self._desired_build_sha_fn() or "").strip().lower()
        return raw if is_valid_build_sha(raw) else ""

    def _desired_rclone_config(self) -> tuple[bytes, str]:
        if not self.rclone_config_path.is_file():
            return b"", ""
        try:
            raw = self.rclone_config_path.read_bytes()
        except OSError:
            return b"", ""
        if not raw:
            return b"", ""
        return raw, hashlib.sha256(raw).hexdigest()

    def _desired_vault_profiles(self) -> dict[str, dict[str, Any]]:
        store = getattr(self.profile_provisioner, "store", None)
        if store is None:
            return {}
        list_fn = getattr(store, "list_profiles", None)
        desired_fn = getattr(store, "desired_revision", None)
        bundle_fn = getattr(store, "bundle_for_revision", None)
        if not callable(list_fn) or not callable(desired_fn):
            return {}
        result: dict[str, dict[str, Any]] = {}
        try:
            entries = list_fn()
        except Exception:
            return {}
        for entry in entries if isinstance(entries, list) else []:
            name = (
                str(entry.get("profile") or entry.get("name") or "").strip().lower()
                if isinstance(entry, dict)
                else str(entry or "").strip().lower()
            )
            if not name:
                continue
            try:
                rev = desired_fn(name)
            except Exception:
                continue
            if not isinstance(rev, dict) or rev.get("revision") is None:
                continue
            if callable(bundle_fn):
                try:
                    if bundle_fn(name, int(rev["revision"])) is None:
                        continue
                except Exception:
                    continue
            result[name] = rev
        return result

    def _enabled_workers(self) -> dict[str, dict[str, Any]]:
        listing = getattr(self.worker_registry, "list", None)
        raw = listing() if callable(listing) else {}
        if not isinstance(raw, dict):
            return {}
        return {
            name: record
            for name, record in sorted(raw.items())
            if isinstance(record, dict) and record.get("enabled", True) is not False
        }

    def inspect_worker(
        self,
        worker: str,
        *,
        desired_sha: str | None = None,
        desired_profiles: dict[str, dict[str, Any]] | None = None,
        desired_rclone_sha: str | None = None,
    ) -> dict[str, Any]:
        if desired_sha is None:
            desired_sha = self._desired_build_sha()
        if desired_profiles is None:
            desired_profiles = self._desired_vault_profiles()
        if desired_rclone_sha is None:
            _, desired_rclone_sha = self._desired_rclone_config()

        cap_fn = getattr(self.worker_dispatcher, "capabilities", None)
        if not callable(cap_fn):
            return {
                "worker": worker,
                "reachable": False,
                "error": "Worker dispatcher tidak mendukung pemeriksaan capabilities.",
                "needs_remediation": False,
            }
        try:
            cap = cap_fn(worker)
        except Exception as exc:
            return {
                "worker": worker,
                "reachable": False,
                "error": str(exc)[:240] or "Worker tidak terjangkau.",
                "build_sha": "",
                "image_outdated": False,
                "local_profiles": [],
                "missing_profiles": [],
                "rclone_config_sha256": "",
                "rclone_outdated": False,
                "active_jobs_count": 0,
                "busy": False,
                "upgrade_agent": {"installed": False},
                "needs_remediation": False,
            }

        cap = cap if isinstance(cap, dict) else {}
        worker_sha = str(cap.get("build_sha") or "").strip().lower()
        image_outdated = bool(desired_sha) and worker_sha != desired_sha
        local_profiles = sorted(
            {
                str(item).strip().lower()
                for item in (cap.get("local_profiles") or cap.get("profiles") or [])
                if str(item).strip()
            }
        )
        missing_profiles = sorted(
            name for name in desired_profiles.keys() if name not in local_profiles
        )
        worker_rclone_sha = str(cap.get("rclone_config_sha256") or "").strip().lower()
        rclone_outdated = bool(desired_rclone_sha) and worker_rclone_sha != desired_rclone_sha
        try:
            active_jobs_count = max(0, int(cap.get("active_jobs_count") or 0))
        except (TypeError, ValueError):
            active_jobs_count = 0
        upgrade_agent = cap.get("upgrade_agent")
        if not isinstance(upgrade_agent, dict):
            upgrade_agent = {"installed": False}

        needs_remediation = image_outdated or bool(missing_profiles) or rclone_outdated
        return {
            "worker": worker,
            "reachable": True,
            "error": "",
            "build_sha": worker_sha,
            "image_outdated": image_outdated,
            "local_profiles": local_profiles,
            "missing_profiles": missing_profiles,
            "rclone_config_sha256": worker_rclone_sha,
            "rclone_outdated": rclone_outdated,
            "active_jobs_count": active_jobs_count,
            "busy": active_jobs_count > 0,
            "upgrade_agent": upgrade_agent,
            "needs_remediation": needs_remediation,
        }

    def fleet_status(self) -> dict[str, Any]:
        desired_sha = self._desired_build_sha()
        desired_profiles = self._desired_vault_profiles()
        _, desired_rclone_sha = self._desired_rclone_config()
        workers = [
            self.inspect_worker(
                name,
                desired_sha=desired_sha,
                desired_profiles=desired_profiles,
                desired_rclone_sha=desired_rclone_sha,
            )
            for name in self._enabled_workers().keys()
        ]
        return {
            "desired_build_sha": desired_sha,
            "desired_profiles": sorted(desired_profiles.keys()),
            "rclone_config_sha256": desired_rclone_sha,
            "auto_reconcile_enabled": self.auto_enabled,
            "auto_reconcile_interval_seconds": self.interval_seconds,
            "last_auto_run_at": self._last_auto_run_at,
            "workers": workers,
        }

    def reconcile_worker(
        self,
        worker: str,
        *,
        apply_image: bool = True,
        apply_profiles: bool = True,
        apply_rclone: bool = True,
        force: bool = False,
        actor_user_id: int | None = None,
        respect_cooldown: bool = False,
    ) -> dict[str, Any]:
        desired_sha = self._desired_build_sha()
        desired_profiles = self._desired_vault_profiles()
        rclone_bytes, desired_rclone_sha = self._desired_rclone_config()

        inspection = self.inspect_worker(
            worker,
            desired_sha=desired_sha,
            desired_profiles=desired_profiles,
            desired_rclone_sha=desired_rclone_sha,
        )
        outcome: dict[str, Any] = {
            "worker": worker,
            "reachable": inspection["reachable"],
            "rclone_action": "skipped",
            "profiles_queued": [],
            "profiles_errors": {},
            "image_action": "skipped",
            "errors": [],
            "inspection": inspection,
        }
        if not inspection["reachable"]:
            outcome["rclone_action"] = "unreachable"
            outcome["image_action"] = "unreachable"
            return outcome

        # 1. Sync rclone.conf if drifted
        if apply_rclone and inspection["rclone_outdated"] and rclone_bytes and desired_rclone_sha:
            sync_fn = getattr(self.worker_dispatcher, "sync_worker_rclone_config", None)
            if callable(sync_fn):
                try:
                    content_b64 = base64.b64encode(rclone_bytes).decode("ascii")
                    sync_fn(worker, content_b64, desired_rclone_sha)
                    outcome["rclone_action"] = "synced"
                except Exception as exc:
                    outcome["rclone_action"] = "failed"
                    outcome["errors"].append(f"rclone: {str(exc)[:180]}")
            else:
                outcome["rclone_action"] = "unsupported"

        # 2. Distribute missing vaulted profiles over HTTPS
        if apply_profiles and inspection["missing_profiles"]:
            dist_store = self.profile_distribution_store
            dist_service = self.profile_distribution_service
            effective_actor = (
                int(actor_user_id) if actor_user_id is not None else self.default_actor_user_id
            )
            if dist_store is not None:
                for profile_name in inspection["missing_profiles"]:
                    rev = desired_profiles.get(profile_name)
                    if not isinstance(rev, dict):
                        continue
                    try:
                        key = f"fleet-auto:{worker}:{profile_name}:r{int(rev['revision'])}"
                        _, created = dist_store.create(
                            actor_user_id=effective_actor or int(rev.get("telegram_user_id") or 0),
                            idempotency_key=key,
                            profile=profile_name,
                            revision=int(rev["revision"]),
                            bundle_sha256=str(rev["bundle_sha256"]),
                            telegram_user_id=int(rev.get("telegram_user_id") or 0),
                            target_workers=[worker],
                        )
                        outcome["profiles_queued"].append(profile_name)
                        if created and dist_service is not None:
                            dist_service.wake()
                    except Exception as exc:
                        outcome["profiles_errors"][profile_name] = str(exc)[:180]
                        outcome["errors"].append(f"profile:{profile_name}: {str(exc)[:140]}")

        # 3. Trigger image upgrade if outdated
        if apply_image and inspection["image_outdated"] and desired_sha:
            if inspection["busy"] and not force:
                outcome["image_action"] = "deferred_busy"
            else:
                now = time.monotonic()
                cooldown_key = (worker, desired_sha)
                with self._lock:
                    last_ts = self._last_upgrade_requested_at.get(cooldown_key, 0.0)
                    in_cooldown = respect_cooldown and (now - last_ts) < self.upgrade_cooldown_seconds
                if in_cooldown:
                    outcome["image_action"] = "cooldown"
                else:
                    upgrade_fn = getattr(self.worker_dispatcher, "request_worker_upgrade", None)
                    if callable(upgrade_fn):
                        try:
                            upgrade_fn(worker, desired_sha, force=force)
                            with self._lock:
                                self._last_upgrade_requested_at[cooldown_key] = now
                            outcome["image_action"] = "upgrade_queued"
                        except Exception as exc:
                            outcome["image_action"] = "failed"
                            outcome["errors"].append(f"upgrade: {str(exc)[:180]}")
                    else:
                        outcome["image_action"] = "unsupported"

        return outcome

    def reconcile_all(
        self,
        *,
        apply_image: bool = True,
        apply_profiles: bool = True,
        apply_rclone: bool = True,
        force: bool = False,
        actor_user_id: int | None = None,
        respect_cooldown: bool = False,
    ) -> dict[str, Any]:
        results = [
            self.reconcile_worker(
                name,
                apply_image=apply_image,
                apply_profiles=apply_profiles,
                apply_rclone=apply_rclone,
                force=force,
                actor_user_id=actor_user_id,
                respect_cooldown=respect_cooldown,
            )
            for name in self._enabled_workers().keys()
        ]
        return {
            "desired_build_sha": self._desired_build_sha(),
            "results": results,
        }
