"""验证一件事：模型永远不能自己写库。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langgraph.types import Command

from flow import build_flow
from model import AgentAnswer, Proposal, guard
from warehouse import Warehouse


def make_flow():
    wh = Warehouse()
    return wh, build_flow(wh)


def test_问建议不会启动流程():
    wh, _ = make_flow()
    verdict = guard(AgentAnswer(text="该怎么报货？").proposal, "该怎么报货？", "hq")
    assert verdict.action == "advice"
    assert wh.write_count == 0


def test_说算了不会启动流程():
    wh, _ = make_flow()
    verdict = guard(None, "算了，先不报", "hq")
    assert verdict.action == "cancel"
    assert wh.write_count == 0


def test_二网提总店流程会被拒绝():
    wh, _ = make_flow()
    p = Proposal(workflow="replenish", arguments={"items": [{"sku_id": 1, "qty": 2}]})
    assert guard(p, "报两台", "dealer").action == "deny"
    assert wh.write_count == 0


def test_报货缺明细会被否决():
    wh, _ = make_flow()
    p = Proposal(workflow="replenish", arguments={"items": []})
    assert guard(p, "报两台", "hq").action == "invalid"
    assert wh.write_count == 0


def test_确认卡出来时还没有写库():
    wh, graph = make_flow()
    out = graph.invoke(
        {"arguments": {"items": [{"sku_id": 1, "qty": 2}]}},
        {"configurable": {"thread_id": "t1"}},
    )
    card = out["__interrupt__"][0].value["card"]
    assert card["type"] == "replenish_confirm_card"
    assert card["items"][0]["available"] == 2  # 4 在库 - 2 安全库存
    assert wh.write_count == 0


def test_人点确认后才写库():
    wh, graph = make_flow()
    cfg = {"configurable": {"thread_id": "t2"}}
    graph.invoke({"arguments": {"items": [{"sku_id": 1, "qty": 2}]}}, cfg)
    assert wh.write_count == 0

    out = graph.invoke(Command(resume={"approved": True}), cfg)
    assert out["result"]["status"] == "success"
    assert wh.write_count == 1
    assert wh.orders[0]["no"] == "BH0001"


def test_人拒绝后不写库():
    wh, graph = make_flow()
    cfg = {"configurable": {"thread_id": "t3"}}
    graph.invoke({"arguments": {"items": [{"sku_id": 1, "qty": 2}]}}, cfg)
    out = graph.invoke(Command(resume={"approved": False}), cfg)
    assert out["result"]["status"] == "cancelled"
    assert wh.write_count == 0
