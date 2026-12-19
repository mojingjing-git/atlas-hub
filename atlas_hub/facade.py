"""冻结四元工具 Facade（atlas_list_worlds / atlas_describe_world / atlas_call / atlas_reload）与无损透传。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atlas_core import budget as core_budget
from atlas_core import codec
from atlas_core import contracts as core_contracts
from mcp.types import CallToolResult, TextContent

from .contracts import (
    DEFAULT_DESCRIBE_SCHEMA_MAX_BYTES,
    DEFAULT_DESCRIBE_SUMMARY_MAX_BYTES,
    build_describe_schema,
    build_describe_summary,
)
from .errors import HubError, make_hub_error_payload, sanitize_hub_exception
from .lifecycle import HubManager

DEFAULT_LIST_MAX_BYTES = 4096
DEFAULT_RELOAD_MAX_BYTES = 4096

HUB_SERVER_INSTRUCTIONS = (
    "atlas-hub 是 Atlas 系列独立只读游戏知识库 MCP 的统一调度总控。\n"
    "固定四元工具工作流：\n"
    "1. 先调用 atlas_list_worlds 查看当前已批准启用的世界观与运行状态（不拉起未加载世界）。\n"
    "2. 进入任一世界前，必须先调用 atlas_describe_world(world=...) 完整获取该世界的研究纪律、工具清单与 contract_id。\n"
    "3. 业务查询统一通过 atlas_call(world=..., contract_id=..., tool=..., arguments={...}) 透传执行；"
    "支持可选 expected_data_revision 防止热更新前后混用新旧语料版本。"
    "参数校验失败时，保持原 world、contract_id、tier 与 budget_key，按需调用 "
    "atlas_describe_world(world=..., detail='schema', tool=...) 核对完整参数定义后修正重试；"
    "未经用户授权不得更换预算键或升档。\n"
    "4. 下游游戏代码或语料快照更新后，可调用 atlas_reload(world=...) 在不中断当前会话的前提下触发蓝绿代际重载；"
    "新增世界或修改命令/路径须在本地终端运行 `atlas-hub apply` 批准。"
)

HUB_TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "atlas_list_worlds",
        "description": (
            "列出当前已批准挂载的 Atlas 世界 ID、标题、所属世界观（universe_id）、状态与语料版本概况。"
            "只读且不启动未加载的世界进程，不返回本地路径或可执行命令。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_bytes": {
                    "type": "integer",
                    "minimum": 512,
                    "maximum": 1000000,
                    "description": "可选 UTF-8 字节预算上限（默认 4096）",
                },
            },
        },
    },
    {
        "name": "atlas_describe_world",
        "description": (
            "获取指定 Atlas 世界的完整领域研究纪律（instructions）、工具摘要或单工具原生 JSON Schema，"
            "并在完整送达摘要时发放用于 atlas_call 握手的 contract_id。"
            "示例: atlas_describe_world(world=\"arknights\") 或 atlas_describe_world(world=\"lobcorp\", detail=\"schema\", tool=\"search\")"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "world": {
                    "type": "string",
                    "minLength": 1,
                    "description": "目标世界 ID（来自 atlas_list_worlds）",
                },
                "detail": {
                    "type": "string",
                    "enum": ["summary", "schema"],
                    "default": "summary",
                    "description": "summary（默认，返回完整研究纪律、紧凑工具摘要与 contract_id）或 schema（按工具/分页获取完整 JSON Schema）",
                },
                "tool": {
                    "type": "string",
                    "description": "detail='schema' 时可选指定单个下游工具名，仅返回该工具完整 Schema",
                },
                "cursor": {
                    "type": "string",
                    "description": "detail='schema' 未指定 tool 时的分页游标",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": 512,
                    "maximum": 1000000,
                    "description": (
                        f"可选 UTF-8 字节预算上限（summary 默认 {DEFAULT_DESCRIBE_SUMMARY_MAX_BYTES}，"
                        f"schema 默认 {DEFAULT_DESCRIBE_SCHEMA_MAX_BYTES}）"
                    ),
                },
            },
            "required": ["world"],
        },
    },
    {
        "name": "atlas_call",
        "description": (
            "透传调用指定 Atlas 世界的原生只读工具，原样保留下游 content、structuredContent、budget_quota 与 max_bytes 语义。"
            "必须携带该世界最新 atlas_describe_world 返回的 contract_id。"
            "示例: atlas_call(world=\"lobcorp\", contract_id=\"ctr_...\", tool=\"search\", arguments={\"query\":\"碧蓝新星\",\"tier\":\"lite\",\"budget_key\":\"case-a1b2c3d4\"})"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "world": {
                    "type": "string",
                    "minLength": 1,
                    "description": "目标世界 ID",
                },
                "contract_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "由 atlas_describe_world 签发的世界契约握手 ID",
                },
                "tool": {
                    "type": "string",
                    "minLength": 1,
                    "description": "目标世界原生工具名称（如 search / get_chunk / get_entity_dossier）",
                },
                "arguments": {
                    "type": "object",
                    "description": "透传给目标世界原生工具的完整参数对象（含下游门禁所需的 tier 与 budget_key）",
                },
                "expected_data_revision": {
                    "type": "string",
                    "description": "可选语料版本锁；若世界实际 data_revision 发生变化则返回 WORLD_DATA_REVISION_CHANGED",
                },
            },
            "required": ["world", "contract_id", "tool", "arguments"],
        },
    },
    {
        "name": "atlas_reload",
        "description": (
            "在不中断当前对话的前提下，对已批准的 Atlas 世界执行蓝绿代际热重载并同步跨客户端 reload_epochs。"
            "新代启动失败时自动保留原可用代继续服务；磁盘上未经过 `atlas-hub apply` 批准的新命令不会执行。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "world": {
                    "type": "string",
                    "description": "可选指定重载单个世界 ID；省略则重载全部活跃世界",
                },
                "mode": {
                    "type": "string",
                    "enum": ["restart", "changed"],
                    "default": "restart",
                    "description": "restart（默认，重启目标活跃世界以吃进代码或原地数据更新）或 changed（仅切换检测到变更的世界）",
                },
                "warm": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否对当前未启动的世界执行预热拉起（默认 false）",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": 512,
                    "maximum": 1000000,
                    "description": "可选 UTF-8 字节预算上限（默认 4096）",
                },
            },
        },
    },
)

_ALLOWED_TOOL_NAMES = frozenset(str(d["name"]) for d in HUB_TOOL_DEFINITIONS)


def _json_call_result(payload: dict[str, Any], *, is_error: bool | None = None) -> CallToolResult:
    raw = codec.json_text(payload)
    if is_error is None:
        err = payload.get("error")
        effective_err = bool(err.strip()) if isinstance(err, str) else (err is not None and err is not False)
    else:
        effective_err = bool(is_error)
    return CallToolResult(
        content=[TextContent(type="text", text=raw)],
        structuredContent=payload,
        isError=effective_err,
    )


def _parse_optional_max_bytes(raw: Any, *, default: int) -> tuple[int | None, dict[str, Any] | None]:
    if raw is None:
        return default, None
    try:
        return core_budget.parse_max_bytes(raw), None
    except ValueError as exc:
        return None, make_hub_error_payload("INVALID_ARGUMENT", str(exc), retryable=True)


def _fit_simple_budget(payload: dict[str, Any], *, tool: str, max_bytes: int) -> dict[str, Any]:
    size = codec.utf8_byte_len(payload)
    if size <= max_bytes:
        return payload
    err = core_budget.page_overflow_error(max_bytes=max_bytes, minimum_required_bytes=size)
    err["tool"] = tool
    return err


def _passthrough_downstream_result(
    res: CallToolResult,
    *,
    world_id: str,
    generation: int,
    data_revision: str | None,
) -> CallToolResult:
    """无损透传下游 content / structuredContent / isError，仅在 _meta 附加受控 Hub 命名空间字段。"""
    meta: dict[str, Any] = {}
    raw_meta = getattr(res, "meta", None)
    if isinstance(raw_meta, Mapping):
        for k, v in raw_meta.items():
            if isinstance(k, str) and not k.startswith("atlas-hub/"):
                meta[k] = v
    meta["atlas-hub/world"] = world_id
    meta["atlas-hub/generation"] = generation
    meta["atlas-hub/data_revision"] = data_revision

    kwargs: dict[str, Any] = {
        "content": list(res.content),
        "isError": bool(res.is_error),
        "_meta": meta,
    }
    sc = getattr(res, "structured_content", None)
    if sc is not None:
        kwargs["structuredContent"] = sc
    return CallToolResult(**kwargs)


async def dispatch_hub_tool(
    manager: HubManager,
    name: str,
    arguments: Any,
) -> CallToolResult:
    """四元工具统一路由入口。"""
    if name not in _ALLOWED_TOOL_NAMES:
        return _json_call_result(
            make_hub_error_payload(
                "UNKNOWN_TOOL",
                f"未知 Hub 工具: {core_contracts.clip_echo(name)}",
                retryable=False,
                extra={"allowed_tools": sorted(_ALLOWED_TOOL_NAMES)},
            )
        )

    if arguments is None:
        args: Mapping[str, Any] = {}
    elif not isinstance(arguments, Mapping):
        return _json_call_result(make_hub_error_payload("INVALID_ARGUMENT", "工具参数必须是 JSON 对象", retryable=True))
    else:
        args = arguments

    # 先校验未声明参数与孤立 UTF-16 代理项（atlas_call 允许缺失 contract_id 以便返回明确 WORLD_DESCRIPTION_REQUIRED）
    spec = next(d for d in HUB_TOOL_DEFINITIONS if d["name"] == name)
    props = (spec.get("inputSchema") or {}).get("properties") or {}
    bad_utf8 = core_contracts.invalid_utf8_argument(args)
    if bad_utf8 is not None:
        return _json_call_result(
            make_hub_error_payload("INVALID_ARGUMENT", f"参数 {bad_utf8} 包含非法 UTF-8 代理项", retryable=True)
        )
    unknown = sorted(set(args.keys()) - set(props.keys()))
    if unknown:
        return _json_call_result(
            make_hub_error_payload(
                "UNKNOWN_ARGUMENT",
                f"工具 {name} 收到未声明参数: {', '.join(core_contracts.clip_echo(k) for k in unknown)}",
                retryable=True,
                extra={"allowed_arguments": sorted(props.keys())},
            )
        )

    try:
        if name == "atlas_list_worlds":
            mb, mb_err = _parse_optional_max_bytes(args.get("max_bytes"), default=DEFAULT_LIST_MAX_BYTES)
            if mb_err is not None:
                return _json_call_result(mb_err)
            assert mb is not None
            payload = manager.list_worlds_view()
            return _json_call_result(_fit_simple_budget(payload, tool=name, max_bytes=mb))

        if name == "atlas_describe_world":
            world_id = args.get("world")
            if not isinstance(world_id, str) or not world_id.strip():
                return _json_call_result(make_hub_error_payload("INVALID_ARGUMENT", "world 必须是非空字符串", retryable=True))
            world_id = world_id.strip()
            detail = args.get("detail", "summary")
            if detail not in ("summary", "schema"):
                return _json_call_result(
                    make_hub_error_payload("INVALID_ARGUMENT", "detail 必须是 'summary' 或 'schema'", world=world_id, retryable=True)
                )
            default_mb = (
                DEFAULT_DESCRIBE_SUMMARY_MAX_BYTES
                if detail == "summary"
                else DEFAULT_DESCRIBE_SCHEMA_MAX_BYTES
            )
            mb, mb_err = _parse_optional_max_bytes(args.get("max_bytes"), default=default_mb)
            if mb_err is not None:
                return _json_call_result(mb_err)
            assert mb is not None

            snap = await manager.describe_world(world_id)
            if detail == "summary":
                return _json_call_result(build_describe_summary(snap, max_bytes=mb))
            tool_name = args.get("tool")
            if tool_name is not None and not isinstance(tool_name, str):
                return _json_call_result(make_hub_error_payload("INVALID_ARGUMENT", "tool 必须是字符串", world=world_id, retryable=True))
            cursor = args.get("cursor")
            if cursor is not None and not isinstance(cursor, str):
                return _json_call_result(make_hub_error_payload("INVALID_ARGUMENT", "cursor 必须是字符串", world=world_id, retryable=True))
            return _json_call_result(
                build_describe_schema(
                    snap,
                    tool=tool_name.strip() if isinstance(tool_name, str) and tool_name.strip() else None,
                    cursor=cursor,
                    max_bytes=mb,
                )
            )

        if name == "atlas_call":
            world_id = args.get("world")
            if not isinstance(world_id, str) or not world_id.strip():
                return _json_call_result(make_hub_error_payload("INVALID_ARGUMENT", "world 必须是非空字符串", retryable=True))
            world_id = world_id.strip()
            tool_name = args.get("tool")
            if not isinstance(tool_name, str) or not tool_name.strip():
                return _json_call_result(make_hub_error_payload("INVALID_ARGUMENT", "tool 必须是非空字符串", world=world_id, retryable=True))
            raw_tool_args = args.get("arguments")
            if not isinstance(raw_tool_args, Mapping):
                return _json_call_result(
                    make_hub_error_payload("INVALID_ARGUMENT", "arguments 必须是 JSON 对象", world=world_id, retryable=True)
                )
            exp_rev = args.get("expected_data_revision")
            if exp_rev is not None:
                if not isinstance(exp_rev, str) or not exp_rev.strip():
                    return _json_call_result(
                        make_hub_error_payload(
                            "INVALID_ARGUMENT",
                            "expected_data_revision 必须是非空字符串（如需跳过版本锁请省略该字段）",
                            world=world_id,
                            retryable=True,
                        )
                    )
                clean_exp_rev: str | None = exp_rev.strip()
            else:
                clean_exp_rev = None
            raw_cid = args.get("contract_id")
            cid = raw_cid.strip() if isinstance(raw_cid, str) else None
            res, snap = await manager.call_world_tool(
                world_id=world_id,
                contract_id=cid,
                tool=tool_name.strip(),
                arguments=dict(raw_tool_args),
                expected_data_revision=clean_exp_rev,
            )
            return _passthrough_downstream_result(
                res,
                world_id=snap.world_id,
                generation=snap.generation,
                data_revision=snap.data_revision,
            )

        if name == "atlas_reload":
            raw_w = args.get("world")
            if raw_w is not None and (not isinstance(raw_w, str) or not raw_w.strip()):
                return _json_call_result(make_hub_error_payload("INVALID_ARGUMENT", "world 必须是非空字符串", retryable=True))
            mode = args.get("mode", "restart")
            if not isinstance(mode, str):
                return _json_call_result(make_hub_error_payload("INVALID_ARGUMENT", "mode 必须是字符串", retryable=True))
            warm = args.get("warm", False)
            if not isinstance(warm, bool):
                return _json_call_result(make_hub_error_payload("INVALID_ARGUMENT", "warm 必须是布尔值", retryable=True))
            mb, mb_err = _parse_optional_max_bytes(args.get("max_bytes"), default=DEFAULT_RELOAD_MAX_BYTES)
            if mb_err is not None:
                return _json_call_result(mb_err)
            assert mb is not None
            payload = await manager.reload_worlds(
                world=raw_w.strip() if isinstance(raw_w, str) else None,
                mode=mode,
                warm=warm,
                source="mcp",
            )
            return _json_call_result(_fit_simple_budget(payload, tool=name, max_bytes=mb))
    except HubError as exc:
        return _json_call_result(exc.to_payload())
    except Exception as exc:  # noqa: BLE001
        return _json_call_result(sanitize_hub_exception(exc))

    return _json_call_result(make_hub_error_payload("UNKNOWN_TOOL", f"未处理工具: {name}"))
