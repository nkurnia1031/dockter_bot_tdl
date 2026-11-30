from __future__ import annotations

import json
import threading
from pathlib import Path

from tme3bot.persistence import write_json_atomic_private
from tme3bot.worker_registry import canonical_worker_identity


class GatewayOrigin:
    """The worker's shared Gateway origin, persisted before it becomes live."""

    def __init__(self, path: Path, fallback: str):
        self.path = path
        self._lock = threading.Lock()
        try:
            stored = json.loads(path.read_text(encoding="utf-8"))["origin"]
        except FileNotFoundError:
            self._origin = fallback
        else:
            self._origin = self.validate(stored)

    @staticmethod
    def validate(value: str) -> str:
        return "https://" + canonical_worker_identity(value)

    def get(self) -> str:
        with self._lock:
            return self._origin

    def update(self, value: str) -> str:
        origin = self.validate(value)
        with self._lock:
            write_json_atomic_private(self.path, {"origin": origin})
            self._origin = origin
        return origin
