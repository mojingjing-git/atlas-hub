"""声明式注册表配置模型（hub.json）、严格校验与子进程受控环境构造。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atlas_core import tier_store as core_tier_store

from .errors import HubError

SCHEMA_VERSION: int = 1
ENV_HUB_CONFIG = "ATLAS_HUB_CONFIG"
ENV_HUB_STATE_DIR = "ATLAS_HUB_STATE_DIR"

_HUB_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_WORLD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_SAFE_OS_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "LOCALAPPDATA",
    "APPDATA",
    "USERPROFILE",
    "HOME",
    "LANG",
    "LC_ALL",
)
_LONG_CALL_TOOL_DEFAULT: tuple[str, ...] = (
    "get_character_assets",
    "get_entity_assets",
)


def default_config_path() -> Path:
    raw = (os.environ.get(ENV_HUB_CONFIG) or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".config" / "atlas" / "hub.json").resolve()


def default_state_dir() -> Path:
    raw = (os.environ.get(ENV_HUB_STATE_DIR) or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".local" / "state" / "atlas").resolve()


def state_db_path(state_dir: Path) -> Path:
    return state_dir / "hub_state.sqlite"


def tier_db_path(state_dir: Path) -> Path:
    return state_dir / "tier.sqlite"


@dataclass(frozen=True)
class HubDefaults:
    idle_ttl_sec: int = 900
    startup_timeout_sec: int = 15
    call_timeout_sec: int = 30
    long_call_timeout_sec: int = 120
    drain_timeout_sec: int = 30
    max_resident_worlds: int = 4
    max_parallel_cold_starts: int = 2
    max_world_queue: int = 8
    stderr_max_bytes: int = 1_048_576

    def to_dict(self) -> dict[str, int]:
        return {
            "idle_ttl_sec": self.idle_ttl_sec,
            "startup_timeout_sec": self.startup_timeout_sec,
            "call_timeout_sec": self.call_timeout_sec,
            "long_call_timeout_sec": self.long_call_timeout_sec,
            "drain_timeout_sec": self.drain_timeout_sec,
            "max_resident_worlds": self.max_resident_worlds,
            "max_parallel_cold_starts": self.max_parallel_cold_starts,
            "max_world_queue": self.max_world_queue,
            "stderr_max_bytes": self.stderr_max_bytes,
        }


@dataclass(frozen=True)
class WorldConfig:
    world_id: str
    title: str
    universe_id: str
    work_id: str
    enabled: bool
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: str | None = None
    tier_store: str = "persistent"
    description: str = ""
    snapshot_pointer: str | None = None
    idle_ttl_sec: int | None = None
    startup_timeout_sec: int | None = None
    call_timeout_sec: int | None = None
    long_call_timeout_sec: int | None = None
    long_call_tools: tuple[str, ...] = _LONG_CALL_TOOL_DEFAULT

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "title": self.title,
            "universe_id": self.universe_id,
            "work_id": self.work_id,
            "enabled": self.enabled,
            "command": self.command,
            "args": list(self.args),
            "env": dict(sorted(self.env.items())),
            "tier_store": self.tier_store,
        }
        if self.cwd is not None:
            out["cwd"] = self.cwd
        if self.description:
            out["description"] = self.description
        if self.snapshot_pointer is not None:
            out["snapshot_pointer"] = self.snapshot_pointer
        if self.idle_ttl_sec is not None:
            out["idle_ttl_sec"] = self.idle_ttl_sec
        if self.startup_timeout_sec is not None:
            out["startup_timeout_sec"] = self.startup_timeout_sec
        if self.call_timeout_sec is not None:
            out["call_timeout_sec"] = self.call_timeout_sec
        if self.long_call_timeout_sec is not None:
            out["long_call_timeout_sec"] = self.long_call_timeout_sec
        if tuple(self.long_call_tools) != _LONG_CALL_TOOL_DEFAULT:
            out["long_call_tools"] = list(self.long_call_tools)
        return out

    def runtime_fingerprint(self) -> str:
        """针对运行时启动、契约身份、超时与预算边界字段计算稳定指纹（用于判断配置变更与审批边界）。"""
        canonical = json.dumps(
            {
                "enabled": self.enabled,
                "universe_id": self.universe_id,
                "work_id": self.work_id,
                "command": self.command,
                "args": list(self.args),
                "env": dict(sorted(self.env.items())),
                "cwd": self.cwd,
                "tier_store": self.tier_store,
                "snapshot_pointer": self.snapshot_pointer,
                "idle_ttl_sec": self.idle_ttl_sec,
                "startup_timeout_sec": self.startup_timeout_sec,
                "call_timeout_sec": self.call_timeout_sec,
                "long_call_timeout_sec": self.long_call_timeout_sec,
                "long_call_tools": list(self.long_call_tools),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class HubConfig:
    schema_version: int = SCHEMA_VERSION
    hub_id: str = "local-atlas"
    defaults: HubDefaults = field(default_factory=HubDefaults)
    worlds: Mapping[str, WorldConfig] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "hub_id": self.hub_id,
            "defaults": self.defaults.to_dict(),
            "worlds": {wid: self.worlds[wid].to_dict() for wid in sorted(self.worlds.keys())},
        }

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def config_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise HubError("CONFIG_INVALID", f"配置存在重复 JSON 键: {k!r}")
        out[k] = v
    return out


def _check_int(raw: Any, *, field: str, minimum: int, maximum: int, default: int) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise HubError("CONFIG_INVALID", f"{field} 必须是整数")
    if raw < minimum or raw > maximum:
        raise HubError("CONFIG_INVALID", f"{field} 超出允许范围 [{minimum}, {maximum}]")
    return raw


def _check_optional_int(raw: Any, *, field: str, minimum: int, maximum: int) -> int | None:
    if raw is None:
        return None
    return _check_int(raw, field=field, minimum=minimum, maximum=maximum, default=minimum)


def _check_abs_path(raw: Any, *, field: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise HubError("CONFIG_INVALID", f"{field} 必须是非空路径字符串")
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise HubError("CONFIG_INVALID", f"{field} 包含非法控制字符")
    p = Path(raw)
    if not p.is_absolute():
        raise HubError("CONFIG_INVALID", f"{field} 必须是绝对路径")
    return str(p)


def parse_hub_config_dict(raw: Any) -> HubConfig:
    if not isinstance(raw, Mapping):
        raise HubError("CONFIG_INVALID", "hub.json 顶层必须是 JSON 对象")

    ver = raw.get("schema_version")
    if isinstance(ver, bool) or ver != SCHEMA_VERSION:
        raise HubError("CONFIG_INVALID", f"仅支持 schema_version={SCHEMA_VERSION}")

    hub_id = raw.get("hub_id", "local-atlas")
    if not isinstance(hub_id, str) or not _HUB_ID_RE.fullmatch(hub_id):
        raise HubError("CONFIG_INVALID", "hub_id 格式非法（1-64 位 ASCII 字母/数字/._-）")

    raw_def = raw.get("defaults") or {}
    if not isinstance(raw_def, Mapping):
        raise HubError("CONFIG_INVALID", "defaults 必须是 JSON 对象")
    defaults = HubDefaults(
        idle_ttl_sec=_check_int(raw_def.get("idle_ttl_sec"), field="defaults.idle_ttl_sec", minimum=5, maximum=86400, default=900),
        startup_timeout_sec=_check_int(raw_def.get("startup_timeout_sec"), field="defaults.startup_timeout_sec", minimum=1, maximum=120, default=15),
        call_timeout_sec=_check_int(raw_def.get("call_timeout_sec"), field="defaults.call_timeout_sec", minimum=1, maximum=600, default=30),
        long_call_timeout_sec=_check_int(raw_def.get("long_call_timeout_sec"), field="defaults.long_call_timeout_sec", minimum=1, maximum=600, default=120),
        drain_timeout_sec=_check_int(raw_def.get("drain_timeout_sec"), field="defaults.drain_timeout_sec", minimum=1, maximum=300, default=30),
        max_resident_worlds=_check_int(raw_def.get("max_resident_worlds"), field="defaults.max_resident_worlds", minimum=1, maximum=32, default=4),
        max_parallel_cold_starts=_check_int(raw_def.get("max_parallel_cold_starts"), field="defaults.max_parallel_cold_starts", minimum=1, maximum=8, default=2),
        max_world_queue=_check_int(raw_def.get("max_world_queue"), field="defaults.max_world_queue", minimum=1, maximum=64, default=8),
        stderr_max_bytes=_check_int(raw_def.get("stderr_max_bytes"), field="defaults.stderr_max_bytes", minimum=4096, maximum=16_777_216, default=1_048_576),
    )

    raw_worlds = raw.get("worlds")
    if raw_worlds is None:
        raw_worlds = {}
    if not isinstance(raw_worlds, Mapping):
        raise HubError("CONFIG_INVALID", "worlds 必须是 JSON 对象")

    worlds: dict[str, WorldConfig] = {}
    for wid, wspec in raw_worlds.items():
        if not isinstance(wid, str) or not _WORLD_ID_RE.fullmatch(wid):
            raise HubError("CONFIG_INVALID", f"world_id 格式非法: {wid!r}")
        if not isinstance(wspec, Mapping):
            raise HubError("CONFIG_INVALID", f"worlds.{wid} 必须是 JSON 对象")

        command = _check_abs_path(wspec.get("command"), field=f"worlds.{wid}.command")
        raw_args = wspec.get("args", [])
        if not isinstance(raw_args, list) or not all(isinstance(a, str) and "\x00" not in a for a in raw_args):
            raise HubError("CONFIG_INVALID", f"worlds.{wid}.args 必须是字符串数组")

        raw_env = wspec.get("env") or {}
        if not isinstance(raw_env, Mapping):
            raise HubError("CONFIG_INVALID", f"worlds.{wid}.env 必须是字符串字典")
        clean_env: dict[str, str] = {}
        for ek, ev in raw_env.items():
            if not isinstance(ek, str) or not isinstance(ev, str) or not ek or "=" in ek or "\x00" in ek or "\x00" in ev:
                raise HubError("CONFIG_INVALID", f"worlds.{wid}.env 存在非法键值")
            if ek.upper().startswith("ATLAS_TIER_"):
                raise HubError("CONFIG_INVALID", f"worlds.{wid}.env 禁止覆盖 Hub 托管变量 {ek}")
            clean_env[ek] = ev

        raw_cwd = wspec.get("cwd")
        cwd = _check_abs_path(raw_cwd, field=f"worlds.{wid}.cwd") if raw_cwd is not None else None

        raw_ptr = wspec.get("snapshot_pointer")
        snap_ptr = (
            _check_abs_path(raw_ptr, field=f"worlds.{wid}.snapshot_pointer")
            if raw_ptr is not None
            else None
        )

        enabled = wspec.get("enabled", True)
        if not isinstance(enabled, bool):
            raise HubError("CONFIG_INVALID", f"worlds.{wid}.enabled 必须是布尔值")

        tstore = wspec.get("tier_store", "persistent")
        if tstore not in ("persistent", "memory"):
            raise HubError("CONFIG_INVALID", f"worlds.{wid}.tier_store 必须是 persistent 或 memory")

        title = str(wspec.get("title") or wid).strip() or wid
        universe_id = str(wspec.get("universe_id") or wid).strip() or wid
        work_id = str(wspec.get("work_id") or wid).strip() or wid
        description = str(wspec.get("description") or "").strip()

        raw_long_tools = wspec.get("long_call_tools")
        if raw_long_tools is None:
            long_tools = _LONG_CALL_TOOL_DEFAULT
        elif isinstance(raw_long_tools, list) and all(isinstance(t, str) and t.strip() for t in raw_long_tools):
            long_tools = tuple(t.strip() for t in raw_long_tools)
        else:
            raise HubError("CONFIG_INVALID", f"worlds.{wid}.long_call_tools 必须是字符串数组")

        worlds[wid] = WorldConfig(
            world_id=wid,
            title=title,
            universe_id=universe_id,
            work_id=work_id,
            enabled=enabled,
            command=command,
            args=tuple(raw_args),
            env=clean_env,
            cwd=cwd,
            tier_store=tstore,
            description=description,
            snapshot_pointer=snap_ptr,
            idle_ttl_sec=_check_optional_int(wspec.get("idle_ttl_sec"), field=f"worlds.{wid}.idle_ttl_sec", minimum=5, maximum=86400),
            startup_timeout_sec=_check_optional_int(wspec.get("startup_timeout_sec"), field=f"worlds.{wid}.startup_timeout_sec", minimum=1, maximum=120),
            call_timeout_sec=_check_optional_int(wspec.get("call_timeout_sec"), field=f"worlds.{wid}.call_timeout_sec", minimum=1, maximum=600),
            long_call_timeout_sec=_check_optional_int(wspec.get("long_call_timeout_sec"), field=f"worlds.{wid}.long_call_timeout_sec", minimum=1, maximum=600),
            long_call_tools=long_tools,
        )

    return HubConfig(
        schema_version=SCHEMA_VERSION,
        hub_id=hub_id,
        defaults=defaults,
        worlds=worlds,
    )


def parse_hub_config_text(text: str) -> HubConfig:
    try:
        raw = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except HubError:
        raise
    except Exception as exc:
        raise HubError("CONFIG_INVALID", f"hub.json 解析失败: {type(exc).__name__}") from exc
    return parse_hub_config_dict(raw)


def load_hub_config_file(path: Path) -> HubConfig:
    if not path.is_file():
        raise HubError("CONFIG_NOT_FOUND", "未找到 Hub 配置文件")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HubError("CONFIG_UNREADABLE", f"无法读取 Hub 配置文件: {type(exc).__name__}") from exc
    return parse_hub_config_text(text)


def write_hub_config_atomic(path: Path, cfg: HubConfig) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def resolve_world_launch_spec(world: WorldConfig) -> tuple[list[str], str | None, str | None]:
    """解析世界启动参数与快照指针元数据，严格校验 {snapshot_dir} / {snapshot_db} 存在性。"""
    args = list(world.args)
    if world.snapshot_pointer is None:
        return args, None, None
    ptr_path = Path(world.snapshot_pointer)
    if not ptr_path.is_file():
        raise HubError("SNAPSHOT_POINTER_MISSING", "世界快照指针文件缺失", world=world.world_id)
    try:
        ptr = json.loads(ptr_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HubError("SNAPSHOT_POINTER_INVALID", f"快照指针解析失败: {type(exc).__name__}", world=world.world_id) from exc
    if not isinstance(ptr, dict):
        raise HubError("SNAPSHOT_POINTER_INVALID", "快照指针 JSON 顶层必须是对象", world=world.world_id)
    snap_dir = str(ptr.get("work_dir") or ptr.get("snapshot_dir") or "").strip()
    snap_db = str(ptr.get("db_path") or "").strip()
    snap_rev = str(ptr.get("revision") or "").strip() or None
    if not snap_dir and snap_db:
        snap_dir = str(Path(snap_db).parent)

    needs_dir = any("{snapshot_dir}" in a for a in args)
    needs_db = any("{snapshot_db}" in a for a in args)
    if needs_dir and not snap_dir:
        raise HubError("SNAPSHOT_POINTER_INVALID", "快照指针缺少 work_dir / snapshot_dir", world=world.world_id)
    if needs_db and not snap_db:
        raise HubError("SNAPSHOT_POINTER_INVALID", "快照指针缺少 db_path", world=world.world_id)
    if snap_dir and not Path(snap_dir).is_dir():
        raise HubError("SNAPSHOT_DIR_MISSING", "快照指针指向的快照目录不存在", world=world.world_id)
    if needs_db and snap_db and not Path(snap_db).is_file():
        raise HubError("SNAPSHOT_DIR_MISSING", "快照指针指向的快照数据库文件不存在", world=world.world_id)

    resolved_dir = str(Path(snap_dir).resolve()) if snap_dir else None
    resolved_db = str(Path(snap_db).resolve()) if snap_db else ""
    resolved_args = [
        a.replace("{snapshot_dir}", resolved_dir or "").replace("{snapshot_db}", resolved_db)
        for a in args
    ]
    return resolved_args, snap_rev, resolved_dir


def resolve_world_launch_args(world: WorldConfig) -> tuple[list[str], str | None]:
    """解析世界启动参数；如配置了不可变快照指针 current.json，则展开 {snapshot_dir} / {snapshot_db}。"""
    resolved_args, snap_rev, _ = resolve_world_launch_spec(world)
    return resolved_args, snap_rev


def build_child_env(
    hub_id: str,
    world: WorldConfig,
    *,
    state_dir: Path,
    base_environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """构造最小受控子进程环境变量（不继承任意宿主凭据，隔离 ATLAS_TIER_* 并按逻辑 hub_id/world_id 注入）。"""
    src = os.environ if base_environ is None else base_environ
    out: dict[str, str] = {}
    for k in _SAFE_OS_ENV_KEYS:
        if k in src:
            out[k] = src[k]
    for k, v in world.env.items():
        if not k.upper().startswith("ATLAS_TIER_"):
            out[k] = v
    out["PYTHONIOENCODING"] = "utf-8"
    out["PYTHONUTF8"] = "1"
    out["PYTHONDONTWRITEBYTECODE"] = "1"
    if world.tier_store == "persistent":
        out[core_tier_store.ENV_TIER_STORE] = "sqlite"
        out[core_tier_store.ENV_TIER_DB] = str(tier_db_path(state_dir).resolve())
        out[core_tier_store.ENV_TIER_NAMESPACE] = f"{hub_id}/{world.world_id}"
    return out
