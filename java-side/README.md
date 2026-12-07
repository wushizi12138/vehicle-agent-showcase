# Java 侧

模型约束的落地点。这两个文件解释了"为什么模型拿不到越权数据"和"为什么执行权在人手里"。

## 文件说明

| 文件 | 作用 |
|---|---|
| `AgentToolService.java` | 工具网关：工具名白名单 + 参数白名单 + 行级权限 |
| `AgentWorkflowController.java` | resume 代理：身份校验 + 审计 + 转发 |

## AgentToolService：三层过滤

```
Python 发来 {name: "query_stock", params: {...}}
        │
        ▼
   ┌─────────────────┐
   │ 工具名白名单     │  不在表里 → 拒绝（"工具不存在或不允许调用"）
   └────────┬────────┘
            ▼
   ┌─────────────────┐
   │ 参数名白名单     │  出现未声明的 key → 拒绝（"参数不在白名单内"）
   └────────┬────────┘
            ▼
   ┌─────────────────┐
   │ 行级权限         │  用 CurrentUser 覆盖入参里的身份
   └────────┬────────┘
            ▼
        返回 ToolResult(ok, facts, message)
```

第三层最容易做错。代码里是这样的：

```java
private ToolResult queryStock(Map<String, Object> params, String role, Integer dealerId) {
    ...
    if (hq) {
        // 只有总店分支才读 params 里的 dealer_id / dealer_name
        String askedName = asString(params.get("dealer_name"));
        ...
    } else {
        // 二网分支：dealerId 是方法参数，来自 CurrentUser
        scopeDealerId = dealerId;
    }
```

`dealerId` 从 `CurrentUser` 传下来，`params.get("dealer_id")` 只在总店分支里被读取。这意味着二网**在协议层面就无法**指定要查哪个网点——不是校验后拒绝，而是根本走不到那条分支。

## AgentWorkflowController：两个必须的设置

```java
this.httpClient = HttpClient.newBuilder()
        .version(HttpClient.Version.HTTP_1_1)   // 不做 h2c 升级
        .proxy(HttpClient.Builder.NO_PROXY)     // 本地回环不走代理
        .connectTimeout(Duration.ofSeconds(10))
        .build();
```

这两个设置各自对应一个真实的坑，详见 [../docs/decisions.md](../docs/decisions.md#坑-1java-调-python-一直收到空-body)：

- **h2c 升级**：JDK 默认先试 HTTP/2 明文升级，uvicorn 不支持，body 会被丢掉
- **系统代理**：Java 的 `ProxySelector` 读系统代理，但**不读 `NO_PROXY` 环境变量**，`127.0.0.1` 也会被发给代理

另外这里刻意注入了服务端解析出的身份：

```java
payload.put("_account_id", user.accountId());
payload.put("_role", user.role());
payload.put("_dealer_id", user.dealerId());
```

带下划线前缀是有意的——这些字段只能由 Java 写，Python 侧只读。真实业务参数用不带前缀的 key，两边不会撞。

## 依赖的模块

```java
import com.dealer.ai.order.Order;              // 订单实体
import com.dealer.ai.sku.Sku;                  // 车型配置（SKU）
import com.dealer.ai.vehicle.Vehicle;          // 车辆台账（一台一行，带 VIN）
import com.dealer.ai.availability.AvailabilityService;  // 可订量计算
import com.dealer.ai.security.CurrentUser;     // JWT 解析出的当前用户
```

## 关于库存的两个口径

`AgentToolService` 里有一个注释值得单独看：

> 零售口径以「已售车辆台账」为准（车是实物，不会错位），二网视角才回退到流水。

系统里曾有 `stock`（聚合数量表）和 `vehicle`（车辆台账）两个数据源，二者会不同步。最终统一到 `vehicle`：**一台车一行，不可能错位**。聚合表只作缓存。

代价是查询稍慢（要 `COUNT(*)` 而不是读一行），换来的是"总仓有 4 台却显示 0 台"这类问题不再出现。
