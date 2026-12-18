# 现行设计决策

## 子进程代理池与稳定四元工具 Facade

每个游戏仓库继续保持 100% 独立可运行，Hub 通过子进程池按需懒加载下游 stdio 服务，避免 Python 进程内热重载的模块残留与状态污染，并直接兼容不同演进阶段的游戏 MCP 外壳。上游固定暴露四个元工具（`atlas_list_worlds`、`atlas_describe_world`、`atlas_call`、`atlas_reload`）和一个稳定 Prompt（`atlas_research_guide`），使上下文工具描述体量恒定且不依赖宿主对 `notifications/tools/list_changed` 的实现。

## 强制世界契约握手与三版本分离

首次访问任一世界前必须通过 `atlas_describe_world` 获取完整领域研究纪律并领取 128-bit `contract_id`。`atlas_call` 校验 `contract_id` 一致性，错误回包绝不回传新 `contract_id` 以防绕过纪律阅读。系统显式分离 `contract_id`（研究纪律与工具/Prompt 契约）、`generation`（子进程代际）与 `data_revision`（语料快照版本），纯数据更新无需重新握手，同时提供可选 `expected_data_revision` 防止研究过程中静默混用新旧证据。

## 下游原生门禁 + 共享 SQLite 预算存储

研究预算校验与零扣次领域预校验留在各游戏原生 `TierBudgetGate` 中，Hub 启动子进程时通过受控环境变量装配 `atlas-core` 提供的独立 `SQLiteTierStore`（按逻辑部署身份 `hub_id/world_id` 隔离），并在初始化能力声明 `experimental.atlas` 中强制验证下游真实启用了兼容版本的 SQLite 门禁；验证失败的候选代禁止进入就绪状态。控制面状态库记录预算库初始化标记，普通启动与普通 `apply` 均以非创建模式打开并校验已有预算库，缺失或损坏时 fail-closed 拒绝，避免意外丢失文件导致额度静默重置。

## 蓝绿代际切换、单一原子发布与跨实例 epoch 自愈

每个 `WorldSlot` 重载时先拉起候选代进程并完成握手、工具表与持久化能力校验，冷启动与热重载共用单一原子代际发布入口，按批准版本号与 epoch 严格单调推进活跃代并立即关闭过期候选，新代启动失败时保留原可用代继续服务。并发冷启动采用单飞共享任务并屏蔽单个等待者的取消传播。多客户端并存的多个 Hub 实例通过 `hub_state.sqlite` 的 `reload_epochs` 协同同步，按世界独立追踪 `desired_epoch` 与 `applied_epoch`，仅在候选切换成功后推进 `applied_epoch`，失败后按有界退避自动追平。

## 共享世界观作品拆分为独立世界

同属月亮计划世界观的《脑叶公司》《废墟图书馆》《边狱巴士》保持为独立 `world_id` 并共享 `universe_id="pmoon"`，避免后作身份揭示破坏前作 L3 剧透隔离边界。
