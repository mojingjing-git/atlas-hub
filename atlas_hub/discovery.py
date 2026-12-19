"""Magpie 注册项导入预览与安装包静态元数据发现（绝不自动导入或执行第三方候选包）。"""

from __future__ import annotations

import importlib.metadata as md
import json
from pathlib import Path
from typing import Any

from .config import HubConfig, WorldConfig
from .errors import HubError

DEFAULT_MAGPIE_LIBRARY = Path.home() / ".config" / "magpie" / "library.json"

_KNOWN_WORLD_HINTS: dict[str, dict[str, str]] = {
    "prts-atlas": {
        "world_id": "arknights",
        "title": "明日方舟",
        "universe_id": "arknights",
        "work_id": "arknights",
        "description": "《明日方舟》只读剧情、干员档案、人物关系、媒体资产与国服上线时间轴知识库",
    },
    "iop-atlas": {
        "world_id": "gfl1",
        "title": "少女前线",
        "universe_id": "gfl",
        "work_id": "gfl1",
        "description": "《少女前线》只读剧情、人形档案、人物关系、媒体资产与国服上线时间轴知识库",
    },
    "laplace-atlas": {
        "world_id": "r1999",
        "title": "重返未来：1999",
        "universe_id": "r1999",
        "work_id": "r1999",
        "description": "《重返未来：1999》双语剧情、角色图鉴、媒体资产与国服版本时间轴知识库",
    },
    "lobcorp-atlas": {
        "world_id": "lobcorp",
        "title": "脑叶公司",
        "universe_id": "pmoon",
        "work_id": "lobcorp",
        "description": "《脑叶公司》五译本异想体档案、50+1 天主线剧情、L3 剧透隔离与图素知识库",
    },
}


def import_from_magpie(
    library_path: Path | None = None,
    *,
    hub_id: str = "local-atlas",
    only_atlas: bool = True,
) -> HubConfig:
    """只读读取 Magpie library.json 生成标准 HubConfig（绝不修改 Magpie 自身配置）。"""
    src = (library_path or DEFAULT_MAGPIE_LIBRARY).expanduser().resolve()
    if not src.is_file():
        raise HubError("MAGPIE_LIBRARY_NOT_FOUND", "未找到 Magpie library.json 文件")
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HubError("MAGPIE_LIBRARY_INVALID", f"读取 Magpie library.json 失败: {type(exc).__name__}") from exc

    worlds: dict[str, WorldConfig] = {}
    for entry in data.get("mcp") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("transport") != "stdio":
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        if only_atlas and name not in _KNOWN_WORLD_HINTS and not name.endswith("-atlas"):
            continue
        command = str(entry.get("command") or "").strip()
        if not command or not Path(command).is_absolute():
            continue
        hint = _KNOWN_WORLD_HINTS.get(name) or {}
        wid = hint.get("world_id") or name.removesuffix("-atlas").replace("-", "_").lower()
        raw_env = entry.get("env") or {}
        clean_env = {
            str(k): str(v)
            for k, v in raw_env.items()
            if isinstance(k, str) and isinstance(v, str) and not k.upper().startswith("ATLAS_TIER_")
        }
        raw_args = [str(a) for a in (entry.get("args") or [])]
        snap_ptr: str | None = None
        for idx, arg in enumerate(raw_args):
            if arg in ("--work", "--work-dir") and idx + 1 < len(raw_args):
                work_val = raw_args[idx + 1]
                if work_val not in ("{snapshot_dir}", "{snapshot_db}"):
                    wpath = Path(work_val).expanduser()
                    cand_ptr = (wpath.parent / "current.json") if wpath.name.lower() == "default" else (wpath / "current.json")
                    if cand_ptr.is_file():
                        snap_ptr = str(cand_ptr.resolve())
                        raw_args[idx + 1] = "{snapshot_dir}"
                        for wk in list(clean_env.keys()):
                            if wk.upper().endswith("_ATLAS_WORK"):
                                clean_env.pop(wk, None)
                break
        worlds[wid] = WorldConfig(
            world_id=wid,
            title=hint.get("title") or name,
            universe_id=hint.get("universe_id") or wid,
            work_id=hint.get("work_id") or wid,
            enabled=True,
            command=command,
            args=tuple(raw_args),
            env=clean_env,
            tier_store="persistent",
            snapshot_pointer=snap_ptr,
            description=hint.get("description") or f"Imported from Magpie entry {name}",
        )

    return HubConfig(hub_id=hub_id, worlds=worlds)


def discover_installed_packages() -> list[dict[str, Any]]:
    """静态扫描已安装包的分布元数据与 `atlas.plugins` entry_points（严禁导入或执行候选包代码）。"""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for dist in md.distributions():
        name = (dist.metadata.get("Name") or "").strip()
        if not name:
            continue
        lower = name.lower()
        eps = [
            {"group": ep.group, "name": ep.name, "value": ep.value}
            for ep in dist.entry_points
            if ep.group in ("atlas.plugins", "console_scripts")
        ]
        has_atlas_ep = any(ep["group"] == "atlas.plugins" for ep in eps)
        is_atlas_pkg = has_atlas_ep or (
            lower.endswith("-atlas") and lower not in ("atlas-core", "mojingjing-atlas-core", "atlas-hub", "mojingjing-atlas-hub")
        )
        if not is_atlas_pkg or lower in seen:
            continue
        seen.add(lower)
        scripts = [ep["name"] for ep in eps if ep["group"] == "console_scripts"]
        found.append(
            {
                "package": name,
                "version": dist.version,
                "summary": (dist.metadata.get("Summary") or "").strip(),
                "console_scripts": sorted(scripts),
                "atlas_entry_points": [ep for ep in eps if ep["group"] == "atlas.plugins"],
            }
        )
    found.sort(key=lambda x: x["package"].lower())
    return found
