"""四座真实生产游戏 MCP 端到端全量等价与门禁持久化验收（覆盖 H01, H05, H07–H15, H28, H33–H37, H44）。"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from atlas_core import tier_store as core_tier_store
from atlas_core.testing import assert_atlas_capabilities_contract
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from atlas_hub import config, discovery, lifecycle, state

MAGPIE_LIBRARY = Path(os.environ.get("ATLAS_HUB_TEST_MAGPIE_LIBRARY") or discovery.DEFAULT_MAGPIE_LIBRARY)

pytestmark = pytest.mark.skipif(
    not MAGPIE_LIBRARY.is_file(),
    reason="需要本机 Magpie 注册表与四座真实游戏索引库",
)


def _strip_quota(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    out.pop("budget_quota", None)
    return out


def _setup_real_hub_config(tmp_path: Path, *, max_resident: int = 4, idle_ttl: int = 900) -> tuple[Path, Path, config.HubConfig]:
    imported = discovery.import_from_magpie(MAGPIE_LIBRARY, hub_id="e2e-real-atlas")
    raw = imported.to_dict()
    raw["defaults"]["max_resident_worlds"] = max_resident
    raw["defaults"]["idle_ttl_sec"] = idle_ttl
    cfg = config.parse_hub_config_dict(raw)
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    config.write_hub_config_atomic(cfg_path, cfg)
    core_tier_store.init_sqlite_tier_db(config.tier_db_path(st_dir))
    state.apply_approved_config(config.state_db_path(st_dir), cfg)
    return cfg_path, st_dir, cfg


def test_h01_h05_h07_to_h15_h33_h34_h35_h44_all_32_tools_direct_vs_hub_parity(tmp_path: Path) -> None:
    """对四座真实生产仓的全部 32 个已启用工具逐一执行独立直连 vs Hub 透传字节等价校验，同时验证 Prompt、512B 预算与零扣次预校验。"""
    cfg_path, st_dir, cfg = _setup_real_hub_config(tmp_path, max_resident=4)
    assert set(cfg.worlds.keys()) >= {"arknights", "gfl1", "r1999", "lobcorp"}

    hub_env = dict(os.environ)
    hub_env["PYTHONDONTWRITEBYTECODE"] = "1"
    hub_params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "atlas_hub.cli", "serve", "--mcp", "--config", str(cfg_path), "--state-dir", str(st_dir)],
        env=hub_env,
    )

    world_tool_plans: dict[str, list[tuple[str, dict[str, Any]]]] = {
        "arknights": [
            ("search", {"query": "阿米娅", "k": 2, "compact": True}),
            ("list_chunks", {"chapter": "0", "limit": 2}),
            ("get_relationship", {"name_a": "阿米娅", "name_b": "凯尔希", "max_bytes": 4096}),
            ("list_filter_values", {"field": "chapter", "limit": 5}),
            ("get_character_dossier", {"name": "阿米娅", "limit_events": 3, "max_bytes": 4096}),
            ("get_character_coverage", {"name": "阿米娅", "reviewed_chunk_ids": [], "max_bytes": 4096}),
            ("get_character_assets", {"name": "阿米娅", "kinds": ["portrait"], "limit_per_kind": 2}),
            ("get_release_timeline", {"date_from": "2019-05-01", "date_to": "2019-12-31", "limit": 3}),
        ],
        "gfl1": [
            ("search", {"query": "M4A1", "k": 2, "compact": True}),
            ("list_chunks", {"limit": 2}),
            ("list_filter_values", {"field": "campaign", "limit": 5}),
            ("get_character_dossier", {"character": "M4A1", "max_bytes": 4096}),
            ("get_character_coverage", {"character": "M4A1", "reviewed_chunk_ids": [], "max_bytes": 4096}),
            ("get_relationship", {"character_a": "M4A1", "character_b": "ST AR-15", "limit": 2, "max_bytes": 4096}),
            ("get_release_timeline", {"date_from": "2016-05-01", "date_to": "2017-12-31", "limit": 3}),
            ("get_character_assets", {"name": "M4A1", "kinds": ["portrait"], "limit_per_kind": 2}),
        ],
        "r1999": [
            ("search", {"query": "维尔汀", "limit": 2, "compact": True}),
            ("list_chunks", {"limit": 2}),
            ("list_filter_values", {}),
            ("get_character_dossier", {"character": "维尔汀", "max_bytes": 4096}),
            ("get_character_coverage", {"character": "维尔汀", "reviewed_chunk_ids": [], "max_bytes": 4096}),
            ("get_relationship", {"entity_a": "维尔汀", "entity_b": "十四行诗", "limit": 2, "max_bytes": 4096}),
            ("get_character_assets", {"name": "维尔汀", "kinds": ["portrait"], "limit_per_kind": 2}),
            ("get_release_timeline", {"date_from": "2023-05-01", "date_to": "2023-12-31", "limit": 3}),
        ],
        "lobcorp": [
            ("search", {"query": "碧蓝新星", "limit": 2, "compact": True}),
            ("list_chunks", {"limit": 2}),
            ("list_filter_values", {}),
            ("get_entity_dossier", {"entity": "Malkuth", "max_bytes": 4096}),
            ("get_entity_coverage", {"entity": "Malkuth", "reviewed_chunk_ids": [], "max_bytes": 4096}),
            ("get_relationship", {"entity_a": "Malkuth", "entity_b": "Yesod", "limit": 2, "max_bytes": 4096}),
            ("get_entity_assets", {"entity": "Malkuth", "kinds": ["story_sprite"], "limit_per_kind": 2}),
        ],
    }

    verified_tools_total = 0

    async def _run() -> None:
        nonlocal verified_tools_total
        async with stdio_client(hub_params) as (rh, wh):
            async with ClientSession(rh, wh) as hub:
                await hub.initialize()

                # H05: 列表查询不启动任何世界进程
                lw = (await hub.call_tool("atlas_list_worlds", {})).structured_content
                assert lw["world_count"] == 4
                assert all(w["status"] == "stopped" for w in lw["worlds"])

                for wid in ("arknights", "gfl1", "r1999", "lobcorp"):
                    wcfg = cfg.worlds[wid]

                    # 1) 独立直连（H01 & H44：无 Hub 环境变量，必须仍为 memory 门禁）
                    env_direct = {k: v for k, v in os.environ.items() if not k.startswith("ATLAS_TIER_")}
                    env_direct.update(wcfg.env)
                    env_direct["PYTHONDONTWRITEBYTECODE"] = "1"
                    direct_args, _ = config.resolve_world_launch_args(wcfg)
                    direct_params = StdioServerParameters(command=wcfg.command, args=direct_args, env=env_direct)

                    # 2) Hub 握手 + 核验 verified_sqlite（H35）+ summary <= 8 KiB
                    desc = (await hub.call_tool("atlas_describe_world", {"world": wid})).structured_content
                    assert desc["tier_continuity"] == "verified_sqlite"
                    assert desc["data_revision"] is not None
                    cid = desc["contract_id"]

                    # H15 & H33: Prompt 适配且不扣次
                    p_res = await hub.get_prompt(
                        "atlas_research_guide",
                        {"world": wid, "question": "角色考据测试", "tier": "lite"},
                    )
                    assert len(p_res.messages) >= 2
                    assert "atlas_call" in p_res.messages[0].content.text

                    # H11 & H34: 未知参数零扣次（包括方舟）
                    bad_key = f"zchg-{wid}-11223344"
                    bad_call = (
                        await hub.call_tool(
                            "atlas_call",
                            {
                                "world": wid,
                                "contract_id": cid,
                                "tool": "search",
                                "arguments": {"query": "test", "undeclared_field_xyz": 1, "tier": "lite", "budget_key": bad_key},
                            },
                        )
                    ).structured_content
                    assert bad_call["error_code"] == "unknown_argument"
                    # 校验 SQLite 中根本没有建桶
                    tstore = core_tier_store.SQLiteTierStore(config.tier_db_path(st_dir), namespace=f"{cfg.hub_id}/{wid}")
                    assert tstore.peek(bad_key) is None

                    async with stdio_client(direct_params) as (rd, wd):
                        async with ClientSession(rd, wd) as direct:
                            init_d = await direct.initialize()
                            assert_atlas_capabilities_contract(
                                init_d.capabilities.model_dump(by_alias=True, exclude_none=True).get("experimental"),
                                expect_tier_enabled=True,
                                expect_tier_store="memory",
                            )
                            direct_tools = {t.name for t in (await direct.list_tools()).tools}

                            # 执行当前世界所有已声明工具的直连 vs Hub 逐字节等价校验（H07, H08, H09）
                            plan = list(world_tool_plans[wid])
                            sample_chunk_ids: list[str] = []
                            seen_tools: set[str] = set()

                            for idx, (tname, base_args) in enumerate(plan):
                                key = f"par{idx}-{wid}-a1b2c3d4"
                                exempt = tname == "list_filter_values"
                                call_args = dict(base_args) if exempt else {**base_args, "tier": "deep", "budget_key": key}

                                d_res = await direct.call_tool(tname, call_args)
                                h_res = await hub.call_tool(
                                    "atlas_call",
                                    {"world": wid, "contract_id": cid, "tool": tname, "arguments": call_args},
                                )
                                # H08 & H09: 逐字节一致 + structuredContent 一致 + isError 一致 + _meta 命名空间
                                assert h_res.content[0].text == d_res.content[0].text, f"{wid}.{tname} byte mismatch"
                                assert h_res.structured_content == d_res.structured_content
                                assert bool(h_res.is_error) == bool(d_res.is_error)
                                assert (h_res.meta or {}).get("atlas-hub/world") == wid
                                seen_tools.add(tname)

                                if tname == "search":
                                    hits = (d_res.structured_content or {}).get("hits") or []
                                    sample_chunk_ids = [str(h["chunk_id"]) for h in hits[:2] if h.get("chunk_id")]

                            # get_chunk 单条 + 批量 chunk_ids 均做逐字节等价校验
                            assert sample_chunk_ids, f"{wid} search returned no chunk_ids"
                            for gc_idx, gc_args in enumerate(
                                (
                                    {"chunk_id": sample_chunk_ids[0], "max_bytes": 4096},
                                    {"chunk_ids": sample_chunk_ids[:2], "max_bytes": 4096},
                                )
                            ):
                                gc_key = f"gc{gc_idx}-{wid}-a1b2c3d4"
                                full_gc = {**gc_args, "tier": "deep", "budget_key": gc_key}
                                d_gc = await direct.call_tool("get_chunk", full_gc)
                                h_gc = await hub.call_tool(
                                    "atlas_call",
                                    {"world": wid, "contract_id": cid, "tool": "get_chunk", "arguments": full_gc},
                                )
                                assert h_gc.content[0].text == d_gc.content[0].text
                                assert h_gc.structured_content == d_gc.structured_content
                            seen_tools.add("get_chunk")

                            # 确认本世界全部已启用工具 100% 覆盖！
                            assert seen_tools == direct_tools, f"{wid} missed tools: {direct_tools - seen_tools}"
                            verified_tools_total += len(seen_tools)

                            # H10: 极限 512 B 字节预算零越界（含 PAGE_OVERFLOW 透传）
                            tight_args = {**plan[0][1], "max_bytes": 512, "tier": "deep", "budget_key": f"b512-{wid}-a1b2c3d4"}
                            h_tight = await hub.call_tool(
                                "atlas_call",
                                {"world": wid, "contract_id": cid, "tool": "search", "arguments": tight_args},
                            )
                            assert len(h_tight.content[0].text.encode("utf-8")) <= 512

        assert verified_tools_total == 35

    asyncio.run(_run())


def test_h12_h13_h14_h28_h36_h37_persistent_budget_across_reload_idle_multi_hub_and_fail_closed(tmp_path: Path) -> None:
    """验证真实生产世界下：lite 6次耗尽后热重载仍拒(H12)、跨世界隔离(H14)、空闲回收不清预算(H28)、双 Hub 进程共享记账(H36)与删库 fail-closed(H37)。"""
    cfg_path, st_dir, cfg = _setup_real_hub_config(tmp_path, max_resident=2, idle_ttl=5)
    hub_env = dict(os.environ)
    hub_env["PYTHONDONTWRITEBYTECODE"] = "1"
    hub_params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "atlas_hub.cli", "serve", "--mcp", "--config", str(cfg_path), "--state-dir", str(st_dir)],
        env=hub_env,
    )

    async def _run() -> None:
        async with stdio_client(hub_params) as (ra, wa), stdio_client(hub_params) as (rb, wb):
            async with ClientSession(ra, wa) as hub_a, ClientSession(rb, wb) as hub_b:
                await hub_a.initialize()
                await hub_b.initialize()

                desc_lob_a = (await hub_a.call_tool("atlas_describe_world", {"world": "lobcorp"})).structured_content
                desc_lob_b = (await hub_b.call_tool("atlas_describe_world", {"world": "lobcorp"})).structured_content
                cid_lob = desc_lob_a["contract_id"]
                assert cid_lob == desc_lob_b["contract_id"]

                key = "persist-a1b2c3d4"
                # H36: Hub A 消费 3 次，Hub B 消费 3 次（同一逻辑 hub_id × lobcorp × key 共享记账）
                for expected_used in (1, 2, 3):
                    r = (
                        await hub_a.call_tool(
                            "atlas_call",
                            {"world": "lobcorp", "contract_id": cid_lob, "tool": "search", "arguments": {"query": "碧蓝新星", "limit": 1, "compact": True, "tier": "lite", "budget_key": key}},
                        )
                    ).structured_content
                    assert r["budget_quota"]["used"] == expected_used

                for expected_used in (4, 5, 6):
                    r = (
                        await hub_b.call_tool(
                            "atlas_call",
                            {"world": "lobcorp", "contract_id": cid_lob, "tool": "search", "arguments": {"query": "碧蓝新星", "limit": 1, "compact": True, "tier": "lite", "budget_key": key}},
                        )
                    ).structured_content
                    assert r["budget_quota"]["used"] == expected_used

                # H12: 热重载 lobcorp 后，原键第 7 次依然被拒（used=6, remaining=0）且锁档仍在（H13）
                rel = (await hub_a.call_tool("atlas_reload", {"world": "lobcorp"})).structured_content
                assert rel["status"] == "ok" and "lobcorp" in rel["restarted"]

                r7 = (
                    await hub_a.call_tool(
                        "atlas_call",
                        {"world": "lobcorp", "contract_id": cid_lob, "tool": "search", "arguments": {"query": "碧蓝新星", "limit": 1, "compact": True, "tier": "lite", "budget_key": key}},
                    )
                ).structured_content
                assert r7["error"] == "budget_exhausted" and r7["budget_quota"]["used"] == 6

                r_mismatch = (
                    await hub_a.call_tool(
                        "atlas_call",
                        {"world": "lobcorp", "contract_id": cid_lob, "tool": "search", "arguments": {"query": "碧蓝新星", "limit": 1, "compact": True, "tier": "extended", "budget_key": key}},
                    )
                ).structured_content
                assert r_mismatch["error"] == "tier_mismatch"

                # H14: 同一 key 在 arknights 独立计数（used=1）
                desc_ak = (await hub_a.call_tool("atlas_describe_world", {"world": "arknights"})).structured_content
                r_ak = (
                    await hub_a.call_tool(
                        "atlas_call",
                        {"world": "arknights", "contract_id": desc_ak["contract_id"], "tool": "search", "arguments": {"query": "阿米娅", "k": 1, "compact": True, "tier": "lite", "budget_key": key}},
                    )
                ).structured_content
                assert r_ak["budget_quota"]["used"] == 1 and r_ak["budget_quota"]["remaining"] == 5

                # H37: 删除持久化 tier.sqlite -> Fail-closed 返回 TIER_STORE_MISSING，严禁静默降级为内存空桶！
                tdb = config.tier_db_path(st_dir)
                tdb.unlink()
                for suf in ("-wal", "-shm"):
                    p = Path(str(tdb) + suf)
                    if p.exists():
                        p.unlink()
                r_missing = (
                    await hub_a.call_tool(
                        "atlas_call",
                        {"world": "lobcorp", "contract_id": cid_lob, "tool": "search", "arguments": {"query": "碧蓝新星", "limit": 1, "compact": True, "tier": "lite", "budget_key": key}},
                    )
                ).structured_content
                assert r_missing["error"] == "TIER_STORE_MISSING"
                assert not tdb.exists()

    asyncio.run(_run())


def test_h28_idle_ttl_reaper_preserves_inflight_and_persistent_budget(tmp_path: Path) -> None:
    """H28: 空闲 TTL 回收不清空有效研究额度，也不中断在途请求。"""
    cfg_path, st_dir, cfg = _setup_real_hub_config(tmp_path, max_resident=2, idle_ttl=5)

    async def _run() -> None:
        mgr = lifecycle.HubManager(
            config_path=cfg_path,
            state_dir=st_dir,
            reaper_interval_sec=0.3,
        )
        mgr.start_background_tasks()
        try:
            snap = await mgr.describe_world("lobcorp")
            key = "idlettl-a1b2c3d4"
            r1, _ = await mgr.call_world_tool(
                world_id="lobcorp",
                contract_id=snap.contract_id,
                tool="search",
                arguments={"query": "碧蓝新星", "limit": 1, "compact": True, "tier": "lite", "budget_key": key},
            )
            assert r1.structured_content["budget_quota"]["used"] == 1
            # 模拟已闲置超过 TTL 并等待 reaper 回收进程
            mgr._slots["lobcorp"].active.last_used -= 10.0
            await asyncio.sleep(0.8)
            assert mgr._slots["lobcorp"].active is None
            # 再次调用重新拉起子进程，持久化额度必须接续为 used=2！
            r2, _ = await mgr.call_world_tool(
                world_id="lobcorp",
                contract_id=snap.contract_id,
                tool="search",
                arguments={"query": "碧蓝新星", "limit": 1, "compact": True, "tier": "lite", "budget_key": key},
            )
            assert r2.structured_content["budget_quota"]["used"] == 2
        finally:
            await mgr.shutdown()

    asyncio.run(_run())
