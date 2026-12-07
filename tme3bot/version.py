from __future__ import annotations

import os
import re

_BUILD_SHA_RE = re.compile(r"^[0-9a-f]{12}$")


def is_valid_build_sha(value: str | None) -> bool:
    return bool(_BUILD_SHA_RE.fullmatch(str(value or "").strip().lower()))


def current_build_sha() -> str:
    raw = str(os.environ.get("APP_BUILD_SHA") or "").strip().lower()
    if is_valid_build_sha(raw):
        return raw
    return ""
