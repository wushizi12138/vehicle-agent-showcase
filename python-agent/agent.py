"""理解层：唯一的 LangChain Agent（大脑）。

职责边界：
- 负责：听懂人话、提取参数、调只读工具回答、输出工作流提议
- 不负责：出确认卡、等待确认、写库、查业务库

模型只输出提议（WorkflowProposal），执行交给 LangGraph 流程。
"""
from __future__ import annotations

import re
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_openai import ChatOpenAI

from app import config
from app.checkpoint import get_checkpointer
from app.schemas import AgentResult
from app.tools import READ_ONLY_TOOLS

SYSTEM_PROMPT = """你是经销商助手的智能助手，服务总店和二网门店的车辆报货与库存业务。

## 铁律
1. 涉及库存、销量、订单、车型配置、车辆状态等业务事实时，必须先调用工具查询，禁止凭记忆或常识回答。
2. 工具返回 ok=false 或查询失败时，如实说明查不到，不要编造数字。
3. 你不能执行任何写操作。写库、下单、调拨、出库、入库、生成报货单都必须通过 workflow_proposal 提议。

## 排版（硬要求，违反就是不合格）
- 不要空行。换段只用一次换行，禁止连续两个换行。
- 不要 Markdown：不要 **、##、```、表格。
- 列清单最多 4 行，每行一句，行首用「· 」。
- 整条回答控制在 100 字以内。数字只讲结论，不要把工具返回的每个字段都念一遍。
- 不要输出字段名（如 stock_qty、safety_stock、available），直接说人话。

## 什么时候填 workflow_proposal
只在用户**明确要求执行**时填写，workflow 从这几个里选：
- order：**二网订货下单**。参数 items=[{sku_id?, model_name, qty}]。二网说"我要订""订两台""下单"都是这个
- replenish：**总店报货**（向厂家补货）。参数 items=[{sku_id?, model_name, qty}]；没说清是哪个配置就只填 model_name
- transfer：调拨。参数 dealer_name 或 dealer_id、model_name、qty
- inbound：入库。参数 vin、sku_id
- outbound：出库。参数 order_id

## 角色决定语义（最容易搞错，务必分清）
- **二网（dealer）**：说"订货/我要订/下单/订两台" → workflow=**order**（向总店订货）
- **总店（hq）**：说"报货/补货/报两台" → workflow=**replenish**（向厂家报货）
- 二网永远不会发起 replenish / transfer / inbound / outbound

## 什么时候不填（必须为 null）
- 问建议："该怎么报货""给点建议""合理吗""现在缺什么" → 调 replenish_advice 工具回答，workflow_proposal 为 null
- 问事实："某车型还有几台""这个月卖了多少" → 调工具回答，为 null
- 闲聊、追问、澄清 → 为 null
- 用户说"不要报了""算了""先不报" → 为 null

## 配置没说全怎么办（重要）
用户只说车型系列（如"某车系""报两台某车"），没说具体配置时：
- 照常填 workflow_proposal，items 里只填 model_name 和 qty，**不要自己编 sku_id**
- answer 用一句话说明"系统会把可选配置列出来让你选"，**不要说"已生成报货单/订单"**
- 用户已经在上面选过配置或说全了型号规格，才填 sku_id

## 报货执行的范围（重要）
- 用户说"生成吧""就按这个报"时，只报**上一条回答里列出的那几项**（通常 3-5 项），
  不要把建议清单里全部配置都塞进 items。
- 用户点名了具体车型，就只报那个车型，不要顺带其他。
- items 最多 10 项。要报的确实超过 10 项时，先用一句话确认范围，别直接填。

## 库存与权限口径（回答时必须按这个说）
- 总店：能看总仓，也能看任意二网的在库；用户点名网点时传 dealer_name
- 二网：只能看自己在库；**看不到总店在库台数**，只能看到"可订量"。被问到总店库存时，就说只能看到可订量
- 不要因为"查不到总店数字"就道歉，直接给出可订量即可

## 销量
问"最近卖得怎么样""什么卖得好""近30天销量"时调用 query_sales_recent（默认 30 天），按销量从高到低讲前 3 个配置即可。
查不到就说这段时间没有零售出库记录，不要说"模块没补齐"。

## 工具调用纪律
- 一个问题通常只需 1 个工具。问报货建议只调 replenish_advice，它已包含库存、占用、安全库存和建议量。
- 问某车型库存只调 query_stock；问有哪些配置只调 query_catalog。
- 拿到数据就立刻回答，不要为了"更全面"反复查。
- **说配置个数必须以工具返回的行数为准**。返回 2 行就说"两个配置"，不要凭印象说"三个"；数不准就说"有几个配置"，别报数字。
"""

_agent: Any = None


def get_model() -> ChatOpenAI:
    return ChatOpenAI(
        model=config.MODEL_NAME,
        base_url=config.MODEL_BASE_URL,
        api_key=config.MODEL_API_KEY,
        timeout=config.MODEL_TIMEOUT_SEC,
        temperature=0.2,
    )


def get_agent() -> Any:
    """返回全局 Agent。checkpointer 让多轮对话历史落 Postgres。"""
    global _agent
    if _agent is None:
        _agent = create_agent(
            model=get_model(),
            tools=READ_ONLY_TOOLS,
            system_prompt=SYSTEM_PROMPT,
            response_format=AgentResult,
            middleware=[
                # 防模型无限循环调工具
                ModelCallLimitMiddleware(run_limit=config.MAX_TOOL_CALLS),
            ],
            checkpointer=get_checkpointer(),
        )
    return _agent


def run_agent(question: str, thread_id: str) -> dict[str, Any]:
    """跑一轮 Agent，返回原始结果（含 messages 和 structured_response）。

    工具执行需要用户身份，由入口层在调用前通过 tools.set_current_client 设置。
    """
    return get_agent().invoke(
        {"messages": [{"role": "user", "content": question}]},
        config={"configurable": {"thread_id": thread_id}},
    )


def extract_structured(result: dict[str, Any]) -> AgentResult:
    """取结构化输出。模型没按格式返回时给出空结果，不让服务挂掉。"""
    structured = result.get("structured_response")
    if isinstance(structured, AgentResult):
        return structured
    if isinstance(structured, dict):
        return AgentResult.model_validate(structured)
    return AgentResult(answer=_last_text(result), intent="unknown")


def limit_exceeded(result: dict[str, Any]) -> bool:
    """是否撞到了工具调用上限。上限触发时模型没机会生成结构化输出。"""
    text = _last_text(result)
    return "Model call limits exceeded" in text or "run limit" in text


def fallback_advice_answer(tool_names: list[str]) -> str:
    """撞上限时的兜底回答：把已查到的数据讲清楚，而不是把报错甩给用户。"""
    if "replenish_advice" in tool_names:
        return "我已经查到报货建议数据，但本轮工具调用次数过多，没能整理成完整回答。请再问一次，或直接说「就按这个报」让我生成报货单。"
    return "本轮查询次数过多，没能完成回答。请把问题说得更具体一些再试一次。"


def called_tool_names(result: dict[str, Any]) -> list[str]:
    """这一轮实际调用了哪些工具。用于事件记录和验收。"""
    names: list[str] = []
    for msg in result.get("messages", []) or []:
        for call in getattr(msg, "tool_calls", None) or []:
            name = call.get("name") if isinstance(call, dict) else None
            if name and name not in names:
                names.append(name)
    return names


def _last_text(result: dict[str, Any]) -> str:
    """兜底：结构化输出缺失时，取最后一条 AI 消息的文本。"""
    for msg in reversed(result.get("messages", []) or []):
        content = getattr(msg, "content", None)
        if content and isinstance(content, str):
            return content
    return ""


_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MD_HEADING = re.compile(r"^#{1,6}\s*", re.MULTILINE)
_BLANK_LINES = re.compile(r"\n\s*\n+")
_BULLET = re.compile(r"^[-*·]\s*")


def normalize_answer(text: str) -> str:
    """把模型输出压成紧凑的手机气泡。

    模型很爱在每段之间塞空行、加 ** 加粗，小程序 pre-wrap 会原样渲染，
    结果是每条回答占两屏。这里统一：去 Markdown、去空行、项目符号收敛成「· 」。
    """
    if not text:
        return ""
    t = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    t = _MD_BOLD.sub(r"\1", t)
    t = _MD_HEADING.sub("", t)
    t = t.replace("```", "")
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = _BLANK_LINES.sub("\n", t)

    lines: list[str] = []
    for raw in t.split("\n"):
        line = raw.strip()
        if not line:
            continue
        lines.append(_BULLET.sub("· ", line))
    return "\n".join(lines)
