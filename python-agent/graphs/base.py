"""统一五步流程的状态与装配器。

所有高风险动作（报货/调拨/入库/下单/出库）共用同一套结构：

    parse → fetch → card → confirm(interrupt) → commit

区别只在每个节点查什么数据、调哪个 Java 接口、出什么卡。
新增高风险动作只要填 4 个函数，守卫和确认逻辑只写一份。
"""
from __future__ import annotations

from typing import Any, Callable, TypedDict

from langgraph.graph import END, StateGraph
from langgraph.types import interrupt

from app.checkpoint import get_checkpointer


class FlowState(TypedDict, total=False):
    """所有流程共用的状态。字段含义对每个流程一致。"""

    workflow: str  # replenish / transfer / inbound / order / outbound
    arguments: dict  # Agent 提取 + parse 规范化后的参数
    role: str  # hq / dealer
    account_id: int
    facts: dict  # fetch 节点查到的数据（只读）
    card: dict  # 确认卡，给前端展示
    decision: dict  # interrupt 返回的人工确认结果
    result: dict  # commit 后的最终结果
    error: str  # 出错原因，非空表示流程终止


def build_flow(
    workflow: str,
    parse: Callable[[FlowState], dict],
    fetch: Callable[[FlowState], dict],
    card: Callable[[FlowState], dict],
    commit: Callable[[FlowState], dict],
) -> Any:
    """按统一五步装配并编译一张图。

    confirm 节点是所有流程共用的：用 interrupt 暂停等人工确认，状态存进 Postgres。
    """

    def confirm(state: FlowState) -> dict:
        # interrupt 会在这里停住，把当前状态存进 checkpointer；
        # 用户确认后用同一个 thread_id + Command(resume=...) 从这里继续。
        decision = interrupt({"question": f"确认执行 {workflow} 吗？", "card": state.get("card")})
        return {"decision": decision}

    graph = StateGraph(FlowState)
    graph.add_node("parse", parse)
    graph.add_node("fetch", fetch)
    graph.add_node("card", card)
    graph.add_node("confirm", confirm)
    graph.add_node("commit", commit)

    graph.set_entry_point("parse")
    graph.add_edge("parse", "fetch")
    graph.add_edge("fetch", "card")
    graph.add_edge("card", "confirm")
    graph.add_edge("confirm", "commit")
    graph.add_edge("commit", END)

    return graph.compile(checkpointer=get_checkpointer())


def interrupt_payload(result: dict) -> dict | None:
    """从 invoke 结果里取出 interrupt 的载荷（确认卡）。没有则返回 None。"""
    interrupts = result.get("__interrupt__")
    if not interrupts:
        return None
    first = interrupts[0]
    value = getattr(first, "value", first)
    return value if isinstance(value, dict) else {"value": value}
