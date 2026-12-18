"""世界契约指纹（128-bit contract_id）与分层 atlas_describe_world 响应构造。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from atlas_core import budget as core_budget
from atlas_core import codec

from .config import WorldConfig
from .errors import HubError

DEFAULT_DESCRIBE_SUMMARY_MAX_BYTES = 8192
DEFAULT_DESCRIBE_SCHEMA_MAX_BYTES = 16384


def _normalize_tools(raw_tools: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """按工具名确定性排序，保留各工具 inputSchema 内部语义数组顺序。"""
    normalized = sorted(
        (dict(t) for t in raw_tools),
        key=lambda t: str(t.get("name") or ""),
    )
    return tuple(normalized)


def _normalize_prompts(raw_prompts: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    normalized = sorted(
        (dict(p) for p in raw_prompts),
        key=lambda p: str(p.get("name") or ""),
    )
    return tuple(normalized)


def compute_contract_id(
    *,
    world_id: str,
    work_id: str,
    universe_id: str,
    instructions: str,
    tools: tuple[dict[str, Any], ...],
    prompts: tuple[dict[str, Any], ...],
    atlas_capabilities: Mapping[str, Any],
) -> str:
    """基于世界研究纪律、工具/Prompt 声明与门禁策略计算 128-bit 稳定契约指纹。

    严格排除 PID、generation、数据库 mtime、data_revision/build_commit、冷启动耗时与当前额度使用量。
    """
    policy_slice = {
        "protocol_version": atlas_capabilities.get("protocol_version"),
        "tier_enabled": atlas_capabilities.get("tier_enabled"),
        "tier_policy_version": atlas_capabilities.get("tier_policy_version"),
    }
    canonical = json.dumps(
        {
            "world_id": world_id,
            "work_id": work_id,
            "universe_id": universe_id,
            "instructions": instructions,
            "tools": list(tools),
            "prompts": list(prompts),
            "policy": policy_slice,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"ctr_{digest}"


@dataclass(frozen=True)
class WorldContractSnapshot:
    world_id: str
    title: str
    universe_id: str
    work_id: str
    description: str
    server_name: str
    server_version: str
    instructions: str
    tools: tuple[dict[str, Any], ...]
    prompts: tuple[dict[str, Any], ...]
    atlas_capabilities: Mapping[str, Any]
    data_revision: str | None
    data_revision_kind: str
    tier_continuity: str
    contract_id: str
    generation: int

    def tool_names(self) -> tuple[str, ...]:
        return tuple(str(t.get("name") or "") for t in self.tools)

    def get_tool(self, name: str) -> dict[str, Any] | None:
        for t in self.tools:
            if t.get("name") == name:
                return t
        return None

    def get_prompt(self, name: str) -> dict[str, Any] | None:
        for p in self.prompts:
            if p.get("name") == name:
                return p
        return None


def build_contract_snapshot(
    *,
    world_cfg: WorldConfig,
    generation: int,
    server_name: str,
    server_version: str,
    instructions: str,
    raw_tools: list[dict[str, Any]],
    raw_prompts: list[dict[str, Any]],
    experimental_capabilities: Mapping[str, Any] | None,
    snapshot_pointer_revision: str | None = None,
) -> WorldContractSnapshot:
    tools = _normalize_tools(raw_tools)
    prompts = _normalize_prompts(raw_prompts)
    atlas_cap: dict[str, Any] = {}
    if isinstance(experimental_capabilities, Mapping) and isinstance(
        experimental_capabilities.get("atlas"), Mapping
    ):
        atlas_cap = dict(experimental_capabilities["atlas"])

    cap_rev = atlas_cap.get("data_revision")
    cap_kind = str(atlas_cap.get("data_revision_kind") or "unknown")
    if isinstance(cap_rev, str) and cap_rev.strip():
        data_revision: str | None = cap_rev.strip()
        data_revision_kind = cap_kind if cap_kind else "unknown"
    elif snapshot_pointer_revision:
        data_revision = snapshot_pointer_revision
        data_revision_kind = "snapshot_pointer"
    else:
        data_revision = None
        data_revision_kind = "unknown"

    tier_enabled = atlas_cap.get("tier_enabled")
    reported_store = str(atlas_cap.get("tier_store") or "")
    if world_cfg.tier_store == "persistent":
        if tier_enabled is False or reported_store == "disabled":
            tier_continuity = "tier_disabled"
        elif reported_store == "sqlite":
            tier_continuity = "verified_sqlite"
        else:
            tier_continuity = "legacy_unverified"
    else:
        if tier_enabled is False or reported_store == "disabled":
            tier_continuity = "tier_disabled"
        else:
            tier_continuity = "memory_only"

    cid = compute_contract_id(
        world_id=world_cfg.world_id,
        work_id=world_cfg.work_id,
        universe_id=world_cfg.universe_id,
        instructions=instructions,
        tools=tools,
        prompts=prompts,
        atlas_capabilities=atlas_cap,
    )
    return WorldContractSnapshot(
        world_id=world_cfg.world_id,
        title=world_cfg.title,
        universe_id=world_cfg.universe_id,
        work_id=world_cfg.work_id,
        description=world_cfg.description,
        server_name=server_name,
        server_version=server_version,
        instructions=instructions,
        tools=tools,
        prompts=prompts,
        atlas_capabilities=atlas_cap,
        data_revision=data_revision,
        data_revision_kind=data_revision_kind,
        tier_continuity=tier_continuity,
        contract_id=cid,
        generation=generation,
    )


def _summarize_tool(
    tool: Mapping[str, Any],
    *,
    desc_chars: int,
    include_enums: bool,
) -> dict[str, Any]:
    schema = tool.get("inputSchema") or {}
    props = schema.get("properties") or {}
    required = list(schema.get("required") or [])
    raw_desc = str(tool.get("description") or "").strip().replace("\r\n", "\n")
    first_line = raw_desc.splitlines()[0] if raw_desc else ""
    if desc_chars <= 0:
        summary = ""
    elif len(first_line) > desc_chars:
        summary = first_line[: desc_chars - 1] + "…"
    else:
        summary = first_line

    entry: dict[str, Any] = {
        "name": str(tool.get("name") or ""),
        "required": required,
        "params": sorted(str(k) for k in props.keys()),
    }
    if summary:
        entry["summary"] = summary
    if include_enums:
        enums: dict[str, list[Any]] = {}
        for pk, pv in sorted(props.items()):
            if isinstance(pv, Mapping) and isinstance(pv.get("enum"), list) and len(pv["enum"]) <= 12:
                enums[str(pk)] = list(pv["enum"])
        if enums:
            entry["enums"] = enums
    return entry


def build_describe_summary(
    snap: WorldContractSnapshot,
    *,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """构造分层紧凑世界契约摘要（默认 <= 8 KiB）。

    绝不静默截断完整领域 instructions；若预算连完整契约最低语义都无法容纳，
    返回可重试 PAGE_OVERFLOW 且不发放可用 contract_id。
    """
    eff_mb = DEFAULT_DESCRIBE_SUMMARY_MAX_BYTES if max_bytes is None else max_bytes
    eff_mb = core_budget.parse_max_bytes(eff_mb)
    assert eff_mb is not None

    prompts_summary = [
        {
            "name": str(p.get("name") or ""),
            "arguments": [
                {"name": str(a.get("name") or ""), "required": bool(a.get("required"))}
                for a in (p.get("arguments") or [])
                if isinstance(a, Mapping)
            ],
        }
        for p in snap.prompts
    ]

    def _assemble(desc_chars: int, include_enums: bool, include_prompts_args: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "world": snap.world_id,
            "title": snap.title,
            "universe_id": snap.universe_id,
            "work_id": snap.work_id,
            "contract_id": snap.contract_id,
            "generation": snap.generation,
            "data_revision": snap.data_revision,
            "data_revision_kind": snap.data_revision_kind,
            "tier_continuity": snap.tier_continuity,
            "instructions": snap.instructions,
            "tools": [
                _summarize_tool(t, desc_chars=desc_chars, include_enums=include_enums)
                for t in snap.tools
            ],
            "prompts": (
                prompts_summary
                if include_prompts_args
                else [str(p.get("name") or "") for p in snap.prompts]
            ),
            "usage_hint": (
                f"通过 atlas_call(world='{snap.world_id}', contract_id='{snap.contract_id}', "
                "tool=..., arguments={...}) 调用上述工具；需要单个工具完整参数定义时调 "
                f"atlas_describe_world(world='{snap.world_id}', detail='schema', tool='<name>')。"
            ),
        }
        return payload

    # 逐档收敛工具说明长度，但始终保留完整 instructions、全部工具名/必填项/参数列表
    for desc_chars, include_enums, include_prompts_args in (
        (160, True, True),
        (100, True, True),
        (80, False, True),
        (40, False, True),
        (0, False, True),
        (0, False, False),
    ):
        cand = _assemble(desc_chars, include_enums, include_prompts_args)
        if codec.utf8_byte_len(cand) <= eff_mb:
            return cand

    # 最低必需契约（含完整 instructions 与工具名）仍超预算 -> 拒发 contract_id，返回 PAGE_OVERFLOW
    min_cand = _assemble(0, False, False)
    min_bytes = codec.utf8_byte_len(min_cand)
    err = core_budget.page_overflow_error(
        max_bytes=eff_mb,
        minimum_required_bytes=min_bytes,
    )
    err["tool"] = "atlas_describe_world"
    return err


def build_describe_schema(
    snap: WorldContractSnapshot,
    *,
    tool: str | None = None,
    cursor: str | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """按单工具或分页方式返回原生工具完整 JSON Schema。"""
    eff_mb = DEFAULT_DESCRIBE_SCHEMA_MAX_BYTES if max_bytes is None else max_bytes
    eff_mb = core_budget.parse_max_bytes(eff_mb)
    assert eff_mb is not None

    if tool is not None:
        target = snap.get_tool(tool)
        if target is None:
            raise HubError(
                "UNKNOWN_TOOL",
                f"世界 {snap.world_id} 未声明工具 {tool!r}",
                world=snap.world_id,
                extra={"allowed_tools": list(snap.tool_names())},
            )
        payload = {
            "world": snap.world_id,
            "generation": snap.generation,
            "data_revision": snap.data_revision,
            "tool": target,
        }
        size = codec.utf8_byte_len(payload)
        if size > eff_mb:
            err = core_budget.page_overflow_error(
                max_bytes=eff_mb,
                minimum_required_bytes=size,
            )
            err["tool"] = "atlas_describe_world"
            return err
        return payload

    start = 0
    if cursor is not None and cursor != "":
        try:
            start = int(cursor)
            if start < 0 or start > len(snap.tools):
                raise ValueError("out of range")
        except ValueError as exc:
            raise HubError("INVALID_ARGUMENT", "cursor 必须为有效分页偏移", world=snap.world_id) from exc

    collected: list[dict[str, Any]] = []
    idx = start
    while idx < len(snap.tools):
        candidate_list = collected + [snap.tools[idx]]
        next_cur = str(idx + 1) if (idx + 1) < len(snap.tools) else None
        cand_payload = {
            "world": snap.world_id,
            "generation": snap.generation,
            "data_revision": snap.data_revision,
            "total_tools": len(snap.tools),
            "offset": start,
            "returned": len(candidate_list),
            "next_cursor": next_cur,
            "tools": candidate_list,
        }
        size = codec.utf8_byte_len(cand_payload)
        if size <= eff_mb:
            collected = candidate_list
            idx += 1
        else:
            if not collected:
                err = core_budget.page_overflow_error(
                    max_bytes=eff_mb,
                    minimum_required_bytes=size,
                )
                err["tool"] = "atlas_describe_world"
                return err
            break

    next_cursor = str(idx) if idx < len(snap.tools) else None
    return {
        "world": snap.world_id,
        "generation": snap.generation,
        "data_revision": snap.data_revision,
        "total_tools": len(snap.tools),
        "offset": start,
        "returned": len(collected),
        "next_cursor": next_cursor,
        "tools": collected,
    }
