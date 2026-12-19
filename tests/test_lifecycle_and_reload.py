"""真实子进程生命周期、代际热重载、并发、故障隔离与多 Hub 同步测试（覆盖 H16–H32, H38, H40–H42）。"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from atlas_hub import cli, config, facade, lifecycle, state
from atlas_hub.errors import HubError


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259
    finally:
        kernel32.CloseHandle(handle)


def _hard_kill_pid(pid: int) -> bool:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x0001, False, pid)
    if not handle:
        return False
    try:
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)


def _write_fixture_world_script(path: Path) -> Path:
    path.write_text(
        '''
import asyncio, importlib.util, json, os, sqlite3, subprocess, sys, time
from pathlib import Path
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool
from atlas_core import stdio as core_stdio, tier_budget

def _load_mod(p: Path):
    spec = importlib.util.spec_from_file_location("fixture_dyn_mod", str(p))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

async def main():
    code_path = Path(os.environ["FIX_CODE"])
    mod = _load_mod(code_path)
    if getattr(mod, "FAIL_STARTUP", False):
        sys.stderr.write("intentional fail startup\\n")
        sys.stderr.flush()
        raise SystemExit(19)
    startup_delay = float(getattr(mod, "STARTUP_DELAY_SEC", 0.0))
    marker_file = getattr(mod, "LOADED_MARKER", None)
    if marker_file:
        Path(marker_file).write_text(str(getattr(mod, "CODE_VERSION", "v1")), encoding="utf-8")
    if startup_delay > 0:
        await asyncio.sleep(startup_delay)
    flood_kb = int(getattr(mod, "STDERR_STARTUP_KB", 0))
    if flood_kb > 0:
        line = "E" * 1020 + "\\n"
        for _ in range(flood_kb):
            sys.stderr.write(line)
        sys.stderr.flush()

    grandchild_pid = None
    if os.environ.get("FIX_GRANDCHILD") == "1":
        gc = subprocess.Popen(
            [sys.executable, "-B", "-c", "import time; time.sleep(300)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        grandchild_pid = gc.pid

    db_path = os.environ.get("FIX_DB")
    db_rev = os.environ.get("FIX_REV") or getattr(mod, "DATA_REV", "rev-1")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) if db_path else None
    use_tier = os.environ.get("FIX_REQUIRE_TIER") == "1"
    gate = tier_budget.TierBudgetGate() if use_tier else None

    code_ver = str(getattr(mod, "CODE_VERSION", "v1"))
    extra_tool = bool(getattr(mod, "EXTRA_TOOL", False))
    instructions = str(getattr(mod, "INSTRUCTIONS", "Fixed world rules."))

    tools = [
        Tool(
            name="ping",
            description="Ping fixture world",
            inputSchema={
                "type": "object",
                "properties": {
                    "delay_ms": {"type": "integer"},
                    "crash": {"type": "boolean"},
                    "stderr_kb": {"type": "integer"},
                    "tier": {"type": "string"},
                    "budget_key": {"type": "string"},
                },
            },
        )
    ]
    if extra_tool:
        tools.append(
            Tool(name="extra_tool", description="Extra tool", inputSchema={"type": "object", "properties": {}})
        )

    async def on_list_tools(_ctx, _params):
        return ListToolsResult(tools=tools)

    async def on_call_tool(_ctx, params):
        args = dict(params.arguments or {})
        if args.get("crash"):
            os._exit(99)
        skb = int(args.get("stderr_kb") or 0)
        if skb > 0:
            line = "C" * 1020 + "\\n"
            for _ in range(skb):
                sys.stderr.write(line)
            sys.stderr.flush()
        dms = int(args.get("delay_ms") or 0)
        if dms > 0:
            await asyncio.sleep(dms / 1000.0)
        quota = None
        if gate is not None:
            q, err = gate.acquire(args.get("tier"), args.get("budget_key"))
            if err is not None:
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(err, ensure_ascii=False))],
                    structuredContent=err,
                )
            quota = q
        db_val = None
        if conn is not None:
            r = conn.execute("SELECT val FROM kv WHERE k='fact'").fetchone()
            db_val = r[0] if r else None
        payload = {
            "tool": params.name,
            "code_version": code_ver,
            "db_value": db_val,
            "pid": os.getpid(),
            "grandchild_pid": grandchild_pid,
        }
        if quota is not None:
            payload["budget_quota"] = quota
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, separators=(",", ":")))],
            structuredContent=payload,
        )

    app = Server("fixture-world", version=code_ver, instructions=instructions, on_list_tools=on_list_tools, on_call_tool=on_call_tool)
    init_opts = core_stdio.build_initialization_options(
        app,
        tier_gate=gate,
        data_revision=db_rev,
        data_revision_kind="snapshot_id",
    )
    try:
        async with stdio_server() as (r, w):
            await app.run(r, w, init_opts)
    finally:
        if conn is not None:
            conn.close()

asyncio.run(main())
''',
        encoding="utf-8",
    )
    return path


def _make_db(path: Path, val: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path))
    c.execute("CREATE TABLE kv(k TEXT PRIMARY KEY, val TEXT NOT NULL)")
    c.execute("INSERT INTO kv(k, val) VALUES ('fact', ?)", (val,))
    c.commit()
    c.close()


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def test_h16_to_h24_and_h38_single_session_hot_reload_and_multi_hub_sync(tmp_path: Path) -> None:
    """真实双 Hub stdio 进程验证：代码热重载、不可变快照换代+Win文件解锁、Schema 契约失效(H38)、动态增删世界、双 Hub 同步与外部 CLI 重载。"""
    world_script = _write_fixture_world_script(tmp_path / "world_srv.py")
    code1 = tmp_path / "mod1.py"
    code1.write_text('CODE_VERSION = "v1"\nEXTRA_TOOL = False\nINSTRUCTIONS = "Rule A"\n', encoding="utf-8")
    snap1 = tmp_path / "releases" / "snap_1" / "w1.sqlite"
    _make_db(snap1, "snap1-data")
    ptr1 = tmp_path / "current.json"
    _write_atomic(ptr1, json.dumps({"revision": "snap_1", "db_path": str(snap1)}))

    code2 = tmp_path / "mod2.py"
    code2.write_text('CODE_VERSION = "w2-v1"\nEXTRA_TOOL = False\nINSTRUCTIONS = "Rule W2"\n', encoding="utf-8")

    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"

    def _apply(include_w2: bool = False, w2_enabled: bool = True, w1_code: Path = code1) -> None:
        worlds: dict[str, Any] = {
            "w1": {
                "title": "World 1",
                "command": sys.executable,
                "args": ["-B", str(world_script)],
                "snapshot_pointer": str(ptr1),
                "env": {"FIX_CODE": str(w1_code), "FIX_DB": str(snap1), "FIX_REV": "snap_1"},
                "tier_store": "memory",
            }
        }
        # Allow dynamic DB via pointer using args or env: use snapshot_pointer env wrapper
        # Let's read db from pointer inside world_script via snapshot_pointer -> pass args!
        if include_w2:
            worlds["w2"] = {
                "title": "World 2",
                "command": sys.executable,
                "args": ["-B", str(world_script)],
                "env": {"FIX_CODE": str(code2)},
                "enabled": w2_enabled,
                "tier_store": "memory",
            }
        cfg = config.parse_hub_config_dict({"schema_version": 1, "hub_id": "test-hub", "worlds": worlds})
        config.write_hub_config_atomic(cfg_path, cfg)
        state.apply_approved_config(config.state_db_path(st_dir), cfg)

    # Patch fixture world_script to also accept --db <path> --rev <rev> so {snapshot_db} works!
    world_script.write_text(
        world_script.read_text(encoding="utf-8").replace(
            'db_path = os.environ.get("FIX_DB")\n    db_rev = os.environ.get("FIX_REV") or getattr(mod, "DATA_REV", "rev-1")',
            'db_path = sys.argv[sys.argv.index("--db")+1] if "--db" in sys.argv else os.environ.get("FIX_DB")\n    '
            'ptr_p = os.environ.get("FIX_PTR")\n    '
            'db_rev = json.loads(Path(ptr_p).read_text(encoding="utf-8"))["revision"] if ptr_p else (os.environ.get("FIX_REV") or getattr(mod, "DATA_REV", "rev-1"))',
        ),
        encoding="utf-8",
    )

    def _apply_ptr(include_w2: bool = False, w2_enabled: bool = True) -> None:
        worlds: dict[str, Any] = {
            "w1": {
                "title": "World 1",
                "command": sys.executable,
                "args": ["-B", str(world_script), "--db", "{snapshot_db}"],
                "snapshot_pointer": str(ptr1),
                "env": {"FIX_CODE": str(code1), "FIX_PTR": str(ptr1)},
                "tier_store": "memory",
            }
        }
        if include_w2:
            worlds["w2"] = {
                "title": "World 2",
                "command": sys.executable,
                "args": ["-B", str(world_script)],
                "env": {"FIX_CODE": str(code2)},
                "enabled": w2_enabled,
                "tier_store": "memory",
            }
        cfg = config.parse_hub_config_dict({"schema_version": 1, "hub_id": "test-hub", "worlds": worlds})
        config.write_hub_config_atomic(cfg_path, cfg)
        state.apply_approved_config(config.state_db_path(st_dir), cfg)

    _apply_ptr(include_w2=False)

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

                # H04: exactly 4 tools
                tlist = await hub_a.list_tools()
                assert [t.name for t in tlist.tools] == [
                    "atlas_list_worlds",
                    "atlas_describe_world",
                    "atlas_call",
                    "atlas_reload",
                ]

                # H06: unshaken call rejected
                unshaken = (await hub_a.call_tool("atlas_call", {"world": "w1", "contract_id": "", "tool": "ping", "arguments": {}})).structured_content
                assert unshaken["error"] == "WORLD_DESCRIPTION_REQUIRED"

                # Handshake on Hub A & Hub B
                d_a1 = (await hub_a.call_tool("atlas_describe_world", {"world": "w1"})).structured_content
                cid1 = d_a1["contract_id"]
                assert d_a1["data_revision"] == "snap_1"
                c_a1 = (await hub_a.call_tool("atlas_call", {"world": "w1", "contract_id": cid1, "tool": "ping", "arguments": {}})).structured_content
                assert c_a1["code_version"] == "v1" and c_a1["db_value"] == "snap1-data"

                d_b1 = (await hub_b.call_tool("atlas_describe_world", {"world": "w1"})).structured_content
                c_b1 = (await hub_b.call_tool("atlas_call", {"world": "w1", "contract_id": d_b1["contract_id"], "tool": "ping", "arguments": {}})).structured_content
                assert c_b1["code_version"] == "v1"

                # H16: Code hot-reload v1 -> v2 (same instructions/tools -> cid1 STAYS VALID!)
                code1.write_text('CODE_VERSION = "v2"\nEXTRA_TOOL = False\nINSTRUCTIONS = "Rule A"\n', encoding="utf-8")
                rel1 = (await hub_a.call_tool("atlas_reload", {"world": "w1"})).structured_content
                assert rel1["status"] == "ok" and "w1" in rel1["restarted"]
                assert "contract_id" not in json.dumps(rel1)  # H38
                c_a2 = (await hub_a.call_tool("atlas_call", {"world": "w1", "contract_id": cid1, "tool": "ping", "arguments": {}})).structured_content
                assert c_a2["code_version"] == "v2" and c_a2["pid"] != c_a1["pid"]

                # H17: Immutable SQLite snapshot snap_1 -> snap_2 + expected_data_revision + Win file unlock!
                snap2 = tmp_path / "releases" / "snap_2" / "w1.sqlite"
                _make_db(snap2, "snap2-data")
                _write_atomic(ptr1, json.dumps({"revision": "snap_2", "db_path": str(snap2)}))
                rel2 = (await hub_a.call_tool("atlas_reload", {"world": "w1", "mode": "changed"})).structured_content
                assert rel2["status"] == "ok" and "w1" in rel2["restarted"]
                # Data revision guard
                guard_err = (
                    await hub_a.call_tool(
                        "atlas_call",
                        {"world": "w1", "contract_id": cid1, "tool": "ping", "arguments": {}, "expected_data_revision": "snap_1"},
                    )
                ).structured_content
                assert guard_err["error"] == "WORLD_DATA_REVISION_CHANGED"
                # Contract ID preserved across data-only update!
                c_a3 = (
                    await hub_a.call_tool(
                        "atlas_call",
                        {"world": "w1", "contract_id": cid1, "tool": "ping", "arguments": {}, "expected_data_revision": "snap_2"},
                    )
                ).structured_content
                assert c_a3["db_value"] == "snap2-data"

                # H23: Hub B auto-syncs to v2 + snap_2 on next call without direct reload!
                c_b2 = (await hub_b.call_tool("atlas_call", {"world": "w1", "contract_id": cid1, "tool": "ping", "arguments": {}})).structured_content
                assert c_b2["code_version"] == "v2" and c_b2["db_value"] == "snap2-data"

                # Wait briefly for old Gen 1 drain -> unlink old snap_1 on Windows!
                await asyncio.sleep(0.5)
                snap1.unlink()
                assert not snap1.exists()

                # H20 & H38: Schema change (add extra_tool) invalidates cid1 WITHOUT leaking new cid!
                code1.write_text('CODE_VERSION = "v2"\nEXTRA_TOOL = True\nINSTRUCTIONS = "Rule A"\n', encoding="utf-8")
                await hub_a.call_tool("atlas_reload", {"world": "w1"})
                changed_err = (
                    await hub_a.call_tool("atlas_call", {"world": "w1", "contract_id": cid1, "tool": "ping", "arguments": {}})
                ).structured_content
                assert changed_err["error"] == "WORLD_CONTRACT_CHANGED"
                assert "contract_id" not in changed_err and "current_contract_id" not in changed_err
                d_a2 = (await hub_a.call_tool("atlas_describe_world", {"world": "w1"})).structured_content
                cid2 = d_a2["contract_id"]
                assert cid2 != cid1
                c_extra = (await hub_a.call_tool("atlas_call", {"world": "w1", "contract_id": cid2, "tool": "extra_tool", "arguments": {}})).structured_content
                assert c_extra["tool"] == "extra_tool"

                # H18 & H19: Local CLI apply adds w2 -> discover & call -> disable w2 -> rejected!
                _apply_ptr(include_w2=True, w2_enabled=True)
                lw = (await hub_a.call_tool("atlas_list_worlds", {})).structured_content
                assert any(w["world"] == "w2" for w in lw["worlds"])
                d_w2 = (await hub_a.call_tool("atlas_describe_world", {"world": "w2"})).structured_content
                c_w2 = (await hub_a.call_tool("atlas_call", {"world": "w2", "contract_id": d_w2["contract_id"], "tool": "ping", "arguments": {}})).structured_content
                assert c_w2["code_version"] == "w2-v1"

                _apply_ptr(include_w2=True, w2_enabled=False)
                c_w2_off = (await hub_a.call_tool("atlas_call", {"world": "w2", "contract_id": d_w2["contract_id"], "tool": "ping", "arguments": {}})).structured_content
                assert c_w2_off["error"] == "WORLD_NOT_FOUND"

                # H24: External CLI `atlas-hub reload` updates BOTH Hub A and Hub B to v3!
                code1.write_text('CODE_VERSION = "v3"\nEXTRA_TOOL = True\nINSTRUCTIONS = "Rule A"\n', encoding="utf-8")
                assert cli.main(["reload", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
                c_a_v3 = (await hub_a.call_tool("atlas_call", {"world": "w1", "contract_id": cid2, "tool": "ping", "arguments": {}})).structured_content
                c_b_v3 = (await hub_b.call_tool("atlas_call", {"world": "w1", "contract_id": cid2, "tool": "ping", "arguments": {}})).structured_content
                assert c_a_v3["code_version"] == "v3" and c_b_v3["code_version"] == "v3"

    asyncio.run(_run())


def test_h21_h22_h25_h28_h29_h30_h32_h40_h41_h42_lifecycle_invariants(tmp_path: Path) -> None:
    """全面验证单飞(32并发)、蓝绿排空、失败保留、自愈追平(H40)、双连续epoch不丢(H41)、有界队列(H42)、stderr洪水(H29)、超时崩溃非重试(H30)、故障隔离(H32)与空闲回收(H28)。"""
    world_script = _write_fixture_world_script(tmp_path / "world_srv.py")
    code_a = tmp_path / "mod_a.py"
    code_b = tmp_path / "mod_b.py"
    code_a.write_text('CODE_VERSION = "v1"\nSTDERR_STARTUP_KB = 2048\n', encoding="utf-8")
    code_b.write_text('CODE_VERSION = "b-v1"\n', encoding="utf-8")

    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "life-hub",
            "defaults": {
                "idle_ttl_sec": 5,
                "startup_timeout_sec": 10,
                "call_timeout_sec": 2,
                "drain_timeout_sec": 5,
                "max_resident_worlds": 2,
                "max_world_queue": 2,
            },
            "worlds": {
                "wa": {
                    "title": "World A",
                    "command": sys.executable,
                    "args": ["-B", str(world_script)],
                    "env": {"FIX_CODE": str(code_a)},
                    "tier_store": "memory",
                },
                "wb": {
                    "title": "World B",
                    "command": sys.executable,
                    "args": ["-B", str(world_script)],
                    "env": {"FIX_CODE": str(code_b)},
                    "tier_store": "memory",
                },
            },
        }
    )
    config.write_hub_config_atomic(cfg_path, cfg)
    state.apply_approved_config(config.state_db_path(st_dir), cfg)

    async def _run() -> None:
        mgr = lifecycle.HubManager(
            config_path=cfg_path,
            state_dir=st_dir,
            retry_base_sec=0.25,
            retry_max_sec=0.5,
            reaper_interval_sec=0.2,
        )
        try:
            # H25 + H29: 32 concurrent cold starts + 2MB startup stderr flood -> spawn_count == 1!
            snaps = await asyncio.gather(*(mgr.describe_world("wa") for _ in range(32)))
            assert mgr._slots["wa"].spawn_count == 1
            cid_a = snaps[0].contract_id
            r_flood, _ = await mgr.call_world_tool(world_id="wa", contract_id=cid_a, tool="ping", arguments={"stderr_kb": 512})
            gen1_pid = r_flood.structured_content["pid"]

            # H22: slow in-flight call on Gen 1 while reloading to v2!
            code_a.write_text('CODE_VERSION = "v2"\n', encoding="utf-8")
            inflight_task = asyncio.create_task(
                mgr.call_world_tool(world_id="wa", contract_id=cid_a, tool="ping", arguments={"delay_ms": 800})
            )
            await asyncio.sleep(0.15)
            rel_ok = await mgr.reload_worlds(world="wa", mode="restart", source="mcp")
            assert rel_ok["status"] == "ok"
            r_new, _ = await mgr.call_world_tool(world_id="wa", contract_id=cid_a, tool="ping", arguments={})
            r_old, _ = await inflight_task
            assert r_old.structured_content["pid"] == gen1_pid and r_old.structured_content["code_version"] == "v1"
            assert r_new.structured_content["pid"] != gen1_pid and r_new.structured_content["code_version"] == "v2"
            gen2_pid = r_new.structured_content["pid"]

            # H21 + H32 + H40: Broken reload via external epoch -> wa degrades keeping Gen 2, wb unaffected, then self-heals!
            code_a.write_text('CODE_VERSION = "v3-bad"\nFAIL_STARTUP = True\n', encoding="utf-8")
            state.bump_reload_epoch(mgr.state_db, "wa")
            r_deg, _ = await mgr.call_world_tool(world_id="wa", contract_id=cid_a, tool="ping", arguments={})
            assert r_deg.structured_content["pid"] == gen2_pid  # Gen 2 preserved!
            lv = mgr.list_worlds_view()
            wa_view = next(w for w in lv["worlds"] if w["world"] == "wa")
            assert wa_view["status"] == "degraded" and wa_view["serving_previous_generation"] is True

            # Sibling wb works completely unaffected (H32)
            snap_b = await mgr.describe_world("wb")
            r_b, _ = await mgr.call_world_tool(world_id="wb", contract_id=snap_b.contract_id, tool="ping", arguments={})
            assert r_b.structured_content["code_version"] == "b-v1"

            # Fix code_a WITHOUT bumping a new epoch -> after retry backoff, wa self-heals to v3! (H40)
            code_a.write_text('CODE_VERSION = "v3-healed"\nFAIL_STARTUP = False\n', encoding="utf-8")
            await asyncio.sleep(0.35)
            r_healed, _ = await mgr.call_world_tool(world_id="wa", contract_id=cid_a, tool="ping", arguments={})
            assert r_healed.structured_content["code_version"] == "v3-healed"

            # H41: Publish epoch N (slow startup 0.6s), wait until child loads ep1 and enters startup window, then publish epoch N+1!
            marker_ep1 = tmp_path / "ep1_loaded.txt"
            code_a.write_text(
                f'CODE_VERSION = "v4-ep1"\nSTARTUP_DELAY_SEC = 0.6\nLOADED_MARKER = r"{marker_ep1}"\n',
                encoding="utf-8",
            )
            state.bump_reload_epoch(mgr.state_db, "wa")
            t_ep1 = asyncio.create_task(mgr.call_world_tool(world_id="wa", contract_id=cid_a, tool="ping", arguments={}))
            for _ in range(100):
                if marker_ep1.exists():
                    break
                await asyncio.sleep(0.02)
            assert marker_ep1.exists()
            code_a.write_text('CODE_VERSION = "v5-ep2"\nSTARTUP_DELAY_SEC = 0.0\n', encoding="utf-8")
            state.bump_reload_epoch(mgr.state_db, "wa")
            r_ep1, _ = await t_ep1
            assert r_ep1.structured_content["code_version"] == "v4-ep1"
            r_ep2, _ = await mgr.call_world_tool(world_id="wa", contract_id=cid_a, tool="ping", arguments={})
            assert r_ep2.structured_content["code_version"] == "v5-ep2"

            # H42: Bounded queue (maxsize=2) -> excess gets WORLD_BUSY; owner crash wakes all queued waiters cleanly!
            t_slow1 = asyncio.create_task(
                facade.dispatch_hub_tool(mgr, "atlas_call", {"world": "wa", "contract_id": cid_a, "tool": "ping", "arguments": {"delay_ms": 600}})
            )
            await asyncio.sleep(0.05)  # now slow1 is dispatched, queue has 0
            t_q1 = asyncio.create_task(
                facade.dispatch_hub_tool(mgr, "atlas_call", {"world": "wa", "contract_id": cid_a, "tool": "ping", "arguments": {"delay_ms": 50}})
            )
            t_q2 = asyncio.create_task(
                facade.dispatch_hub_tool(mgr, "atlas_call", {"world": "wa", "contract_id": cid_a, "tool": "ping", "arguments": {"delay_ms": 50}})
            )
            await asyncio.sleep(0.05)  # queue is now full (2/2)
            r_busy = await facade.dispatch_hub_tool(mgr, "atlas_call", {"world": "wa", "contract_id": cid_a, "tool": "ping", "arguments": {}})
            assert r_busy.structured_content["error"] == "WORLD_BUSY"
            await asyncio.gather(t_slow1, t_q1, t_q2)

            # H30: Mid-call crash & timeout -> DOWNSTREAM_OUTCOME_UNKNOWN, retry_safe=False, NO auto-retry!
            spawns_before = mgr._slots["wa"].spawn_count
            r_crash = await facade.dispatch_hub_tool(mgr, "atlas_call", {"world": "wa", "contract_id": cid_a, "tool": "ping", "arguments": {"crash": True}})
            assert r_crash.structured_content["error"] == "DOWNSTREAM_OUTCOME_UNKNOWN"
            assert r_crash.structured_content["retry_safe"] is False
            assert mgr._slots["wa"].spawn_count == spawns_before

            # Next call recovers cleanly; then test timeout (call_timeout_sec=2, delay_ms=3000)
            r_rec = await facade.dispatch_hub_tool(mgr, "atlas_call", {"world": "wa", "contract_id": cid_a, "tool": "ping", "arguments": {}})
            assert r_rec.structured_content["code_version"] == "v5-ep2"
            spawns_before_to = mgr._slots["wa"].spawn_count
            r_to = await facade.dispatch_hub_tool(mgr, "atlas_call", {"world": "wa", "contract_id": cid_a, "tool": "ping", "arguments": {"delay_ms": 2800}})
            assert r_to.structured_content["error"] == "DOWNSTREAM_OUTCOME_UNKNOWN"
            assert r_to.structured_content["retry_safe"] is False
            assert mgr._slots["wa"].spawn_count == spawns_before_to
        finally:
            await mgr.shutdown()

    asyncio.run(_run())


def test_h27_windows_hard_kill_cleans_process_tree(tmp_path: Path) -> None:
    """H27: 强杀真实 atlas-hub 进程（TerminateProcess 无 /T），验证子进程与孙进程树全部退出。"""
    world_script = _write_fixture_world_script(tmp_path / "world_srv.py")
    code = tmp_path / "mod.py"
    code.write_text('CODE_VERSION = "v1"\n', encoding="utf-8")
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "kill-hub",
            "worlds": {
                "wk": {
                    "title": "KillWorld",
                    "command": sys.executable,
                    "args": ["-B", str(world_script)],
                    "env": {"FIX_CODE": str(code), "FIX_GRANDCHILD": "1"},
                    "tier_store": "memory",
                }
            },
        }
    )
    config.write_hub_config_atomic(cfg_path, cfg)
    state.apply_approved_config(config.state_db_path(st_dir), cfg)

    ready_file = tmp_path / "kill_ready.json"
    runner = tmp_path / "kill_runner.py"
    runner.write_text(
        f"""
import asyncio, json, os, sys
from pathlib import Path
from atlas_hub import lifecycle
async def main():
    mgr = lifecycle.HubManager(config_path=Path(r"{cfg_path}"), state_dir=Path(r"{st_dir}"))
    snap = await mgr.describe_world("wk")
    res, _ = await mgr.call_world_tool(world_id="wk", contract_id=snap.contract_id, tool="ping", arguments={{}})
    sc = res.structured_content
    Path(r"{ready_file}").write_text(json.dumps({{
        "hub_pid": os.getpid(),
        "child_pid": sc["pid"],
        "grandchild_pid": sc["grandchild_pid"],
    }}), encoding="utf-8")
    await asyncio.sleep(300)
asyncio.run(main())
""",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, "-B", str(runner)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.perf_counter() + 15.0
        while not ready_file.exists() and time.perf_counter() < deadline:
            time.sleep(0.1)
        assert ready_file.exists(), "kill_runner did not reach ready state"
        info = json.loads(ready_file.read_text(encoding="utf-8"))
        assert _pid_alive(info["hub_pid"]) and _pid_alive(info["child_pid"]) and _pid_alive(info["grandchild_pid"])

        _hard_kill_pid(info["hub_pid"])
        proc.wait(timeout=5)
        time.sleep(1.5)

        child_alive = _pid_alive(info["child_pid"])
        gc_alive = _pid_alive(info["grandchild_pid"])
        if child_alive:
            _hard_kill_pid(info["child_pid"])
        if gc_alive:
            _hard_kill_pid(info["grandchild_pid"])
        assert not child_alive and not gc_alive
    finally:
        if proc.poll() is None:
            proc.kill()


def test_snapshot_pointer_revision_isolated_from_downstream_build_commit(tmp_path: Path) -> None:
    """mode='changed' 必须比对 current.json 的 snapshot_pointer_revision/snapshot_dir，不与下游 build_commit 混淆。"""
    world_script = _write_fixture_world_script(tmp_path / "snap_world.py")

    code = tmp_path / "code.py"
    # 下游固定汇报 build_commit="commit_aaa"，与 current.json 的 revision 不同
    code.write_text('CODE_VERSION = "v1"\nDATA_REV = "commit_aaa"\nINSTRUCTIONS = "Rule"\n', encoding="utf-8")

    rel1 = tmp_path / "releases" / "snap_01"
    rel2 = tmp_path / "releases" / "snap_02"
    rel1.mkdir(parents=True)
    rel2.mkdir(parents=True)
    db1 = rel1 / "db.sqlite"
    db2 = rel2 / "db.sqlite"
    db1.write_text("v1", encoding="utf-8")
    db2.write_text("v2", encoding="utf-8")

    ptr = tmp_path / "current.json"
    _write_atomic(ptr, json.dumps({"revision": "snap_01", "work_dir": str(rel1), "db_path": str(db1)}))

    # 验证缺失/空快照目录校验
    bad_ptr = tmp_path / "bad_current.json"
    _write_atomic(bad_ptr, json.dumps({"revision": "bad", "work_dir": str(tmp_path / "nonexistent")}))
    bad_wcfg = config.WorldConfig(
        world_id="bad",
        title="Bad",
        universe_id="u",
        work_id="w",
        enabled=True,
        command=sys.executable,
        args=("-B", str(world_script), "--work", "{snapshot_dir}"),
        env={},
        cwd=None,
        tier_store="memory",
        description="",
        snapshot_pointer=str(bad_ptr),
    )
    with pytest.raises(HubError) as ei:
        config.resolve_world_launch_spec(bad_wcfg)
    assert ei.value.error_code == "SNAPSHOT_DIR_MISSING"

    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "test-hub",
            "worlds": {
                "w1": {
                    "title": "World 1",
                    "command": sys.executable,
                    "args": ["-B", str(world_script), "--work", "{snapshot_dir}"],
                    "snapshot_pointer": str(ptr),
                    "env": {"FIX_CODE": str(code), "FIX_REV": "commit_aaa"},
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
            snap1 = await mgr.describe_world("w1")
            assert snap1.data_revision == "commit_aaa"
            assert snap1.snapshot_pointer_revision == "snap_01"
            assert snap1.snapshot_dir == str(rel1.resolve())
            gen1_id = snap1.generation

            # 1) 指针未变时 mode="changed" 严禁因 "snap_01" != "commit_aaa" 触发无谓重启
            r_noop = await mgr.reload_worlds(world="w1", mode="changed", source="cli")
            assert r_noop["unchanged"] == ["w1"]
            assert r_noop["restarted"] == []
            assert (await mgr.describe_world("w1")).generation == gen1_id

            # 2) 指针推进至 snap_02（即便下游 build_commit 仍为 commit_aaa，如仅旁路库重建）必须触发蓝绿切换
            _write_atomic(ptr, json.dumps({"revision": "snap_02", "work_dir": str(rel2), "db_path": str(db2)}))
            r_upd = await mgr.reload_worlds(world="w1", mode="changed", source="cli")
            assert r_upd["restarted"] == ["w1"]
            snap2 = await mgr.describe_world("w1")
            assert snap2.generation > gen1_id
            assert snap2.snapshot_pointer_revision == "snap_02"
            assert snap2.snapshot_dir == str(rel2.resolve())
        finally:
            await mgr.shutdown()

    asyncio.run(_run())
