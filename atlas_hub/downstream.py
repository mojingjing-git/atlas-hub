"""下游子进程代际拥有者（WorldGeneration）：单一 owner task、有界队列、QUEUED/DISPATCHED 隔离与无损透传。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, GetPromptResult

from .config import WorldConfig, build_child_env, resolve_world_launch_spec
from .contracts import (
    WorldContractSnapshot,
    build_contract_snapshot,
    validate_persistent_capabilities,
)
from .errors import HubError


def _extract_hub_error(exc: BaseException) -> HubError | None:
    """从单异常或 anyio TaskGroup 包装的异常组中提取原始 HubError（兼容 Python 3.10+）。"""
    if isinstance(exc, HubError):
        return exc
    sub_excs = getattr(exc, "exceptions", None)
    if isinstance(sub_excs, tuple):
        for sub in sub_excs:
            if isinstance(sub, BaseException):
                found = _extract_hub_error(sub)
                if found is not None:
                    return found
    return None


@dataclass
class _ToolJob:
    kind: str  # "call_tool" | "get_prompt"
    name: str
    arguments: dict[str, Any]
    timeout_sec: float
    fut: asyncio.Future[Any]
    dispatched: bool = False


class WorldGeneration:
    """由单一长期存活 asyncio owner task 持有并关闭 stdio_client + ClientSession 的子进程代际。"""

    def __init__(
        self,
        *,
        generation: int,
        hub_id: str,
        world_cfg: WorldConfig,
        state_dir: Path,
        log_dir: Path,
        target_registry_revision: int,
        target_epoch: int,
        max_queue: int,
        startup_timeout_sec: float,
        default_call_timeout_sec: float,
        long_call_timeout_sec: float,
        drain_timeout_sec: float,
        stderr_max_bytes: int = 1_048_576,
        on_unhealthy: Callable[[WorldGeneration], None] | None = None,
    ) -> None:
        self.generation = generation
        self.hub_id = hub_id
        self.world_cfg = world_cfg
        self.state_dir = state_dir
        self.target_registry_revision = target_registry_revision
        self.target_epoch = target_epoch
        self._max_queue = max_queue
        self._startup_timeout_sec = startup_timeout_sec
        self._default_call_timeout_sec = default_call_timeout_sec
        self._long_call_timeout_sec = long_call_timeout_sec
        self._drain_timeout_sec = drain_timeout_sec
        self._stderr_max_bytes = max(4096, int(stderr_max_bytes))
        self._on_unhealthy = on_unhealthy

        self.stderr_path = log_dir / f"{world_cfg.world_id}_gen{generation}.stderr.log"
        self._queue: asyncio.Queue[_ToolJob | None] = asyncio.Queue(maxsize=max_queue)
        self._ready_fut: asyncio.Future[WorldContractSnapshot] = asyncio.get_running_loop().create_future()

        self._accepting: bool = False
        self.draining: bool = False
        self.closed: bool = False
        self.failed: bool = False
        self.inflight: int = 0
        self.last_used: float = time.monotonic()
        self.snapshot: WorldContractSnapshot | None = None

        self._task: asyncio.Task[None] = asyncio.create_task(
            self._owner_loop(),
            name=f"atlas-hub-gen-{world_cfg.world_id}-{generation}",
        )

    @property
    def is_usable(self) -> bool:
        return self._accepting and not self.draining and not self.closed and not self.failed

    def _mark_unhealthy_sync(self) -> None:
        """严格按退出前序停收、标记 draining/failed，再通知 Slot 摘除失效代。"""
        was_active = self._accepting or not self.draining
        self._accepting = False
        self.draining = True
        self.failed = True
        if was_active and self._on_unhealthy is not None:
            try:
                self._on_unhealthy(self)
            except Exception:
                pass

    def _fail_queued_waiters(self) -> None:
        """将队列中尚未派发至下游的等待者全部以 REJECTED_BEFORE_DISPATCH 立即结单（H42）。"""
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item is None:
                continue
            if not item.fut.done():
                item.fut.set_exception(
                    HubError(
                        "REJECTED_BEFORE_DISPATCH",
                        "下游世界进程在请求派发前已进入排空或退出状态",
                        world=self.world_cfg.world_id,
                        retryable=True,
                        retry_safe=True,
                    )
                )

    def _finalize_stderr_log(self) -> None:
        """正常退出时清理临时日志；失败或崩溃退出时按 stderr_max_bytes 截断并保留最近 5 份诊断现场。"""
        if not self.stderr_path.exists():
            return
        if not self.failed:
            try:
                self.stderr_path.unlink()
            except OSError:
                pass
            return
        try:
            size = self.stderr_path.stat().st_size
            if size == 0:
                self.stderr_path.unlink(missing_ok=True)
                return
            if size > self._stderr_max_bytes:
                with self.stderr_path.open("rb") as fh:
                    fh.seek(size - self._stderr_max_bytes)
                    tail = fh.read(self._stderr_max_bytes)
                self.stderr_path.write_bytes(tail)
            # 按世界保留最近 5 份失败日志，避免长期积累占盘
            pattern = f"{self.world_cfg.world_id}_gen*.stderr.log"
            siblings = sorted(
                self.stderr_path.parent.glob(pattern),
                key=lambda p: (p.stat().st_mtime_ns, p.name),
                reverse=True,
            )
            for stale in siblings[5:]:
                stale.unlink(missing_ok=True)
        except OSError:
            pass

    async def _owner_loop(self) -> None:
        self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
        errlog = self.stderr_path.open("w+", encoding="utf-8", errors="replace")
        try:
            resolved_args, snap_ptr_rev, snap_dir = resolve_world_launch_spec(self.world_cfg)
            child_env = build_child_env(
                self.hub_id,
                self.world_cfg,
                state_dir=self.state_dir,
            )
            params = StdioServerParameters(
                command=self.world_cfg.command,
                args=resolved_args,
                env=child_env,
                cwd=self.world_cfg.cwd,
            )
            async with stdio_client(params, errlog=errlog) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    init = await asyncio.wait_for(
                        session.initialize(),
                        timeout=self._startup_timeout_sec,
                    )
                    tools_res = await asyncio.wait_for(
                        session.list_tools(),
                        timeout=self._startup_timeout_sec,
                    )
                    raw_prompts: list[dict[str, Any]] = []
                    caps_dump = init.capabilities.model_dump(by_alias=True, exclude_none=True)
                    if caps_dump.get("prompts") is not None:
                        try:
                            prompts_res = await asyncio.wait_for(
                                session.list_prompts(),
                                timeout=self._startup_timeout_sec,
                            )
                            raw_prompts = [
                                p.model_dump(by_alias=True, exclude_none=True)
                                for p in prompts_res.prompts
                            ]
                        except Exception:
                            raw_prompts = []

                    raw_tools = [
                        t.model_dump(by_alias=True, exclude_none=True) for t in tools_res.tools
                    ]
                    snap = build_contract_snapshot(
                        world_cfg=self.world_cfg,
                        generation=self.generation,
                        server_name=init.server_info.name,
                        server_version=init.server_info.version,
                        instructions=init.instructions or "",
                        raw_tools=raw_tools,
                        raw_prompts=raw_prompts,
                        experimental_capabilities=caps_dump.get("experimental"),
                        snapshot_pointer_revision=snap_ptr_rev,
                        snapshot_dir=snap_dir,
                    )
                    # persistent 模式必须实证验证下游具备 SQLite 门禁能力，否则禁止进入 READY
                    try:
                        validate_persistent_capabilities(self.world_cfg, snap)
                    except HubError as cap_err:
                        self._mark_unhealthy_sync()
                        if not self._ready_fut.done():
                            self._ready_fut.set_exception(cap_err)
                        return
                    self.snapshot = snap
                    self._accepting = True
                    self.last_used = time.monotonic()
                    if not self._ready_fut.done():
                        self._ready_fut.set_result(snap)

                    while True:
                        job = await self._queue.get()
                        if job is None:
                            break
                        job.dispatched = True
                        self.last_used = time.monotonic()
                        try:
                            if job.kind == "call_tool":
                                res = await asyncio.wait_for(
                                    session.call_tool(job.name, job.arguments),
                                    timeout=job.timeout_sec,
                                )
                            else:
                                res = await asyncio.wait_for(
                                    session.get_prompt(job.name, job.arguments),
                                    timeout=job.timeout_sec,
                                )
                            self.last_used = time.monotonic()
                            if not job.fut.done():
                                job.fut.set_result(res)
                        except asyncio.TimeoutError:
                            # 先停收并摘除失效代，再唤醒当前 Future，最后清空等待队列
                            self._mark_unhealthy_sync()
                            if not job.fut.done():
                                job.fut.set_exception(
                                    HubError(
                                        "DOWNSTREAM_OUTCOME_UNKNOWN",
                                        "下游调用超时，无法确认是否已扣次或完成执行，禁止自动重试",
                                        world=self.world_cfg.world_id,
                                        retryable=False,
                                        retry_safe=False,
                                    )
                                )
                            self._fail_queued_waiters()
                            break
                        except BaseException as exc:
                            # 仅当 Prompt 参数级协议错误（INVALID_PARAMS=-32602）时不视为子进程死亡
                            from mcp.shared.exceptions import MCPError
                            from mcp.types import INVALID_PARAMS

                            if (
                                isinstance(exc, MCPError)
                                and job.kind == "get_prompt"
                                and getattr(getattr(exc, "error", None), "code", None) == INVALID_PARAMS
                            ):
                                if not job.fut.done():
                                    job.fut.set_exception(
                                        HubError(
                                            "DOWNSTREAM_PROMPT_ERROR",
                                            f"下游拒绝 Prompt 请求: {exc}",
                                            world=self.world_cfg.world_id,
                                            retryable=False,
                                            retry_safe=False,
                                        )
                                    )
                                continue

                            self._mark_unhealthy_sync()
                            if not job.fut.done():
                                job.fut.set_exception(
                                    HubError(
                                        "DOWNSTREAM_OUTCOME_UNKNOWN",
                                        f"下游进程在调用期间中断（{type(exc).__name__}），无法确认结果，禁止自动重试",
                                        world=self.world_cfg.world_id,
                                        retryable=False,
                                        retry_safe=False,
                                    )
                                )
                            self._fail_queued_waiters()
                            break
        except BaseException as exc:
            self._mark_unhealthy_sync()
            if not self._ready_fut.done():
                err = _extract_hub_error(exc) or HubError(
                    "STARTUP_FAILED",
                    f"世界启动失败: {type(exc).__name__}",
                    world=self.world_cfg.world_id,
                    retryable=True,
                    retry_safe=True,
                )
                self._ready_fut.set_exception(err)
        finally:
            self._accepting = False
            self.draining = True
            self.closed = True
            self._fail_queued_waiters()
            try:
                errlog.close()
            finally:
                self._finalize_stderr_log()

    async def wait_ready(self) -> WorldContractSnapshot:
        try:
            return await asyncio.wait_for(self._ready_fut, timeout=self._startup_timeout_sec + 2.0)
        except asyncio.TimeoutError as exc:
            await self.drain_and_close(timeout_sec=1.0)
            raise HubError(
                "STARTUP_TIMEOUT",
                "世界进程启动握手超时",
                world=self.world_cfg.world_id,
                retryable=True,
                retry_safe=True,
            ) from exc

    def _enqueue_atomic(self, job: _ToolJob) -> None:
        """原子检查准入状态并入队（单线程事件循环内无 await，杜绝状态检查与入队分裂）。"""
        if not self.is_usable:
            raise HubError(
                "REJECTED_BEFORE_DISPATCH",
                "当前世界进程代际已停止接收新请求",
                world=self.world_cfg.world_id,
                retryable=True,
                retry_safe=True,
            )
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull as exc:
            raise HubError(
                "WORLD_BUSY",
                "当前世界请求队列已满，请稍后重试",
                world=self.world_cfg.world_id,
                retryable=True,
                retry_safe=True,
            ) from exc

    async def call_tool(self, tool: str, arguments: dict[str, Any]) -> CallToolResult:
        timeout = (
            self._long_call_timeout_sec
            if tool in self.world_cfg.long_call_tools
            else self._default_call_timeout_sec
        )
        fut: asyncio.Future[CallToolResult] = asyncio.get_running_loop().create_future()
        job = _ToolJob(
            kind="call_tool",
            name=tool,
            arguments=arguments,
            timeout_sec=timeout,
            fut=fut,
        )
        self._enqueue_atomic(job)
        self.inflight += 1
        try:
            return await fut
        finally:
            self.inflight -= 1

    async def get_prompt(self, name: str, arguments: dict[str, str]) -> GetPromptResult:
        fut: asyncio.Future[GetPromptResult] = asyncio.get_running_loop().create_future()
        job = _ToolJob(
            kind="get_prompt",
            name=name,
            arguments=arguments,
            timeout_sec=self._default_call_timeout_sec,
            fut=fut,
        )
        self._enqueue_atomic(job)
        self.inflight += 1
        try:
            return await fut
        finally:
            self.inflight -= 1

    async def drain_and_close(self, timeout_sec: float | None = None) -> None:
        """停止接收新请求，立即退回未派发排队任务，等待在途调用排空后优雅关闭进程。"""
        self._accepting = False
        self.draining = True
        # 立即弹出队列中尚未派发给子进程的任务（REJECTED_BEFORE_DISPATCH），交由 Hub 透明重路由至新代
        self._fail_queued_waiters()
        limit = self._drain_timeout_sec if timeout_sec is None else timeout_sec
        deadline = time.monotonic() + limit
        while self.inflight > 0 and not self.closed and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        if not self.closed:
            try:
                self._queue.put_nowait(None)
            except asyncio.QueueFull:
                self._fail_queued_waiters()
                try:
                    self._queue.put_nowait(None)
                except asyncio.QueueFull:
                    pass
        try:
            await asyncio.wait_for(self._task, timeout=max(2.0, min(limit, 8.0)))
        except BaseException:
            self._task.cancel()
            try:
                await asyncio.wait_for(self._task, timeout=2.0)
            except BaseException:
                pass
