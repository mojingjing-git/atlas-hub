"""世界契约指纹、分层摘要、防泄漏握手与 Prompt 动态适配测试（覆盖 H04, H06, H33, H38, H39）。"""

from __future__ import annotations

import sys

import pytest

from atlas_hub import config, contracts, facade, prompts
from atlas_hub.errors import HubError


def _sample_world() -> config.WorldConfig:
    return config.WorldConfig(
        world_id="lobcorp",
        title="脑叶公司",
        universe_id="pmoon",
        work_id="lobcorp",
        enabled=True,
        command=sys.executable,
        args=("-B",),
        tier_store="persistent",
    )


def _sample_tools() -> list[dict]:
    return [
        {
            "name": "search",
            "description": "在五张语种隔离索引中检索剧情与异想体档案。\n支持多译本与剧透过滤。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "edition": {"type": "string", "enum": ["community_zh_hans", "official_kr"]},
                    "tier": {"type": "string", "enum": ["lite", "extended", "deep", "unlimited"]},
                    "budget_key": {"type": "string"},
                },
                "required": ["query", "tier", "budget_key"],
            },
        },
        {
            "name": "get_chunk",
            "description": "按 chunk_id 读取原文与五轨对照。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "chunk_id": {"type": "string"},
                    "tier": {"type": "string"},
                    "budget_key": {"type": "string"},
                },
                "required": ["tier", "budget_key"],
            },
        },
    ]


def test_h04_facade_exposes_exactly_four_stable_tools() -> None:
    names = [d["name"] for d in facade.HUB_TOOL_DEFINITIONS]
    assert names == [
        "atlas_list_worlds",
        "atlas_describe_world",
        "atlas_call",
        "atlas_reload",
    ]


def test_h39_contract_id_sensitivity_and_stability() -> None:
    w = _sample_world()
    tools = _sample_tools()
    p1 = [{"name": "story_research_guide", "arguments": [{"name": "topic", "required": False}, {"name": "tier", "required": True}]}]
    cap1 = {"atlas": {"protocol_version": 1, "tier_enabled": True, "tier_store": "sqlite", "tier_policy_version": 1, "data_revision": "rev-1", "data_revision_kind": "build_commit"}}
    cap2 = {"atlas": {"protocol_version": 1, "tier_enabled": True, "tier_store": "sqlite", "tier_policy_version": 1, "data_revision": "rev-2", "data_revision_kind": "build_commit"}}

    s1 = contracts.build_contract_snapshot(
        world_cfg=w,
        generation=1,
        server_name="lobcorp-atlas",
        server_version="0.1.0",
        instructions="严格执行 L3 剧透隔离。",
        raw_tools=tools,
        raw_prompts=p1,
        experimental_capabilities=cap1,
    )
    assert s1.contract_id.startswith("ctr_") and len(s1.contract_id) == 36  # 128-bit hex
    assert s1.tier_continuity == "verified_sqlite"

    # 仅改变 generation 与 data_revision（工具顺序颠倒）-> contract_id 必须保持完全不变！
    s_same = contracts.build_contract_snapshot(
        world_cfg=w,
        generation=99,
        server_name="lobcorp-atlas",
        server_version="0.1.0",
        instructions="严格执行 L3 剧透隔离。",
        raw_tools=list(reversed(tools)),
        raw_prompts=p1,
        experimental_capabilities=cap2,
    )
    assert s_same.contract_id == s1.contract_id
    assert s_same.data_revision == "rev-2"

    # 仅修改 instructions -> contract_id 必须失效（H39）
    s_inst = contracts.build_contract_snapshot(
        world_cfg=w,
        generation=2,
        server_name="lobcorp-atlas",
        server_version="0.1.0",
        instructions="严格执行 L3 剧透隔离（追加规则）。",
        raw_tools=tools,
        raw_prompts=p1,
        experimental_capabilities=cap1,
    )
    assert s_inst.contract_id != s1.contract_id

    # 仅修改 Prompt 声明 -> contract_id 必须失效（H39）
    p2 = [{"name": "story_research_guide", "arguments": [{"name": "question", "required": True}, {"name": "tier", "required": True}]}]
    s_prompt = contracts.build_contract_snapshot(
        world_cfg=w,
        generation=2,
        server_name="lobcorp-atlas",
        server_version="0.1.0",
        instructions="严格执行 L3 剧透隔离。",
        raw_tools=tools,
        raw_prompts=p2,
        experimental_capabilities=cap1,
    )
    assert s_prompt.contract_id != s1.contract_id


def test_h38_describe_summary_budget_overflow_refuses_contract_id_and_schema_pagination() -> None:
    w = _sample_world()
    snap = contracts.build_contract_snapshot(
        world_cfg=w,
        generation=1,
        server_name="lobcorp-atlas",
        server_version="0.1.0",
        instructions="核心研究纪律：" + ("严禁剧透L3真名。" * 120),
        raw_tools=_sample_tools(),
        raw_prompts=[],
        experimental_capabilities={"atlas": {"tier_enabled": True, "tier_store": "sqlite"}},
    )
    # 正常 8 KiB 返回完整 instructions + contract_id
    summary = contracts.build_describe_summary(snap, max_bytes=8192)
    assert summary["contract_id"] == snap.contract_id
    assert summary["instructions"] == snap.instructions

    # 极小预算无法容纳完整 instructions -> PAGE_OVERFLOW 且不发放 contract_id！
    overflow = contracts.build_describe_summary(snap, max_bytes=512)
    assert overflow["error"] == "PAGE_OVERFLOW"
    assert overflow["retryable"] is True
    assert "contract_id" not in overflow
    # 用返回的 minimum_required_bytes 重试必成功
    retried = contracts.build_describe_summary(snap, max_bytes=overflow["minimum_required_bytes"])
    assert retried["contract_id"] == snap.contract_id

    # Schema 单工具查询与分页（550 B 恰好装入 1 个工具，验证游标翻页）
    single = contracts.build_describe_schema(snap, tool="search")
    assert single["tool"]["name"] == "search"
    page1 = contracts.build_describe_schema(snap, max_bytes=550)
    assert page1["returned"] == 1 and page1["next_cursor"] == "1"
    page2 = contracts.build_describe_schema(snap, cursor=page1["next_cursor"], max_bytes=550)
    assert page2["returned"] == 1 and page2["next_cursor"] is None


def test_h33_prompt_argument_dynamic_mapping_and_refusals() -> None:
    w = _sample_world()

    def _snap_with_args(arg_specs: list[dict]) -> contracts.WorldContractSnapshot:
        return contracts.build_contract_snapshot(
            world_cfg=w,
            generation=1,
            server_name="demo",
            server_version="0.1.0",
            instructions="r",
            raw_tools=[],
            raw_prompts=[{"name": "story_research_guide", "arguments": arg_specs}] if arg_specs is not None else [],
            experimental_capabilities={},
        )

    # 1) question + required tier (prts/iop style)
    s_q = _snap_with_args([{"name": "question", "required": True}, {"name": "tier", "required": True}])
    pname, mapped = prompts.adapt_prompt_arguments(s_q, question="阿米娅身世", tier="lite")
    assert pname == "story_research_guide" and mapped == {"question": "阿米娅身世", "tier": "lite"}
    with pytest.raises(HubError) as ei_tier:
        prompts.adapt_prompt_arguments(s_q, question="阿米娅身世", tier=None)
    assert ei_tier.value.error_code == "INVALID_ARGUMENT"

    # 2) topic + required tier (laplace/lobcorp style)
    s_t = _snap_with_args([{"name": "topic", "required": False}, {"name": "tier", "required": True}])
    _, mapped_t = prompts.adapt_prompt_arguments(s_t, question="碧蓝新星", tier="extended")
    assert mapped_t == {"topic": "碧蓝新星", "tier": "extended"}

    # 3) no tier declared -> must not forward tier
    s_notier = _snap_with_args([{"name": "topic", "required": False}])
    _, mapped_nt = prompts.adapt_prompt_arguments(s_notier, question="暴雨", tier="lite")
    assert mapped_nt == {"topic": "暴雨"}

    # 4) simultaneous question & topic -> PROMPT_CONTRACT_UNSUPPORTED
    s_both = _snap_with_args([{"name": "question", "required": True}, {"name": "topic", "required": True}])
    with pytest.raises(HubError) as ei_both:
        prompts.adapt_prompt_arguments(s_both, question="q")
    assert ei_both.value.error_code == "PROMPT_CONTRACT_UNSUPPORTED"

    # 5) unknown required arg -> PROMPT_CONTRACT_UNSUPPORTED
    s_extra = _snap_with_args([{"name": "topic", "required": True}, {"name": "spoiler_key", "required": True}])
    with pytest.raises(HubError) as ei_ex:
        prompts.adapt_prompt_arguments(s_extra, question="q")
    assert ei_ex.value.error_code == "PROMPT_CONTRACT_UNSUPPORTED"

    # 6) missing prompt -> PROMPT_UNAVAILABLE
    s_none = contracts.build_contract_snapshot(
        world_cfg=w, generation=1, server_name="d", server_version="0.1",
        instructions="r", raw_tools=[], raw_prompts=[], experimental_capabilities={},
    )
    with pytest.raises(HubError) as ei_none:
        prompts.adapt_prompt_arguments(s_none, question="q")
    assert ei_none.value.error_code == "PROMPT_UNAVAILABLE"
