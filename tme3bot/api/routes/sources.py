from __future__ import annotations

from fastapi import Depends, Request
from tme3bot.chat_refs import normalize_tdl_chat_ref
from tme3bot.api.schemas import BatchSourcesRequest, ExportRequest, ItemListResponse, JobResponse, LabelRequest, ObjectResponse, SourceListResponse, SourceResponse, SourceUpdateRequest
from tme3bot.api.activity import track_activity_jobs
from tme3bot.domain.models import DomainError

def register_sources(app, context, *, _model_dict, current_actor, job_dict, verify_target):

    @app.get("/api/v1/sources", response_model=SourceListResponse)
    def list_sources(profile: str | None = None, actor=Depends(current_actor)):
        selected_profile = context.control_plane.require_profile(actor, profile)
        store = context.profile_manager.state_store(selected_profile)
        return {
            "items": [
                {"chat_ref": chat_ref, **source.to_dict()}
                for chat_ref, source in store.list_sources()
            ]
        }

    @app.get("/api/v1/sources/{chat_ref:path}", response_model=SourceResponse)
    def get_source(chat_ref: str, profile: str | None = None, actor=Depends(current_actor)):
        selected_profile = context.control_plane.require_profile(actor, profile)
        source = context.profile_manager.state_store(selected_profile).get_source(chat_ref)
        if source is None:
            raise DomainError("SOURCE_NOT_FOUND", "Source tidak ditemukan.", status_code=404)
        return {"chat_ref": chat_ref, **source.to_dict()}

    @app.delete("/api/v1/sources/{chat_ref:path}", response_model=ObjectResponse)
    def delete_source(chat_ref: str, profile: str | None = None, actor=Depends(current_actor)):
        selected_profile = context.control_plane.require_profile(actor, profile)
        deleted = context.profile_manager.state_store(selected_profile).delete_source(chat_ref)
        return {"deleted": deleted}

    @app.patch("/api/v1/sources/{chat_ref:path}", response_model=SourceResponse)
    def update_source(
        chat_ref: str, body: SourceUpdateRequest, profile: str | None = None, actor=Depends(current_actor)
    ):
        selected_profile = context.control_plane.require_profile(actor, profile)
        store = context.profile_manager.state_store(selected_profile)
        source = store.get_source(chat_ref)
        if source is None:
            raise DomainError(
                "SOURCE_NOT_FOUND", "Source tidak ditemukan.", status_code=404
            )
        updated = store.upsert_source(
            chat_ref,
            body.label,
            source.last_id,
            source.warmup_url,
            source.warmup_done,
        )
        return {"chat_ref": chat_ref, **updated.to_dict()}

    @app.post("/api/v1/sources/batch-delete", response_model=ObjectResponse)
    def batch_delete_sources(body: BatchSourcesRequest, profile: str | None = None, actor=Depends(current_actor)):
        selected_profile = context.control_plane.require_profile(actor, profile)
        deleted = context.profile_manager.state_store(selected_profile).delete_sources(body.chat_refs)
        return {"deleted": deleted}

    @app.post("/api/v1/exports", response_model=JobResponse)
    def submit_export(body: ExportRequest, request: Request, actor=Depends(current_actor)):
        values = _model_dict(body)
        if not values.get("url") and not values.get("chat_ref"):
            raise DomainError(
                "EXPORT_REFERENCE_REQUIRED",
                "Isi URL lama atau chat_ref username/numeric ID.",
                status_code=422,
            )
        if values.get("chat_ref"):
            try:
                values["chat_ref"] = normalize_tdl_chat_ref(values["chat_ref"])
            except ValueError as exc:
                raise DomainError("INVALID_CHAT_REF", str(exc), status_code=422) from exc
        export_mode = str(values.get("export_mode") or "standard").strip().lower()
        if export_mode != "standard" and bool(values.get("quick_mode")):
            raise DomainError(
                "EXPORT_MODE_CONFLICT",
                "Export Lanjutan tidak dapat digabungkan dengan Quick Mode.",
                status_code=422,
            )
        if values.get("post_id") is not None and export_mode != "channel_discussion":
            raise DomainError(
                "EXPORT_MODE_CONFLICT",
                "ID post channel hanya berlaku untuk mode Per Post Channel (Discussion).",
                status_code=422,
            )
        if values.get("date_from") or values.get("date_to"):
            from tme3bot.worker.advanced_export import parse_date_range_to_unix

            try:
                parse_date_range_to_unix(values.get("date_from"), values.get("date_to"))
            except ValueError as exc:
                raise DomainError("EXPORT_DATE_RANGE_INVALID", str(exc), status_code=422) from exc
        if bool(values.get("quick_mode")):
            raw_rclone_path = str(values.get("quick_rclone_path") or "").replace("\\", "/")
            normalized_rclone_path = raw_rclone_path.strip("/")
            path_parts = normalized_rclone_path.split("/") if normalized_rclone_path else []
            if raw_rclone_path.startswith(("/", "\\")) or len(normalized_rclone_path) > 2048 or any(
                ord(char) < 32 for char in normalized_rclone_path
            ) or any(not part or part in {".", ".."} or ":" in part for part in path_parts):
                raise DomainError(
                    "RCLONE_BROWSER_PATH_INVALID",
                    "Path rclone harus berada di bawah root yang dikonfigurasi.",
                    status_code=422,
                )
            if values.get("quick_rclone_create") and not normalized_rclone_path:
                raise DomainError(
                    "RCLONE_TARGET_INVALID",
                    "Pilih nama subfolder baru di bawah root rclone.",
                    status_code=422,
                )
            values["quick_rclone_path"] = normalized_rclone_path
            # Snapshot settings at submission time. The password is retained
            # only in the internal worker command and redacted from the Job API.
            values["quick_settings"] = context.utility_settings.get()
            values["quick_settings"].setdefault(
                "rclone_destination", "googledrive:backup"
            )
        elif values.get("quick_rclone_path") or values.get("quick_rclone_create"):
            raise DomainError(
                "QUICK_MODE_DESTINATION_REQUIRES_QUICK_MODE",
                "Folder rclone per job hanya berlaku untuk Quick Mode.",
                status_code=422,
            )
        job = context.control_plane.submit_job(
            actor, "export", values, profile=values.get("profile"), worker=values.get("worker")
        )
        track_activity_jobs(request, job)
        return job_dict(job)

    @app.get("/api/v1/labels", response_model=ItemListResponse)
    def list_labels(actor=Depends(current_actor)):
        del actor
        if context.label_store is None:
            return {"items": []}
        return {
            "items": [
                {"label": item.label, "updated_at": item.updated_at}
                for item in context.label_store.list_labels(limit=100)
            ]
        }

    @app.post("/api/v1/labels", response_model=ObjectResponse)
    def add_label(body: LabelRequest, actor=Depends(current_actor)):
        del actor
        if context.label_store is None:
            raise DomainError(
                "LABEL_STORE_UNAVAILABLE",
                "Label store belum tersedia.",
                status_code=503,
            )
        return {"label": context.label_store.add(body.label)}

    @app.post("/api/v1/sources/leave", response_model=JobResponse)
    def submit_leave(body: BatchSourcesRequest, request: Request, actor=Depends(current_actor)):
        try:
            chat_refs = sorted({normalize_tdl_chat_ref(item) for item in body.chat_refs})
        except ValueError as exc:
            raise DomainError("INVALID_CHAT_REF", str(exc), status_code=422) from exc
        job = context.control_plane.submit_job(
            actor, "leave", {"chat_refs": chat_refs}, profile=actor.profile
        )
        track_activity_jobs(request, job)
        return job_dict(job)
