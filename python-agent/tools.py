"""Agent 的只读工具（技能）。

设计要点：
- 全部只读，全部通过 java_client 调 Java，Agent 自己不碰业务库
- 事实问题必须先调工具再回答，避免模型凭记忆编数字
- replenish_advice 是"查库存的升级版"：给建议但不写库
- 工具失败时返回明确的失败说明，让模型改口而不是编数据
"""
from __future__ import annotations

import json
from typing import Any, Callable

from langchain.tools import tool

from app.java_client import JavaClient, JavaError

# 当前请求的 Java 客户端。入口层在每个请求进来时设置，保证用户身份正确透传。
_current_client: JavaClient | None = None


def set_current_client(client: JavaClient | None) -> None:
    global _current_client
    _current_client = client


def _client() -> JavaClient:
    if _current_client is None:
        raise RuntimeError("Java 客户端未初始化：请先调用 set_current_client")
    return _current_client


def _fmt(payload: Any) -> str:
    """工具返回给模型的内容。统一 JSON 字符串，模型容易解析。"""
    return json.dumps(payload, ensure_ascii=False)


def _call_tool(name: str, params: dict[str, Any] | None = None) -> str:
    """统一处理工具网关返回：ok=false 或异常都转成模型能理解的说明。"""
    try:
        result = _client().call_tool(name, params)
    except JavaError as exc:
        return _fmt({"ok": False, "tool": name, "message": f"查询失败：{exc}"})
    return _fmt(result)


@tool
def query_stock(
    model_name: str | None = None,
    sku_id: int | None = None,
    dealer_name: str | None = None,
    dealer_id: int | None = None,
) -> str:
    """查询库存与可订量。

    涉及库存、在库数、可订量的任何问题都必须先调用本工具，禁止凭记忆回答。
    model_name 传车型名（可模糊，如"某车系"）；sku_id 传具体配置 id。

    网点维度（只有总店生效）：用户点名某个二网时传 dealer_name 或 dealer_id，
    返回该网点在库明细。二网账号不传这两个参数，系统只会返回自己网点，
    且不会给出总店在库台数，只给可订量。
    """
    params: dict[str, Any] = {}
    if model_name:
        params["model_name"] = model_name
    if sku_id is not None:
        params["sku_id"] = sku_id
    if dealer_name:
        params["dealer_name"] = dealer_name
    if dealer_id is not None:
        params["dealer_id"] = dealer_id
    return _call_tool("query_stock", params)


@tool
def query_safety_stock() -> str:
    """查询各配置的安全库存。涉及补货判断、安全库存时调用。"""
    return _call_tool("query_safety_stock")


@tool
def query_catalog(model_name: str | None = None, body_type: str | None = None) -> str:
    """查询在售车型配置目录（款式、颜色、高低速、篷、保险杠）。

    需要确认"这个车型有哪些配置可选"时调用；也用于把用户的口语车型名收敛到具体配置。
    """
    params: dict[str, Any] = {}
    if model_name:
        params["model_name"] = model_name
    if body_type:
        params["body_type"] = body_type
    return _call_tool("query_catalog", params)


@tool
def query_vehicle(vin: str) -> str:
    """按 VIN 查询单台车的状态和持有方。涉及具体某台车时调用。"""
    return _call_tool("query_vehicle", {"vin": vin})


@tool
def query_sales_recent(days: int = 30) -> str:
    """查询近期销量排行。涉及销量、动销、卖得好不好时调用。

    口径是零售出库流水：总店看全网，二网只看自己网点卖出的台数。
    """
    return _call_tool("query_sales_recent", {"days": days})


@tool
def query_dealer_order(status: str | None = None, days: int = 30) -> str:
    """查询订单列表。涉及订单状态、待接单、已出库等问题时调用。

    status 传订单状态（如"待接单""已确认""已出库""已签收"），不传则返回全部状态。
    """
    params: dict[str, Any] = {"days": days}
    if status:
        params["status"] = status
    return _call_tool("query_dealer_order", params)


@tool
def replenish_advice(model_name: str | None = None, body_type: str | None = None) -> str:
    """查询报货建议：该补哪些配置、建议补多少、紧急程度。

    用户问"该怎么报货""给点报货建议""现在缺什么"时调用。
    只读，不生成报货单、不写任何数据——用户说"就按这个报"时不要调用本工具。
    """
    params: dict[str, Any] = {}
    if model_name:
        params["model_name"] = model_name
    if body_type:
        params["body_type"] = body_type
    try:
        result = _client().get("/api/v1/replenish/suggest", params=params)
    except JavaError as exc:
        return _fmt({"ok": False, "tool": "replenish_advice", "message": f"查询失败：{exc}"})
    return _fmt(result)


# 工具白名单：模型能调用的只有这些。编造的名字进不来。
READ_ONLY_TOOLS: list[Callable[..., Any]] = [
    query_stock,
    query_safety_stock,
    query_catalog,
    query_vehicle,
    query_sales_recent,
    query_dealer_order,
    replenish_advice,
]

TOOL_NAMES: frozenset[str] = frozenset(t.name for t in READ_ONLY_TOOLS)
