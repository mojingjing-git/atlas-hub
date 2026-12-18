# 职责边界与运行约束

## 显式排除项

以下职责明确不在 `atlas-hub` 范围内：

- 任何游戏语料解析、全文检索、排序打分、实体别名解析或媒体切图逻辑。
- 跨世界联合搜索（federated search）、跨作品实体自动合并与全局时间线推断。
- 包安装、自动下载升级（`pip install`）与插件市场管理。
- 修改 Magpie 生产配置文件。

## 热更新准确边界

在 `atlas-hub` 上游四元工具契约保持稳定的前提下，以下变更支持运行时重载而无需重启宿主客户端或 Hub：

- 游戏 MCP Python 代码升级与依赖更新。
- 游戏 SQLite 索引与不可变发布快照换代。
- 游戏工具 Schema、研究纪律说明与 Prompt 声明变化。
- 经本地 `atlas-hub apply` 批准的新增、启用、禁用或移除世界。

升级 `atlas-hub` 自身代码或其依赖的 `atlas-core` 时需要重启 Hub 进程；调整 Hub 上游四工具 Schema 时需要按宿主规则刷新工具列表。

## 安全与并发约束

- 可信发布边界：新增世界、变更可执行文件路径、参数、工作目录或环境变量须经本地 CLI `atlas-hub apply` 批准并将规范化快照固化至 `hub_state.sqlite`；MCP 侧 `atlas_reload` 仅重载已批准快照中的世界，拒绝执行未批准磁盘变更。当磁盘 `hub.json` 已包含其他未批准差异时，单世界管理命令（`add`/`enable`/`disable`/`remove`）仅写入草稿而不自动发布，防止隐式批准无关世界的启动命令。
- 进程隔离：子进程通过 `StdioServerParameters` 直接拉起绝对路径可执行文件，禁用 `shell=True`，仅继承最小 OS 运行环境变量并剥离任意宿主凭据及上游 `ATLAS_TIER_*` 覆盖。
- 持久化门禁保证：配置为 `tier_store="persistent"` 的世界要求下游在初始化能力 `experimental.atlas` 中实证声明 `tier_enabled=true`、`tier_store="sqlite"` 以及受支持的 `tier_store_protocol` 与 `tier_policy_version`；不满足条件时拒绝进入就绪状态并保留健康旧代。预算库 `tier.sqlite` 首次建立后登记在 `hub_state.sqlite` 中，后续普通 `serve` 与 `apply` 均以非创建模式校验，文件缺失、零字节或表结构损坏一律 fail-closed 拒绝，仅显式管理员命令 `atlas-hub repair-tier-store --yes` 允许重建。
- 输出脱敏：`atlas_list_worlds`、`atlas_reload` 与所有错误回包均不暴露本地绝对路径、命令参数、环境变量或可复用的新 `contract_id`。
- 非透明重试：已进入 `DISPATCHED` 状态的调用发生超时或下游中断时固定返回 `DOWNSTREAM_OUTCOME_UNKNOWN`（`retry_safe: false`），禁止自动重发；仅确定尚未派发（`REJECTED_BEFORE_DISPATCH`）的请求允许安全重路由一次。
- 单一原子发布与并发单飞：冷启动、热重载与自愈恢复统一经过 `WorldSlot` 原子代际发布校验，单调递增目标版本令牌并拒绝过期候选覆盖新代；共享冷启动任务对单调用者取消进行隔离保护。
- 状态库隔离：控制面 `hub_state.sqlite` 仅由 Hub 进程读写，与下游共享的预算库 `tier.sqlite` 物理分离。
