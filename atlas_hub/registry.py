"""注册表快照 Diff、草稿未批准变更检测与安全边界校验。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import HubConfig, load_hub_config_file


@dataclass(frozen=True)
class RegistryDiff:
    added: tuple[str, ...]
    removed: tuple[str, ...]
    changed: tuple[str, ...]
    disabled: tuple[str, ...]
    enabled: tuple[str, ...]
    unchanged: tuple[str, ...]
    defaults_changed: bool = False
    hub_id_changed: bool = False

    @property
    def has_changes(self) -> bool:
        return bool(
            self.added
            or self.removed
            or self.changed
            or self.disabled
            or self.enabled
            or self.defaults_changed
            or self.hub_id_changed
        )


def diff_configs(old: HubConfig, new: HubConfig) -> RegistryDiff:
    old_keys = set(old.worlds.keys())
    new_keys = set(new.worlds.keys())
    added = tuple(sorted(new_keys - old_keys))
    removed = tuple(sorted(old_keys - new_keys))
    changed: list[str] = []
    disabled: list[str] = []
    enabled: list[str] = []
    unchanged: list[str] = []

    for wid in sorted(old_keys & new_keys):
        ow = old.worlds[wid]
        nw = new.worlds[wid]
        if ow.enabled and not nw.enabled:
            disabled.append(wid)
        elif not ow.enabled and nw.enabled:
            enabled.append(wid)
        elif ow.runtime_fingerprint() != nw.runtime_fingerprint():
            changed.append(wid)
        else:
            unchanged.append(wid)

    return RegistryDiff(
        added=added,
        removed=removed,
        changed=tuple(changed),
        disabled=tuple(disabled),
        enabled=tuple(enabled),
        unchanged=tuple(unchanged),
        defaults_changed=(old.defaults != new.defaults),
        hub_id_changed=(old.hub_id != new.hub_id),
    )


@dataclass(frozen=True)
class DraftCheckResult:
    file_exists: bool
    parse_error: str | None
    has_unapproved_changes: bool
    unapproved_worlds: tuple[str, ...]


def inspect_draft_file(config_path: Path, approved: HubConfig | None) -> DraftCheckResult:
    """只读对比磁盘 hub.json 与控制库已批准快照，判断是否存在未批准配置改动或语法损坏。"""
    if not config_path.is_file():
        return DraftCheckResult(
            file_exists=False,
            parse_error=None,
            has_unapproved_changes=False,
            unapproved_worlds=(),
        )
    try:
        draft = load_hub_config_file(config_path)
    except Exception as exc:
        return DraftCheckResult(
            file_exists=True,
            parse_error=getattr(exc, "detail", type(exc).__name__),
            has_unapproved_changes=True,
            unapproved_worlds=(),
        )

    if approved is None:
        return DraftCheckResult(
            file_exists=True,
            parse_error=None,
            has_unapproved_changes=bool(draft.worlds),
            unapproved_worlds=tuple(sorted(draft.worlds.keys())),
        )

    if draft.config_hash() == approved.config_hash():
        return DraftCheckResult(
            file_exists=True,
            parse_error=None,
            has_unapproved_changes=False,
            unapproved_worlds=(),
        )

    diff = diff_configs(approved, draft)
    touched = sorted(set(diff.added) | set(diff.removed) | set(diff.changed) | set(diff.enabled) | set(diff.disabled))
    if not touched and diff.hub_id_changed:
        touched = ["__hub_id__"]
    elif not touched and diff.defaults_changed:
        touched = ["__defaults__"]
    return DraftCheckResult(
        file_exists=True,
        parse_error=None,
        has_unapproved_changes=True,
        unapproved_worlds=tuple(touched),
    )
