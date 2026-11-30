from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Callable

from tme3bot.worker_registry import canonical_worker_identity


class GatewayOriginUpdates:
    """Push a Gateway origin to workers and persist each worker's acknowledgement."""

    def __init__(self, worker_registry, worker_dispatcher, *, clock=None) -> None:
        self.worker_registry = worker_registry
        self.worker_dispatcher = worker_dispatcher
        self.clock: Callable[[], datetime] = clock or (lambda: datetime.now(timezone.utc))

    def update(self, origin: str, *, workers: list[str] | None = None) -> dict:
        normalized_origin = "https://" + canonical_worker_identity(origin)
        send_update = getattr(self.worker_dispatcher, "update_gateway_origin", None)
        if not callable(send_update):
            raise RuntimeError("Worker gateway-origin update is unavailable.")

        records = self.worker_registry.list()
        requested = list(records) if workers is None else workers
        if not requested:
            raise ValueError("At least one worker must be selected.")

        selected = []
        for value in requested:
            name = self.worker_registry.resolve_name(str(value))
            if name not in records:
                raise KeyError(name)
            if name not in selected:
                selected.append(name)

        items = []
        for name in selected:
            requested_at = self.clock().isoformat()
            update = {
                "origin": normalized_origin,
                "status": "pending",
                "requested_at": requested_at,
                "acknowledged_at": None,
                "error_code": "",
            }
            self.worker_registry.record_gateway_origin_update(name, update)
            try:
                response = send_update(name, normalized_origin)
                if (
                    not isinstance(response, dict)
                    or response.get("applied") is not True
                    or response.get("origin") != normalized_origin
                ):
                    raise RuntimeError("worker_ack_invalid")
            except Exception as exc:
                update["status"] = "unapplied"
                update["error_code"] = self._error_code(exc)
            else:
                update["status"] = "acknowledged"
                update["acknowledged_at"] = self.clock().isoformat()
            self.worker_registry.record_gateway_origin_update(name, update)
            items.append({"worker": name, **update})

        return {"origin": normalized_origin, "items": items}

    @staticmethod
    def _error_code(error: Exception) -> str:
        kind = str(getattr(error, "kind", "") or "").strip().upper()
        status = getattr(error, "status", None)
        if kind in {"NETWORK", "TIMEOUT"}:
            return f"{kind}_ERROR"
        if isinstance(status, int) and 100 <= status <= 599:
            return f"HTTP_{status}"
        if kind and re.fullmatch(r"[A-Z0-9_]{1,40}", kind):
            return f"{kind}_ERROR"
        return "UPDATE_FAILED"
