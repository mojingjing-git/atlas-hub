"""atlas-hub 本地管理与 MCP 服务命令行入口。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__, config, discovery, registry, server, state
from .errors import HubError


def _resolve_paths(args: argparse.Namespace) -> tuple[Path, Path]:
    raw_cfg = getattr(args, "sub_config", None) or getattr(args, "config", None)
    raw_st = getattr(args, "sub_state_dir", None) or getattr(args, "state_dir", None)
    cfg_path = Path(raw_cfg).expanduser().resolve() if raw_cfg else config.default_config_path()
    st_dir = Path(raw_st).expanduser().resolve() if raw_st else config.default_state_dir()
    return cfg_path, st_dir


def _apply_cfg_locally(cfg_path: Path, st_dir: Path, cfg: config.HubConfig) -> dict[str, Any]:
    s_db = config.state_db_path(st_dir)
    t_db = config.tier_db_path(st_dir)
    if any(w.enabled and w.tier_store == "persistent" for w in cfg.worlds.values()):
        state.ensure_tier_store_for_apply(s_db, t_db, allow_reinit=False)
    approved, epochs = state.apply_approved_config(s_db, cfg)
    return {
        "status": "applied",
        "approved_registry_revision": approved.revision,
        "config_hash": approved.config_hash[:16],
        "world_count": len(cfg.worlds),
        "worlds": sorted(cfg.worlds.keys()),
        "epochs": epochs,
    }


def _inspect_prior_draft(cfg_path: Path, st_dir: Path) -> registry.DraftCheckResult:
    s_db = config.state_db_path(st_dir)
    approved = state.load_approved_config(s_db)
    return registry.inspect_draft_file(cfg_path, approved.config if approved else None)


def _cmd_serve(args: argparse.Namespace) -> int:
    if not args.mcp:
        print("请传入 --mcp 以启动 Atlas Hub stdio MCP 服务。", file=sys.stderr)
        return 2
    cfg_path, st_dir = _resolve_paths(args)
    server.serve_hub_stdio_sync(
        config_path=cfg_path,
        state_dir=st_dir,
        reload_policy=args.reload_policy,
    )
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    cfg_path, st_dir = _resolve_paths(args)
    s_db = config.state_db_path(st_dir)
    approved = state.load_approved_config(s_db)
    draft = registry.inspect_draft_file(cfg_path, approved.config if approved else None)
    out = {
        "config_path": str(cfg_path),
        "state_dir": str(st_dir),
        "approved_registry_revision": approved.revision if approved else 0,
        "worlds": [
            {
                "world": wid,
                "title": w.title,
                "universe_id": w.universe_id,
                "work_id": w.work_id,
                "enabled": w.enabled,
                "tier_store": w.tier_store,
                "command": w.command,
            }
            for wid, w in sorted((approved.config.worlds if approved else {}).items())
        ],
        "pending_unapproved_changes": draft.has_unapproved_changes,
        "unapproved_worlds": list(draft.unapproved_worlds),
        "draft_parse_error": draft.parse_error,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    cfg_path, st_dir = _resolve_paths(args)
    cfg = config.load_hub_config_file(cfg_path)
    out = _apply_cfg_locally(cfg_path, st_dir, cfg)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_reload(args: argparse.Namespace) -> int:
    _, st_dir = _resolve_paths(args)
    s_db = config.state_db_path(st_dir)
    approved = state.load_approved_config(s_db)
    if approved is None:
        raise HubError("NO_APPROVED_CONFIG", "尚未批准任何配置，请先运行 `atlas-hub apply`。")
    if args.world and args.world not in approved.config.worlds:
        raise HubError("WORLD_NOT_FOUND", f"未找到已批准世界: {args.world}")
    scope = args.world if args.world else state.GLOBAL_EPOCH_SCOPE
    new_ep = state.bump_reload_epoch(s_db, scope)
    print(
        json.dumps(
            {
                "status": "reloaded",
                "scope": scope,
                "mode": getattr(args, "mode", "restart"),
                "epoch": new_ep,
                "approved_registry_revision": approved.revision,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_add(args: argparse.Namespace) -> int:
    cfg_path, st_dir = _resolve_paths(args)
    prior_draft = _inspect_prior_draft(cfg_path, st_dir)
    base = config.load_hub_config_file(cfg_path) if cfg_path.is_file() else config.HubConfig()
    env_map: dict[str, str] = {}
    for item in args.env or []:
        if "=" not in item:
            raise HubError("CONFIG_INVALID", f"--env 参数必须为 KEY=VALUE 格式: {item!r}")
        k, v = item.split("=", 1)
        env_map[k] = v
    cmd_args = list(args.cmd_args or [])
    if cmd_args and cmd_args[0] == "--":
        cmd_args = cmd_args[1:]
    new_world = {
        "title": args.title or args.world,
        "universe_id": args.universe or args.world,
        "work_id": args.work_id or args.world,
        "description": args.description or "",
        "enabled": True,
        "command": args.command,
        "args": cmd_args,
        "env": env_map,
        "tier_store": args.tier_store,
    }
    if args.cwd:
        new_world["cwd"] = args.cwd
    if args.snapshot_pointer:
        new_world["snapshot_pointer"] = args.snapshot_pointer

    raw = base.to_dict()
    raw["worlds"][args.world] = new_world
    updated = config.parse_hub_config_dict(raw)
    config.write_hub_config_atomic(cfg_path, updated)
    res: dict[str, Any] = {"written": str(cfg_path), "world": args.world, "applied": False}
    if not args.no_apply:
        if prior_draft.has_unapproved_changes:
            res["pending_unapproved_changes"] = True
            res["pending_unapproved_worlds"] = list(prior_draft.unapproved_worlds)
            res["warning"] = (
                "检测到 hub.json 此前已存在其他未批准变更，本次命令仅写入草稿而未自动批准发布；"
                "请核对后运行 `atlas-hub apply` 显式审批全部变更。"
            )
        else:
            res["apply"] = _apply_cfg_locally(cfg_path, st_dir, updated)
            res["applied"] = True
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_toggle_or_remove(args: argparse.Namespace, *, op: str) -> int:
    cfg_path, st_dir = _resolve_paths(args)
    prior_draft = _inspect_prior_draft(cfg_path, st_dir)
    base = config.load_hub_config_file(cfg_path)
    raw = base.to_dict()
    if args.world not in raw["worlds"]:
        raise HubError("WORLD_NOT_FOUND", f"配置中不存在世界: {args.world}")
    if op == "remove":
        raw["worlds"].pop(args.world)
    elif op == "enable":
        raw["worlds"][args.world]["enabled"] = True
    elif op == "disable":
        raw["worlds"][args.world]["enabled"] = False
    updated = config.parse_hub_config_dict(raw)
    config.write_hub_config_atomic(cfg_path, updated)
    res: dict[str, Any] = {"operation": op, "world": args.world, "applied": False}
    if not args.no_apply:
        if prior_draft.has_unapproved_changes:
            res["pending_unapproved_changes"] = True
            res["pending_unapproved_worlds"] = list(prior_draft.unapproved_worlds)
            res["warning"] = (
                "检测到 hub.json 此前已存在其他未批准变更，本次单世界操作仅写入草稿而未自动批准发布；"
                "请核对后运行 `atlas-hub apply` 显式审批全部变更。"
            )
        else:
            res["apply"] = _apply_cfg_locally(cfg_path, st_dir, updated)
            res["applied"] = True
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_repair_tier_store(args: argparse.Namespace) -> int:
    if not args.yes:
        raise HubError(
            "CONFIRMATION_REQUIRED",
            "显式修复或重建持久化预算库需要本地管理员传入 --yes 确认。",
        )
    _, st_dir = _resolve_paths(args)
    s_db = config.state_db_path(st_dir)
    t_db = config.tier_db_path(st_dir)
    outcome = state.ensure_tier_store_for_apply(s_db, t_db, allow_reinit=True)
    print(
        json.dumps(
            {
                "status": outcome["action"],
                "tier_db": str(t_db),
                "state_db": str(s_db),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_import_magpie(args: argparse.Namespace) -> int:
    cfg_path, st_dir = _resolve_paths(args)
    lib_path = Path(args.library).expanduser().resolve() if args.library else None
    imported = discovery.import_from_magpie(lib_path, hub_id=args.hub_id)
    out: dict[str, Any] = {
        "preview": imported.to_dict(),
        "written": False,
        "applied": False,
    }
    if args.write:
        config.write_hub_config_atomic(cfg_path, imported)
        out["written"] = True
        out["config_path"] = str(cfg_path)
        if args.apply:
            out["apply"] = _apply_cfg_locally(cfg_path, st_dir, imported)
            out["applied"] = True
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_discover(_args: argparse.Namespace) -> int:
    pkgs = discovery.discover_installed_packages()
    print(json.dumps({"discovered": pkgs}, ensure_ascii=False, indent=2))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg_path, st_dir = _resolve_paths(args)
    s_db = config.state_db_path(st_dir)
    t_db = config.tier_db_path(st_dir)
    approved = state.load_approved_config(s_db)
    draft = registry.inspect_draft_file(cfg_path, approved.config if approved else None)
    checks: list[dict[str, Any]] = []
    if approved is not None:
        for wid, w in sorted(approved.config.worlds.items()):
            exe_ok = Path(w.command).is_file()
            ptr_ok = True if w.snapshot_pointer is None else Path(w.snapshot_pointer).is_file()
            checks.append(
                {
                    "world": wid,
                    "enabled": w.enabled,
                    "command_exists": exe_ok,
                    "snapshot_pointer_ok": ptr_ok,
                    "tier_store": w.tier_store,
                }
            )
    tier_initialized = state.is_tier_store_initialized(s_db)
    if tier_initialized or t_db.exists():
        try:
            state.verify_existing_tier_db(t_db)
            tier_status = "ok"
        except HubError as exc:
            tier_status = exc.error_code
    else:
        tier_status = "not_initialized"
    report = {
        "version": __version__,
        "config_path": str(cfg_path),
        "config_exists": cfg_path.is_file(),
        "state_db_exists": s_db.is_file(),
        "tier_db_exists": t_db.is_file(),
        "tier_db_initialized": tier_initialized,
        "tier_db_status": tier_status,
        "approved_registry_revision": approved.revision if approved else 0,
        "pending_unapproved_changes": draft.has_unapproved_changes,
        "draft_parse_error": draft.parse_error,
        "world_checks": checks,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="atlas-hub", description="Atlas Hub CLI")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--config", default=None, help="hub.json 路径（默认 ~/.config/atlas/hub.json）")
    p.add_argument("--state-dir", default=None, help="控制面与预算状态目录（默认 ~/.local/state/atlas）")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", dest="sub_config", default=None, help=argparse.SUPPRESS)
    common.add_argument("--state-dir", dest="sub_state_dir", default=None, help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("serve", parents=[common], help="启动 Atlas Hub MCP stdio 服务")
    ps.add_argument("--mcp", action="store_true", help="启用 MCP stdio 传输")
    ps.add_argument(
        "--reload-policy",
        choices=["registered", "local-only"],
        default="registered",
        help="MCP 侧重载策略（默认 registered）",
    )
    ps.set_defaults(func=_cmd_serve)

    pl = sub.add_parser("list", parents=[common], help="列出已批准世界与未批准草稿状态")
    pl.set_defaults(func=_cmd_list)

    pd = sub.add_parser("doctor", parents=[common], help="检查配置、控制库、预算库与世界可执行文件健康状态")
    pd.set_defaults(func=_cmd_doctor)

    pa = sub.add_parser("apply", parents=[common], help="校验 hub.json 并批准发布到控制面状态库（同步递增 epoch）")
    pa.set_defaults(func=_cmd_apply)

    pr = sub.add_parser("reload", parents=[common], help="递增跨实例 reload_epochs 触发所有活跃 Hub 重载")
    pr.add_argument("--world", default=None, help="可选仅重载指定世界")
    pr.add_argument(
        "--mode",
        choices=["restart", "changed"],
        default="restart",
        help="可选重载语义标记（restart 或 changed，默认 restart）",
    )
    pr.set_defaults(func=_cmd_reload)

    padd = sub.add_parser("add", parents=[common], help="向 hub.json 登记一个 Atlas 世界并默认批准发布")
    padd.add_argument("world", help="世界 ID（如 arknights / lobcorp）")
    padd.add_argument("command", help="世界 MCP 可执行文件绝对路径")
    padd.add_argument("--title", default=None, help="世界展示名称")
    padd.add_argument("--universe", default=None, help="所属世界观 ID（如 pmoon）")
    padd.add_argument("--work-id", default=None, help="作品 ID")
    padd.add_argument("--description", default="", help="一句话简介")
    padd.add_argument("--cwd", default=None, help="可选工作目录绝对路径")
    padd.add_argument("--snapshot-pointer", default=None, help="可选不可变快照 current.json 绝对路径")
    padd.add_argument("--tier-store", choices=["persistent", "memory"], default="persistent")
    padd.add_argument("--env", action="append", help="子进程环境变量 KEY=VALUE（可重复）")
    padd.add_argument("--no-apply", action="store_true", help="仅写入 hub.json，暂不批准发布")
    padd.add_argument("cmd_args", nargs="*", help="传给下游命令的参数（置于 -- 之后）")
    padd.set_defaults(func=_cmd_add)

    for op_name, help_txt in (
        ("remove", "从 hub.json 移除指定世界"),
        ("enable", "启用指定世界"),
        ("disable", "禁用指定世界"),
    ):
        pt = sub.add_parser(op_name, parents=[common], help=help_txt)
        pt.add_argument("world", help="世界 ID")
        pt.add_argument("--no-apply", action="store_true", help="仅更新 hub.json，暂不批准发布")
        pt.set_defaults(func=lambda a, _op=op_name: _cmd_toggle_or_remove(a, op=_op))

    pim = sub.add_parser("import-magpie", parents=[common], help="从 Magpie library.json 生成 Hub 配置预览（默认不改写任何文件）")
    pim.add_argument("--library", default=None, help="指定 Magpie library.json 路径")
    pim.add_argument("--hub-id", default="local-atlas", help="逻辑 Hub 部署 ID")
    pim.add_argument("--write", action="store_true", help="写入 hub.json")
    pim.add_argument("--apply", action="store_true", help="写入后同步批准发布（须配合 --write）")
    pim.set_defaults(func=_cmd_import_magpie)

    pdisc = sub.add_parser("discover", parents=[common], help="静态扫描本机已安装的 Atlas 包元数据（不导入执行代码）")
    pdisc.set_defaults(func=_cmd_discover)

    prep = sub.add_parser(
        "repair-tier-store",
        parents=[common],
        help="本地管理员显式修复或重建缺失/损坏的持久化预算库（需 --yes）",
    )
    prep.add_argument("--yes", action="store_true", help="显式确认重建损坏或缺失的持久化预算库")
    prep.set_defaults(func=_cmd_repair_tier_store)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except HubError as exc:
        print(json.dumps(exc.to_payload(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
