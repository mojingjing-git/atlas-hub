# atlas-hub

`atlas-hub`（分发包名 `mojingjing-atlas-hub`，命令 `atlas-hub`）是面向 Atlas 系列独立只读游戏知识库 MCP 的子进程代理与代际热重载总控层。所有游戏 MCP 保持独立安装与直连运行能力；`atlas-hub` 以固定四元工具 Facade 与单一稳定 Prompt 聚合多座世界，在不中断宿主对话的前提下支持游戏代码、语料快照与已批准世界注册表的运行时热重载。

## 安装与基础用法

```powershell
pip install -e .
atlas-hub discover
atlas-hub import-magpie --write --apply
atlas-hub serve --mcp
```

## 固定对外工具面与 Prompt

| 名称 | 类型 | 职责 |
|---|---|---|
| `atlas_list_worlds` | Tool | 列出已批准世界的 ID、标题、世界观（`universe_id`）、运行状态与语料版本（不启动未加载世界） |
| `atlas_describe_world` | Tool | 返回完整世界研究纪律、紧凑工具摘要或单工具/分页原生 Schema，并签发 128-bit `contract_id` |
| `atlas_call` | Tool | 校验 `contract_id` 与可选 `expected_data_revision` 后无损透传调用下游原生工具 |
| `atlas_reload` | Tool | 对已批准世界执行蓝绿代际热重载并同步跨客户端 `reload_epochs` |
| `atlas_research_guide` | Prompt | 动态适配各世界 `story_research_guide` 参数（`question`/`topic`/`tier`）并附带 Hub 调用适配头 |

## 本地管理命令

```powershell
atlas-hub list                  # 查看已批准世界与磁盘草稿差异
atlas-hub doctor                # 检查配置、控制库、预算库与可执行文件健康状态
atlas-hub add <world> <cmd> -- <args...>
atlas-hub enable <world>
atlas-hub disable <world>
atlas-hub remove <world>
atlas-hub apply                 # 批准发布 hub.json 快照并同步递增 epoch
atlas-hub reload [--world <id>] # 通知所有活跃 Hub 实例在下一次请求同步重载
atlas-hub repair-tier-store --yes # 本地管理员显式修复缺失或损坏的持久化预算库
atlas-hub import-magpie [--write --apply]
atlas-hub discover              # 静态扫描已安装的 Atlas 包元数据
```

## 文档导航

完整架构、安全与运维边界、现行设计决策见 [docs/README.md](docs/README.md)。
