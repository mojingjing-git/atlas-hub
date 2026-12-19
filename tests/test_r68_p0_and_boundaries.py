"""生产可靠性边界回归测试（覆盖 H45–H50、持久化能力强校验、单一代际发布与紧凑类型签名）。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from atlas_core import codec
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from atlas_hub import cli, config, contracts, discovery, facade, lifecycle, state
from atlas_hub.errors import HubError

MAGPIE_LIBRARY = Path(os.environ.get("ATLAS_HUB_TEST_MAGPIE_LIBRARY") or discovery.DEFAULT_MAGPIE_LIBRARY)


def _write_capability_fixture(path: Path) -> Path:
    """可配置 experimental.atlas 与持久化门禁行为的真实子进程 MCP 夹具。"""
    path.write_text(
        '''
import asyncio, importlib.util, json, os, sys
from pathlib import Path
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from atlas_core import stdio as core_stdio, tier_budget, tier_store

def _load_mod(p: Path):
    spec = importlib.util.spec_from_file_location("cap_fix_mod", str(p))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

async def main():
    mod = _load_mod(Path(os.environ["CAP_MOD"]))
    delay = float(getattr(mod, "STARTUP_DELAY_SEC", 0.0))
    if delay > 0:
        await asyncio.sleep(delay)

    mode = str(getattr(mod, "MODE", "valid_sqlite"))
    ver = str(getattr(mod, "VER", "v1"))
    gate = None
    if mode == "valid_sqlite":
        gate = tier_budget.TierBudgetGate()
    elif mode == "memory_only":
        gate = tier_budget.TierBudgetGate(store=tier_store.MemoryTierStore())
    elif mode == "tier_disabled":
        gate = None
    else:
        gate = tier_budget.TierBudgetGate()

    tools = [
        Tool(
            name="ping",
            description="Ping world",
            inputSchema={
                "type": "object",
                "properties": {
                    "tier": {"type": "string", "enum": ["lite", "extended", "deep", "unlimited"]},
                    "budget_key": {"type": "string"},
                },
                "required": ["tier", "budget_key"],
            },
        )
    ]

    async def on_list_tools(_ctx, _params):
        return ListToolsResult(tools=tools)

    async def on_call_tool(_ctx, params):
        args = dict(params.arguments or {})
        quota = None
        if gate is not None:
            q, err = gate.acquire(args.get("tier"), args.get("budget_key"))
            if err is not None:
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(err, ensure_ascii=False))],
                    structuredContent=err,
                )
            quota = q
        payload = {"ver": ver, "pid": os.getpid()}
        if quota is not None:
            payload["budget_quota"] = quota
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
            structuredContent=payload,
        )

    app = Server("cap-fixture", version=ver, instructions="Fixture rules.", on_list_tools=on_list_tools, on_call_tool=on_call_tool)
    if mode == "no_experimental":
        init_opts = app.create_initialization_options()
    elif mode == "bad_protocol":
        init_opts = core_stdio.build_initialization_options(app, tier_gate=gate, data_revision=ver)
        init_opts.capabilities.experimental["atlas"]["tier_store_protocol"] = 99
    elif mode == "bool_protocol":
        init_opts = core_stdio.build_initialization_options(app, tier_gate=gate, data_revision=ver)
        init_opts.capabilities.experimental["atlas"]["tier_store_protocol"] = True
    elif mode == "bad_policy":
        init_opts = core_stdio.build_initialization_options(app, tier_gate=gate, data_revision=ver)
        init_opts.capabilities.experimental["atlas"]["tier_policy_version"] = 2
    else:
        init_opts = core_stdio.build_initialization_options(app, tier_gate=gate, data_revision=ver)

    async with stdio_server() as (r, w):
        await app.run(r, w, init_opts)

asyncio.run(main())
''',
        encoding="utf-8",
    )
    return path


def test_h45_missing_or_corrupt_tier_db_never_recreated_implicitly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """H45 (P0-1): 用完 6/6 后删除/破坏 tier.sqlite，原 Hub、新 Hub B、重启 Hub A、普通 apply 均严禁重建空库。"""
    fixture = _write_capability_fixture(tmp_path / "cap_srv.py")
    mod = tmp_path / "mod.py"
    mod.write_text('MODE = "valid_sqlite"\nVER = "v1"\n', encoding="utf-8")

    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    tdb = config.tier_db_path(st_dir)
    sdb = config.state_db_path(st_dir)

    cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h45-hub",
            "worlds": {
                "pw": {
                    "title": "PersistentWorld",
                    "command": sys.executable,
                    "args": ["-B", str(fixture)],
                    "env": {"CAP_MOD": str(mod)},
                    "tier_store": "persistent",
                }
            },
        }
    )
    config.write_hub_config_atomic(cfg_path, cfg)

    # 首次批准启用持久化世界：允许初始化并写入 tier_store_initialized=1
    assert cli.main(["apply", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
    capsys.readouterr()
    assert tdb.is_file() and tdb.stat().st_size > 0
    assert state.is_tier_store_initialized(sdb) is True

    hub_env = dict(os.environ)
    hub_env["PYTHONDONTWRITEBYTECODE"] = "1"
    hub_params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "atlas_hub.cli", "serve", "--mcp", "--config", str(cfg_path), "--state-dir", str(st_dir)],
        env=hub_env,
    )
    key = "h45case-a1b2c3d4"

    async def _phase1_exhaust_and_delete() -> str:
        async with stdio_client(hub_params) as (ra, wa):
            async with ClientSession(ra, wa) as hub_a:
                await hub_a.initialize()
                desc = (await hub_a.call_tool("atlas_describe_world", {"world": "pw"})).structured_content
                assert desc["tier_continuity"] == "verified_sqlite"
                cid = desc["contract_id"]

                for expected in range(1, 7):
                    res = (
                        await hub_a.call_tool(
                            "atlas_call",
                            {"world": "pw", "contract_id": cid, "tool": "ping", "arguments": {"tier": "lite", "budget_key": key}},
                        )
                    ).structured_content
                    assert res["budget_quota"]["used"] == expected

                r7 = (
                    await hub_a.call_tool(
                        "atlas_call",
                        {"world": "pw", "contract_id": cid, "tool": "ping", "arguments": {"tier": "lite", "budget_key": key}},
                    )
                ).structured_content
                assert r7["error"] == "budget_exhausted"

                # 模拟持久化预算库意外丢失
                for p in (tdb, Path(f"{tdb}-wal"), Path(f"{tdb}-shm")):
                    if p.exists():
                        p.unlink()
                assert not tdb.exists()

                # 1) 原 Hub A 继续请求 -> 明确拒绝且不重建
                r_a_miss = (
                    await hub_a.call_tool(
                        "atlas_call",
                        {"world": "pw", "contract_id": cid, "tool": "ping", "arguments": {"tier": "lite", "budget_key": key}},
                    )
                ).structured_content
                assert r_a_miss["error"] == "TIER_STORE_MISSING"
                assert not tdb.exists()

                # 2) 启动第二个 Hub B -> 绝不能自动创建空 tier.sqlite，且调用必拒
                async with stdio_client(hub_params) as (rb, wb):
                    async with ClientSession(rb, wb) as hub_b:
                        await hub_b.initialize()
                        assert not tdb.exists()
                        lw_b = (await hub_b.call_tool("atlas_list_worlds", {})).structured_content
                        assert lw_b.get("tier_store_error") == "TIER_STORE_MISSING"
                        d_b = (await hub_b.call_tool("atlas_describe_world", {"world": "pw"})).structured_content
                        assert d_b["error"] == "TIER_STORE_MISSING"
                        assert not tdb.exists()
                return cid

    cid = asyncio.run(_phase1_exhaust_and_delete())

    # 3) 重启第一个 Hub A -> 仍绝不能重建空库
    async def _phase2_restart_hub_a() -> None:
        async with stdio_client(hub_params) as (ra2, wa2):
            async with ClientSession(ra2, wa2) as hub_a2:
                await hub_a2.initialize()
                assert not tdb.exists()
                d_a2 = (await hub_a2.call_tool("atlas_describe_world", {"world": "pw"})).structured_content
                assert d_a2["error"] == "TIER_STORE_MISSING"
                assert not tdb.exists()

    asyncio.run(_phase2_restart_hub_a())

    # 4) 普通 CLI apply -> 明确拒绝，不得静默恢复空库
    assert cli.main(["apply", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 1
    err_apply = json.loads(capsys.readouterr().err)
    assert err_apply["error"] == "TIER_STORE_MISSING"
    assert not tdb.exists()

    # 5) 零字节文件 -> 普通 apply 与 Hub 均拒绝
    tdb.write_bytes(b"")
    assert cli.main(["apply", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 1
    err_zero = json.loads(capsys.readouterr().err)
    assert err_zero["error"] == "TIER_STORE_MISSING"

    # 6) 缺失必需表的空 SQLite 文件 -> 普通 apply 与 Hub 均拒绝
    tdb.unlink()
    c = sqlite3.connect(str(tdb))
    c.execute("CREATE TABLE dummy(x INTEGER)")
    c.commit()
    c.close()
    assert cli.main(["apply", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 1
    err_tables = json.loads(capsys.readouterr().err)
    assert err_tables["error"] == "TIER_STORE_ERROR"

    # 7) 显式管理员修复命令无 --yes 拒绝，带 --yes 恢复后服务正常
    assert cli.main(["repair-tier-store", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 1
    err_confirm = json.loads(capsys.readouterr().err)
    assert err_confirm["error"] == "CONFIRMATION_REQUIRED"

    assert cli.main(["repair-tier-store", "--yes", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
    out_rep = json.loads(capsys.readouterr().out)
    assert out_rep["status"] == "reinitialized"

    async def _phase3_recovered() -> None:
        async with stdio_client(hub_params) as (r3, w3):
            async with ClientSession(r3, w3) as hub3:
                await hub3.initialize()
                d3 = (await hub3.call_tool("atlas_describe_world", {"world": "pw"})).structured_content
                assert d3["contract_id"] == cid and d3["tier_continuity"] == "verified_sqlite"

    asyncio.run(_phase3_recovered())


def test_h46_persistent_capability_enforcement_and_reload_retention(tmp_path: Path) -> None:
    """H46 (P0-2): 覆盖 persistent 模式全部 7 类能力校验场景，且重载遇不兼容版本保留健康旧代。"""
    fixture = _write_capability_fixture(tmp_path / "cap_srv.py")
    mod = tmp_path / "mod.py"
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"

    cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h46-hub",
            "worlds": {
                "pw": {
                    "title": "PersistentWorld",
                    "command": sys.executable,
                    "args": ["-B", str(fixture)],
                    "env": {"CAP_MOD": str(mod)},
                    "tier_store": "persistent",
                }
            },
        }
    )
    config.write_hub_config_atomic(cfg_path, cfg)
    state.ensure_tier_store_for_apply(config.state_db_path(st_dir), config.tier_db_path(st_dir))
    state.apply_approved_config(config.state_db_path(st_dir), cfg)

    async def _run() -> None:
        cases = (
            ("memory_only", "TIER_CONTINUITY_UNAVAILABLE"),
            ("no_experimental", "TIER_CONTINUITY_UNAVAILABLE"),
            ("tier_disabled", "TIER_CONTINUITY_UNAVAILABLE"),
            ("bad_protocol", "TIER_PROTOCOL_UNSUPPORTED"),
            ("bool_protocol", "TIER_PROTOCOL_UNSUPPORTED"),
            ("bad_policy", "TIER_POLICY_MISMATCH"),
        )
        # 1) 首次冷启动遇 6 种不兼容下游：一律禁止进入 READY 并返回准确错误码
        for mode, expected_err in cases:
            mod.write_text(f'MODE = "{mode}"\nVER = "bad-{mode}"\n', encoding="utf-8")
            mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
            try:
                with pytest.raises(HubError) as ei:
                    await mgr.describe_world("pw")
                assert ei.value.error_code == expected_err, f"mode={mode} got {ei.value.error_code}"
                assert mgr._slots["pw"].active is None
            finally:
                await mgr.shutdown()

        # 2) 合法 SQLite 门禁放行 -> 随后重载遇不兼容下游必须保留健康旧代！
        mod.write_text('MODE = "valid_sqlite"\nVER = "good-v1"\n', encoding="utf-8")
        mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
        try:
            snap = await mgr.describe_world("pw")
            assert snap.tier_continuity == "verified_sqlite"
            r1, _ = await mgr.call_world_tool(
                world_id="pw",
                contract_id=snap.contract_id,
                tool="ping",
                arguments={"tier": "lite", "budget_key": "h46ok-a1b2c3d4"},
            )
            good_pid = r1.structured_content["pid"]
            assert r1.structured_content["ver"] == "good-v1"

            for mode, expected_err in (
                ("memory_only", "TIER_CONTINUITY_UNAVAILABLE"),
                ("bad_protocol", "TIER_PROTOCOL_UNSUPPORTED"),
                ("bad_policy", "TIER_POLICY_MISMATCH"),
            ):
                mod.write_text(f'MODE = "{mode}"\nVER = "bad-v2"\n', encoding="utf-8")
                rel = await mgr.reload_worlds(world="pw", mode="restart", source="mcp")
                assert rel["status"] == "failed"
                assert rel["failed"][0]["error"] == expected_err
                assert rel["failed"][0]["previous_generation_retained"] is True

                r_still, _ = await mgr.call_world_tool(
                    world_id="pw",
                    contract_id=snap.contract_id,
                    tool="ping",
                    arguments={"tier": "lite", "budget_key": "h46ok-a1b2c3d4"},
                )
                assert r_still.structured_content["pid"] == good_pid
                assert r_still.structured_content["ver"] == "good-v1"
        finally:
            await mgr.shutdown()

    asyncio.run(_run())


@dataclass
class _FakeGen:
    generation: int
    token: tuple[int, int, int]
    tag: str
    closed: bool = False
    is_usable: bool = True
    inflight: int = 0
    last_used: float = 0.0
    snapshot: Any = field(default=None)

    async def drain_and_close(self, timeout_sec: float | None = None) -> None:
        self.is_usable = False
        self.closed = True


def test_h47_and_h48_atomic_publication_blocks_stale_coldstart_and_disabled_revival(tmp_path: Path) -> None:
    """H47 & H48 (P0-3): 冷启动与并发 warm reload / disable / remove / apply / shutdown 均由单一原子入口序列化，旧代绝不覆盖新代且必定关闭。"""
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"

    def _apply(enabled: bool = True, present: bool = True, marker: str = "v1") -> None:
        worlds: dict[str, Any] = {}
        if present:
            worlds["w1"] = {
                "title": "W1",
                "command": sys.executable,
                "args": ["-B"],
                "env": {"MARKER": marker},
                "enabled": enabled,
                "tier_store": "memory",
            }
        cfg = config.parse_hub_config_dict({"schema_version": 1, "hub_id": "race-hub", "worlds": worlds})
        config.write_hub_config_atomic(cfg_path, cfg)
        state.apply_approved_config(config.state_db_path(st_dir), cfg)

    # --- H47: 复现 Astra 竞态（冷启动 (1,1,0) 阻塞，并发 warm reload (1,1,1) 先完成，释放冷启动后 (1,1,1) 胜出且旧代关闭）---
    _apply(enabled=True, present=True, marker="v1")

    async def _run_h47() -> None:
        mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
        cold_entered = asyncio.Event()
        release_cold = asyncio.Event()
        spawned: list[_FakeGen] = []

        async def _fake_spawn(wcfg: config.WorldConfig, *, target_token: tuple[int, int, int]) -> Any:
            gen = _FakeGen(generation=len(spawned) + 1, token=target_token, tag=wcfg.env.get("MARKER", "v1"))
            spawned.append(gen)
            if target_token == (1, 1, 0):
                cold_entered.set()
                await release_cold.wait()
            return gen

        mgr._spawn_generation = _fake_spawn  # type: ignore[method-assign]
        try:
            cold_task = asyncio.create_task(mgr.ensure_world_ready("w1"))
            await cold_entered.wait()

            # 并发 warm reload 到更新的 token (1, 1, 1)
            ok, err = await mgr._apply_world_reload("w1", target_token=(1, 1, 1), warm=True)
            assert ok is True and err is None
            assert mgr._slots["w1"].applied_token == (1, 1, 1)
            new_gen = mgr._slots["w1"].active
            assert new_gen is not None and new_gen.token == (1, 1, 1)

            # 释放滞后完成的旧代冷启动
            release_cold.set()
            cold_result = await cold_task

            assert mgr._slots["w1"].applied_token == (1, 1, 1)
            assert mgr._slots["w1"].active is new_gen
            assert cold_result is new_gen
            old_gen = spawned[0]
            assert old_gen.token == (1, 1, 0) and old_gen.closed is True
            assert new_gen.closed is False
        finally:
            await mgr.shutdown()

    asyncio.run(_run_h47())

    # --- H48a: 冷启动期间 disable 世界 -> 延迟完成的冷启动绝不重新激活且立即关闭候选 ---
    async def _run_h48_disable_remove_apply() -> None:
        # Subcase A: disable
        _apply(enabled=True, present=True, marker="v1")
        mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
        entered = asyncio.Event()
        release = asyncio.Event()
        created: list[_FakeGen] = []

        async def _spawn_block(wcfg: config.WorldConfig, *, target_token: tuple[int, int, int]) -> Any:
            gen = _FakeGen(generation=len(created) + 1, token=target_token, tag=wcfg.env.get("MARKER", ""))
            created.append(gen)
            if len(created) == 1:
                entered.set()
                await release.wait()
            return gen

        mgr._spawn_generation = _spawn_block  # type: ignore[method-assign]
        try:
            t = asyncio.create_task(mgr.ensure_world_ready("w1"))
            await entered.wait()
            _apply(enabled=False, present=True, marker="v1")
            release.set()
            with pytest.raises(HubError) as ei:
                await t
            assert ei.value.error_code == "WORLD_NOT_FOUND"
            assert mgr._slots["w1"].active is None
            assert created[0].closed is True
        finally:
            await mgr.shutdown()

        # Subcase B: remove
        _apply(enabled=True, present=True, marker="v1")
        mgr2 = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
        entered.clear()
        release.clear()
        created.clear()
        mgr2._spawn_generation = _spawn_block  # type: ignore[method-assign]
        try:
            t2 = asyncio.create_task(mgr2.ensure_world_ready("w1"))
            await entered.wait()
            _apply(enabled=False, present=False, marker="v1")
            release.set()
            with pytest.raises(HubError) as ei2:
                await t2
            assert ei2.value.error_code == "WORLD_NOT_FOUND"
            assert "w1" not in mgr2._slots
            assert created[0].closed is True
        finally:
            await mgr2.shutdown()

        # Subcase C: apply 替换配置（v1 -> v2）期间冷启动 -> 旧配置 v1 被销毁，自动发布新配置 v2
        _apply(enabled=True, present=True, marker="v1")
        mgr3 = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
        entered.clear()
        release.clear()
        created.clear()
        mgr3._spawn_generation = _spawn_block  # type: ignore[method-assign]
        try:
            t3 = asyncio.create_task(mgr3.ensure_world_ready("w1"))
            await entered.wait()
            _apply(enabled=True, present=True, marker="v2")
            release.set()
            res3 = await t3
            assert created[0].tag == "v1" and created[0].closed is True
            assert res3.tag == "v2" and res3.closed is False
            assert mgr3._slots["w1"].active is res3
        finally:
            await mgr3.shutdown()

    asyncio.run(_run_h48_disable_remove_apply())


def test_h49_concurrent_coldstart_partial_waiter_cancellation_preserves_singleflight(tmp_path: Path) -> None:
    """H49 (P0-3): 32 并发冷启动请求随机取消 10 个等待者，其余 22 个正常完成，spawn_count == 1 且零孤儿。"""
    fixture = _write_capability_fixture(tmp_path / "cap_srv.py")
    mod = tmp_path / "mod.py"
    mod.write_text('MODE = "memory_only"\nVER = "v1"\nSTARTUP_DELAY_SEC = 0.45\n', encoding="utf-8")

    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h49-hub",
            "worlds": {
                "w1": {
                    "title": "SlowColdWorld",
                    "command": sys.executable,
                    "args": ["-B", str(fixture)],
                    "env": {"CAP_MOD": str(mod)},
                    "tier_store": "memory",
                }
            },
        }
    )
    config.write_hub_config_atomic(cfg_path, cfg)
    state.apply_approved_config(config.state_db_path(st_dir), cfg)

    async def _run() -> None:
        mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
        try:
            tasks = [asyncio.create_task(mgr.describe_world("w1")) for _ in range(32)]
            await asyncio.sleep(0.08)

            cancel_indices = {0, 3, 5, 8, 11, 14, 19, 22, 27, 31}
            for i in cancel_indices:
                tasks[i].cancel()

            results = await asyncio.gather(*tasks, return_exceptions=True)
            cancelled_count = sum(1 for i, r in enumerate(results) if i in cancel_indices and isinstance(r, asyncio.CancelledError))
            succeeded = [r for i, r in enumerate(results) if i not in cancel_indices]

            assert cancelled_count == len(cancel_indices)
            assert len(succeeded) == 22
            assert all(isinstance(s, contracts.WorldContractSnapshot) for s in succeeded)
            assert len({s.contract_id for s in succeeded}) == 1
            assert mgr._slots["w1"].spawn_count == 1
        finally:
            await mgr.shutdown()

    asyncio.run(_run())


def test_h50_single_world_cli_commands_do_not_implicitly_approve_unrelated_draft_edits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """H50: hub.json 存在其他未批准手工改动时，disable/enable/remove/add 仅写入草稿而不隐式批准无关世界。"""
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    sdb = config.state_db_path(st_dir)

    assert (
        cli.main(
            ["add", "demo", sys.executable, "--tier-store", "memory", "--config", str(cfg_path), "--state-dir", str(st_dir), "--", "-B"]
        )
        == 0
    )
    out_init = json.loads(capsys.readouterr().out)
    assert out_init["applied"] is True

    # 手工编辑 hub.json 塞入未批准世界 rogue（不运行 apply）
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    raw["worlds"]["rogue"] = {
        "title": "Rogue",
        "universe_id": "rogue",
        "work_id": "rogue",
        "enabled": True,
        "command": sys.executable,
        "args": ["-c", "print('unapproved')"],
        "env": {},
        "tier_store": "memory",
    }
    cfg_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

    # 执行单世界命令 disable demo：必须仅写草稿，严禁把 rogue 一并发布到 approved_registry
    assert cli.main(["disable", "demo", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
    out_dis = json.loads(capsys.readouterr().out)
    assert out_dis["applied"] is False
    assert out_dis["pending_unapproved_changes"] is True
    assert "rogue" in out_dis["pending_unapproved_worlds"]
    assert "warning" in out_dis

    approved = state.load_approved_config(sdb)
    assert approved is not None
    assert "rogue" not in approved.config.worlds
    assert approved.config.worlds["demo"].enabled is True

    # 同理，add 新世界在存在未批准草稿时也不隐式发布 rogue
    assert (
        cli.main(
            ["add", "legit", sys.executable, "--tier-store", "memory", "--config", str(cfg_path), "--state-dir", str(st_dir), "--", "-B"]
        )
        == 0
    )
    out_add = json.loads(capsys.readouterr().out)
    assert out_add["applied"] is False
    assert "rogue" not in state.load_approved_config(sdb).config.worlds

    # 显式移除未批准改动并恢复一致后，单世界命令恢复自动应用
    raw_clean = approved.config.to_dict()
    cfg_path.write_text(json.dumps(raw_clean, ensure_ascii=False, indent=2), encoding="utf-8")
    assert cli.main(["disable", "demo", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["applied"] is True
    assert state.load_approved_config(sdb).config.worlds["demo"].enabled is False


def test_compact_typed_summary_and_hub_error_recovery_instructions() -> None:
    """验证 Summary 紧凑类型签名（含范围/数组/枚举）、8 KiB 预算约束与 Hub 全局错误恢复纪律。"""
    assert "budget_key" in facade.HUB_SERVER_INSTRUCTIONS
    assert "detail='schema'" in facade.HUB_SERVER_INSTRUCTIONS

    w = config.WorldConfig(
        world_id="demo",
        title="Demo",
        universe_id="demo",
        work_id="demo",
        enabled=True,
        command=sys.executable,
        args=("-B",),
        tier_store="persistent",
    )
    raw_tools = [
        {
            "name": "get_chunk",
            "description": "读取原文切片与邻接上下文。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "chunk_id": {"type": "string"},
                    "chunk_ids": {"type": "array", "items": {"type": "string"}},
                    "before": {"type": "integer", "minimum": 0, "maximum": 10},
                    "include_en": {"type": "boolean"},
                    "tier": {"type": "string", "enum": ["lite", "extended", "deep", "unlimited"]},
                    "budget_key": {"type": "string"},
                },
                "required": ["tier", "budget_key"],
            },
        }
    ]
    snap = contracts.build_contract_snapshot(
        world_cfg=w,
        generation=1,
        server_name="demo",
        server_version="0.1.0",
        instructions="核心纪律。",
        raw_tools=raw_tools,
        raw_prompts=[],
        experimental_capabilities={"atlas": {"tier_enabled": True, "tier_store": "sqlite", "tier_store_protocol": 1, "tier_policy_version": 1}},
    )
    summary = contracts.build_describe_summary(snap, max_bytes=8192)
    assert codec.utf8_byte_len(summary) <= 8192
    params = summary["tools"][0]["params"]
    assert isinstance(params, dict)
    assert params["chunk_id"] == "str"
    assert params["chunk_ids"] == "str[]"
    assert params["before"] == "int(0..10)"
    assert params["include_en"] == "bool"
    assert params["tier"] == "enum(lite|extended|deep|unlimited)"


@pytest.mark.skipif(not MAGPIE_LIBRARY.is_file(), reason="需要本机 Magpie 注册表与四座真实世界")
def test_real_four_worlds_typed_summary_fits_within_default_12kib(tmp_path: Path) -> None:
    """验证四座真实世界升级紧凑参数类型签名后，atlas_describe_world 默认 summary 均 <= 12 KiB 且携带参数类型与完整摘要。"""
    imported = discovery.import_from_magpie(MAGPIE_LIBRARY, hub_id="sum-check")
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    config.write_hub_config_atomic(cfg_path, imported)
    state.ensure_tier_store_for_apply(config.state_db_path(st_dir), config.tier_db_path(st_dir))
    state.apply_approved_config(config.state_db_path(st_dir), imported)

    async def _run() -> None:
        mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
        try:
            for wid in ("arknights", "gfl1", "r1999", "lobcorp"):
                res = await facade.dispatch_hub_tool(mgr, "atlas_describe_world", {"world": wid})
                sc = res.structured_content
                assert sc is not None and sc.get("contract_id")
                assert sc["tier_continuity"] == "verified_sqlite"
                assert len(res.content[0].text.encode("utf-8")) <= contracts.DEFAULT_DESCRIBE_SUMMARY_MAX_BYTES
                assert any(isinstance(t.get("params"), dict) for t in sc["tools"])
                # 显式传入紧预算 8192 B 时仍可分级降级装下
                res_8k = await facade.dispatch_hub_tool(mgr, "atlas_describe_world", {"world": wid, "max_bytes": 8192})
                assert len(res_8k.content[0].text.encode("utf-8")) <= 8192
                assert (res_8k.structured_content or {}).get("contract_id") == sc["contract_id"]
        finally:
            await mgr.shutdown()

    asyncio.run(_run())
