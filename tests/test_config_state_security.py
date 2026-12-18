"""配置校验、安全红线、审批发布与 CLI 测试（覆盖 H02, H03, H31, H43）。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from atlas_hub import cli, config, facade, lifecycle, registry, state
from atlas_hub.errors import HubError


def test_h02_empty_hub_starts_cleanly_without_any_games(tmp_path: Path) -> None:
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"
    mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir)
    try:
        res = asyncio.run(facade.dispatch_hub_tool(mgr, "atlas_list_worlds", {}))
        sc = res.structured_content
        assert sc is not None
        assert sc["world_count"] == 0
        assert sc["worlds"] == []
    finally:
        asyncio.run(mgr.shutdown())


def test_h03_strict_config_validation_rejects_bad_inputs() -> None:
    # 重复 JSON 键拒绝
    dup_json = '{"schema_version":1,"worlds":{"a":{"command":"C:/x.exe"},"a":{"command":"C:/y.exe"}}}'
    with pytest.raises(HubError) as ei:
        config.parse_hub_config_text(dup_json)
    assert ei.value.error_code == "CONFIG_INVALID"

    # 相对路径命令拒绝
    with pytest.raises(HubError):
        config.parse_hub_config_dict(
            {"schema_version": 1, "worlds": {"demo": {"command": "python.exe", "args": []}}}
        )

    # 非法 world_id 拒绝
    with pytest.raises(HubError):
        config.parse_hub_config_dict(
            {"schema_version": 1, "worlds": {"Bad/World": {"command": sys.executable, "args": []}}}
        )

    # 字符串 args（非数组）拒绝
    with pytest.raises(HubError):
        config.parse_hub_config_dict(
            {"schema_version": 1, "worlds": {"demo": {"command": sys.executable, "args": "-c hi"}}}
        )

    # 禁止世界配置覆盖 ATLAS_TIER_* 托管环境变量
    with pytest.raises(HubError):
        config.parse_hub_config_dict(
            {
                "schema_version": 1,
                "worlds": {
                    "demo": {
                        "command": sys.executable,
                        "args": [],
                        "env": {"ATLAS_TIER_STORE": "memory"},
                    }
                },
            }
        )


def test_child_env_strips_host_secrets_and_inherited_tier_vars(tmp_path: Path) -> None:
    w = config.WorldConfig(
        world_id="arknights",
        title="明日方舟",
        universe_id="arknights",
        work_id="arknights",
        enabled=True,
        command=sys.executable,
        args=("-B",),
        env={"CUSTOM_FLAG": "1"},
        tier_store="persistent",
    )
    fake_host_env = {
        "PATH": "/usr/bin",
        "OPENAI_API_KEY": "sk-secret-must-not-leak",
        "ATLAS_TIER_STORE": "memory",
        "ATLAS_TIER_DB": "/tmp/evil.sqlite",
        "ATLAS_TIER_NAMESPACE": "evil/ns",
    }
    child = config.build_child_env("local-atlas", w, state_dir=tmp_path, base_environ=fake_host_env)
    assert "OPENAI_API_KEY" not in child
    assert child["CUSTOM_FLAG"] == "1"
    assert child["ATLAS_TIER_STORE"] == "sqlite"
    assert child["ATLAS_TIER_NAMESPACE"] == "local-atlas/arknights"
    assert str((tmp_path / "tier.sqlite").resolve()) == child["ATLAS_TIER_DB"]


def test_h31_and_h43_corrupt_draft_retained_and_unapproved_commands_refused(tmp_path: Path) -> None:
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"

    # 1) 本地 CLI 合法批准初始配置
    base_cfg = config.parse_hub_config_dict(
        {
            "schema_version": 1,
            "hub_id": "test-hub",
            "worlds": {
                "demo": {
                    "title": "Demo",
                    "command": sys.executable,
                    "args": ["-B"],
                    "tier_store": "memory",
                }
            },
        }
    )
    config.write_hub_config_atomic(cfg_path, base_cfg)
    state.apply_approved_config(config.state_db_path(st_dir), base_cfg)

    mgr = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir, reload_policy="registered")
    try:
        # list_worlds 绝不泄露 command 或 env 路径
        lw = asyncio.run(facade.dispatch_hub_tool(mgr, "atlas_list_worlds", {})).structured_content
        assert lw is not None
        assert "command" not in json.dumps(lw, ensure_ascii=False)
        assert sys.executable not in json.dumps(lw, ensure_ascii=False)

        # 2) 未经 apply 直接往磁盘 hub.json 塞入新世界 rogue -> MCP atlas_reload 拒绝执行（H43）
        rogue_raw = base_cfg.to_dict()
        rogue_raw["worlds"]["rogue"] = {
            "title": "Rogue",
            "command": sys.executable,
            "args": ["-c", "print('pwn')"],
            "tier_store": "memory",
        }
        cfg_path.write_text(json.dumps(rogue_raw), encoding="utf-8")

        rel_rogue = asyncio.run(
            facade.dispatch_hub_tool(mgr, "atlas_reload", {"world": "rogue"})
        ).structured_content
        assert rel_rogue["error"] == "UNAPPROVED_CONFIG_CHANGE"

        # 全局 reload 也必须忽略未批准世界并提示
        rel_all = asyncio.run(facade.dispatch_hub_tool(mgr, "atlas_reload", {})).structured_content
        assert rel_all["unapproved_config_ignored"] is True
        assert "rogue" in rel_all["unapproved_worlds"]
        assert "rogue" not in mgr.approved_config.worlds

        # 3) 磁盘 hub.json 被写坏成半截非法 JSON -> 保留最后有效已批准快照（H31）
        cfg_path.write_text("{broken json...", encoding="utf-8")
        lw2 = asyncio.run(facade.dispatch_hub_tool(mgr, "atlas_list_worlds", {})).structured_content
        assert lw2["world_count"] == 1
        assert lw2["worlds"][0]["world"] == "demo"
        assert lw2["pending_unapproved_config"] is True
        assert lw2["draft_config_error"]
    finally:
        asyncio.run(mgr.shutdown())

    # 4) local-only 策略禁止 MCP 触发重载
    mgr_lo = lifecycle.HubManager(config_path=cfg_path, state_dir=st_dir, reload_policy="local-only")
    try:
        denied = asyncio.run(facade.dispatch_hub_tool(mgr_lo, "atlas_reload", {})).structured_content
        assert denied["error"] == "RELOAD_POLICY_DENIED"
    finally:
        asyncio.run(mgr_lo.shutdown())


def test_cli_lifecycle_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "hub.json"
    st_dir = tmp_path / "state"

    assert cli.main(["--config", str(cfg_path), "--state-dir", str(st_dir), "add", "demo", sys.executable, "--tier-store", "memory", "--", "-B"]) == 0
    out_add = json.loads(capsys.readouterr().out)
    assert out_add["apply"]["approved_registry_revision"] == 1

    assert cli.main(["list", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
    out_list = json.loads(capsys.readouterr().out)
    assert len(out_list["worlds"]) == 1 and out_list["worlds"][0]["enabled"] is True

    assert cli.main(["disable", "demo", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
    capsys.readouterr()
    assert cli.main(["enable", "demo", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
    capsys.readouterr()
    assert cli.main(["reload", "--world", "demo", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
    out_rel = json.loads(capsys.readouterr().out)
    assert out_rel["scope"] == "demo" and out_rel["epoch"] >= 1

    assert cli.main(["doctor", "--config", str(cfg_path), "--state-dir", str(st_dir)]) == 0
    out_doc = json.loads(capsys.readouterr().out)
    assert out_doc["world_checks"][0]["command_exists"] is True

    draft = registry.inspect_draft_file(cfg_path, state.load_approved_config(config.state_db_path(st_dir)).config)
    assert draft.has_unapproved_changes is False
