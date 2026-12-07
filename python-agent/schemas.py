"""Agent 的结构化输出定义。

用 Pydantic 约束模型输出：
- workflow 用 Literal 限定，模型只能从固定流程名里选，编不出不存在的流程
- workflow_proposal 为 None 表示日常问答/建议，为非空表示要交给 LangGraph 执行
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# 高风险动作：模型识别出这些意图时必须走固定流程，不能自己执行
WorkflowName = Literal["replenish", "transfer", "inbound", "order", "outbound"]

# 只有总店能发起的流程（二网的提议会被守卫拒绝）
HQ_ONLY_WORKFLOWS: frozenset[str] = frozenset({"replenish", "transfer", "inbound", "outbound"})


class WorkflowProposal(BaseModel):
    """工作流提议。模型只提议，不执行。"""

    workflow: WorkflowName = Field(description="要启动的固定流程名")
    arguments: dict = Field(
        default_factory=dict,
        description=(
            "流程参数。replenish: {items:[{sku_id,qty}], draft_id?}；"
            "transfer: {dealer_name|dealer_id, model_name, qty}；"
            "inbound: {vin, ...}；order: {items:[{sku_id,qty}]}；outbound: {order_id}"
        ),
    )
    reason: str = Field(default="", description="为什么判断是这个流程")


class AgentResult(BaseModel):
    """Agent 一轮对话的输出。"""

    answer: str = Field(default="", description="给用户的自然语言回答")
    intent: str = Field(
        default="",
        description="识别到的意图，如 stock / replenish_advice / replenish / transfer / chat",
    )
    entities: dict = Field(default_factory=dict, description="提取到的关键实体")
    workflow_proposal: WorkflowProposal | None = Field(
        default=None,
        description=(
            "只有用户明确要求执行高风险动作时才填。"
            "问建议、问库存、闲聊一律为 null。"
        ),
    )
