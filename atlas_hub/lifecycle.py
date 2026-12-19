"""世界槽位状态机（WorldSlot）、代际热重载、并发单飞、LRU 驻留裁剪与跨实例 epoch 自愈同步。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from atlas_core import tier_store as core_tier_store
from mcp.types import CallToolResult, GetPromptResult

from . import registry, state
from .config import (
    HubConfig,
    WorldConfig,
    resolve_world_launch_spec,
    state_db_path,
    tier_db_path,
)
from .contracts import WorldContractSnapshot
from .downstream import WorldGeneration
from .errors import HubError
from .prompts import adapt_prompt_arguments, format_hub_prompt_preamble

VersionToken = tuple[int, int, int]  # (approved_registry_revision, global_epoch, world_epoch)


@dataclass
class WorldSlot:
    world_id: str
    active: WorldGeneration | None = None
    startup_task: asyncio.Task[WorldGeneration] | None = None
    reload_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    publish_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    applied_token: VersionToken | None = None
    last_failed_token: VersionToken | None = None
    last_error: str | None = None
    fail_streak: int = 0
    next_retry_at: float = 0.0
    last_known_revision: str | None = None
    last_known_tier_continuity: str | None = None
    spawn_count: int = 0

    @property
    def status(self) -> str:
        if self.active is not None and self.active.is_usable:
            if self.last_failed_token is not None and self.last_failed_token != self.applied_token:
                return "degraded"
            return "running"
        if self.startup_task is not None and not self.startup_task.done():
            return "starting"
        if self.last_error is not None:
            return "failed"
        return "stopped"


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()


class HubManager:
    """管理全部已批准世界的生命周期、代际切换、跨实例 epoch 与受控热重载。"""

    def __init__(
        self,
        *,
        config_path: Path,
        state_dir: Path,
        reload_policy: str = "registered",
        retry_base_sec: float = 5.0,
        retry_max_sec: float = 60.0,
        reaper_interval_sec: float = 15.0,
    ) -> None:
        if reload_policy not in ("registered", "local-only"):
            raise ValueError("reload_policy 必须是 'registered' 或 'local-only'")
        self.config_path = config_path.expanduser().resolve()
        self.state_dir = state_dir.expanduser().resolve()
        self.state_db = state_db_path(self.state_dir)
        self.tier_db = tier_db_path(self.state_dir)
        self.log_dir = self.state_dir / "logs"
        self.reload_policy = reload_policy
        self._retry_base_sec = float(retry_base_sec)
        self._retry_max_sec = float(retry_max_sec)
        self._reaper_interval_sec = float(reaper_interval_sec)

        self._approved: HubConfig = HubConfig()
        self._approved_revision: int = 0
        self._approved_hash: str | None = None
        self._slots: dict[str, WorldSlot] = {}
        self._gen_seq: int = 0
        self._cold_start_sem: asyncio.Semaphore = asyncio.Semaphore(2)
        self._drain_tasks: set[asyncio.Task[None]] = set()
        self._reaper_task: asyncio.Task[None] | None = None
        self._closed: bool = False
        self._state_conn: Any = None
        self._draft_cache_key: tuple[int, int, str | None] | None = None
        self._draft_cache_val: registry.DraftCheckResult | None = None

        self._bootstrap_state()

    def _bootstrap_state(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        state.init_state_db(self.state_db)
        self._state_conn = state.open_reader_connection(self.state_db)
        approved = state.load_approved_config_from_conn(self._state_conn)
        if approved is not None:
            self._approved = approved.config
            self._approved_revision = approved.revision
            self._approved_hash = approved.config_hash
            self._cold_start_sem = asyncio.Semaphore(self._approved.defaults.max_parallel_cold_starts)
            for wid in self._approved.worlds:
                self._slots[wid] = WorldSlot(world_id=wid)
            if any(w.enabled and w.tier_store == "persistent" for w in self._approved.worlds.values()):
                # 普通 serve 绝不自动创建或恢复缺失或损坏的持久化预算库
                try:
                    state.verify_existing_tier_db(self.tier_db)
                    if not state.is_tier_store_initialized(self.state_db):
                        state.mark_tier_store_initialized(self.state_db)
                    try:
                        core_tier_store.purge_expired_global(self.tier_db, batch_limit=256)
                    except core_tier_store.TierStoreError:
                        pass
                except HubError:
                    pass

    @property
    def approved_config(self) -> HubConfig:
        return self._approved

    @property
    def approved_revision(self) -> int:
        return self._approved_revision

    def start_background_tasks(self) -> None:
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._idle_reaper_loop(), name="atlas-hub-idle-reaper")

    def _schedule_drain(self, gen: WorldGeneration) -> None:
        task = asyncio.create_task(gen.drain_and_close(), name=f"atlas-hub-drain-{gen.world_cfg.world_id}-{gen.generation}")
        self._drain_tasks.add(task)
        task.add_done_callback(self._drain_tasks.discard)

    def _on_gen_unhealthy(self, gen: WorldGeneration) -> None:
        slot = self._slots.get(gen.world_cfg.world_id)
        if slot is not None and slot.active is gen:
            slot.active = None

    def _desired_token(self, world_id: str, epochs: dict[str, int]) -> VersionToken:
        return (
            self._approved_revision,
            int(epochs.get(state.GLOBAL_EPOCH_SCOPE, 0)),
            int(epochs.get(world_id, 0)),
        )

    def _inspect_draft_cached(self) -> registry.DraftCheckResult:
        try:
            st = self.config_path.stat()
            cache_key: tuple[int, int, str | None] = (st.st_mtime_ns, st.st_size, self._approved_hash)
        except OSError:
            cache_key = (-1, -1, self._approved_hash)
        if self._draft_cache_key == cache_key and self._draft_cache_val is not None:
            return self._draft_cache_val
        res = registry.inspect_draft_file(
            self.config_path,
            self._approved if self._approved_revision > 0 else None,
        )
        self._draft_cache_key = cache_key
        self._draft_cache_val = res
        return res

    def _refresh_approved_snapshot_only(self) -> tuple[registry.RegistryDiff | None, dict[str, int]]:
        """热路径单次常驻连接查询版本号与 epochs；仅在版本号变动时解析快照，控制库损坏时保留最后有效快照（H31）。"""
        old_cfg = self._approved
        diff: registry.RegistryDiff | None = None
        latest_rev = self._approved_revision
        epochs: dict[str, int] = {}
        try:
            if self._state_conn is None:
                self._state_conn = state.open_reader_connection(self.state_db)
            latest_rev, epochs = state.read_revision_and_epochs(self._state_conn)
        except HubError:
            latest_rev = self._approved_revision
            epochs = {}

        latest: state.ApprovedRegistryState | None = None
        if latest_rev != self._approved_revision:
            try:
                latest = state.load_approved_config_from_conn(self._state_conn)
            except HubError:
                latest = None

        if latest is not None and latest.revision != self._approved_revision:
            diff = registry.diff_configs(old_cfg, latest.config)
            self._approved = latest.config
            self._approved_revision = latest.revision
            self._approved_hash = latest.config_hash
            self._draft_cache_key = None
            if (
                latest.config.defaults.max_parallel_cold_starts
                != old_cfg.defaults.max_parallel_cold_starts
            ):
                self._cold_start_sem = asyncio.Semaphore(
                    self._approved.defaults.max_parallel_cold_starts
                )

            for wid in self._approved.worlds:
                if wid not in self._slots:
                    self._slots[wid] = WorldSlot(world_id=wid)

            # 立即摘除已删除或已禁用的世界，绝不再接收新请求（P10 / H19）
            for wid in list(self._slots.keys()):
                wcfg = self._approved.worlds.get(wid)
                if wcfg is None or not wcfg.enabled:
                    slot = self._slots[wid]
                    old = slot.active
                    slot.active = None
                    slot.applied_token = None
                    if old is not None:
                        self._schedule_drain(old)
                    if wcfg is None:
                        self._slots.pop(wid, None)

        return diff, epochs

    def _evict_lru_idle_if_needed(self, *, exclude_world: str) -> None:
        """若活跃驻留世界数达到上限，回收最久未用的空闲世界（inflight==0，不中断在途请求）。"""
        cap = self._approved.defaults.max_resident_worlds
        running = [
            slot
            for wid, slot in self._slots.items()
            if wid != exclude_world and slot.active is not None and slot.active.is_usable
        ]
        if len(running) < cap:
            return
        candidates = [s for s in running if s.active is not None and s.active.inflight == 0 and not s.reload_lock.locked()]
        candidates.sort(key=lambda s: s.active.last_used if s.active is not None else 0.0)
        to_evict = len(running) - cap + 1
        for slot in candidates[:to_evict]:
            old = slot.active
            slot.active = None
            if old is not None:
                self._schedule_drain(old)

    async def _spawn_generation(
        self,
        world_cfg: WorldConfig,
        *,
        target_token: VersionToken,
    ) -> WorldGeneration:
        if self._closed:
            raise HubError("HUB_SHUTTING_DOWN", "Atlas Hub 正在关闭", world=world_cfg.world_id, retryable=False)
        if world_cfg.tier_store == "persistent":
            # 启动持久化世界前按非创建模式验证预算库，严禁隐式重建空库
            state.verify_existing_tier_db(self.tier_db)
        async with self._cold_start_sem:
            if self._closed:
                raise HubError("HUB_SHUTTING_DOWN", "Atlas Hub 正在关闭", world=world_cfg.world_id, retryable=False)
            self._gen_seq += 1
            gen_id = self._gen_seq
            defaults = self._approved.defaults
            gen = WorldGeneration(
                generation=gen_id,
                hub_id=self._approved.hub_id,
                world_cfg=world_cfg,
                state_dir=self.state_dir,
                log_dir=self.log_dir,
                target_registry_revision=target_token[0],
                target_epoch=target_token[1] + target_token[2],
                max_queue=defaults.max_world_queue,
                startup_timeout_sec=float(world_cfg.startup_timeout_sec or defaults.startup_timeout_sec),
                default_call_timeout_sec=float(world_cfg.call_timeout_sec or defaults.call_timeout_sec),
                long_call_timeout_sec=float(world_cfg.long_call_timeout_sec or defaults.long_call_timeout_sec),
                drain_timeout_sec=float(defaults.drain_timeout_sec),
                stderr_max_bytes=defaults.stderr_max_bytes,
                on_unhealthy=self._on_gen_unhealthy,
            )
            slot = self._slots.get(world_cfg.world_id)
            if slot is not None:
                slot.spawn_count += 1
            try:
                await gen.wait_ready()
            except BaseException:
                await gen.drain_and_close(timeout_sec=1.0)
                raise
            return gen

    async def _publish_candidate(
        self,
        *,
        world_id: str,
        slot: WorldSlot,
        wcfg: WorldConfig,
        target_token: VersionToken,
        cand: WorldGeneration,
        force: bool = False,
    ) -> tuple[str, WorldGeneration | None]:
        """冷启动、热重载与自动恢复共用的单一原子代际发布入口。"""
        to_close: WorldGeneration | None = None
        to_drain_old: WorldGeneration | None = None
        outcome: tuple[str, WorldGeneration | None]

        async with slot.publish_lock:
            if self._closed:
                to_close = cand
                outcome = ("rejected_closed", None)
            else:
                self._refresh_approved_snapshot_only()
                cur_slot = self._slots.get(world_id)
                cur_wcfg = self._approved.worlds.get(world_id)
                if cur_slot is not slot or cur_wcfg is None or not cur_wcfg.enabled:
                    to_close = cand
                    outcome = ("rejected_disabled", None)
                elif (
                    target_token[0] != self._approved_revision
                    or cur_wcfg.runtime_fingerprint() != wcfg.runtime_fingerprint()
                ):
                    to_close = cand
                    if (
                        slot.active is not None
                        and slot.active.is_usable
                        and slot.applied_token is not None
                        and slot.applied_token > target_token
                    ):
                        outcome = ("superseded_active", slot.active)
                    else:
                        outcome = ("superseded_retry", None)
                elif slot.applied_token is not None and target_token < slot.applied_token:
                    to_close = cand
                    if slot.active is not None and slot.active.is_usable:
                        outcome = ("superseded_active", slot.active)
                    else:
                        outcome = ("superseded_retry", None)
                elif (
                    not force
                    and slot.active is not None
                    and slot.active.is_usable
                    and slot.applied_token == target_token
                ):
                    to_close = cand
                    outcome = ("superseded_active", slot.active)
                elif not cand.is_usable:
                    to_close = cand
                    outcome = ("superseded_retry", None)
                else:
                    to_drain_old = slot.active if slot.active is not cand else None
                    slot.active = cand
                    slot.applied_token = target_token
                    if cand.snapshot is not None:
                        slot.last_known_revision = cand.snapshot.data_revision
                        slot.last_known_tier_continuity = cand.snapshot.tier_continuity
                    if slot.last_failed_token is None or target_token >= slot.last_failed_token:
                        slot.last_failed_token = None
                        slot.last_error = None
                        slot.fail_streak = 0
                        slot.next_retry_at = 0.0
                    outcome = ("published", cand)

        if to_drain_old is not None:
            self._schedule_drain(to_drain_old)
        if to_close is not None:
            await to_close.drain_and_close(timeout_sec=2.0)
        return outcome

    async def _apply_world_reload(
        self,
        world_id: str,
        *,
        target_token: VersionToken,
        warm: bool,
        force: bool = False,
    ) -> tuple[bool, str | None]:
        """对单个世界执行蓝绿代际切换；候选失败时保留原可用代继续服务，且通过单一发布入口防旧代回写。"""
        slot = self._slots.get(world_id)
        wcfg = self._approved.worlds.get(world_id)
        if slot is None or wcfg is None or not wcfg.enabled:
            return False, "WORLD_DISABLED"

        async with slot.reload_lock:
            cur_slot = self._slots.get(world_id)
            cur_wcfg = self._approved.worlds.get(world_id)
            if cur_slot is not slot or cur_wcfg is None or not cur_wcfg.enabled:
                return False, "WORLD_DISABLED"
            # 并发请求可能已把本世界切到目标或更高版本
            if (
                not force
                and slot.active is not None
                and slot.active.is_usable
                and slot.applied_token is not None
                and slot.applied_token >= target_token
            ):
                return True, None
            if slot.active is None and not warm:
                async with slot.publish_lock:
                    if slot.active is None and (slot.applied_token is None or target_token > slot.applied_token):
                        slot.applied_token = target_token
                        if slot.last_failed_token is None or target_token >= slot.last_failed_token:
                            slot.last_failed_token = None
                            slot.last_error = None
                            slot.fail_streak = 0
                return True, None

            try:
                cand = await self._spawn_generation(cur_wcfg, target_token=target_token)
            except BaseException as exc:
                err_code = exc.error_code if isinstance(exc, HubError) else type(exc).__name__
                async with slot.publish_lock:
                    if slot.applied_token is None or target_token > slot.applied_token:
                        slot.fail_streak += 1
                        backoff = min(self._retry_base_sec * (2 ** (slot.fail_streak - 1)), self._retry_max_sec)
                        slot.last_failed_token = target_token
                        slot.next_retry_at = time.monotonic() + backoff
                        slot.last_error = err_code
                return False, err_code

            outcome_kind, _ = await self._publish_candidate(
                world_id=world_id,
                slot=slot,
                wcfg=cur_wcfg,
                target_token=target_token,
                cand=cand,
                force=force,
            )
            if outcome_kind in ("published", "superseded_active"):
                return True, None
            if outcome_kind == "rejected_disabled":
                return False, "WORLD_DISABLED"
            if outcome_kind == "rejected_closed":
                return False, "HUB_SHUTTING_DOWN"
            return False, "GENERATION_SUPERSEDED"

    async def ensure_world_ready(self, world_id: str) -> WorldGeneration:
        """确保目标世界处于可用且与最新批准 epoch 同步的代际（含单飞受盾冷启动、原子发布与失败自愈追平）。"""
        if self._closed:
            raise HubError("HUB_SHUTTING_DOWN", "Atlas Hub 正在关闭", world=world_id, retryable=False)
        _, epochs = self._refresh_approved_snapshot_only()
        wcfg = self._approved.worlds.get(world_id)
        if wcfg is None or not wcfg.enabled:
            raise HubError("WORLD_NOT_FOUND", f"未找到已启用世界: {world_id}", world=world_id)

        slot = self._slots[world_id]
        target_token = self._desired_token(world_id, epochs)

        # 已在运行但存在更新的 epoch：尝试蓝绿切换（若处于退避窗口则暂继续服务旧代，到点自动追平 H40）
        if slot.active is not None and slot.active.is_usable:
            if slot.applied_token is None or slot.applied_token < target_token:
                now = time.monotonic()
                if slot.last_failed_token != target_token or now >= slot.next_retry_at:
                    await self._apply_world_reload(world_id, target_token=target_token, warm=True)
            if slot.active is not None and slot.active.is_usable:
                return slot.active

        # 冷启动退避门禁：同一 target_token 连续启动失败时在退避窗口内快速拒绝，防止风暴重拉子进程
        if slot.startup_task is None or slot.startup_task.done():
            now = time.monotonic()
            if (
                slot.fail_streak > 0
                and slot.last_failed_token == target_token
                and now < slot.next_retry_at
            ):
                rem = max(0.1, round(slot.next_retry_at - now, 2))
                raise HubError(
                    "STARTUP_BACKOFF",
                    f"世界 {world_id} 冷启动处于失败退避窗口，请在约 {rem}s 后重试（或更新配置/执行 reload）",
                    world=world_id,
                    retryable=True,
                    retry_safe=True,
                    extra={"retry_after_sec": rem, "last_error": slot.last_error},
                )

        # 冷启动单飞：32 并发请求只产生 1 个启动任务，且单个等待者取消不会打断共享启动（H25 / H49）
        if slot.startup_task is None or slot.startup_task.done():
            async def _cold_start() -> WorldGeneration:
                for _attempt in range(2):
                    _, latest_epochs = self._refresh_approved_snapshot_only()
                    cur_slot = self._slots.get(world_id)
                    cur_wcfg = self._approved.worlds.get(world_id)
                    if self._closed:
                        raise HubError("HUB_SHUTTING_DOWN", "Atlas Hub 正在关闭", world=world_id, retryable=False)
                    if cur_slot is not slot or cur_wcfg is None or not cur_wcfg.enabled:
                        raise HubError("WORLD_NOT_FOUND", f"未找到已启用世界: {world_id}", world=world_id)
                    cur_token = self._desired_token(world_id, latest_epochs)
                    if (
                        slot.active is not None
                        and slot.active.is_usable
                        and (slot.applied_token is None or slot.applied_token >= cur_token)
                    ):
                        return slot.active

                    self._evict_lru_idle_if_needed(exclude_world=world_id)
                    try:
                        gen = await self._spawn_generation(cur_wcfg, target_token=cur_token)
                    except BaseException as exc:
                        async with slot.publish_lock:
                            if slot.applied_token is None or cur_token > slot.applied_token:
                                slot.fail_streak += 1
                                slot.last_failed_token = cur_token
                                slot.last_error = exc.error_code if isinstance(exc, HubError) else type(exc).__name__
                                backoff = min(self._retry_base_sec * (2 ** (slot.fail_streak - 1)), self._retry_max_sec)
                                slot.next_retry_at = time.monotonic() + backoff
                        raise

                    outcome_kind, published = await self._publish_candidate(
                        world_id=world_id,
                        slot=slot,
                        wcfg=cur_wcfg,
                        target_token=cur_token,
                        cand=gen,
                        force=False,
                    )
                    if outcome_kind in ("published", "superseded_active") and published is not None:
                        return published
                    if outcome_kind == "rejected_closed":
                        raise HubError("HUB_SHUTTING_DOWN", "Atlas Hub 正在关闭", world=world_id, retryable=False)
                    if outcome_kind == "rejected_disabled":
                        raise HubError("WORLD_NOT_FOUND", f"世界 {world_id} 已被禁用或移除", world=world_id)
                raise HubError(
                    "GENERATION_SUPERSEDED",
                    f"世界 {world_id} 冷启动期间配置或纪元连续变化，请重试",
                    world=world_id,
                    retryable=True,
                    retry_safe=True,
                )

            task = asyncio.create_task(_cold_start(), name=f"atlas-hub-coldstart-{world_id}")
            task.add_done_callback(_consume_task_exception)
            slot.startup_task = task

        return await asyncio.shield(slot.startup_task)

    def list_worlds_view(self) -> dict[str, Any]:
        """只读列出所有已批准世界（不启动任何未加载世界 H05，不返回 command/env/contract_id）。"""
        _, epochs = self._refresh_approved_snapshot_only()
        draft = self._inspect_draft_cached()

        items: list[dict[str, Any]] = []
        for wid in sorted(self._approved.worlds.keys()):
            wcfg = self._approved.worlds[wid]
            slot = self._slots.get(wid)
            desired = self._desired_token(wid, epochs)
            gen = slot.active if slot is not None else None
            snap = gen.snapshot if (gen is not None and gen.is_usable) else None
            entry: dict[str, Any] = {
                "world": wid,
                "title": wcfg.title,
                "universe_id": wcfg.universe_id,
                "work_id": wcfg.work_id,
                "description": wcfg.description,
                "enabled": wcfg.enabled,
                "status": "disabled" if not wcfg.enabled else (slot.status if slot else "stopped"),
                "generation": gen.generation if (gen and gen.is_usable) else None,
                "data_revision": snap.data_revision if snap else (slot.last_known_revision if slot else None),
                "tier_continuity": snap.tier_continuity if snap else (slot.last_known_tier_continuity if slot else None),
            }
            if slot is not None and slot.status == "degraded":
                entry["desired_epoch"] = desired[1] + desired[2]
                entry["applied_epoch"] = (slot.applied_token[1] + slot.applied_token[2]) if slot.applied_token else 0
                entry["serving_previous_generation"] = True
                entry["last_error"] = slot.last_error
            items.append(entry)

        out: dict[str, Any] = {
            "hub_id": self._approved.hub_id,
            "approved_registry_revision": self._approved_revision,
            "reload_policy": self.reload_policy,
            "world_count": len(items),
            "worlds": items,
        }
        if any(w.enabled and w.tier_store == "persistent" for w in self._approved.worlds.values()):
            try:
                if not self.tier_db.is_file() or self.tier_db.stat().st_size == 0:
                    out["tier_store_error"] = "TIER_STORE_MISSING"
            except OSError:
                out["tier_store_error"] = "TIER_STORE_ERROR"
        if draft.has_unapproved_changes:
            out["pending_unapproved_config"] = True
            if draft.parse_error:
                out["draft_config_error"] = draft.parse_error
            elif draft.unapproved_worlds:
                out["unapproved_worlds"] = list(draft.unapproved_worlds)
            out["apply_hint"] = "检测到 hub.json 存在未批准变更，请在本地终端运行 `atlas-hub apply` 发布。"
        return out

    async def describe_world(self, world_id: str) -> WorldContractSnapshot:
        gen = await self.ensure_world_ready(world_id)
        if gen.snapshot is None:
            raise HubError("STARTUP_FAILED", "世界尚未完成初始化契约握手", world=world_id)
        return gen.snapshot

    async def call_world_tool(
        self,
        *,
        world_id: str,
        contract_id: str | None,
        tool: str,
        arguments: dict[str, Any],
        expected_data_revision: str | None = None,
    ) -> tuple[CallToolResult, WorldContractSnapshot]:
        """校验世界契约握手与可选数据版本锁，并原样透传下游 CallToolResult。"""
        if not contract_id or not isinstance(contract_id, str) or not contract_id.strip():
            raise HubError(
                "WORLD_DESCRIPTION_REQUIRED",
                f"首次调用世界 {world_id} 前必须先执行 atlas_describe_world 获取研究纪律与 contract_id。",
                world=world_id,
                retryable=True,
                next_tool="atlas_describe_world",
            )

        for attempt in range(2):
            gen = await self.ensure_world_ready(world_id)
            snap = gen.snapshot
            assert snap is not None

            if contract_id != snap.contract_id:
                # H38: 绝不回传可直接复用的新 contract_id
                raise HubError(
                    "WORLD_CONTRACT_CHANGED",
                    f"世界 {world_id} 的研究纪律或工具契约已变化，请重新调用 atlas_describe_world。",
                    world=world_id,
                    retryable=True,
                    next_tool="atlas_describe_world",
                )

            if expected_data_revision is not None:
                actual_rev = snap.data_revision
                if actual_rev is None or expected_data_revision != actual_rev:
                    raise HubError(
                        "WORLD_DATA_REVISION_CHANGED",
                        f"世界 {world_id} 已加载语料版本不匹配（期望 {expected_data_revision}，实际 {actual_rev or 'null'}）。",
                        world=world_id,
                        retryable=False,
                        extra={
                            "expected_data_revision": expected_data_revision,
                            "actual_data_revision": actual_rev,
                        },
                    )

            effective_tool = tool
            if snap.get_tool(effective_tool) is None:
                # Hub 外层短期工具名兼容转换（仅当原名未声明且对应标准/旧名唯一存在时生效）
                _tool_compat_map = {
                    "get_character_dossier": "get_entity_dossier",
                    "get_character_coverage": "get_entity_coverage",
                    "get_character_assets": "get_entity_assets",
                    "get_entity_dossier": "get_character_dossier",
                    "get_entity_coverage": "get_character_coverage",
                    "get_entity_assets": "get_character_assets",
                }
                mapped = _tool_compat_map.get(effective_tool)
                if mapped and snap.get_tool(mapped) is not None:
                    effective_tool = mapped
                else:
                    raise HubError(
                        "UNKNOWN_TOOL",
                        f"世界 {world_id} 未声明工具 {tool!r}",
                        world=world_id,
                        retryable=False,
                        extra={"allowed_tools": list(snap.tool_names())},
                    )

            try:
                result = await gen.call_tool(effective_tool, arguments)
                return result, snap
            except HubError as exc:
                # 仅在确定未派发至下游（REJECTED_BEFORE_DISPATCH）时安全重路由一次
                if exc.error_code == "REJECTED_BEFORE_DISPATCH" and exc.retry_safe is True and attempt == 0:
                    continue
                raise

        raise HubError("DOWNSTREAM_OUTCOME_UNKNOWN", "下游路由失败", world=world_id, retryable=False, retry_safe=False)

    async def get_world_research_guide(
        self,
        *,
        world_id: str,
        question: str,
        tier: str | None = None,
    ) -> tuple[str, GetPromptResult]:
        gen = await self.ensure_world_ready(world_id)
        snap = gen.snapshot
        assert snap is not None
        prompt_name, mapped_args = adapt_prompt_arguments(snap, question=question, tier=tier)
        res = await gen.get_prompt(prompt_name, mapped_args)
        return format_hub_prompt_preamble(world_id), res

    async def reload_worlds(
        self,
        *,
        world: str | None = None,
        mode: str = "restart",
        warm: bool = False,
        source: str = "mcp",
    ) -> dict[str, Any]:
        """执行已批准世界的代际热重载并同步跨实例 epoch；未批准磁盘配置变更一律拒绝自动执行（H43）。"""
        if source == "mcp" and self.reload_policy == "local-only":
            raise HubError(
                "RELOAD_POLICY_DENIED",
                "当前 Hub 启动策略为 local-only，请通过本地 CLI `atlas-hub reload` 执行重载。",
                world=world,
                retryable=False,
            )

        if mode not in ("restart", "changed"):
            raise HubError("INVALID_ARGUMENT", "mode 必须是 'restart' 或 'changed'", world=world)

        diff, _ = self._refresh_approved_snapshot_only()
        draft = registry.inspect_draft_file(self.config_path, self._approved if self._approved_revision > 0 else None)

        if world is not None:
            if world not in self._approved.worlds:
                if world in draft.unapproved_worlds:
                    raise HubError(
                        "UNAPPROVED_CONFIG_CHANGE",
                        f"世界 {world} 尚未经本地 CLI `atlas-hub apply` 批准，拒绝执行未授权配置。",
                        world=world,
                        retryable=False,
                    )
                raise HubError("WORLD_NOT_FOUND", f"未找到已批准世界: {world}", world=world)
            if not self._approved.worlds[world].enabled:
                raise HubError("WORLD_DISABLED", f"世界 {world} 当前已禁用", world=world)

        # 递增跨实例 epoch（重启类操作通知其他已打开的 Hub 进程下跳同步）
        if mode == "restart":
            scope = world if world is not None else state.GLOBAL_EPOCH_SCOPE
            state.bump_reload_epoch(self.state_db, scope)
        epochs = state.read_reload_epochs(self.state_db)

        added = list(diff.added) if diff else []
        removed = list(diff.removed) if diff else []
        restarted: list[str] = []
        unchanged: list[str] = []
        failed: list[dict[str, Any]] = []

        if world is not None:
            candidate_worlds = [world]
        else:
            candidate_worlds = sorted(
                wid for wid, wcfg in self._approved.worlds.items() if wcfg.enabled
            )

        for wid in candidate_worlds:
            slot = self._slots[wid]
            target_token = self._desired_token(wid, epochs)
            is_running = slot.active is not None and slot.active.is_usable
            config_changed = diff is not None and (wid in diff.changed or wid in diff.enabled)

            force_switch = False
            if mode == "changed":
                snap_changed = False
                wcfg_cur = self._approved.worlds[wid]
                if is_running and wcfg_cur.snapshot_pointer is not None and slot.active and slot.active.snapshot:
                    try:
                        _, ptr_rev, ptr_dir = resolve_world_launch_spec(wcfg_cur)
                        cur_snap = slot.active.snapshot
                        if (ptr_rev and ptr_rev != cur_snap.snapshot_pointer_revision) or (
                            ptr_dir and ptr_dir != cur_snap.snapshot_dir
                        ):
                            snap_changed = True
                    except HubError:
                        snap_changed = True
                should_switch = is_running and (
                    slot.applied_token != target_token or config_changed or snap_changed
                )
                if not should_switch and not warm:
                    unchanged.append(wid)
                    continue
                if snap_changed:
                    # 不可变快照指针变动时同步递增该世界 epoch，确保其他 Hub 实例下跳同步
                    state.bump_reload_epoch(self.state_db, wid)
                    epochs = state.read_reload_epochs(self.state_db)
                    target_token = self._desired_token(wid, epochs)
                    force_switch = True
            else:
                if not is_running and not warm:
                    async with slot.publish_lock:
                        if slot.active is None and (slot.applied_token is None or target_token > slot.applied_token):
                            slot.applied_token = target_token
                    unchanged.append(wid)
                    continue

            ok, err_code = await self._apply_world_reload(
                wid,
                target_token=target_token,
                warm=warm or is_running,
                force=force_switch,
            )
            if ok:
                restarted.append(wid)
            else:
                failed.append(
                    {
                        "world": wid,
                        "error": err_code or "STARTUP_FAILED",
                        "previous_generation_retained": slot.active is not None and slot.active.is_usable,
                    }
                )

        if failed and (restarted or unchanged or added or removed):
            status = "partial_success"
        elif failed:
            status = "failed"
        else:
            status = "ok"

        out: dict[str, Any] = {
            "status": status,
            "mode": mode,
            "approved_registry_revision": self._approved_revision,
            "added": added,
            "removed": removed,
            "restarted": restarted,
            "unchanged": unchanged,
            "failed": failed,
        }
        if draft.has_unapproved_changes:
            out["unapproved_config_ignored"] = True
            if draft.parse_error:
                out["draft_config_error"] = draft.parse_error
            elif draft.unapproved_worlds:
                out["unapproved_worlds"] = list(draft.unapproved_worlds)
            out["apply_hint"] = "磁盘 hub.json 存在未批准变更（如新增世界或修改命令），已忽略；请运行 `atlas-hub apply` 批准。"
        return out

    async def _idle_reaper_loop(self) -> None:
        while not self._closed:
            await asyncio.sleep(self._reaper_interval_sec)
            now = time.monotonic()
            defaults = self._approved.defaults
            for wid, slot in list(self._slots.items()):
                gen = slot.active
                wcfg = self._approved.worlds.get(wid)
                if gen is None or not gen.is_usable or wcfg is None:
                    continue
                if gen.inflight > 0 or slot.reload_lock.locked():
                    continue
                ttl = float(wcfg.idle_ttl_sec or defaults.idle_ttl_sec)
                if (now - gen.last_used) >= ttl:
                    slot.active = None
                    self._schedule_drain(gen)

    async def shutdown(self) -> None:
        """优雅关闭全部子进程、排空任务与后台回收器（P09）。"""
        self._closed = True
        if self._reaper_task is not None and not self._reaper_task.done():
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except BaseException:
                pass
        startup_tasks: list[asyncio.Task[Any]] = []
        closers = []
        for slot in list(self._slots.values()):
            if slot.startup_task is not None and not slot.startup_task.done():
                slot.startup_task.cancel()
                startup_tasks.append(slot.startup_task)
            gen = slot.active
            slot.active = None
            if gen is not None:
                closers.append(gen.drain_and_close(timeout_sec=3.0))
        if startup_tasks:
            await asyncio.gather(*startup_tasks, return_exceptions=True)
        if closers:
            await asyncio.gather(*closers, return_exceptions=True)
        if self._drain_tasks:
            await asyncio.gather(*list(self._drain_tasks), return_exceptions=True)
        if self._state_conn is not None:
            try:
                self._state_conn.close()
            except Exception:
                pass
            self._state_conn = None
