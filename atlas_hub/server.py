"""Atlas Hub 上游 MCP stdio 服务适配层（兼容 MCP SDK v1/v2）。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    GetPromptResult,
    ListPromptsResult,
    ListToolsResult,
    Prompt,
    PromptArgument,
    PromptMessage,
    TextContent,
    Tool,
)

from . import __version__
from .errors import HubError
from .facade import HUB_SERVER_INSTRUCTIONS, HUB_TOOL_DEFINITIONS, dispatch_hub_tool
from .lifecycle import HubManager
from .prompts import HUB_PROMPT_DEFINITION, HUB_PROMPT_NAME


def create_hub_server(manager: HubManager) -> Server:
    tools = [
        Tool(name=d["name"], description=d["description"], inputSchema=d["inputSchema"])
        for d in HUB_TOOL_DEFINITIONS
    ]
    prompt_obj = Prompt(
        name=HUB_PROMPT_DEFINITION["name"],
        description=HUB_PROMPT_DEFINITION["description"],
        arguments=[PromptArgument(**a) for a in HUB_PROMPT_DEFINITION["arguments"]],
    )

    async def _list_tools() -> list[Tool]:
        return list(tools)

    async def _list_prompts() -> list[Prompt]:
        return [prompt_obj]

    async def _get_prompt(name: str, arguments: Mapping[str, Any] | None) -> GetPromptResult:
        if name != HUB_PROMPT_NAME:
            raise MCPError(INVALID_PARAMS, f"未知 Prompt: {name}")
        args = dict(arguments or {})
        world_id = str(args.get("world") or "").strip()
        question = str(args.get("question") or "").strip()
        tier = str(args.get("tier") or "").strip() or None
        if not world_id:
            raise MCPError(INVALID_PARAMS, "atlas_research_guide 必须提供 world 参数")
        if not question:
            raise MCPError(INVALID_PARAMS, "atlas_research_guide 必须提供 question 参数")
        try:
            preamble, downstream_res = await manager.get_world_research_guide(
                world_id=world_id,
                question=question,
                tier=tier,
            )
        except HubError as exc:
            raise MCPError(INVALID_PARAMS, f"[{exc.error_code}] {exc.detail}") from exc

        messages: list[PromptMessage] = [
            PromptMessage(role="user", content=TextContent(type="text", text=preamble))
        ]
        messages.extend(downstream_res.messages)
        return GetPromptResult(
            description=downstream_res.description or HUB_PROMPT_DEFINITION["description"],
            messages=messages,
        )

    init_params = inspect.signature(Server.__init__).parameters
    if "on_list_tools" in init_params:
        async def _on_list_tools(_ctx: Any, _params: Any) -> ListToolsResult:
            return ListToolsResult(tools=await _list_tools())

        async def _on_call_tool(_ctx: Any, params: Any) -> Any:
            return await dispatch_hub_tool(manager, params.name, params.arguments)

        async def _on_list_prompts(_ctx: Any, _params: Any) -> ListPromptsResult:
            return ListPromptsResult(prompts=await _list_prompts())

        async def _on_get_prompt(_ctx: Any, params: Any) -> GetPromptResult:
            return await _get_prompt(params.name, getattr(params, "arguments", None))

        kwargs: dict[str, Any] = {
            "version": __version__,
            "on_list_tools": _on_list_tools,
            "on_call_tool": _on_call_tool,
        }
        if "instructions" in init_params:
            kwargs["instructions"] = HUB_SERVER_INSTRUCTIONS
        if "on_list_prompts" in init_params:
            kwargs["on_list_prompts"] = _on_list_prompts
        if "on_get_prompt" in init_params:
            kwargs["on_get_prompt"] = _on_get_prompt
        return Server("atlas-hub", **kwargs)

    kwargs = {"instructions": HUB_SERVER_INSTRUCTIONS} if "instructions" in init_params else {}
    app = Server("atlas-hub", **kwargs)
    app.list_tools()(_list_tools)

    async def _v1_call_tool(name: str, arguments: Mapping[str, Any] | None) -> Any:
        return await dispatch_hub_tool(manager, name, arguments)

    app.call_tool()(_v1_call_tool)
    app.list_prompts()(_list_prompts)
    app.get_prompt()(_get_prompt)
    return app


async def run_hub_stdio(
    *,
    config_path: Path,
    state_dir: Path,
    reload_policy: str = "registered",
) -> None:
    manager = HubManager(
        config_path=config_path,
        state_dir=state_dir,
        reload_policy=reload_policy,
    )
    manager.start_background_tasks()
    app = create_hub_server(manager)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await app.run(read_stream, write_stream, app.create_initialization_options())
    finally:
        await manager.shutdown()


def serve_hub_stdio_sync(
    *,
    config_path: Path,
    state_dir: Path,
    reload_policy: str = "registered",
) -> None:
    asyncio.run(
        run_hub_stdio(
            config_path=config_path,
            state_dir=state_dir,
            reload_policy=reload_policy,
        )
    )
