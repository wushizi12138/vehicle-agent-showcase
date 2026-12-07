"""报货流程的五个节点。

    parse → fetch(只读) → card(确认卡) → interrupt(等人) → commit(写库)

用 MemorySaver 存状态，不依赖 Postgres——这样拿下来就能跑。
真实系统里换成 PostgresSaver，节点代码一行不用改。
"""
from __future__ import annotations

from typing import Any, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

from warehouse import Warehouse


class State(TypedDict, total=False):
    arguments: dict
    facts: dict
    card: dict
    decision: dict
    result: dict


def build_flow(warehouse: Warehouse):
    def parse(state: State) -> dict:
        items = state["arguments"].get("items") or []
        clean = []
        for it in items:
            try:
                sku_id, qty = int(it.get("sku_id") or 0), int(it.get("qty") or 0)
            except (TypeError, ValueError):
                continue
            if sku_id > 0 and qty > 0:
                clean.append({"sku_id": sku_id, "qty": qty})
        if not clean:
            return {"arguments": {}, "card": {"type": "error", "message": "明细为空或数量非法"}}
        return {"arguments": {"items": clean}}

    def fetch(state: State) -> dict:
        # 只读。恢复时这个节点会重跑，所以这里绝不能改状态。
        if not state.get("arguments"):
            return {}
        facts = {}
        for it in state["arguments"]["items"]:
            facts[str(it["sku_id"])] = warehouse.query(it["sku_id"])
        return {"facts": facts}

    def card(state: State) -> dict:
        if not state.get("arguments"):
            return {"card": state.get("card", {"type": "error", "message": "参数不合法"})}
        rows = []
        for it in state["arguments"]["items"]:
            f = state.get("facts", {}).get(str(it["sku_id"]), {})
            rows.append({
                "sku_id": it["sku_id"],
                "name": f.get("name"),
                "qty": it["qty"],
                "reference_stock": f.get("in_stock"),
                "available": f.get("available"),
            })
        return {"card": {
            "type": "replenish_confirm_card",
            "title": "确认报货",
            "items": rows,
            "hint": "确认后才生成报货单",
        }}

    def confirm(state: State) -> dict:
        decision = interrupt({"question": "确认执行报货吗？", "card": state.get("card")})
        return {"decision": decision}

    def commit(state: State) -> dict:
        d = state.get("decision") or {}
        if not d.get("approved"):
            return {"result": {"status": "cancelled"}}
        items = d.get("items") or state["arguments"]["items"]
        result = warehouse.submit(items)
        return {"result": {"status": "success", **result}}

    g = StateGraph(State)
    g.add_node("parse", parse)
    g.add_node("fetch", fetch)
    g.add_node("card", card)
    g.add_node("confirm", confirm)
    g.add_node("commit", commit)
    g.set_entry_point("parse")
    g.add_edge("parse", "fetch")
    g.add_edge("fetch", "card")
    g.add_edge("card", "confirm")
    g.add_edge("confirm", "commit")
    g.add_edge("commit", END)
    return g.compile(checkpointer=MemorySaver())


def run_demo() -> None:
    """命令行演示：把「谁在什么时候能写库」打印出来。"""
    from model import AgentAnswer, Proposal, guard

    warehouse = Warehouse()
    graph = build_flow(warehouse)
    cfg = {"configurable": {"thread_id": "demo-1"}}

    print("=" * 60)
    print("1) 问建议 —— 守卫拦下，不启动流程")
    ans = AgentAnswer(text="该怎么报货？")
    v = guard(ans.proposal, "该怎么报货？", "hq")
    print(f"   action={v.action}  reason={v.reason}  写库次数={warehouse.write_count}")

    print("=" * 60)
    print("2) 明确报货 —— 出确认卡，流程停在 interrupt")
    q = "报两台车型A"
    proposal = Proposal(
        workflow="replenish",
        arguments={"items": [{"sku_id": 1, "qty": 2}]},
        reason=QTY_REASON,
    )
    v = guard(proposal, q, "hq")
    print(f"   action={v.action}  reason={v.reason}")

    out = graph.invoke({"arguments": v.proposal.arguments}, cfg)
    card = out["__interrupt__"][0].value["card"]
    print(f"   确认卡: {card['title']} / {len(card['items'])} 项")
    print(f"   写库次数={warehouse.write_count}   <-- 关键：还是 0")

    print("=" * 60)
    print("3) 人点确认 —— resume 之后才写库")
    out = graph.invoke(Command(resume={"approved": True}), cfg)
    print(f"   result={out['result']}")
    print(f"   写库次数={warehouse.write_count}   <-- 这时才是 1")


QTY_REASON = "用户明确说了数量，属于执行意图"


if __name__ == "__main__":
    run_demo()
