"""提议守卫（proposal_guard）。

提议守卫守的是"该不该启动流程"——
不是判断意图分类，而是判断 Agent 给出的提议该不该真的执行。

两道关卡：
1. 覆盖：明确边界（取消 / 只要建议 / 角色不符）直接覆盖模型的判断
2. 否决：高风险误判（问建议却判成执行、缺必要参数）否决提议

刻意不做的事：不做全量规则路由。那会退回"规则意图识别"的老路，
普通理解仍然交给模型——下游还有确认卡和 Java 权限兜底。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.schemas import HQ_ONLY_WORKFLOWS, WorkflowProposal

# ── 明确边界词 ──────────────────────────────────────────────

# 用户明确不想执行：模型可能因为句中提到"报货"而误判成执行
CANCEL_TERMS = (
    "不要报", "先不报", "不报了", "取消", "算了", "先别报", "暂时不报", "不弄了",
)

# 用户只要建议：这类问法不该启动任何流程
ADVICE_TERMS = (
    "该怎么报", "怎么报", "给点建议", "报货建议", "有什么建议", "建议吗",
    "合理吗", "要不要报", "该报什么", "缺什么", "现在缺", "帮我看看",
)

# 执行意图词：明确要动手了
EXECUTE_TERMS = (
    "我要报", "我要去报", "帮我报", "给我报", "一定要报", "必须报",
    "就要报", "就是要报", "去报", "报吧", "给我安排", "就按这个报",
    "按这个报", "就按这个", "生成报货单", "提交报货", "下单报货",
)

# 数量句式：同时认阿拉伯数字和中文数字
# 「报5台」和「报五台」必须等价，否则会出现行为不一致
QTY_PATTERN = re.compile(
    r"(?:报|订|要|拿|调|发)\s*(?:\d+|[一二两三四五六七八九十]+)\s*(?:台|辆|部)"
)

# 调拨必需参数：缺任一项说明不是有效的调拨提议
TRANSFER_REQUIRED = ("dealer_name", "dealer_id")


@dataclass
class GuardResult:
    """守卫结论。action 决定服务层怎么处理。"""

    # pass 放行 / cancel 不启动 / advice 转建议技能 / deny 拒绝 / invalid 参数不合法
    action: str
    reason: str = ""
    proposal: WorkflowProposal | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.action == "pass"


def is_cancel(question: str) -> bool:
    return any(term in question for term in CANCEL_TERMS)


def is_advice_only(question: str) -> bool:
    """只要建议，除非同时命中了明确的执行表达。"""
    if not any(term in question for term in ADVICE_TERMS):
        return False
    return not is_execute(question)


def is_execute(question: str) -> bool:
    """用户是否明确要求执行。命中词或数量句式都算。"""
    if any(term in question for term in EXECUTE_TERMS):
        return True
    return bool(QTY_PATTERN.search(question))


def _has_transfer_args(arguments: dict) -> bool:
    """调拨必须知道调给谁。缺这个参数说明模型在瞎猜。"""
    if not isinstance(arguments, dict):
        return False
    if not any(arguments.get(key) for key in TRANSFER_REQUIRED):
        return False
    return bool(arguments.get("model_name") or arguments.get("sku_id"))


def _has_replenish_args(arguments: dict) -> bool:
    """报货必须有明细。明细可以是具体 sku_id，也可以只有车型名（后面用候选卡选全）。"""
    if not isinstance(arguments, dict):
        return False
    items = arguments.get("items")
    if not isinstance(items, list) or not items:
        return False
    return all(
        isinstance(it, dict)
        and (it.get("sku_id") or it.get("model_name"))
        and int(it.get("qty") or 0) > 0
        for it in items
    )


def guard(
    proposal: WorkflowProposal | None,
    question: str,
    role: str,
) -> GuardResult:
    """校验提议是否该启动流程。

    Args:
        proposal: Agent 输出的提议，None 表示日常问答
        question: 用户原话
        role: hq / dealer
    """
    text = question or ""

    # ── 关卡 1：明确边界 → 覆盖 ──────────────────────────────
    if is_cancel(text):
        return GuardResult(
            action="cancel",
            reason="rule_guard_cancel",
            detail={"matched": "用户明确表示不执行"},
        )

    if is_advice_only(text):
        return GuardResult(
            action="advice",
            reason="rule_guard_advice",
            detail={"matched": "用户只要建议，不要执行"},
        )

    if proposal is None:
        # 日常问答，直接放行
        return GuardResult(action="pass", reason="no_proposal")

    if role != "hq" and proposal.workflow in HQ_ONLY_WORKFLOWS:
        return GuardResult(
            action="deny",
            reason="rule_guard_role",
            detail={"workflow": proposal.workflow, "role": role},
        )

    # ── 关卡 2：高风险误判 → 否决 ────────────────────────────
    if proposal.workflow == "replenish":
        if not is_execute(text):
            # 模型把"问建议"判成了"要执行"
            return GuardResult(
                action="advice",
                reason="rule_veto_replenish",
                detail={"workflow": "replenish", "matched": "无明确执行表达"},
            )
        if not _has_replenish_args(proposal.arguments):
            return GuardResult(
                action="invalid",
                reason="rule_veto_replenish_args",
                detail={"workflow": "replenish", "matched": "报货明细缺失或数量非法"},
            )

    if proposal.workflow == "transfer" and not _has_transfer_args(proposal.arguments):
        return GuardResult(
            action="invalid",
            reason="rule_veto_transfer_args",
            detail={"workflow": "transfer", "matched": "缺调入网点或车型"},
        )

    return GuardResult(action="pass", reason="guard_pass", proposal=proposal)
