from __future__ import annotations

from fastapi import Depends

from tme3bot.api.schemas import PikpakAccountCreateRequest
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
        return {"items": _service(context).list_accounts()}

    @app.post("/api/v1/pikpak/accounts", status_code=201)
    def add_pikpak_account(
        body: PikpakAccountCreateRequest,
        actor=Depends(current_actor),
    ):
        return {"item": _service(context).add_account(body.token, body.label)}
