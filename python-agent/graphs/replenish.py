"""报货流程（replenish）。

与其他高风险动作同构：parse → fetch → card → confirm(interrupt) → commit。

关键设计：
- parse 处理修订：Agent 把"改成三台"翻译成 {draft_id, changes}，这里读草稿并应用修订。
  修订和新建共用一张图，没有单独的 revise 图。
- fetch 只读（调 Java 的建议接口），恢复时节点会重跑，所以必须幂等。
- commit 调 Java /replenish/submit 写库——只有用户确认后才执行。
"""
from __future__ import annotations

from typing import Any

from app.graphs.base import FlowState, build_flow
from app.java_client import JavaError
from app.tools import _client


def parse(state: FlowState) -> dict:
    """解析参数。带 draft_id 的是修订，先读草稿再应用变更。"""
    args = dict(state.get("arguments") or {})
    draft_id = args.get("draft_id")

    if draft_id:
        # 修订：读草稿 → 应用变更（改成3台 / 那项不要了）
        try:
            draft = _client().get(f"/api/v1/agent/draft/{draft_id}")
        except JavaError as exc:
            return {"error": f"草稿读取失败：{exc}"}
        items = _apply_revision(draft.get("items") or [], args.get("changes") or {})
        # 草稿的 items 是驼峰（Java 侧 DTO），统一成下划线
        args["items"] = [
            {
                "sku_id": it.get("skuId") or it.get("sku_id"),
                "qty": it.get("qty"),
                "model_name": it.get("modelName") or it.get("model_name"),
                "body_type": it.get("bodyType") or it.get("body_type"),
                "color": it.get("color"),
            }
            for it in items
        ]

    items = _normalize_items(args.get("items"))
    if not items:
        return {"error": "报货明细为空或数量非法"}

    args["items"] = items
    return {"arguments": args}


def fetch(state: FlowState) -> dict:
    """调 Java 查建议量作参考。只读，恢复时重跑也安全。"""
    if state.get("error"):
        return {}
    items = state["arguments"]["items"]
    model_names = {it.get("model_name") for it in items if it.get("model_name")}
    try:
        facts: dict[str, Any] = {}
        # 按车型查参考数据；没给车型名就查全部
        for name in (model_names or {None}):
            result = _client().get("/api/v1/replenish/suggest", params={"modelName": name} if name else {})
            for row in result.get("rows", []) or []:
                facts[str(row.get("skuId"))] = row
        return {"facts": facts}
    except JavaError:
        # 参考数据查不到不阻断流程——用户已经明确要报
        return {"facts": {}, "error": ""}


def card(state: FlowState) -> dict:
    """出报货确认卡。建议量只作参考展示，不阻断。"""
    if state.get("error"):
        return {"card": {"type": "error", "message": state["error"]}}

    items = state["arguments"]["items"]
    facts = state.get("facts") or {}
    rows = []
    for it in items:
        ref = facts.get(str(it["sku_id"]), {})
        rows.append(
            {
                "sku_id": it["sku_id"],
                "model_name": it.get("model_name") or ref.get("modelName"),
                "body_type": it.get("body_type") or ref.get("bodyType"),
                "color": it.get("color") or ref.get("color"),
                "qty": it["qty"],
                # 参考数据：让用户判断报得合不合理
                "stock_qty": ref.get("stockQty"),
                "suggest_qty": ref.get("suggestQty"),
                "urgency": ref.get("urgency"),
            }
        )

    return {
        "card": {
            "type": "replenish_confirm_card",
            "title": "确认报货",
            "items": rows,
            "hint": "确认后才生成报货单；数量可以在确认时调整",
        }
    }


def commit(state: FlowState) -> dict:
    """用户确认后调 Java 提交报货单（写库）。"""
    decision = state.get("decision") or {}
    if not decision.get("approved"):
        return {"result": {"status": "cancelled", "message": "用户取消，未生成报货单"}}

    # 用户可能在确认时改了数量
    items = decision.get("items") or state["arguments"]["items"]
    payload_items = [
        {"skuId": int(it["sku_id"]), "qty": int(it["qty"])} for it in items if int(it.get("qty") or 0) > 0
    ]
    if not payload_items:
        return {"result": {"status": "cancelled", "message": "确认时数量全部为 0，未提交"}}

    try:
        result = _client().post(
            "/api/v1/replenish/submit",
            {"items": payload_items, "remark": decision.get("remark") or "Agent 报货"},
        )
    except JavaError as exc:
        return {"result": {"status": "failed", "message": f"提交失败：{exc}"}}

    return {
        "result": {
            "status": "success",
            "request_id": result.get("requestId"),
            "request_no": result.get("requestNo"),
            "item_count": result.get("itemCount"),
        }
    }


def _normalize_items(items: Any) -> list[dict]:
    """规范化报货明细：sku_id 必填、qty 必须正整数。"""
    if not isinstance(items, list):
        return []
    normalized: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            sku_id = int(it.get("sku_id") or 0)
            qty = int(it.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        if sku_id <= 0 or qty <= 0:
            continue
        row = {"sku_id": sku_id, "qty": qty}
        for key in ("model_name", "body_type", "color"):
            if it.get(key):
                row[key] = it[key]
        normalized.append(row)
    return normalized


def _apply_revision(draft_items: list[dict], changes: dict) -> list[dict]:
    """对草稿应用修订。

    支持三种改法：
    - qty：直接改成指定数量
    - delta：在现有数量上增减（max(1, current + delta)，防改出 0 台）
    - remove_model：把某个车型整项去掉
    """
    items = [dict(it) for it in draft_items]

    remove_model = changes.get("remove_model")
    if remove_model:
        items = [it for it in items if remove_model not in str(it.get("model_name") or "")]

    target_model = changes.get("model_name")
    for it in items:
        if target_model and target_model not in str(it.get("model_name") or ""):
            continue
        if "qty" in changes:
            try:
                it["qty"] = max(1, int(changes["qty"]))
            except (TypeError, ValueError):
                pass
        elif "delta" in changes:
            try:
                # 累加后不低于 1，避免改出 0 台
                it["qty"] = max(1, int(it.get("qty") or 0) + int(changes["delta"]))
            except (TypeError, ValueError):
                pass
        # 配置类修订（带不带棚等）
        for key in ("has_canopy", "has_low_high", "has_bumper"):
            if key in changes:
                try:
                    it[key] = int(changes[key])
                except (TypeError, ValueError):
                    pass

    return items


replenish_graph = build_flow("replenish", parse, fetch, card, commit)
