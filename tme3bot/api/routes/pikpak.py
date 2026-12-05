from __future__ import annotations

from fastapi import Depends

from tme3bot.api.schemas import (
    PikpakAccountCreateRequest,
    PikpakAccountRenameRequest,
    PikpakAccountTokenReplaceRequest,
)
from tme3bot.domain.models import DomainError


def _service(context):
    service = getattr(context, "pikpak_service", None)
    if service is None:
        raise DomainError(
            "PIKPAK_UNAVAILABLE",
            "Layanan akun PikPak belum tersedia.",
            status_code=503,
        )
    return service


def register_pikpak(app, context, *, current_actor) -> None:
    @app.get("/api/v1/pikpak/accounts")
    def list_pikpak_accounts(actor=Depends(current_actor)):
        del actor
        service = _service(context)
        return {
            "items": service.list_accounts(),
            "active_account_id": service.active_account_id(),
        }

    @app.post("/api/v1/pikpak/accounts", status_code=201)
    def add_pikpak_account(
        body: PikpakAccountCreateRequest,
        actor=Depends(current_actor),
    ):
        del actor
        service = _service(context)
        item = service.add_account(body.token, body.label)
        return {"item": item, "active_account_id": service.active_account_id()}

    @app.post("/api/v1/pikpak/accounts/{account_id}/activate")
    def activate_pikpak_account(account_id: str, actor=Depends(current_actor)):
        del actor
        service = _service(context)
        item = service.activate_account(account_id)
        return {"item": item, "active_account_id": service.active_account_id()}

    @app.patch("/api/v1/pikpak/accounts/{account_id}")
    def rename_pikpak_account(
        account_id: str,
        body: PikpakAccountRenameRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return {"item": _service(context).rename_account(account_id, body.label)}

    @app.put("/api/v1/pikpak/accounts/{account_id}/token")
    def replace_pikpak_account_token(
        account_id: str,
        body: PikpakAccountTokenReplaceRequest,
        actor=Depends(current_actor),
    ):
        del actor
        return {"item": _service(context).replace_token(account_id, body.token)}

    @app.delete("/api/v1/pikpak/accounts/{account_id}")
    def delete_pikpak_account(account_id: str, actor=Depends(current_actor)):
        del actor
        return _service(context).delete_account(account_id)

    @app.get("/api/v1/pikpak/accounts/{account_id}/files")
    def list_pikpak_files(
        account_id: str,
        parent_id: str = "",
        actor=Depends(current_actor),
    ):
        del actor
        return _service(context).list_files(account_id, parent_id=parent_id)
