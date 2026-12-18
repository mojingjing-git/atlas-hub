"""稳定研究 Prompt（atlas_research_guide）与确定性下游参数适配。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .contracts import WorldContractSnapshot
from .errors import HubError

HUB_PROMPT_NAME = "atlas_research_guide"
DOWNSTREAM_PROMPT_NAME = "story_research_guide"

HUB_PROMPT_DEFINITION: dict[str, Any] = {
    "name": HUB_PROMPT_NAME,
    "description": "获取指定 Atlas 世界的只读考据研究工作流指引（无状态，不消耗研究预算配额）",
    "arguments": [
        {
            "name": "world",
            "description": "目标世界 ID（如 arknights / gfl1 / r1999 / lobcorp）",
            "required": True,
        },
        {
            "name": "question",
            "description": "本次考据的研究问题或核心主题",
            "required": True,
        },
        {
            "name": "tier",
            "description": "可选研究档位（lite / extended / deep / unlimited）",
            "required": False,
        },
    ],
}


def adapt_prompt_arguments(
    snap: WorldContractSnapshot,
    *,
    question: str,
    tier: str | None = None,
) -> tuple[str, dict[str, str]]:
    """根据下游 prompts/list 声明确定性映射 question/topic 与 tier，绝不猜测或吞错。"""
    pdef = snap.get_prompt(DOWNSTREAM_PROMPT_NAME)
    if pdef is None:
        raise HubError(
            "PROMPT_UNAVAILABLE",
            f"世界 {snap.world_id} 未提供 {DOWNSTREAM_PROMPT_NAME} 研究指引",
            world=snap.world_id,
        )

    raw_args = pdef.get("arguments") or []
    declared: dict[str, bool] = {}
    for arg in raw_args:
        if isinstance(arg, Mapping) and arg.get("name"):
            declared[str(arg["name"])] = bool(arg.get("required"))

    has_question = "question" in declared
    has_topic = "topic" in declared
    if has_question and has_topic:
        raise HubError(
            "PROMPT_CONTRACT_UNSUPPORTED",
            f"世界 {snap.world_id} 的 {DOWNSTREAM_PROMPT_NAME} 同时声明了 question 与 topic，需要显式适配规则",
            world=snap.world_id,
        )

    mapped: dict[str, str] = {}
    if has_question:
        mapped["question"] = question
    elif has_topic:
        mapped["topic"] = question

    if "tier" in declared:
        if tier is not None and tier.strip():
            mapped["tier"] = tier.strip()
        elif declared["tier"]:
            raise HubError(
                "INVALID_ARGUMENT",
                f"世界 {snap.world_id} 的研究指引要求提供 tier 参数（lite / extended / deep / unlimited）",
                world=snap.world_id,
            )

    missing_required = sorted(
        arg_name
        for arg_name, is_req in declared.items()
        if is_req and arg_name not in mapped
    )
    if missing_required:
        raise HubError(
            "PROMPT_CONTRACT_UNSUPPORTED",
            f"世界 {snap.world_id} 的 {DOWNSTREAM_PROMPT_NAME} 包含无法自动构造的必填参数: {missing_required}",
            world=snap.world_id,
        )

    return DOWNSTREAM_PROMPT_NAME, mapped


def format_hub_prompt_preamble(world_id: str) -> str:
    """附加在原生 Prompt 正文前的极短 Hub 调用适配说明（不改写原生正文）。"""
    return (
        f"【Atlas Hub 调用适配说明】以下研究指引中的工具均属于世界「{world_id}」。"
        f"请先调用 atlas_describe_world(world=\"{world_id}\") 获取当前 contract_id，"
        f"随后统一通过 atlas_call(world=\"{world_id}\", contract_id=..., tool=\"<工具名>\", arguments={{...}}) 执行，"
        "并在同一调查中持续沿用相同的 tier 与 budget_key。\n\n"
    )
