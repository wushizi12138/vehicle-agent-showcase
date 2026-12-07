# 技术决策与踩坑记录

选型理由、放弃的方案、以及文档里查不到的那类问题。

---

## 一、为什么守卫不做全量规则路由

**背景**：最初版本是纯规则的意图识别——命中"报货"就启动报货流程，命中"库存"就查库存。覆盖了大约 80% 的常见说法。

**问题出在剩下 20%**：

- "这个月报了没" → 含"报"，被判成执行
- "报货有什么建议" → 含"报"，被判成执行
- "先不报了" → 含"报"，被判成执行
- "上次报的那批到现在还没到" → 含"报"，被判成执行

补规则的过程是无限的：每加一条规则，就多一批新的误判，而且规则之间会互相覆盖。最后规则表比模型本身还难维护。

**现在的做法**：普通理解交给模型，守卫只在两处介入——边界覆盖和误判否决。

```python
# 只处理"明确不该执行"和"明显判错"的两种情况
if is_cancel(text):        return GuardResult(action="cancel")
if is_advice_only(text):   return GuardResult(action="advice")
...
if proposal.workflow == "replenish" and not is_execute(text):
    return GuardResult(action="advice", reason="rule_veto_replenish")
```

**为什么这样就够**：即使守卫漏了，下游还有两道闸——确认卡（用户看到才知道要执行什么）和 Java 权限（二网发不起总店流程）。**纵深防御比单点完美更重要。**

---

## 二、模型编数字怎么防

模型在业务系统里最大的问题是"看起来很自信地编"。三道约束：

### 1. 提示词铁律

```
涉及库存、销量、订单、车型配置、车辆状态等业务事实时，
必须先调用工具查询，禁止凭记忆或常识回答。
工具返回 ok=false 或查询失败时，如实说明查不到，不要编造数字。
```

### 2. 工具返回结构化成功标志

工具不返回裸数据，返回带 `ok` 字段的结构：

```json
{"ok": true,  "tool": "query_stock", "facts": {...}, "message": null}
{"ok": false, "tool": "query_stock", "facts": null, "message": "没有找到匹配的车型：XX"}
```

模型看到 `ok=false` 时倾向于说"查不到"，比让它自己判断"这个结果是不是空的"可靠得多。

### 3. 结构化输出用 Literal 限定

```python
WorkflowName = Literal["replenish", "transfer", "inbound", "order", "outbound"]
```

模型编不出 `"refund"`、`"delete_all"` 这类不存在的流程名——Pydantic 校验会直接失败，服务端拿到的是空提议而不是一个要执行的错误指令。

### 仍会翻车的地方

模型偶尔会说"共 3 个配置"，但工具只返回了 2 行。所以提示词里加了一条：

> 说配置个数必须以工具返回的行数为准。返回 2 行就说"两个配置"，不要凭印象说"三个"；数不准就说"有几个配置"，别报数字。

这不是根治，是把"编数字"降级成"不给数字"。

---

## 三、踩坑记录

### 坑 1：Java 调 Python 一直收到空 body

**现象**：Python 报 422，日志显示请求体为空；Java 侧明明设了 `Content-Length`。

**排查过程**：

1. 先用 Postman 直连 Python → 正常，排除 Python 侧问题
2. 用 curl 从 Java 所在机器调 → 正常，排除网络
3. 抓包发现 Java 发出的请求带 `Upgrade: h2c` 头
4. 关掉 h2c 后仍失败，再查环境变量发现配了 `HTTPS_PROXY`

**两个根因叠加**：

| 根因 | 机制 |
|---|---|
| h2c 升级 | JDK `HttpClient` 默认先尝试 HTTP/2 明文升级；uvicorn 不支持，收到升级请求后连接状态错乱，后续 body 被丢弃 |
| 系统代理 | Java 的默认 `ProxySelector` 读系统代理设置，但**不读 `NO_PROXY` 环境变量**，所以 `127.0.0.1` 也被发到代理 |

**解法**：

```java
HttpClient.newBuilder()
        .version(HttpClient.Version.HTTP_1_1)
        .proxy(HttpClient.Builder.NO_PROXY)
        .build();
```

顺带放弃了 Spring `RestClient`：在 Spring Boot 4 + Jackson 3 的组合下，它写 body 会出现"声明了 Content-Length 但不发字节"的问题。用 JDK 原生 `HttpClient` 反而稳。

**教训**：跨语言调用出问题时，先怀疑协议协商和代理，而不是业务代码。

---

### 坑 2：JSON 列反序列化报未知字段

**现象**：草稿表的 `items` 是 JSON 列，读出来报 `Unrecognized field "sku_id"`。

**根因**：Spring Boot 4 默认用 Jackson 3（`tools.jackson`），而 MyBatis-Plus 的 `JacksonTypeHandler` 依赖 Jackson 2（`com.fasterxml.jackson`）。两个 Jackson 并存时，各自的配置互不生效——Spring 那边配了 snake_case 策略，MyBatis-Plus 用的那个实例并不知道。

**解法**：不依赖全局配置，在实体上显式声明：

```java
@TableName(value = "agent_draft", autoResultMap = true)
@JsonNaming(SnakeCaseStrategy.class)
@JsonIgnoreProperties(ignoreUnknown = true)
public class AgentDraft { ... }
```

三个注解缺一不可：

- `autoResultMap = true` 才会走 TypeHandler
- `@JsonNaming` 解决 snake_case 映射
- `@JsonIgnoreProperties(ignoreUnknown = true)` 让字段增删不炸

---

### 坑 3：可订量算出来是 0，但仓库明明有货

**现象**：某配置总仓停了 4 台，接口返回"可订 0 台"。

**根因**：系统里有两套库存描述——

| 数据源 | 形态 | 特点 |
|---|---|---|
| `stock` | 按「持有方 + 配置」聚合的数量行 | 查询快，但会因历史迁移、测试操作留下脏行 |
| `vehicle` | 一台车一行，带 VIN | 精确，是权威台账 |

新写的查询读了 `stock`，而权威计算（`AvailabilityService`）读的是 `vehicle`，两边不一致。

**解法**：统一以台账为准。`available()`、目录、发货就绪、候选配置卡四处全部改成数 `vehicle`；`stock` 降级为缓存，不再作为权威源。

**可推广的经验**：**任何时候两个数据源描述同一事实，必须明确指定哪个是权威的**。不指定，迟早不一致。

---

### 坑 4：模型把"就按这个报"理解成整张清单

**现象**：用户看了 20 项报货建议，说"就按这个报"，结果生成了 20 项草稿。用户本意是报刚提到的 3-5 项。

**为什么提示词不够**：这是可预期的高频误判，模型在上下文里看到完整清单，很难只挑出"用户真正关心的那几项"。

**解法：两道收敛**

1. 提示词：「只报上一条回答里列出的那几项（通常 3-5 项），不要把建议清单全部塞进 items」
2. 服务端兜底：明细超过 10 项直接拦下，返回"请先确认范围"

```python
MAX_ITEMS = 10
if len(draft_items) > MAX_ITEMS:
    return "这次要报的项有点多（{n} 项），先用一句话确认范围，我再生成。"
```

**原则**：**可预期的高频误判必须在代码里拦，不能只靠提示词。**

---

### 坑 5：同一句话渲染出两个气泡

**现象**：二网助手里，用户自己发的每条消息显示两遍。

**根因**：模板里有两段配对逻辑

```xml
<view wx:if="{{item.role==='user'}}">{{item.text}}</view>
<view wx:if="{{item.role==='ai'}}"> ...卡片区... </view>
<view wx:else>{{item.text}}</view>   <!-- 遗留的这一行 -->
```

`wx:else` 和最近的 `wx:if="role==='ai'"` 配对，所以 user 消息同时命中第一个 `wx:if` 和这个 `wx:else`。

**教训**：`wx:else` 是"就近配对"的，在多个 `wx:if` 并列时极易出错。删除这行即可——数据层没问题（数据库里只有一条）。

---

### 坑 6：回答气泡占两屏

**现象**：模型的回答在小程序里行距很大，一条消息要滑两屏。

**根因**：模型很爱输出 Markdown 风格的空行和 `**加粗**`，而小程序气泡用了 `white-space: pre-wrap`，原样渲染。

**解法：三层一起改**

1. 提示词加硬排版规则（不许空行、不许 Markdown、清单最多 4 行、100 字内）
2. 服务端 `normalize_answer()` 后处理：去 `**`、压连续空行、`- ` 收敛成 `· `
3. 前端 `line-height` 从 1.65 调到 1.5

只改一层都不够——提示词管不住 100%，后处理管不住历史消息，样式管不住内容本身。

---

## 四、其他取舍

### 为什么 checkpoint 用 Postgres 而不是 Redis

- 需要**跨重启保留未确认流程**。Redis 默认不持久化，要额外配 RDB/AOF 并接受丢数据窗口
- Postgres 的 `PostgresSaver` 开箱即用，`setup()` 建表即可
- 代价是多一个中间件，但业务库是 MySQL，Postgres 只服务 Agent，隔离干净

### 为什么 thread_id 直接用会话 id

用户刷新页面、换设备登录，只要能拿到同一个 session_id 就能续上未完成的流程。如果另生成一个 UUID，就得维护"会话 → 线程"的映射表，纯属多余。

### 为什么不给 Agent 开写接口

即使加了权限校验，模型直接调写接口仍有三个问题：

1. 无法中断（模型决定做了就做了）
2. 无法幂等（重试会重复创建）
3. 无法审计到"人"（日志里只有模型，没有确认者）

用固定流程包一层，这三个问题一次解决。

### 为什么回复要限制在 100 字

这是移动端，不是聊天网页。用户在小程序里问"还有几台"，需要的是"2 台"，不是一段分析。限制字数倒逼模型先说结论。

副作用是信息量不够——所以清单类回答放宽到 4 行，每行一句。
