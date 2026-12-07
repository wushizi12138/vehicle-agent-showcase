# 经销商进销存 + AI 业务助手

给总店和二网两级经销体系做的小程序系统。业务这块比较常规：二网下单、总店接单出库、向厂家报货、车辆按 VIN 管、库存分总仓和网点持有。

后来加了个 AI 助手，这是花时间最多的部分。它能查库存、看销量、给报货建议，但**不能直接执行写操作**。你说"报五台"，它只会给出提议和一张确认卡，你点确认之后 Java 才真正写库。

技术栈：Java 21 / Spring Boot 4 / MyBatis-Plus / MySQL，Python 侧 LangChain + LangGraph + FastAPI，checkpoint 用 PostgreSQL，前端是微信小程序，另有 Vue3 + Element Plus 的 PC 后台。

![总店工作台](docs/screenshots/01-workbench.jpg)

助手把可选配置列成一行一个的候选卡，点一行就生成草稿：

![报货候选卡](docs/screenshots/02-replenish-card.jpg)

高风险动作出确认卡，人点了才写库：

![调拨确认卡](docs/screenshots/04-transfer-card.jpg)

更多界面（库存问答、调拨对话、报货建议）在 `docs/screenshots/`。

## 整体怎么分的

```
微信小程序
    │  HTTPS + JWT
    ▼
Java 网关
    ├── 业务数据 / 权限 / 事务 / 幂等 / 审计  ──▶  MySQL
    │
    └── Agent 代理（会话落库 + 身份注入）
            │  HTTP/1.1 + 内网令牌
            ▼
        Python Agent 服务
            ├── LangChain 单 Agent：听懂人话 / 调只读工具 / 输出提议
            └── LangGraph 固定流程：出确认卡 → 中断 → 等人 → 才写库
                    └── Checkpoint ──▶  PostgreSQL
```

业务全在 Java，Python 只管 Agent。模型能调到的工具全是只读的，写接口一个都没给它——所以就算它想乱来也没有入口。

| 谁 | 干什么 | 不干什么 |
|---|---|---|
| Java | 业务数据、权限、事务、审计 | 不做自然语言理解 |
| Python Agent | 理解意图、提取参数、调只读工具、输出提议 | 不碰业务库，不判权限 |
| LangGraph | 固定流程、确认卡、中断恢复 | 不做意图识别 |
| 模型 | 提议 | 不执行 |

## 工具网关

模型只能调白名单里的几个只读工具，工具名和参数名都在白名单里，编出来的名字进不来：

```java
private static final Map<String, List<String>> TOOL_PARAM_KEYS = Map.of(
        "query_stock",        List.of("model_name", "body_type", "sku_id", "dealer_name", "dealer_id"),
        "query_catalog",      List.of("model_name", "body_type"),
        "query_vehicle",      List.of("vin"),
        "query_sales_recent", List.of("days"),
        "query_dealer_order", List.of("status", "days")
);
```

参数白名单不只是防注入，更重要的是防越权。二网传过来的 `dealer_id` 一律不作数，行级权限用登录态重新算。二网只能查自己网点，而且看不到总仓在库台数，只给"可订量"——总仓压了多少货是总店的经营信息，不该让二网看到。

## 防幻觉

模型编数字这事挺吓人的，压了三道：

1. 提示词里写死：涉及库存、销量、订单的事实问题，必须先调工具再回答
2. 工具返回统一带 `ok` 标志，`ok=false` 时模型必须改口说"查不到"，不许补数字
3. 输出用 Pydantic 约束，流程名用 `Literal` 限定，编不出不存在的流程

```python
WorkflowName = Literal["replenish", "transfer", "inbound", "order", "outbound"]
```

## 提议守卫

踩坑最多的地方。用户问"该怎么报货"，模型特别想直接生成报货单；用户说"算了先不报"，模型可能因为句里有"报"字还去执行。

守卫只管两件事：

| 情况 | 处理 |
|---|---|
| 取消词 / 只要建议 / 角色不符 | 直接覆盖模型判断 |
| 报货没有明确执行表达、参数缺失 | 否决提议 |

**没做全量规则路由**。之前试过纯规则识别，覆盖 80% 常见说法没问题，剩下 20% 全是误判——"这个月报了没""先不报了""上次报的那批还没到"，全含"报"字。补规则是个无底洞，而且规则之间还会打架。现在普通理解交给模型，守卫只拦边界情况。

万一守卫漏了，下游还有确认卡和 Java 权限兜底，出不了大事。

## 高风险流程

报货、调拨、入库、下单、出库共用一套结构：

```
parse → fetch(只读) → card(确认卡) → interrupt(等人) → commit(写库)
```

每个流程只提供四个函数，`build_flow()` 只写一次。

```python
def confirm(state: FlowState) -> dict:
    decision = interrupt({"question": f"确认执行 {workflow} 吗？", "card": state.get("card")})
    return {"decision": decision}
```

有个坑：恢复时 `fetch` 节点会重跑，所以 `fetch` 必须只读。另外修订和新建共用同一张图——用户说"改成三台"，不应该是取消旧流程再建新的，那样会有两个 thread、两份 checkpoint、点两次确认。`parse` 读草稿应用变更，后面完全复用。

## Checkpoint

thread_id 直接用了小程序会话 id。刷新页面能续上，服务重启后没确认的流程也还在。代价是多维护一个 Postgres，但确认卡这种要等人的流程，丢了就白瞎了。

## 确认之后

小程序只认 Java 一个域名，resume 走 Java 转发。Java 在这做三件事：用 JWT 解析出的身份覆盖前端传的、写审计日志、把登录态透传给 Python（Python 恢复图后还要回头调 Java 写库）。

权限判断只在 Java 一处做，Python 侧完全不碰——两处都判权限，早晚判出不一样的结果。

## 踩过的坑

**Java 调 Python 一直收到空 body。** 查了半天，两个原因叠一起：JDK HttpClient 默认尝试 h2c 升级，uvicorn 不支持，body 被丢了；环境里配了 `HTTPS_PROXY`，而 Java 不读 `NO_PROXY` 环境变量，本地回环请求也发给代理了。

```java
HttpClient.newBuilder()
        .version(HttpClient.Version.HTTP_1_1)
        .proxy(HttpClient.Builder.NO_PROXY)
        .build();
```

**JSON 列读不出来。** Spring Boot 4 用 Jackson 3（`tools.jackson`），MyBatis-Plus 的 `JacksonTypeHandler` 用 Jackson 2（`com.fasterxml.jackson`），两边配置互不生效。不依赖全局配置，在实体上显式写 `@JsonNaming(SnakeCaseStrategy.class)` 和 `@JsonIgnoreProperties(ignoreUnknown = true)`。

**有货却显示可订 0。** 系统里有两套库存——`stock` 聚合表和 `vehicle` 车辆台账，二者会不同步。后来统一以台账为准，聚合表降级成缓存。两个数据源描述同一件事，必须明确哪个是权威的。

**"就按这个报"生成了 20 项草稿。** 用户本意是报刚提到的 3-5 项。提示词限定了一遍，服务端又加了硬上限——超过 10 项直接拦下让确认范围。可预期的高频误判不能只靠提示词。

## 一些取舍

| 选择 | 放弃的 | 为什么 |
|---|---|---|
| 单 Agent | 多 Agent 分工 | 意图识别一个模型够了，拆开只是把错误从"理解错"变成"路由错" |
| LangGraph 固定流程 | Agent 直接调写接口 | 固定流程能中断、能幂等、能审计到人 |
| PostgreSQL checkpoint | Redis | 要跨重启保留未确认流程 |
| 业务逻辑全在 Java | 部分放 Python | 避免两套权限和事务逻辑 |
| 回答限 100 字 | 详细解答 | 这是小程序，用户问"还有几台"要的就是"2 台" |

## 跑一下

`demo/` 里是一个能独立跑的最小版本，不连数据库、不启 Java、不调模型，用几行假库存数据把守卫和报货流程走一遍：

```bash
cd demo
pip install -r requirements.txt

python flow.py      # 看完整过程：问建议 → 出确认卡 → 人点确认 → 才写库
pytest tests/ -q    # 7 个测试
```

输出里最关键的一行是确认卡出来时的 `写库次数=0`——模型给出提议、出完卡，数据库一个字都没动。人点确认 resume 之后才变成 1。

详细看 [demo/README.md](demo/README.md)。

## 代码

```
demo/                     能独立运行的最小版本 + 测试
python-agent/
├── schemas.py            结构化输出约束
├── agent.py              单 Agent 编排 + 回答后处理
├── proposal_guard.py     提议守卫
├── tools.py              只读工具
└── graphs/
    ├── base.py           统一五段式装配器
    └── replenish.py      报货流程

java-side/
├── AgentToolService.java         工具网关
└── AgentWorkflowController.java  resume 代理
```

## 最后

这个 AI 助手没有改变任何业务流程的权责划分——原来谁能做什么，现在还是谁做，只是入口从表单变成了对话。代价是每笔高风险动作多点一次确认，换来的是不会出现不可逆的误操作。
