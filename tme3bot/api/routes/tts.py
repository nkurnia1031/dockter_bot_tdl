from __future__ import annotations

import re
from typing import Any

from fastapi import Depends, Query, Request
from fastapi.responses import StreamingResponse

from tme3bot.api.schemas import JobResponse, TtsJobRequest
from tme3bot.api.activity import track_activity_jobs
from tme3bot.domain.models import DomainError

_ARTIFACT_REF = re.compile(r"^[a-f0-9]{48}$")
_ACTIVE = {"queued", "dispatched", "running", "paused"}


def _tts_chat_ref(context) -> str:
    values = context.runtime_settings.get() if context.runtime_settings is not None else {}
    return str(
        values.get("telegram_tts_chat_id")
        if "telegram_tts_chat_id" in values
        else getattr(context.config, "telegram_tts_chat_id", "")
    ).strip()


def register_tts(app, context, *, current_actor, job_dict, require_internal, require_service):
    @app.get("/api/v1/tts/workers")
    def list_tts_workers(actor=Depends(current_actor)):
        del actor
        items = context.control_plane.tts_worker_statuses(destination=_tts_chat_ref(context))
        return {
            "items": items,
            "worker_selection_required": str(
                getattr(context.config, "gateway_mode", "full") or "full"
            ).strip().lower() == "lite",
        }

    @app.get("/api/v1/diagnostics/tts/logs")
    def tts_diagnostic_logs(limit: int = Query(100, ge=1, le=500), actor=Depends(current_actor)):
        provisioner = context.profile_provisioner
        if provisioner is None:
            raise DomainError(
                "DIAGNOSTIC_LOGS_UNAVAILABLE",
                "Log diagnosis belum tersedia.",
                status_code=503,
            )
        return {"items": provisioner.store.diagnostic_logs(actor.telegram_user_id, "tts", limit)}

    @app.post("/api/v1/tts/jobs", response_model=JobResponse)
    def submit_tts(body: TtsJobRequest, request: Request, actor=Depends(current_actor)):
        title = body.title.strip()
        text = body.text.strip()
        if not title:
            raise DomainError("TTS_TITLE_REQUIRED", "Judul wajib diisi.", status_code=422)
        if not text:
            raise DomainError("TTS_TEXT_REQUIRED", "Teks wajib diisi.", status_code=422)
        chat_ref = _tts_chat_ref(context)
        if not chat_ref:
            raise DomainError(
                "TTS_CHAT_UNAVAILABLE",
                "Chat tujuan TTS belum dikonfigurasi.",
                status_code=503,
            )
        job = context.control_plane.submit_job(
            actor,
            "tts",
            {"title": title, "text": text},
            profile=actor.profile,
            worker=body.worker,
            private_job_values={"telegram_tts_chat_id": chat_ref},
        )
        track_activity_jobs(request, job)
        return job_dict(job)

    @app.post("/api/v1/tts/jobs/{job_id}/retry", response_model=JobResponse)
    def retry_tts(job_id: str, actor=Depends(current_actor)):
        return job_dict(context.control_plane.retry_tts_job(actor, job_id))

    @app.post(
        "/internal/v1/tts/artifacts/ready",
        include_in_schema=False,
        dependencies=[Depends(require_internal)],
    )
    def tts_artifacts_ready(body: dict[str, Any]):
        job_id = str(body.get("job_id") or "")
        job = context.control_plane.jobs.get(job_id)
        if job is None or job.kind != "tts":
            raise DomainError("TTS_JOB_NOT_FOUND", "Job TTS tidak ditemukan.", status_code=404)
        worker = str(body.get("worker") or "").strip().lower()
        if worker != job.worker.lower():
            raise DomainError("JOB_WORKER_MISMATCH", "Artifact berasal dari worker yang bukan pemilik job.", status_code=403)
        if job.status.terminal or job.status.value == "cancelled":
            raise DomainError("TTS_JOB_TERMINAL", "Job TTS sudah tidak menerima artifact.", status_code=409)
        parts = body.get("parts")
        if not isinstance(parts, list) or not parts or len(parts) > 10_000:
            raise DomainError("TTS_ARTIFACTS_INVALID", "Daftar artifact TTS tidak valid.", status_code=422)
        normalized = []
        total = len(parts)
        for expected_index, item in enumerate(parts, start=1):
            if not isinstance(item, dict):
                raise DomainError("TTS_ARTIFACTS_INVALID", "Metadata artifact TTS tidak valid.", status_code=422)
            ref = str(item.get("artifact_ref") or "")
            if not _ARTIFACT_REF.fullmatch(ref):
                raise DomainError("TTS_ARTIFACTS_INVALID", "Referensi artifact TTS tidak valid.", status_code=422)
            try:
                part_index = int(item.get("part_index"))
                total_parts = int(item.get("total_parts"))
                byte_size = int(item.get("byte_size"))
            except (TypeError, ValueError) as exc:
                raise DomainError("TTS_ARTIFACTS_INVALID", "Ukuran artifact TTS tidak valid.", status_code=422) from exc
            if part_index != expected_index or total_parts != total or not 0 < byte_size <= 48_000_000:
                raise DomainError("TTS_ARTIFACTS_INVALID", "Urutan atau ukuran artifact TTS tidak valid.", status_code=422)
            normalized.append({"artifact_ref": ref, "part_index": part_index, "total_parts": total, "byte_size": byte_size})
        count = context.control_plane.jobs.create_tts_deliveries(
            job.id,
            job.worker,
            str(job.payload.get("title") or "Audio TTS"),
            normalized,
        )
        pinned_chat_ref = context.control_plane.private_job_value(
            job.id, "telegram_tts_chat_id"
        )
        return {
            "registered_parts": count,
            "chat_ref": pinned_chat_ref or _tts_chat_ref(context),
        }

    @app.get(
        "/internal/v1/tts/jobs/{job_id}/delivery",
        include_in_schema=False,
        dependencies=[Depends(require_internal)],
    )
    def tts_delivery_state(job_id: str, worker: str = Query(..., min_length=1, max_length=253)):
        job = context.control_plane.jobs.get(job_id)
        if job is None or job.kind != "tts":
            raise DomainError("TTS_JOB_NOT_FOUND", "Job TTS tidak ditemukan.", status_code=404)
        if worker.strip().lower() != job.worker.lower():
            raise DomainError("JOB_WORKER_MISMATCH", "Worker bukan pemilik job TTS.", status_code=403)
        summary = context.control_plane.jobs.tts_delivery_summary(job_id)
        status = "pending"
        if job.status.value == "cancelled" or summary["cancelled_parts"]:
            status = "cancelled"
        elif job.status.value == "failed":
            status = "failed"
        elif summary["total_parts"] and summary["delivered_parts"] == summary["total_parts"]:
            status = "delivered"
        return {"status": status, **summary}

    @app.post(
        "/internal/v1/tts/jobs/{job_id}/cancel-delivery",
        include_in_schema=False,
        dependencies=[Depends(require_internal)],
    )
    def cancel_tts_delivery(job_id: str, body: dict[str, Any]):
        job = context.control_plane.jobs.get(job_id)
        if job is None or job.kind != "tts":
            raise DomainError("TTS_JOB_NOT_FOUND", "Job TTS tidak ditemukan.", status_code=404)
        if str(body.get("worker") or "").strip().lower() != job.worker.lower():
            raise DomainError("JOB_WORKER_MISMATCH", "Worker bukan pemilik job TTS.", status_code=403)
        context.control_plane.jobs.cancel_tts_deliveries(job_id)
        return {"cancelled": True}

    @app.get(
        "/internal/v1/tts/deliveries/pending",
        include_in_schema=False,
        dependencies=[Depends(require_service)],
    )
    def pending_tts_deliveries(limit: int = Query(10, ge=1, le=100)):
        return {"items": context.control_plane.jobs.claim_tts_deliveries(limit)}

    @app.get(
        "/internal/v1/tts/deliveries/worker-pending",
        include_in_schema=False,
        dependencies=[Depends(require_internal)],
    )
    def worker_pending_tts_deliveries(
        worker: str = Query(..., min_length=1, max_length=253),
        job_id: str = Query(..., min_length=1, max_length=120),
        limit: int = Query(1, ge=1, le=10),
    ):
        job = context.control_plane.jobs.get(job_id)
        if job is None or job.kind != "tts":
            raise DomainError("TTS_JOB_NOT_FOUND", "Job TTS tidak ditemukan.", status_code=404)
        if worker.strip().lower() != job.worker.lower():
            raise DomainError("JOB_WORKER_MISMATCH", "Worker bukan pemilik job TTS.", status_code=403)
        return {
            "items": context.control_plane.jobs.claim_tts_deliveries(
                limit,
                worker=job.worker,
                job_id=job.id,
                include_artifact_ref=True,
            )
        }

    @app.patch(
        "/internal/v1/tts/deliveries/{delivery_id}/worker-result",
        include_in_schema=False,
        dependencies=[Depends(require_internal)],
    )
    def complete_worker_tts_delivery(delivery_id: str, body: dict[str, Any]):
        delivered = body.get("delivered")
        if type(delivered) is not bool:
            raise DomainError("TTS_DELIVERY_RESULT_INVALID", "Hasil delivery harus boolean.", status_code=422)
        reconciliation_required = body.get("reconciliation_required", False)
        verification_pending = body.get("verification_pending", False)
        upload_in_progress = body.get("upload_in_progress", False)
        uploaded_at = body.get("uploaded_at")
        sender_profile = body.get("sender_profile")
        if type(reconciliation_required) is not bool:
            raise DomainError(
                "TTS_DELIVERY_RESULT_INVALID",
                "Status rekonsiliasi delivery harus boolean.",
                status_code=422,
            )
        if type(verification_pending) is not bool:
            raise DomainError(
                "TTS_DELIVERY_RESULT_INVALID",
                "Status verifikasi delivery harus boolean.",
                status_code=422,
            )
        if type(upload_in_progress) is not bool:
            raise DomainError(
                "TTS_DELIVERY_RESULT_INVALID",
                "Status proses upload TDL harus boolean.",
                status_code=422,
            )
        if uploaded_at is not None and (
            isinstance(uploaded_at, bool) or not isinstance(uploaded_at, (int, float))
        ):
            raise DomainError(
                "TTS_DELIVERY_RESULT_INVALID",
                "Waktu upload delivery tidak valid.",
                status_code=422,
            )
        if sum((delivered, reconciliation_required, verification_pending)) > 1:
            raise DomainError(
                "TTS_DELIVERY_RESULT_INVALID",
                "Hasil delivery hanya boleh memiliki satu status akhir.",
                status_code=422,
            )
        if (uploaded_at is None) != (sender_profile is None):
            raise DomainError(
                "TTS_DELIVERY_RESULT_INVALID",
                "Waktu upload dan profil pengirim harus diberikan bersama.",
                status_code=422,
            )
        if verification_pending and uploaded_at is None:
            raise DomainError(
                "TTS_DELIVERY_RESULT_INVALID",
                "Waktu upload diperlukan untuk verifikasi tertunda.",
                status_code=422,
            )
        if upload_in_progress and (delivered or uploaded_at is None):
            raise DomainError(
                "TTS_DELIVERY_RESULT_INVALID",
                "Upload yang sedang berjalan harus memiliki waktu/profil dan belum terkirim terkonfirmasi.",
                status_code=422,
            )
        if sender_profile is not None and (
            not isinstance(sender_profile, str)
            or not sender_profile.strip()
            or len(sender_profile.strip()) > 48
        ):
            raise DomainError(
                "TTS_DELIVERY_RESULT_INVALID",
                "Profil pengirim untuk verifikasi tidak valid.",
                status_code=422,
            )
        item = context.control_plane.jobs.get_tts_delivery(delivery_id)
        if item is None:
            raise DomainError("TTS_DELIVERY_NOT_FOUND", "Delivery TTS tidak ditemukan.", status_code=404)
        if str(body.get("worker") or "").strip().lower() != str(item.get("worker") or "").lower():
            raise DomainError("JOB_WORKER_MISMATCH", "Worker bukan pemilik delivery TTS.", status_code=403)
        updated = context.control_plane.jobs.complete_tts_delivery(
            delivery_id,
            delivered=delivered,
            reconciliation_required=reconciliation_required,
            verification_pending=verification_pending,
            upload_in_progress=upload_in_progress,
            uploaded_at=float(uploaded_at) if uploaded_at is not None else None,
            sender_profile=str(sender_profile) if sender_profile is not None else None,
        )
        return {"status": str(updated.get("status") if updated else "missing")}

    @app.post(
        "/internal/v1/tts/telegram-readiness",
        include_in_schema=False,
        dependencies=[Depends(require_service)],
    )
    def set_tts_telegram_readiness(body: dict[str, Any]):
        ready = body.get("ready")
        if type(ready) is not bool:
            raise DomainError("TTS_READINESS_INVALID", "Status readiness harus boolean.", status_code=422)
        context.control_plane.jobs.set_tts_telegram_ready(ready)
        return {"ready": ready}

    @app.get(
        "/internal/v1/tts/deliveries/{delivery_id}/audio",
        include_in_schema=False,
        dependencies=[Depends(require_service)],
    )
    def tts_delivery_audio(delivery_id: str):
        item = context.control_plane.jobs.get_tts_delivery(delivery_id)
        if item is None or item.get("status") != "claimed":
            raise DomainError("TTS_DELIVERY_NOT_CLAIMED", "Delivery TTS tidak aktif.", status_code=404)
        job = context.control_plane.jobs.get(str(item["job_id"]))
        if job is None or job.kind != "tts" or job.status.value in {"cancelled", "failed"}:
            raise DomainError("TTS_DELIVERY_CANCELLED", "Delivery TTS sudah dibatalkan.", status_code=409)
        opener = getattr(context.worker_dispatcher, "open_tts_artifact", None)
        if not callable(opener):
            raise DomainError("WORKER_INCOMPATIBLE", "Backend belum dapat mengambil audio dari worker.", status_code=409)
        try:
            upstream = opener(str(item["worker"]), job.id, str(item["artifact_ref"]))
        except Exception as exc:
            raise DomainError("TTS_ARTIFACT_UNAVAILABLE", "Audio TTS dari worker belum tersedia.", status_code=502) from exc

        def chunks():
            try:
                while True:
                    chunk = upstream.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                upstream.close()

        headers = {
            "Content-Length": str(int(item["byte_size"])),
            "Content-Disposition": f'attachment; filename="audio-{job.id[:8]}-{int(item["part_index"])}.mp3"',
            "Cache-Control": "no-store",
        }
        return StreamingResponse(chunks(), media_type="audio/mpeg", headers=headers)

    @app.patch(
        "/internal/v1/tts/deliveries/{delivery_id}",
        include_in_schema=False,
        dependencies=[Depends(require_service)],
    )
    def complete_tts_delivery(delivery_id: str, body: dict[str, Any]):
        delivered = body.get("delivered")
        if type(delivered) is not bool:
            raise DomainError("TTS_DELIVERY_RESULT_INVALID", "Hasil delivery harus boolean.", status_code=422)
        item = context.control_plane.jobs.get_tts_delivery(delivery_id)
        if item is None:
            raise DomainError("TTS_DELIVERY_NOT_FOUND", "Delivery TTS tidak ditemukan.", status_code=404)
        job = context.control_plane.jobs.get(str(item["job_id"]))
        if job is None or job.status.value == "cancelled":
            context.control_plane.jobs.cancel_tts_deliveries(str(item["job_id"]))
            return {"status": "cancelled"}
        updated = context.control_plane.jobs.complete_tts_delivery(delivery_id, delivered=delivered)
        return {"status": str(updated.get("status") if updated else "missing")}
