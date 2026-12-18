"""受控错误码、异常定义与输出脱敏。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atlas_core import contracts as core_contracts


class HubError(RuntimeError):
    """Atlas Hub 受控运行或配置错误（响应绝不暴露宿主绝对路径、命令行或环境变量）。"""

    def __init__(
        self,
        error_code: str,
        detail: str,
        *,
        world: str | None = None,
        retryable: bool = False,
        retry_safe: bool | None = None,
        next_tool: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.error_code = error_code
        self.detail = detail
        self.world = world
        self.retryable = retryable
        self.retry_safe = retry_safe
        self.next_tool = next_tool
        self.extra = dict(extra) if extra else {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": self.error_code,
            "error_code": self.error_code,
            "detail": self.detail,
            "retryable": self.retryable,
        }
        if self.world is not None:
            payload["world"] = self.world
        if self.retry_safe is not None:
            payload["retry_safe"] = self.retry_safe
        if self.next_tool is not None:
            payload["next"] = self.next_tool
        if self.extra:
            payload.update(self.extra)
        return payload


def make_hub_error_payload(
    error_code: str,
    detail: str,
    *,
    world: str | None = None,
    retryable: bool = False,
    retry_safe: bool | None = None,
    next_tool: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return HubError(
        error_code,
        detail,
        world=world,
        retryable=retryable,
        retry_safe=retry_safe,
        next_tool=next_tool,
        extra=extra,
    ).to_payload()


def sanitize_hub_exception(exc: BaseException, *, world: str | None = None) -> dict[str, Any]:
    if isinstance(exc, HubError):
        return exc.to_payload()
    payload: dict[str, Any] = {
        "error": "HUB_INTERNAL_ERROR",
        "error_code": "HUB_INTERNAL_ERROR",
        "detail": f"内部错误: {type(exc).__name__}",
        "retryable": False,
    }
    if world is not None:
        payload["world"] = core_contracts.clip_echo(world)
    return payload
