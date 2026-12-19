"""atlas-hub 0.1.3 网关加固回归测试（reload --mode、路径脱敏、失败日志保留、冷启动退避、排空退回、指纹与 isError）。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from atlas_hub import cli, config, discovery, facade, lifecycle, registry, state


def test_reload_cli_accepts_mode_and_fingerprint_tracks_all_runtime_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    assert cli.main(
        ["--config", str(cfg_path), "--state-dir", str(st_dir), "add", "demo", sys.executable, "--tier-store", "memory", "--", "-B"]
    ) == 0
    capsys.readouterr()

    # 1) reload --mode changed 不再报 unrecognized arguments
    assert cli.main(
        ["reload", "--world", "demo", "--mode", "changed", "--config", str(cfg_path), "--state-dir", str(st_dir)]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "reloaded" and out["mode"] == "changed" and out["scope"] == "demo"

    # 2) diff_configs 感知 universe_id、call_timeout_sec 与 defaults 变动
    c1 = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h1",
            "worlds": {
                "w1": {
                    "universe_id": "u1",
                    "command": sys.executable,
                    "args": ["-B"],
                    "call_timeout_sec": 30,
                }
            },
        }
    )
    c2 = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h1",
            "worlds": {
                "w1": {
                    "universe_id": "u2",
                    "command": sys.executable,
                    "args": ["-B"],
                    "call_timeout_sec": 30,
                }
            },
        }
    )
    c3 = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h1",
            "worlds": {
                "w1": {
                    "universe_id": "u1",
                    "command": sys.executable,
                    "args": ["-B"],
                    "call_timeout_sec": 120,
                }
            },
        }
    )
    c4 = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h1",
            "defaults": {"call_timeout_sec": 45},
            "worlds": {
                "w1": {
                    "universe_id": "u1",
                    "command": sys.executable,
                    "args": ["-B"],
                    "call_timeout_sec": 30,
                }
            },
        }
    )
    assert registry.diff_configs(c1, c2).has_changes is True
    assert "w1" in registry.diff_configs(c1, c2).changed
    assert registry.diff_configs(c1, c3).has_changes is True
    assert "w1" in registry.diff_configs(c1, c3).changed
    assert registry.diff_configs(c1, c4).has_changes is True
    assert registry.diff_configs(c1, c4).defaults_changed is True


def test_snapshot_missing_sanitizes_host_path_and_sets_is_error(tmp_path: Path) -> None:
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    secret_missing = tmp_path / "secret_host_folder" / "missing_snap"
    ptr = tmp_path / "current.json"
    ptr.write_text(json.dumps({"revision": "r1", "work_dir": str(secret_missing)}), encoding="utf-8")

    cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h1",
            "worlds": {
                "bad": {
                    "command": sys.executable,
                    "args": ["-B", "{snapshot_dir}"],
                    "snapshot_pointer": str(ptr),
                    "tier_store": "memory",
                }
            },
        }
    )
    config.write_hub_config_atomic(cfg_path, cfg)
    state.apply_approved_config(config.state_db_path(st_dir), cfg)

    mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
    try:
        res = asyncio.run(facade.dispatch_hub_tool(mgr, "atlas_describe_world", {"world": "bad"}))
        assert bool(res.is_error) is True
        sc = res.structured_content
        assert sc["error"] == "SNAPSHOT_DIR_MISSING"
        assert "secret_host_folder" not in json.dumps(sc, ensure_ascii=False)

        # 空白 expected_data_revision 拒绝 + isError=True
        res_blank = asyncio.run(
            facade.dispatch_hub_tool(
                mgr,
                "atlas_call",
                {
                    "world": "bad",
                    "contract_id": "ctr_1",
                    "tool": "search",
                    "arguments": {},
                    "expected_data_revision": "   ",
                },
            )
        )
        assert bool(res_blank.is_error) is True
        assert res_blank.structured_content["error"] == "INVALID_ARGUMENT"
    finally:
        asyncio.run(mgr.shutdown())


def test_cold_start_crash_retains_stderr_log_and_enforces_backoff(tmp_path: Path) -> None:
    crash_py = tmp_path / "crash_srv.py"
    crash_py.write_text(
        "import sys; sys.stderr.write('FATAL_CRASH_MARKER_013\\n' * 10); sys.stderr.flush(); sys.exit(17)\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h1",
            "defaults": {"stderr_max_bytes": 4096},
            "worlds": {
                "crasher": {
                    "command": sys.executable,
                    "args": ["-B", str(crash_py)],
                    "tier_store": "memory",
                }
            },
        }
    )
    config.write_hub_config_atomic(cfg_path, cfg)
    state.apply_approved_config(config.state_db_path(st_dir), cfg)

    mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir, retry_base_sec=30.0)
    try:
        res1 = asyncio.run(facade.dispatch_hub_tool(mgr, "atlas_describe_world", {"world": "crasher"}))
        assert bool(res1.is_error) is True
        assert mgr._slots["crasher"].spawn_count == 1

        # 失败 stderr 日志必须保留且可读到崩溃标记
        logs = list((st_dir / "logs").glob("crasher_gen*.stderr.log"))
        assert len(logs) == 1
        assert "FATAL_CRASH_MARKER_013" in logs[0].read_text(encoding="utf-8")

        # 退避窗口内立即二次请求 -> 快速返回 STARTUP_BACKOFF，不再二次 spawn
        res2 = asyncio.run(facade.dispatch_hub_tool(mgr, "atlas_describe_world", {"world": "crasher"}))
        assert bool(res2.is_error) is True
        assert res2.structured_content["error"] == "STARTUP_BACKOFF"
        assert mgr._slots["crasher"].spawn_count == 1
    finally:
        asyncio.run(mgr.shutdown())


def test_drain_immediately_reroutes_queued_waiters_to_new_generation(tmp_path: Path) -> None:
    srv_py = tmp_path / "slow_srv.py"
    srv_py.write_text(
        """
import asyncio, json, os
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from atlas_core import stdio as core_stdio

async def main():
    tools = [Tool(name="slow", description="slow", inputSchema={"type": "object", "properties": {"seq": {"type": "integer"}}})]
    async def on_list(_ctx, _p): return ListToolsResult(tools=tools)
    async def on_call(_ctx, params):
        await asyncio.sleep(1.5)
        payload = {"pid": os.getpid(), "seq": (params.arguments or {}).get("seq")}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))], structuredContent=payload)
    app = Server("slow-world", version="1.0", instructions="rules", on_list_tools=on_list, on_call_tool=on_call)
    opts = core_stdio.build_initialization_options(app, data_revision=None)
    async with stdio_server() as (r, w):
        await app.run(r, w, opts)

asyncio.run(main())
""",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "h1",
            "worlds": {
                "sw": {
                    "command": sys.executable,
                    "args": ["-B", str(srv_py)],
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
            desc = await facade.dispatch_hub_tool(mgr, "atlas_describe_world", {"world": "sw"})
            cid = desc.structured_content["contract_id"]

            # 无版本世界上 expected_data_revision="unknown" 不再恒放行
            r_unk = await facade.dispatch_hub_tool(
                mgr,
                "atlas_call",
                {
                    "world": "sw",
                    "contract_id": cid,
                    "tool": "slow",
                    "arguments": {"seq": 0},
                    "expected_data_revision": "unknown",
                },
            )
            assert bool(r_unk.is_error) is True
            assert r_unk.structured_content["error"] == "WORLD_DATA_REVISION_CHANGED"

            # 并发提交 3 个调用（1 个派发在途、2 个仍在队列等待）后立即热重载
            t1 = asyncio.create_task(mgr.call_world_tool(world_id="sw", contract_id=cid, tool="slow", arguments={"seq": 1}))
            t2 = asyncio.create_task(mgr.call_world_tool(world_id="sw", contract_id=cid, tool="slow", arguments={"seq": 2}))
            t3 = asyncio.create_task(mgr.call_world_tool(world_id="sw", contract_id=cid, tool="slow", arguments={"seq": 3}))
            await asyncio.sleep(0.05)
            await mgr.reload_worlds(world="sw", mode="restart", source="local")
            (r1, s1), (r2, s2), (r3, s3) = await asyncio.gather(t1, t2, t3)
            # 在途请求 1 由 gen1 完成，排队未派发请求 2/3 必须退回重路由到新代 gen2！
            assert s1.generation == 1
            assert s2.generation >= 2 and s3.generation >= 2
            assert r2.structured_content["pid"] != r1.structured_content["pid"]
        finally:
            await mgr.shutdown()

    asyncio.run(_run())


def test_import_from_magpie_preserves_snapshot_pointer(tmp_path: Path) -> None:
    work_root = tmp_path / "prts-atlas-work"
    default_dir = work_root / "default"
    default_dir.mkdir(parents=True)
    ptr = work_root / "current.json"
    ptr.write_text('{"revision":"r1"}', encoding="utf-8")

    lib = tmp_path / "library.json"
    lib.write_text(
        json.dumps(
            {
                "mcp": [
                    {
                        "name": "prts-atlas",
                        "transport": "stdio",
                        "command": sys.executable,
                        "args": ["serve", "--mcp", "--work", str(default_dir)],
                        "env": {"PRTS_ATLAS_WORK": str(default_dir), "PRTS_ATLAS_ASSETS": "G:\\assets"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    imported = discovery.import_from_magpie(lib)
    w = imported.worlds["arknights"]
    assert w.snapshot_pointer == str(ptr.resolve())
    assert "{snapshot_dir}" in w.args
    assert "PRTS_ATLAS_WORK" not in w.env
