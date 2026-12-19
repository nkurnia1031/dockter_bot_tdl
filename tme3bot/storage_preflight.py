"""Shared inventory preflight planner for Workspace, Telegram Storage, rclone, and cross-endpoint transfers."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

from tme3bot.application.storage_transfer import (
    collision_free_filename,
    normalize_relative_path,
)

InventoryKind = Literal["file", "dir"]
PreflightMode = Literal["copy", "move", "sync", "upload", "download"]
PreflightAction = Literal[
    "skip",
    "transfer",
    "rename",
    "overwrite",
    "merge",
    "mkdir",
    "preflight_failed",
]


@dataclass(frozen=True)
class InventoryItem:
    """Normalized endpoint inventory entry."""

    rel_path: str
    name: str
    kind: InventoryKind
    size: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        normalized = normalize_relative_path(self.rel_path)
        object.__setattr__(self, "rel_path", normalized)
        clean_name = self.name.strip() if self.name else posixpath.basename(normalized)
        object.__setattr__(self, "name", clean_name)
        if self.kind == "dir":
            object.__setattr__(self, "size", None)
        elif self.size is not None:
            object.__setattr__(self, "size", max(0, int(self.size)))


@dataclass
class InventorySnapshot:
    """Current inventory snapshot from an endpoint adapter."""

    items: list[InventoryItem] = field(default_factory=list)
    complete: bool = True
    error: str | None = None

    def by_path(self) -> dict[str, InventoryItem]:
        mapping: dict[str, InventoryItem] = {}
        for item in self.items:
            if item.rel_path:
                mapping[item.rel_path] = item
        return mapping


@dataclass(frozen=True)
class PreflightDecision:
    """Per-item preflight classification before any writer runs."""

    source: InventoryItem
    action: PreflightAction
    target_rel_path: str
    reason_code: str = ""
    reason: str = ""
    matched_target: InventoryItem | None = None
    size_verified: bool = False


@dataclass
class PreflightPlan:
    """Complete preflight plan for a batch."""

    decisions: list[PreflightDecision] = field(default_factory=list)
    source_complete: bool = True
    target_complete: bool = True
    extra_target_paths: list[str] = field(default_factory=list)

    @property
    def skipped(self) -> list[PreflightDecision]:
        return [d for d in self.decisions if d.action == "skip"]

    @property
    def transfers(self) -> list[PreflightDecision]:
        return [d for d in self.decisions if d.action in {"transfer", "rename", "overwrite"}]

    @property
    def failed(self) -> list[PreflightDecision]:
        return [d for d in self.decisions if d.action == "preflight_failed"]


def _sibling_names_in_dir(occupied_paths: set[str], parent_dir: str) -> set[str]:
    names: set[str] = set()
    prefix = f"{parent_dir}/" if parent_dir else ""
    for item_path in occupied_paths:
        if parent_dir:
            if not item_path.startswith(prefix):
                continue
            rest = item_path[len(prefix) :]
        else:
            rest = item_path
        if "/" in rest:
            names.add(rest.split("/", 1)[0])
        elif rest:
            names.add(rest)
    return names


def scan_workspace_inventory(root: Path) -> InventorySnapshot:
    """Read current Workspace directory inventory recursively without following symlinks."""
    items: list[InventoryItem] = []
    complete = True
    error: str | None = None
    if root.is_symlink():
        return InventorySnapshot(
            items=[],
            complete=False,
            error="Folder Workspace tujuan berupa symbolic link.",
        )
    if not root.exists():
        return InventorySnapshot(items=[], complete=True)
    if not root.is_dir():
        return InventorySnapshot(
            items=[],
            complete=False,
            error="Folder Workspace tujuan tidak valid.",
        )

    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            children = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            complete = False
            error = str(exc)
            continue
        for entry in children:
            try:
                if entry.is_symlink():
                    complete = False
                    error = f"Symbolic link dilewati: {entry.name}"
                    continue
                rel = normalize_relative_path(entry.relative_to(root).as_posix())
                if not rel:
                    continue
                if entry.is_dir():
                    items.append(InventoryItem(rel_path=rel, name=entry.name, kind="dir"))
                    stack.append(entry)
                elif entry.is_file():
                    stat = entry.stat()
                    items.append(
                        InventoryItem(
                            rel_path=rel,
                            name=entry.name,
                            kind="file",
                            size=int(stat.st_size),
                        )
                    )
            except OSError as exc:
                complete = False
                error = str(exc)
    return InventorySnapshot(items=items, complete=complete, error=error)


def exact_workspace_target_check(root: Path, rel_path: str) -> InventoryItem | None:
    """Check one exact relative path under Workspace root; raise on unsafe/unreadable target."""
    if root.is_symlink():
        raise OSError("Folder Workspace tujuan berupa symbolic link.")
    clean = normalize_relative_path(rel_path)
    if not clean:
        raise ValueError("Relative path kosong.")
    current = root
    parts = clean.split("/")
    for idx, part in enumerate(parts):
        current = current / part
        if current.is_symlink():
            raise OSError(f"Target path mengandung symbolic link: {clean}")
        if idx < len(parts) - 1 and current.exists() and not current.is_dir():
            raise OSError(f"Parent path bukan direktori: {current.name}")
    if not current.exists():
        return None
    if current.is_dir():
        return InventoryItem(rel_path=clean, name=current.name, kind="dir")
    if current.is_file():
        return InventoryItem(
            rel_path=clean,
            name=current.name,
            kind="file",
            size=int(current.stat().st_size),
        )
    raise OSError(f"Target path bukan file atau direktori reguler: {clean}")


def plan_inventory_preflight(
    source_items: Sequence[InventoryItem],
    target_inventory: InventorySnapshot,
    *,
    mode: PreflightMode = "copy",
    source_complete: bool = True,
    exact_target_check: Callable[[str], InventoryItem | None] | None = None,
    legacy_unknown_size_skip: bool = False,
) -> PreflightPlan:
    """Compare normalized source items against target inventory before writing any bytes."""
    target_by_path = target_inventory.by_path()
    occupied_paths: set[str] = {
        path for path in target_by_path.keys() if path
    }
    decisions: list[PreflightDecision] = []
    matched_target_paths: set[str] = set()
    failed_dir_prefixes: tuple[str, ...] = ()

    for src in source_items:
        rel_path = normalize_relative_path(src.rel_path)
        if not rel_path:
            decisions.append(
                PreflightDecision(
                    source=src,
                    action="preflight_failed",
                    target_rel_path="",
                    reason_code="PREFLIGHT_PATH_INVALID",
                    reason="Path relatif sumber tidak valid.",
                )
            )
            continue

        if failed_dir_prefixes and rel_path.startswith(failed_dir_prefixes):
            decisions.append(
                PreflightDecision(
                    source=src,
                    action="preflight_failed",
                    target_rel_path=rel_path,
                    reason_code="PREFLIGHT_KIND_CONFLICT",
                    reason="Direktori induk berbenturan dengan file di tujuan.",
                )
            )
            continue

        dst = target_by_path.get(rel_path)
        if dst is None and not target_inventory.complete:
            if exact_target_check is None:
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="preflight_failed",
                        target_rel_path=rel_path,
                        reason_code="PREFLIGHT_TARGET_UNVERIFIED",
                        reason="Inventori tujuan parsial dan pemeriksaan exact-path tidak tersedia.",
                    )
                )
                continue
            try:
                dst = exact_target_check(rel_path)
            except Exception as exc:
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="preflight_failed",
                        target_rel_path=rel_path,
                        reason_code="PREFLIGHT_TARGET_UNVERIFIED",
                        reason=f"Target tidak dapat diperiksa saat inventori parsial: {exc}",
                    )
                )
                continue
            if dst is not None:
                target_by_path[rel_path] = dst
                occupied_paths.add(rel_path)

        if src.kind == "dir":
            if dst is not None and dst.kind == "dir":
                matched_target_paths.add(rel_path)
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="merge",
                        target_rel_path=rel_path,
                        reason_code="PREFLIGHT_DIR_MERGED",
                        reason="Direktori tujuan sudah ada; isi dibandingkan rekursif.",
                        matched_target=dst,
                    )
                )
            elif dst is not None and dst.kind == "file":
                failed_dir_prefixes = failed_dir_prefixes + (f"{rel_path}/",)
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="preflight_failed",
                        target_rel_path=rel_path,
                        reason_code="PREFLIGHT_KIND_CONFLICT",
                        reason="Path tujuan sudah berupa file, bukan direktori.",
                        matched_target=dst,
                    )
                )
            else:
                occupied_paths.add(rel_path)
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="mkdir",
                        target_rel_path=rel_path,
                    )
                )
            continue

        # File item
        if dst is not None and dst.kind == "file":
            matched_target_paths.add(rel_path)
            if src.size is not None and dst.size is not None and src.size == dst.size:
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="skip",
                        target_rel_path=rel_path,
                        reason_code="STORAGE_TARGET_EXISTS",
                        reason="File dengan path dan ukuran sama sudah ada di tujuan; dilewati tanpa overwrite.",
                        matched_target=dst,
                        size_verified=True,
                    )
                )
                continue
            if dst.size is None and legacy_unknown_size_skip:
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="skip",
                        target_rel_path=rel_path,
                        reason_code="STORAGE_TARGET_EXISTS",
                        reason="File dengan nama ini sudah ada di folder tujuan; file dilewati tanpa menimpa.",
                        matched_target=dst,
                        size_verified=False,
                    )
                )
                continue
            if mode == "sync":
                occupied_paths.add(rel_path)
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="overwrite",
                        target_rel_path=rel_path,
                        reason_code="PREFLIGHT_CONFLICT_OVERWRITE",
                        reason="Ukuran berbeda; file tujuan diperbarui sesuai mode Sync.",
                        matched_target=dst,
                    )
                )
                continue

        elif dst is not None and dst.kind == "dir":
            if mode == "sync":
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="preflight_failed",
                        target_rel_path=rel_path,
                        reason_code="PREFLIGHT_KIND_CONFLICT",
                        reason="Path tujuan adalah direktori pada mode Sync.",
                        matched_target=dst,
                    )
                )
                continue

        if dst is not None or rel_path in occupied_paths:
            parent_dir = posixpath.dirname(rel_path)
            base_name = src.name or posixpath.basename(rel_path)
            new_rel_path = ""
            rename_unverified: str | None = None
            for _ in range(100):
                siblings = _sibling_names_in_dir(occupied_paths, parent_dir)
                new_name = collision_free_filename(base_name, siblings)
                candidate = f"{parent_dir}/{new_name}" if parent_dir else new_name
                if not target_inventory.complete and exact_target_check is not None:
                    try:
                        checked = exact_target_check(candidate)
                    except Exception as exc:
                        rename_unverified = f"Target suffix tidak dapat diperiksa saat inventori parsial: {exc}"
                        break
                    if checked is not None:
                        target_by_path[candidate] = checked
                        occupied_paths.add(candidate)
                        continue
                new_rel_path = candidate
                break
            if rename_unverified is not None or not new_rel_path:
                decisions.append(
                    PreflightDecision(
                        source=src,
                        action="preflight_failed",
                        target_rel_path=rel_path,
                        reason_code="PREFLIGHT_TARGET_UNVERIFIED",
                        reason=rename_unverified or "Gagal menemukan nama suffix bebas benturan yang terverifikasi.",
                    )
                )
                continue
            occupied_paths.add(new_rel_path)
            decisions.append(
                PreflightDecision(
                    source=src,
                    action="rename",
                    target_rel_path=new_rel_path,
                    reason_code="PREFLIGHT_SIZE_CONFLICT_RENAMED",
                    reason="Nama/path sama dengan ukuran atau jenis berbeda; disimpan dengan suffix aman.",
                    matched_target=dst,
                )
            )
            continue

        occupied_paths.add(rel_path)
        decisions.append(
            PreflightDecision(
                source=src,
                action="transfer",
                target_rel_path=rel_path,
            )
        )

    extra_target_paths: list[str] = []
    if mode == "sync" and source_complete and target_inventory.complete:
        for dst in target_inventory.items:
            if dst.kind == "file" and dst.rel_path and dst.rel_path not in matched_target_paths:
                extra_target_paths.append(dst.rel_path)

    return PreflightPlan(
        decisions=decisions,
        source_complete=source_complete,
        target_complete=target_inventory.complete,
        extra_target_paths=extra_target_paths,
    )
