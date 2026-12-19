# 架构说明

`atlas-hub` 处于宿主客户端与独立游戏 MCP 之间，维持上游长生命周期 stdio 连接，并在下游按世界隔离运行独立子进程。

```mermaid
flowchart TD
    Host["MCP 宿主（Codex / Antigravity / DSH 等）"] --> Server["atlas_hub.server / facade"]
    Server --> Contracts["atlas_hub.contracts / prompts"]
    Server --> Lifecycle["atlas_hub.lifecycle (HubManager / WorldSlot)"]
    Lifecycle --> StateDB["hub_state.sqlite（控制面快照与 reload_epochs）"]
    Lifecycle --> GenA["WorldGeneration Owner Task A"]
    Lifecycle --> GenB["WorldGeneration Owner Task B"]
    GenA --> W1["独立游戏 MCP 子进程（如 prts / lobcorp）"]
    GenB --> W2["独立游戏 MCP 子进程（如 iop / laplace）"]
    W1 --> TierDB["tier.sqlite（atlas-core 跨进程预算库）"]
    W2 --> TierDB
```

## 核心模块

| 模块 | 单一职责 |
|---|---|
| `atlas_hub.config` | `hub.json` 严格解析（拒绝重复 JSON 键与相对路径命令）、快照指针展开与目标目录存在性校验、最小子进程环境构造 |
| `atlas_hub.state` | 控制面 `hub_state.sqlite` 维护已批准配置快照（`approved_registry`）与跨实例 `reload_epochs` |
| `atlas_hub.registry` | 注册表 Diff 与磁盘草稿未批准变更检测 |
| `atlas_hub.discovery` | Magpie 只读导入与安装包静态元数据扫描（不导入或执行候选包） |
| `atlas_hub.contracts` | 128-bit `contract_id` 计算、独立跟踪 `snapshot_pointer_revision` / `snapshot_dir`、分层 `atlas_describe_world` 摘要（默认 12288B）与分页 Schema 构造 |
| `atlas_hub.prompts` | `atlas_research_guide` 确定性 `question`/`topic`/`tier` 映射与适配头拼装 |
| `atlas_hub.downstream` | 单一 AnyIO/asyncio owner task 持有 `stdio_client` 与 `ClientSession`、有界请求队列、`QUEUED`/`DISPATCHED` 隔离与无损透传 |
| `atlas_hub.lifecycle` | `WorldSlot` 单飞冷启动、蓝绿代际切换（`mode="changed"` 独立比对快照指针版本与目录）、旧代排空、LRU 驻留上限（默认 4）与空闲 TTL 回收、按世界 `desired_epoch`/`applied_epoch` 失败退避自愈 |
| `atlas_hub.facade` | 冻结四元工具路由、握手校验、可选 `expected_data_revision` 守卫与 `_meta` 命名空间标记 |
| `atlas_hub.server` | 兼容 MCP SDK v1/v2 的上游 stdio 服务端封装 |
| `atlas_hub.cli` | 本地配置审批发布、重载触发、诊断与服务启动命令行 |
