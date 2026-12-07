# Python Agent 侧

Agent 的理解层和流程编排。

## 文件

| 文件 | 作用 |
|---|---|
| `schemas.py` | 结构化输出约束，`Literal` 限定流程名 |
| `agent.py` | 单 Agent 编排，含回答后处理 |
| `proposal_guard.py` | 提议守卫 |
| `tools.py` | 只读工具，全部经 Java 转发 |
| `graphs/base.py` | 统一五段式装配器 |
| `graphs/replenish.py` | 报货流程 |

## 外部依赖

```python
from app import config                       # 模型地址、超时、工具调用上限
from app.checkpoint import get_checkpointer  # PostgresSaver
from app.java_client import JavaClient, JavaError  # 唯一的 Java 调用出口
```

`java_client` 每个请求一个实例。入口层用 `set_current_client()` 把用户 token 设进去，工具函数从 `_client()` 取——同一个进程处理并发请求时，不会把 A 用户的身份带到 B 用户身上。

```python
set_current_client(JavaClient(base_url=..., token=user_token))
try:
    result = run_agent(question, thread_id)
finally:
    set_current_client(None)
```

依赖版本：`langchain>=1.0`、`langgraph>=1.0`、`langchain-openai`、`psycopg[binary]`、`fastapi/uvicorn`。`create_agent` 和 `ModelCallLimitMiddleware` 是 LangChain 1.x 的 API，`interrupt` 和 `PostgresSaver` 是 LangGraph 1.x 的 API。

## 阅读顺序

先 `schemas.py` 看模型被允许输出什么，再 `proposal_guard.py` 看输出怎么被过滤，然后 `graphs/base.py` 看放行的提议怎么停下来等人，最后 `graphs/replenish.py` 看一个具体流程怎么落地。`agent.py` 主要是提示词，逻辑很薄。

## 关于 confirm 节点

```python
def confirm(state: FlowState) -> dict:
    decision = interrupt({"question": f"确认执行 {workflow} 吗？", "card": state.get("card")})
    return {"decision": decision}
```

这个节点看起来什么都没做，其实是整个设计的关键。`interrupt()` 让图停在这里，把状态写进 checkpointer，控制权交回调用方。用户点确认后，用同一个 `thread_id` + `Command(resume=decision)` 从这一行继续。

**"停下来等人"是一个节点，不是异常，也不是轮询。** 状态由 LangGraph 托管，服务重启也不丢。
