"""输出约束和提议守卫。

模型只能输出这几种流程名，编不出别的。守卫负责判断提议该不该真的启动。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

WorkflowName = Literal["replenish", "transfer", "inbound", "order", "outbound"]
HQ_ONLY = frozenset({"replenish", "transfer", "inbound", "outbound"})


class Proposal(BaseModel):
    workflow: WorkflowName
    arguments: dict = Field(default_factory=dict)
    reason: str = ""


class AgentAnswer(BaseModel):
    text: str = ""
    proposal: Proposal | None = None


CANCEL = ("不要报", "先不报", "不报了", "取消", "算了", "先别报")
ADVICE = ("该怎么报", "怎么报", "给点建议", "报货建议", "建议吗", "合理吗", "缺什么")
EXECUTE = ("我要报", "帮我报", "给我报", "去报", "报吧", "就按这个报", "生成报货单")
QTY = re.compile(r"(?:报|订|要|调)\s*(?:\d+|[一二两三四五六七八九十]+)\s*(?:台|辆)")


@dataclass
class Verdict:
    action: str  # pass / cancel / advice / deny / invalid
    reason: str = ""
    proposal: Proposal | None = None
    detail: dict = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.action == "pass"


def is_execute(text: str) -> bool:
    return any(t in text for t in EXECUTE) or bool(QTY.search(text))


def guard(proposal: Proposal | None, question: str, role: str) -> Verdict:
    text = question or ""

    if any(t in text for t in CANCEL):
        return Verdict("cancel", "用户明确不执行")
    if any(t in text for t in ADVICE) and not is_execute(text):
        return Verdict("advice", "用户只要建议")
    if proposal is None:
        return Verdict("pass", "日常问答")

    if role != "hq" and proposal.workflow in HQ_ONLY:
        return Verdict("deny", "角色不符", detail={"role": role, "workflow": proposal.workflow})

    if proposal.workflow == "replenish":
        if not is_execute(text):
            return Verdict("advice", "问建议却被判成执行")
        items = proposal.arguments.get("items")
        if not isinstance(items, list) or not items:
            return Verdict("invalid", "报货明细为空")
        if not all(isinstance(i, dict) and i.get("sku_id") and int(i.get("qty") or 0) > 0 for i in items):
            return Verdict("invalid", "明细缺 sku_id 或数量非法")

    return Verdict("pass", "guard_pass", proposal)
