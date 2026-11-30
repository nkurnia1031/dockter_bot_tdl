from __future__ import annotations

import logging
import re
import shutil
import threading
import time
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tme3bot.domain.models import utc_now
from tme3bot.infrastructure.http_client import request_json
from tme3bot.tdl import (
    tdl_access_denial_code,
    tdl_session_denial_code,
    tdl_upload_no_progress_bytes,
    tdl_write_denial_code,
)
from tme3bot.worker.tts_pipeline import TtsCancelled, TtsError, TtsPipeline

LOGGER = logging.getLogger(__name__)
_SAFE_JOB = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
_SAFE_ARTIFACT = re.compile(r"^[a-f0-9]{48}$")
_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}


def _truncate_utf8(value: str, max_bytes: int) -> str:
    output: list[str] = []
    used = 0
    for char in value:
        size = len(char.encode("utf-8"))
        if used + size > max_bytes:
            break
        output.append(char)
        used += size
    return "".join(output)


def tts_delivery_filename(title: str, part_index: int, total_parts: int) -> str:
    """Build a portable audio filename from the user-visible TTS title."""
    stem = unicodedata.normalize("NFC", str(title or "")).strip()
    stem = _UNSAFE_FILENAME.sub("_", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    if stem.lower().endswith(".mp3"):
        stem = stem[:-4].rstrip(" .")
    part = f" ({int(part_index)} of {int(total_parts)})" if int(total_parts) > 1 else ""
    suffix = f"{part}.mp3"
    stem = _truncate_utf8(stem, 220 - len(suffix.encode("utf-8"))).rstrip(" .")
    if not stem:
        stem = "Audio TTS"
    if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        stem = f"_{stem}"
    return f"{stem}{suffix}"


class TtsExecutorMixin:
    def _tts_pipeline(self) -> TtsPipeline:
        settings = self.runtime_settings.tts_settings()
        return TtsPipeline.from_config(SimpleNamespace(**settings))

    def tts_health(self) -> dict[str, Any]:
        pipeline = self._tts_pipeline()
        health = pipeline.diagnostics()
        available = getattr(self, "available_export_profiles", None)
        available_profiles = available() if callable(available) else self.available_storage_profiles()
        helpers = health.get("helpers")
        helpers_ready = bool(health.get("helpers_ready")) and isinstance(helpers, list) and len(helpers) == 3 and all(
            isinstance(item, dict) and item.get("status") == "ready" for item in helpers
        )
        health["helpers_ready"] = helpers_ready
        health["available_profiles"] = available_profiles
        # Profile send access is destination-specific and verified separately
        # by the backend. Capability reports local sessions and helper health.
        health["tts_profiles"] = available_profiles
        health["ready"] = helpers_ready
        return health

    def recover_tts_helper(self, slot: int) -> dict[str, Any]:
        return self._tts_pipeline().recover_helper(slot)

    def _tts_artifact_directory(self, job_id: str) -> Path:
        if not _SAFE_JOB.fullmatch(job_id):
            raise TtsError("ID job tidak valid")
        return Path(self.config.tts_data_root).resolve() / job_id

    def tts_artifact_path(self, job_id: str, artifact_ref: str) -> Path | None:
        if not _SAFE_ARTIFACT.fullmatch(str(artifact_ref)):
            return None
        root = Path(self.config.tts_data_root).resolve()
        candidate = (self._tts_artifact_directory(job_id) / f"artifact-{artifact_ref}.mp3").resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def delete_tts_artifacts(self, job_id: str) -> bool:
        root = self._tts_artifact_directory(job_id)
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)
        return not root.exists()

    @staticmethod
    def _prepare_tts_upload_file(
        artifact_path: Path, title: str, part_index: int, total_parts: int
    ) -> Path:
        """Keep the opaque artifact for retries, and upload a title-named copy."""
        outgoing = artifact_path.parent / "outgoing"
        outgoing.mkdir(parents=True, exist_ok=True)
        target = outgoing / tts_delivery_filename(title, part_index, total_parts)
        try:
            shutil.copyfile(artifact_path, target)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return target

    def _tts(self, command: dict[str, Any]) -> dict[str, Any]:
        job_id = str(command["job_id"])
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        title = str(payload.get("title") or "Audio TTS").strip()[:200] or "Audio TTS"
        text = str(payload.get("text") or "")
        worker_name = str(command.get("worker") or self.config.backup_node_name)
        root = self._tts_artifact_directory(job_id)
        pipeline = self._tts_pipeline()
        if not pipeline.ready():
            raise TtsError(
                "TTS_HELPER_UNAVAILABLE: tiga helper TTS dan jalur Tor harus siap",
                code="TTS_HELPER_UNAVAILABLE",
            )
        pause_event = self._pause_events.setdefault(job_id, threading.Event())
        last_phase = {"value": "starting"}

        def emit(event: dict[str, Any]) -> None:
            phase = str(event.get("phase") or "synthesizing")
            current = int(event.get("current") or 0)
            total = int(event.get("total") or 0)
            progress = {
                "phase": phase,
                "message": {
                    "synthesizing": "Membuat audio",
                    "merging": "Menggabungkan audio",
                    "telegram_delivery": "Mengirim audio lewat TDL",
                }.get(phase, "Memproses TTS"),
                "character_count": len(text),
                "part_count": total,
                "parts_completed": current,
                "item": {
                    "index": int(event.get("part") or current),
                    "total": total,
                    "percent": round(current * 100 / total, 1) if total else 0,
                },
                "overall": {
                    "current": current,
                    "total": total,
                    "percent": round(current * 100 / total, 1) if total else 0,
                    "unit": "bagian",
                },
                "indeterminate": not bool(total),
            }
            changed = last_phase["value"] != phase
            last_phase["value"] = phase
            self.publisher.emit(
                job_id,
                "running",
                "tts.phase" if changed else "progress.snapshot",
                progress=progress,
                transient=not changed,
            )
            self._append_job_log(
                f"[TTS] fase={phase} bagian={current}/{total} karakter={len(text)}"
            )

        def publish_paused() -> None:
            phase = last_phase["value"]
            self.publisher.emit(
                job_id,
                "paused",
                "paused",
                progress={
                    "phase": phase,
                    "paused_phase": phase,
                    "pause_kind": "worker",
                    "character_count": len(text),
                    "message": "TTS dijeda setelah batch selesai",
                },
            )
            self._append_job_log("[TTS] pause aktif setelah batch selesai")

        try:
            emit({"phase": "synthesizing", "current": 0, "total": 0})
            result = pipeline.synthesize(
                job_id,
                text,
                root,
                on_progress=emit,
                pause_event=pause_event,
                is_cancelled=lambda: self._job_cancelled(job_id),
                on_paused=publish_paused,
            )
            self._append_job_log(
                f"[TTS] sintesis selesai bagian={result['part_count']} karakter={result['character_count']}"
            )
            registration = request_json(
                self.config.live_backend_origin(),
                self.config.backend_internal_token,
                "POST",
                "/internal/v1/tts/artifacts/ready",
                {
                    "job_id": job_id,
                    "title": title,
                    "worker": worker_name,
                    "parts": [
                        {
                            "artifact_ref": item["artifact_ref"],
                            "part_index": item["part_index"],
                            "total_parts": item["total_parts"],
                            "byte_size": item["byte_size"],
                        }
                        for item in result["artifacts"]
                    ],
                },
                timeout=30,
            )
            target_chat = str(registration.get("chat_ref") or "").strip()
            if not target_chat:
                raise TtsError("Chat tujuan TDL TTS belum dikonfigurasi")
            # The destination is an internal setting. Keep it available to
            # command-audit redaction without publishing it in progress/log
            # payloads.
            secrets = getattr(self._job_log, "secrets", None)
            if isinstance(secrets, list) and target_chat not in secrets:
                secrets.append(target_chat)
            selected_profile = str(command["profile"]).strip().lower()
            raw_sender_profiles = payload.get("_tdl_sender_profiles")
            sender_profiles = [
                str(item).strip().lower()
                for item in raw_sender_profiles
                if str(item).strip()
            ] if isinstance(raw_sender_profiles, list) else []
            use_worker_inventory = payload.get("_tdl_sender_profiles_use_worker_inventory") is True
            if use_worker_inventory:
                list_profiles = getattr(self.profile_manager, "list_profiles", None)
                local_profiles = list_profiles() if callable(list_profiles) else []
                sender_profiles = [
                    str(item).strip().lower()
                    for item in local_profiles
                    if str(item).strip()
                ]
                sender_profiles = list(dict.fromkeys(sender_profiles))
                if not sender_profiles:
                    raise TtsError(
                        "Worker tidak menemukan profil lokal untuk mengirim TTS melalui TDL.",
                        code="TTS_PROFILE_UNAVAILABLE",
                    )
                if selected_profile not in sender_profiles:
                    selected_profile = sender_profiles[0]
            elif selected_profile not in sender_profiles:
                sender_profiles.insert(0, selected_profile)
            sender_profiles = list(dict.fromkeys(sender_profiles))
            reconcile_delivery = bool(payload.get("_tts_reconcile_delivery"))
            runtime = self.profile_manager.runtime(selected_profile)
            verifier = self._telegram_upload_verifier(job_id)
            pending_upload_verifications: list[tuple[str, Any]] = []
            preserve_artifacts_for_reconciliation = False
            self._append_job_log(
                f"[TTS] mengirim lewat TDL profile={runtime.name} parts={len(result['artifacts'])}"
            )

            def save_delivery_result(
                delivery_id: str,
                *,
                delivered: bool,
                reconciliation_required: bool = False,
                verification_pending: bool = False,
                upload_in_progress: bool = False,
                uploaded_at: float | None = None,
                sender_profile: str | None = None,
            ) -> None:
                request_json(
                    self.config.live_backend_origin(),
                    self.config.backend_internal_token,
                    "PATCH",
                    f"/internal/v1/tts/deliveries/{delivery_id}/worker-result",
                    {
                        "worker": worker_name,
                        "delivered": delivered,
                        "reconciliation_required": reconciliation_required,
                        "verification_pending": verification_pending,
                        "upload_in_progress": upload_in_progress,
                        "uploaded_at": uploaded_at,
                        "sender_profile": sender_profile,
                    },
                    timeout=10,
                )

            def finalize_upload_verifications() -> bool:
                if not pending_upload_verifications:
                    return True
                verifier.finalize()
                all_verified = True
                for delivery_id, verification in pending_upload_verifications:
                    if verification.status == "verified" and verification.message_id is not None:
                        save_delivery_result(delivery_id, delivered=True)
                    else:
                        all_verified = False
                        save_delivery_result(
                            delivery_id,
                            delivered=False,
                            reconciliation_required=True,
                            uploaded_at=verification.uploaded_at,
                            sender_profile=verification.profile,
                        )
                pending_upload_verifications.clear()
                return all_verified

            def cancel_remaining_deliveries() -> None:
                nonlocal preserve_artifacts_for_reconciliation
                # An upload accepted by TDL must not disappear into "cancelled"
                # just because cancellation arrived before its final batch check.
                # If persistence of the verification result fails, the backend
                # retains its uploaded_at/profile claim so a retry can verify it.
                if pending_upload_verifications:
                    try:
                        preserve_artifacts_for_reconciliation = not finalize_upload_verifications()
                    except Exception:
                        preserve_artifacts_for_reconciliation = True
                        self._append_job_log(
                            "[TTS] finalisasi verifikasi tertunda gagal saat pembatalan; bukti upload dipertahankan untuk retry"
                        )
                try:
                    state = request_json(
                        self.config.live_backend_origin(),
                        self.config.backend_internal_token,
                        "GET",
                        f"/internal/v1/tts/jobs/{job_id}/delivery?worker={worker_name}",
                        timeout=10,
                    )
                    if int(state.get("unverified_uploaded_parts") or 0) > 0:
                        preserve_artifacts_for_reconciliation = True
                except Exception:
                    # If the outbox cannot be read during cancellation, retain
                    # artifacts rather than risk deleting the source for a
                    # durable accepted-but-unverified delivery.
                    preserve_artifacts_for_reconciliation = True
                    self._append_job_log(
                        "[TTS] status outbox tidak tersedia saat pembatalan; artefak dipertahankan"
                    )
                request_json(
                    self.config.live_backend_origin(),
                    self.config.backend_internal_token,
                    "POST",
                    f"/internal/v1/tts/jobs/{job_id}/cancel-delivery",
                    {"worker": worker_name},
                    timeout=10,
                )

            while True:
                if self._job_cancelled(job_id):
                    cancel_remaining_deliveries()
                    raise TtsCancelled("Job TTS dibatalkan")
                if pause_event.is_set():
                    publish_paused()
                    self._wait_if_paused(job_id)
                pending = request_json(
                    self.config.live_backend_origin(),
                    self.config.backend_internal_token,
                    "GET",
                    f"/internal/v1/tts/deliveries/worker-pending?worker={worker_name}&job_id={job_id}&limit=1",
                    timeout=10,
                )
                items = pending.get("items") if isinstance(pending, dict) else []
                if isinstance(items, list) and items:
                    item = items[0] if isinstance(items[0], dict) else {}
                    delivery_id = str(item.get("id") or "")
                    artifact_ref = str(item.get("artifact_ref") or "")
                    part_index = int(item.get("part_index") or 1)
                    total_parts = int(item.get("total_parts") or len(result["artifacts"]))
                    if not delivery_id:
                        raise TtsError("ID delivery TTS tidak tersedia")
                    if self._job_cancelled(job_id):
                        cancel_remaining_deliveries()
                        raise TtsCancelled("Job TTS dibatalkan")
                    caption = (
                        title
                        if total_parts == 1
                        else f"{title} ({part_index}/{total_parts})"
                    )
                    if item.get("verification_pending") is True:
                        try:
                            uploaded_at = float(item.get("uploaded_at"))
                            sender_profile = str(item.get("sender_profile") or "").strip().lower()
                            if not sender_profile:
                                raise ValueError("sender profile missing")
                            verification = verifier.record_upload(
                                profile=sender_profile,
                                chat_ref=target_chat,
                                filename=tts_delivery_filename(title, part_index, total_parts),
                                caption=caption,
                                uploaded_at=uploaded_at,
                            )
                        except (TypeError, ValueError):
                            save_delivery_result(
                                delivery_id,
                                delivered=False,
                                reconciliation_required=True,
                            )
                            raise TtsError(
                                "Data waktu/profil upload tidak tersedia; bagian audio tetap ambigu.",
                                code="TTS_DELIVERY_RECONCILIATION_FAILED",
                            ) from None
                        if verification.status == "verified":
                            save_delivery_result(delivery_id, delivered=True)
                        else:
                            save_delivery_result(
                                delivery_id,
                                delivered=False,
                                verification_pending=True,
                                uploaded_at=uploaded_at,
                                sender_profile=sender_profile,
                            )
                            pending_upload_verifications.append((delivery_id, verification))
                        continue
                    if (
                        (reconcile_delivery or item.get("upload_in_progress") is True)
                        and not item.get("first_attempt")
                        and not item.get("safe_retry")
                    ):
                        prior_uploaded_at = item.get("uploaded_at")
                        prior_sender = str(item.get("sender_profile") or "").strip().lower()
                        if (
                            (
                                item.get("reconciliation_pending") is not True
                                and item.get("upload_in_progress") is not True
                            )
                            or prior_uploaded_at is None
                            or not prior_sender
                        ):
                            save_delivery_result(
                                delivery_id,
                                delivered=False,
                                reconciliation_required=True,
                            )
                            raise TtsError(
                                "Waktu/profil upload asal tidak tersedia; bagian lama tetap ambigu dan tidak dikirim ulang.",
                                code="TTS_DELIVERY_RECONCILIATION_FAILED",
                            )

                        created_timestamp = float(prior_uploaded_at)
                        retry_sender_profiles = [prior_sender]
                        time_start = int(created_timestamp) - 60
                        time_end = (
                            int(time.time()) + 60
                            if item.get("upload_in_progress") is True
                            else int(created_timestamp) + 60
                        )

                        accessible_profile: str | None = None
                        denied_profiles: set[str] = set()
                        existing_message_id: int | None = None
                        for sender_profile in retry_sender_profiles:
                            try:
                                sender_runtime = self.profile_manager.runtime(sender_profile)
                                with sender_runtime.export_operation_lock:
                                    with self._capture_tdl_output(
                                        sender_runtime.export_tdl_client,
                                        command_callback=self._command_callback(
                                            profile=sender_profile, runtime="tts"
                                        ),
                                    ):
                                        existing = verifier.find_existing_upload(
                                            profile=sender_profile,
                                            chat_ref=target_chat,
                                            filename=tts_delivery_filename(
                                                title, part_index, total_parts
                                            ),
                                            caption=caption,
                                            start=time_start,
                                            end=time_end,
                                            reference_time=created_timestamp,
                                        )
                                        existing_message_id = existing.message_id
                            except Exception as lookup_error:
                                denial = tdl_access_denial_code(lookup_error)
                                if denial:
                                    denied_profiles.add(sender_profile)
                                    self.publisher.emit(
                                        job_id,
                                        "running",
                                        "tdl_access.profile_denied",
                                        result={
                                            "profile": sender_profile,
                                            "error_code": denial,
                                        },
                                    )
                                    self._append_job_log(
                                        f"[TTS] akses pemeriksaan ditolak profile={sender_profile} code={denial}; mencoba profil berikutnya"
                                    )
                                    continue
                                save_delivery_result(
                                    delivery_id,
                                    delivered=False,
                                    reconciliation_required=True,
                                )
                                self._append_job_log(
                                    f"[TTS] pemeriksaan ulang ambigu profile={sender_profile} error={type(lookup_error).__name__}"
                                )
                                raise TtsError(
                                    "Pemeriksaan chat tujuan gagal atau tidak lengkap; bagian audio ditahan agar tidak terkirim ganda.",
                                    code="TTS_DELIVERY_RECONCILIATION_FAILED",
                                ) from None

                            accessible_profile = sender_profile
                            break

                        if accessible_profile is None:
                            save_delivery_result(
                                delivery_id,
                                delivered=False,
                                reconciliation_required=True,
                            )
                            self._append_job_log(
                                "[TTS] tidak ada profil lokal yang dapat mengakses chat tujuan melalui TDL"
                            )
                            raise TtsError(
                                "Tidak ada profil lokal yang dapat mengakses chat tujuan melalui TDL. Periksa akses channel pada profil worker.",
                                code="TTS_CHANNEL_UNAVAILABLE",
                            )

                        selected_profile = accessible_profile
                        sender_profiles = [
                            accessible_profile,
                            *[
                                profile
                                for profile in sender_profiles
                                if profile != accessible_profile and profile not in denied_profiles
                            ],
                        ]
                        if existing_message_id is not None:
                            save_delivery_result(delivery_id, delivered=True)
                            self._append_job_log(
                                f"[TTS] bagian={part_index}/{total_parts} sudah ditemukan di chat tujuan melalui TDL; upload dilewati"
                            )
                            state = request_json(
                                self.config.live_backend_origin(),
                                self.config.backend_internal_token,
                                "GET",
                                f"/internal/v1/tts/jobs/{job_id}/delivery?worker={worker_name}",
                                timeout=10,
                            )
                            delivered = int(state.get("delivered_parts") or 0)
                            total = int(state.get("total_parts") or len(result["artifacts"]))
                            emit({"phase": "telegram_delivery", "current": delivered, "total": total})
                            if state.get("status") == "delivered":
                                self.delete_tts_artifacts(job_id)
                                return {
                                    "title": title,
                                    "character_count": result["character_count"],
                                    "part_count": result["part_count"],
                                    "delivered_parts": delivered,
                                    "sender_profile": selected_profile,
                                }
                            continue

                    artifact_path = self.tts_artifact_path(job_id, artifact_ref)
                    if artifact_path is None:
                        # A retry regenerates artifacts, while the outbox may
                        # retain the old ref for an upload whose send result
                        # was ambiguous. Once export proves the file absent,
                        # use the newly generated artifact for the resend.
                        regenerated = next(
                            (
                                artifact
                                for artifact in result["artifacts"]
                                if int(artifact.get("part_index") or 0) == part_index
                            ),
                            None,
                        )
                        if isinstance(regenerated, dict):
                            artifact_ref = str(regenerated.get("artifact_ref") or "")
                            artifact_path = self.tts_artifact_path(job_id, artifact_ref)
                    if artifact_path is None:
                        save_delivery_result(
                            delivery_id,
                            delivered=False,
                            reconciliation_required=reconcile_delivery,
                        )
                        raise TtsError("Artifact TTS tidak tersedia untuk pengiriman")

                    upload_started = False
                    uploaded_at: float | None = None
                    uploaded_profile: str | None = None
                    upload_verification = None
                    try:
                        self._append_job_log(
                            f"[TTS] upload TDL bagian={part_index}/{total_parts}"
                        )
                        upload_path = self._prepare_tts_upload_file(
                            artifact_path, title, part_index, total_parts
                        )
                        try:
                            uploaded = False
                            last_denial = None
                            for sender_index, sender_profile in enumerate(sender_profiles):
                                sender_runtime = self.profile_manager.runtime(sender_profile)
                                try:
                                    attempt_at = time.time()
                                    save_delivery_result(
                                        delivery_id,
                                        delivered=False,
                                        verification_pending=True,
                                        upload_in_progress=True,
                                        uploaded_at=attempt_at,
                                        sender_profile=sender_profile,
                                    )
                                    uploaded_at = attempt_at
                                    uploaded_profile = sender_profile
                                    upload_started = True
                                    with sender_runtime.export_operation_lock:
                                        with self._capture_tdl_output(
                                            sender_runtime.export_tdl_client,
                                            command_callback=self._command_callback(
                                                profile=sender_profile, runtime="tts"
                                            ),
                                        ):
                                            sender_runtime.export_tdl_client.upload(
                                                upload_path,
                                                target_chat,
                                                caption,
                                            )
                                    if sender_profile != selected_profile:
                                        self._append_job_log(
                                            f"[TTS] memakai profil pengirim cadangan={sender_profile} setelah penolakan izin eksplisit"
                                        )
                                        selected_profile = sender_profile
                                    uploaded_at = time.time()
                                    save_delivery_result(
                                        delivery_id,
                                        delivered=False,
                                        verification_pending=True,
                                        upload_in_progress=False,
                                        uploaded_at=uploaded_at,
                                        sender_profile=sender_profile,
                                    )
                                    uploaded = True
                                    break
                                except Exception as send_error:
                                    denial = (
                                        tdl_write_denial_code(send_error)
                                        or tdl_session_denial_code(send_error)
                                    )
                                    if denial:
                                        self.publisher.emit(
                                            job_id,
                                            "running",
                                            "tdl_access.profile_denied",
                                            result={
                                                "profile": sender_profile,
                                                "error_code": denial,
                                            },
                                        )
                                    if denial and sender_index + 1 < len(sender_profiles):
                                        last_denial = denial
                                        self._append_job_log(
                                            f"[TTS] profil pengirim ditolak={sender_profile} code={denial}; mencoba profil berikutnya"
                                        )
                                        continue
                                    no_progress_bytes = tdl_upload_no_progress_bytes(send_error)
                                    if no_progress_bytes is not None:
                                        if no_progress_bytes > 0:
                                            attempt_verification = verifier.record_upload(
                                                profile=sender_profile,
                                                chat_ref=target_chat,
                                                filename=upload_path.name,
                                                caption=caption,
                                                uploaded_at=attempt_at,
                                            )
                                            if attempt_verification.status == "verified":
                                                upload_verification = attempt_verification
                                                uploaded_at = attempt_at
                                                uploaded_profile = sender_profile
                                                save_delivery_result(
                                                    delivery_id,
                                                    delivered=True,
                                                )
                                                uploaded = True
                                                break
                                            if attempt_verification.error_code:
                                                save_delivery_result(
                                                    delivery_id,
                                                    delivered=False,
                                                    reconciliation_required=True,
                                                    uploaded_at=attempt_at,
                                                    sender_profile=sender_profile,
                                                )
                                                raise TtsError(
                                                    "Upload sempat mentransfer data, tetapi Export tidak dapat memastikan hasilnya.",
                                                    code="TTS_DELIVERY_RECONCILIATION_FAILED",
                                                ) from None
                                            attempt_verification.status = "not_found"

                                        # A byte-stall with no confirmed chat message is
                                        # safe to try on the next selected profile.
                                        upload_started = False
                                        uploaded_at = None
                                        uploaded_profile = None
                                        save_delivery_result(
                                            delivery_id,
                                            delivered=False,
                                            verification_pending=False,
                                            upload_in_progress=False,
                                            uploaded_at=None,
                                            sender_profile=None,
                                        )
                                        if sender_index + 1 < len(sender_profiles):
                                            self._append_job_log(
                                                f"[TTS] tidak ada pertambahan byte untuk profil={sender_profile}; mencoba profil berikutnya"
                                            )
                                            continue
                                        raise TtsError(
                                            "Tidak ada pertambahan byte pada semua profil pengirim; bagian audio dinyatakan gagal.",
                                            code="TTS_UPLOAD_NO_PROGRESS_ALL_PROFILES",
                                        ) from None
                                    if denial:
                                        if reconcile_delivery:
                                            raise TtsError(
                                                "Tidak ada profil lokal yang dapat mengirim ke chat tujuan melalui TDL. Periksa akses channel pada profil worker.",
                                                code="TTS_CHANNEL_UNAVAILABLE",
                                            ) from None
                                        raise TtsError(
                                            f"{denial}: pengiriman TDL ditolak untuk profil pengirim.",
                                            code=denial,
                                        ) from None
                                    raise
                            if not uploaded:
                                raise TtsError(
                                    f"Semua profil pengirim ditolak ({last_denial or 'TDL_WRITE_FORBIDDEN'})."
                                )
                        finally:
                            upload_path.unlink(missing_ok=True)
                    except Exception as exc:
                        denial = tdl_write_denial_code(exc) or tdl_session_denial_code(exc)
                        known_not_accepted = bool(denial) or (
                            isinstance(exc, TtsError)
                            and exc.code == "TTS_CHANNEL_UNAVAILABLE"
                        ) or not upload_started
                        try:
                            save_delivery_result(
                                delivery_id,
                                delivered=False,
                                reconciliation_required=not known_not_accepted,
                                upload_in_progress=not known_not_accepted and upload_started,
                                uploaded_at=None if known_not_accepted else uploaded_at,
                                sender_profile=None if known_not_accepted else uploaded_profile,
                            )
                        except Exception:
                            LOGGER.warning(
                                "Could not persist failed TDL delivery job=%s part=%s",
                                job_id[:8],
                                part_index,
                            )
                        if (
                            isinstance(exc, TtsError)
                            and exc.code == "TTS_CHANNEL_UNAVAILABLE"
                        ):
                            raise exc
                        if denial:
                            raise TtsError(
                                f"{denial}: pengiriman TDL ditolak untuk profil pengirim.",
                                code=denial,
                            ) from None
                        raise TtsError(f"Pengiriman TDL gagal ({type(exc).__name__})") from None
                    if uploaded_at is None or uploaded_profile is None:
                        save_delivery_result(
                            delivery_id,
                            delivered=False,
                            reconciliation_required=True,
                        )
                        raise TtsError(
                            "TDL menerima upload tanpa metadata waktu/profil untuk verifikasi.",
                            code="TTS_DELIVERY_RECONCILIATION_FAILED",
                        )
                    verification = upload_verification or verifier.record_upload(
                        profile=uploaded_profile,
                        chat_ref=target_chat,
                        filename=upload_path.name,
                        caption=caption,
                        uploaded_at=uploaded_at,
                    )
                    if verification.status == "verified":
                        save_delivery_result(delivery_id, delivered=True)
                    else:
                        save_delivery_result(
                            delivery_id,
                            delivered=False,
                            verification_pending=True,
                            uploaded_at=uploaded_at,
                            sender_profile=uploaded_profile,
                        )
                        pending_upload_verifications.append((delivery_id, verification))
                    state = request_json(
                        self.config.live_backend_origin(),
                        self.config.backend_internal_token,
                        "GET",
                        f"/internal/v1/tts/jobs/{job_id}/delivery?worker={worker_name}",
                        timeout=10,
                    )
                    delivered = int(state.get("delivered_parts") or 0)
                    total = int(state.get("total_parts") or len(result["artifacts"]))
                    emit({"phase": "telegram_delivery", "current": delivered, "total": total})
                    if state.get("status") == "delivered":
                        self._append_job_log("[TTS] seluruh bagian terkirim lewat TDL")
                        self.delete_tts_artifacts(job_id)
                        return {
                            "title": title,
                            "character_count": result["character_count"],
                            "part_count": result["part_count"],
                            "delivered_parts": delivered,
                            "sender_profile": selected_profile,
                        }
                    continue
                state = request_json(
                    self.config.live_backend_origin(),
                    self.config.backend_internal_token,
                    "GET",
                    f"/internal/v1/tts/jobs/{job_id}/delivery?worker={worker_name}",
                    timeout=10,
                )
                if state.get("status") == "delivered":
                    self._append_job_log("[TTS] seluruh bagian terkirim lewat TDL")
                    self.delete_tts_artifacts(job_id)
                    return {
                        "title": title,
                        "character_count": result["character_count"],
                        "part_count": result["part_count"],
                        "delivered_parts": int(state.get("delivered_parts") or len(result["artifacts"])),
                        "sender_profile": selected_profile,
                    }
                if pending_upload_verifications:
                    self._append_job_log(
                        "[TTS] semua bagian batch selesai dikirim; memverifikasi ulang bagian yang belum cocok"
                    )
                    all_verified = finalize_upload_verifications()
                    state = request_json(
                        self.config.live_backend_origin(),
                        self.config.backend_internal_token,
                        "GET",
                        f"/internal/v1/tts/jobs/{job_id}/delivery?worker={worker_name}",
                        timeout=10,
                    )
                    if all_verified and state.get("status") == "delivered":
                        self._append_job_log("[TTS] seluruh bagian terverifikasi lewat ekspor waktu")
                        self.delete_tts_artifacts(job_id)
                        return {
                            "title": title,
                            "character_count": result["character_count"],
                            "part_count": result["part_count"],
                            "delivered_parts": int(state.get("delivered_parts") or len(result["artifacts"])),
                            "sender_profile": selected_profile,
                        }
                    if not all_verified:
                        raise TtsError(
                            "Sebagian audio belum ditemukan pada ekspor waktu setelah verifikasi batch; bagian tersebut tidak dikirim ulang.",
                            code="TTS_DELIVERY_NOT_VERIFIED",
                        )
                if state.get("status") in {"cancelled", "failed"}:
                    raise TtsCancelled("Job TTS dibatalkan") if state.get("status") == "cancelled" else TtsError("Delivery TTS gagal")
                delivered = int(state.get("delivered_parts") or 0)
                total = int(state.get("total_parts") or len(result["artifacts"]))
                emit({"phase": "telegram_delivery", "current": delivered, "total": total})
                time.sleep(3.0)
        except TtsCancelled:
            if not preserve_artifacts_for_reconciliation:
                self.delete_tts_artifacts(job_id)
            raise
        except TtsError:
            raise
        except Exception as exc:
            LOGGER.warning(
                "TTS job failed job=%s error_type=%s",
                job_id[:8],
                type(exc).__name__,
            )
            # Filesystem and transport exceptions can contain local paths or
            # response bodies; keep those details out of public job errors.
            raise TtsError(f"Proses TTS gagal ({type(exc).__name__})") from None
