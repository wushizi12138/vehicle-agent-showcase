package com.dealer.ai.tool;

import com.baomidou.mybatisplus.core.toolkit.Wrappers;
import com.dealer.ai.availability.AvailabilityService;
import com.dealer.ai.order.Order;
import com.dealer.ai.order.mapper.OrderMapper;
import com.dealer.ai.sku.Sku;
import com.dealer.ai.sku.mapper.SkuMapper;
import com.dealer.ai.vehicle.Vehicle;
import com.dealer.ai.vehicle.mapper.VehicleMapper;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;

import java.sql.Timestamp;
import java.time.LocalDateTime;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Agent 只读工具网关。
 *
 * <p>设计要点：
 * <ul>
 *   <li>工具名白名单：不在 {@link #TOOL_PARAM_KEYS} 的工具直接拒绝，模型编造的工具名进不来</li>
 *   <li>参数白名单：每个工具只接受指定参数，防止注入</li>
 *   <li>行级权限：二网只能看自己网点数据，由 {@code user} 决定，Python 传的 dealer_id 不作数</li>
 *   <li>全部只读：不提供任何写操作</li>
 * </ul>
 */
@Service
public class AgentToolService {

    /** 工具名 → 允许的参数名白名单。模型想调不存在的工具或塞多余参数都会被拒。 */
    private static final Map<String, List<String>> TOOL_PARAM_KEYS = Map.of(
            "query_stock", List.of("model_name", "body_type", "sku_id", "dealer_name", "dealer_id"),
            "query_safety_stock", List.of(),
            "query_catalog", List.of("model_name", "body_type"),
            "query_vehicle", List.of("vin"),
            "query_sales_recent", List.of("days"),
            "query_dealer_order", List.of("status", "days")
    );

    private final AvailabilityService availabilityService;
    private final SkuMapper skuMapper;
    private final VehicleMapper vehicleMapper;
    private final OrderMapper orderMapper;
    private final JdbcTemplate jdbc;

    public AgentToolService(AvailabilityService availabilityService,
                            SkuMapper skuMapper,
                            VehicleMapper vehicleMapper,
                            OrderMapper orderMapper,
                            JdbcTemplate jdbc) {
        this.availabilityService = availabilityService;
        this.skuMapper = skuMapper;
        this.vehicleMapper = vehicleMapper;
        this.orderMapper = orderMapper;
        this.jdbc = jdbc;
    }

    /** 工具调用结果：ok=false 时 message 说明原因，模型据此改口而不是编数据。 */
    public record ToolResult(boolean ok, String tool, Object facts, String message) {
        static ToolResult ok(String tool, Object facts) {
            return new ToolResult(true, tool, facts, null);
        }

        static ToolResult fail(String tool, String message) {
            return new ToolResult(false, tool, null, message);
        }
    }

    /**
     * 执行一次只读工具调用。
     *
     * @param name      工具名
     * @param params    模型给的参数（已由 Controller 过滤）
     * @param accountId 当前账号 id
     * @param role      hq / dealer
     * @param dealerId  当前账号所属网点（总店为 null）
     */
    public ToolResult call(String name, Map<String, Object> params,
                           int accountId, String role, Integer dealerId) {
        if (!TOOL_PARAM_KEYS.containsKey(name)) {
            return ToolResult.fail(name, "工具不存在或不允许调用：" + name);
        }
        // 参数白名单：模型塞进来的多余 key 直接拒绝
        for (String key : params.keySet()) {
            if (!TOOL_PARAM_KEYS.get(name).contains(key)) {
                return ToolResult.fail(name, "参数不在白名单内：" + key);
            }
        }

        return switch (name) {
            case "query_stock" -> queryStock(params, role, dealerId);
            case "query_safety_stock" -> querySafetyStock();
            case "query_catalog" -> queryCatalog(params);
            case "query_vehicle" -> queryVehicle(params, role, dealerId);
            case "query_sales_recent" -> querySalesRecent(params, role, dealerId);
            case "query_dealer_order" -> queryDealerOrder(params, role, dealerId);
            default -> ToolResult.fail(name, "工具未实现：" + name);
        };
    }

    /**
     * 库存查询（带网点维度）。
     *
     * <p>权限口径（业务要求）：
     * <ul>
     *   <li>总店：可指定网点查该网点在库，也可不指定查总仓口径</li>
     *   <li>二网：只能查自己网点；总仓在库台数、占用、安全库存一律不返回，
     *       只给「可订量」，避免二网看到总店家底</li>
     * </ul>
     */
    private ToolResult queryStock(Map<String, Object> params, String role, Integer dealerId) {
        Long skuId = asLong(params.get("sku_id"));
        String modelName = asString(params.get("model_name"));
        String bodyType = asString(params.get("body_type"));
        boolean hq = "hq".equals(role);

        // ── 先定位查谁 ──
        Integer scopeDealerId = null;
        String scopeDealerName = "总仓";
        if (hq) {
            Long askedId = asLong(params.get("dealer_id"));
            String askedName = asString(params.get("dealer_name"));
            if (askedId != null || askedName != null) {
                List<Map<String, Object>> ds = askedId != null
                        ? jdbc.queryForList("SELECT id, name FROM dealer WHERE status = 1 AND id = ?", askedId)
                        : jdbc.queryForList("SELECT id, name FROM dealer WHERE status = 1 AND name LIKE ? LIMIT 5",
                                "%" + askedName + "%");
                if (ds.isEmpty()) {
                    return ToolResult.fail("query_stock",
                            "没有找到网点：" + (askedName == null ? askedId : askedName));
                }
                if (ds.size() > 1) {
                    List<String> names = new ArrayList<>();
                    for (Map<String, Object> d : ds) {
                        names.add(String.valueOf(d.get("name")));
                    }
                    return ToolResult.fail("query_stock",
                            "匹配到多个网点，需要确认是哪一个：" + String.join("、", names));
                }
                scopeDealerId = ((Number) ds.get(0).get("id")).intValue();
                scopeDealerName = String.valueOf(ds.get(0).get("name"));
            }
        } else {
            if (dealerId == null) {
                return ToolResult.fail("query_stock", "当前账号未绑定网点，查不到库存");
            }
            scopeDealerId = dealerId;
            List<String> names = jdbc.queryForList("SELECT name FROM dealer WHERE id = ?", String.class, dealerId);
            scopeDealerName = names.isEmpty() ? "本网点" : names.get(0);
        }

        // ── 再定位车型 ──
        List<Sku> skus;
        if (skuId != null) {
            Sku sku = skuMapper.selectById(skuId);
            skus = sku == null ? List.of() : List.of(sku);
        } else {
            skus = skuMapper.selectList(Wrappers.lambdaQuery(Sku.class)
                    .eq(Sku::getStatus, 1)
                    .like(modelName != null, Sku::getModelName, modelName)
                    .eq(bodyType != null, Sku::getBodyType, bodyType));
        }
        if (skus.isEmpty()) {
            return ToolResult.fail("query_stock",
                    modelName == null ? "没有符合条件的车型" : "没有找到匹配的车型：" + modelName);
        }

        List<Map<String, Object>> rows = new ArrayList<>();
        int total = 0;
        boolean filterEmpty = modelName == null && skuId == null;
        for (Sku sku : skus) {
            int inStock;
            if (scopeDealerId != null) {
                inStock = vehicleMapper.selectCount(Wrappers.lambdaQuery(Vehicle.class)
                        .eq(Vehicle::getSkuId, sku.getId())
                        .eq(Vehicle::getHolderType, "dealer")
                        .eq(Vehicle::getHolderId, scopeDealerId)
                        .eq(Vehicle::getStatus, "在库")).intValue();
            } else {
                inStock = availabilityService.available(sku.getId(), null).stockQty();
            }
            // 没指定车型时把 0 台的行滤掉，否则回答会被一堆 0 撑长
            if (filterEmpty && inStock == 0) {
                continue;
            }

            AvailabilityService.Result warehouse = availabilityService.available(sku.getId(), null);
            Map<String, Object> row = new LinkedHashMap<>();
            row.put("sku_id", sku.getId());
            row.put("model_name", sku.getModelName());
            row.put("body_type", sku.getBodyType());
            row.put("color", sku.getColor());
            row.put("in_stock", inStock);
            if (scopeDealerId != null) {
                row.put("scope", scopeDealerName);
                // 二网只给可订量；总店看网点时再给总仓口径，便于判断能不能调
                row.put("orderable", warehouse.available());
                if (hq) {
                    row.put("warehouse_stock", warehouse.stockQty());
                }
            } else {
                row.put("occupied_qty", warehouse.occupiedQty());
                row.put("safety_stock", warehouse.safetyStock());
                row.put("orderable", warehouse.available());
            }
            rows.add(row);
            total += inStock;
        }

        rows.sort((a, b) -> Integer.compare(
                ((Number) b.get("in_stock")).intValue(), ((Number) a.get("in_stock")).intValue()));

        Map<String, Object> facts = new LinkedHashMap<>();
        facts.put("scope", scopeDealerName);
        facts.put("total_in_stock", total);
        facts.put("rows", rows);
        facts.put("note", "in_stock 是「" + scopeDealerName + "」的在库台数；orderable 是能向总店订到的数量。");
        return ToolResult.ok("query_stock", facts);
    }

    private ToolResult querySafetyStock() {
        List<Sku> skus = skuMapper.selectList(Wrappers.lambdaQuery(Sku.class)
                .eq(Sku::getStatus, 1));
        List<Map<String, Object>> rows = new ArrayList<>();
        for (Sku sku : skus) {
            Map<String, Object> row = new LinkedHashMap<>();
            row.put("sku_id", sku.getId());
            row.put("model_name", sku.getModelName());
            row.put("body_type", sku.getBodyType());
            row.put("safety_stock", sku.getSafetyStock());
            rows.add(row);
        }
        return ToolResult.ok("query_safety_stock", rows);
    }

    private ToolResult queryCatalog(Map<String, Object> params) {
        String modelName = asString(params.get("model_name"));
        String bodyType = asString(params.get("body_type"));
        List<Sku> skus = skuMapper.selectList(Wrappers.lambdaQuery(Sku.class)
                .eq(Sku::getStatus, 1)
                .like(modelName != null, Sku::getModelName, modelName)
                .eq(bodyType != null, Sku::getBodyType, bodyType));
        List<Map<String, Object>> rows = new ArrayList<>();
        for (Sku sku : skus) {
            Map<String, Object> row = new LinkedHashMap<>();
            row.put("sku_id", sku.getId());
            row.put("model_name", sku.getModelName());
            row.put("body_type", sku.getBodyType());
            row.put("color", sku.getColor());
            row.put("has_low_high", sku.getHasLowHigh());
            row.put("has_canopy", sku.getHasCanopy());
            row.put("has_bumper", sku.getHasBumper());
            rows.add(row);
        }
        return ToolResult.ok("query_catalog", rows);
    }

    private ToolResult queryVehicle(Map<String, Object> params, String role, Integer dealerId) {
        String vin = asString(params.get("vin"));
        if (vin == null) {
            return ToolResult.fail("query_vehicle", "需要 vin");
        }
        Vehicle v = vehicleMapper.selectOne(Wrappers.lambdaQuery(Vehicle.class)
                .eq(Vehicle::getVin, vin));
        if (v == null) {
            return ToolResult.fail("query_vehicle", "没有找到 VIN：" + vin);
        }
        // 行级权限：二网不能查别的网点的车
        if (!"hq".equals(role) && dealerId != null
                && !dealerId.equals(v.getHolderId())) {
            return ToolResult.fail("query_vehicle", "无权查看该车辆");
        }
        Map<String, Object> row = new LinkedHashMap<>();
        row.put("vin", v.getVin());
        row.put("sku_id", v.getSkuId());
        row.put("status", v.getStatus());
        row.put("holder_type", v.getHolderType());
        row.put("holder_id", v.getHolderId());
        return ToolResult.ok("query_vehicle", row);
    }

    /**
     * 近 N 天销量。
     *
     * <p>口径说明（踩过的坑）：{@code stock_movement} 里早期那批 sale 流水的
     * {@code sku_id} 指向旧主键，车型表重建后主键整体后移，直接 JOIN 会全部落空、
     * 查出来永远是 0。所以零售口径以「已售车辆台账」为准（车是实物，不会错位），
     * 二网视角才回退到流水。
     *
     * <p>这条经验可以推广：两个数据源描述同一事实时，必须明确指定哪一个是权威的。
     */
    private ToolResult querySalesRecent(Map<String, Object> params, String role, Integer dealerId) {
        int days = Math.max(1, Math.min(asInt(params.get("days"), 30), 365));
        Timestamp cutoff = Timestamp.valueOf(LocalDateTime.now().minusDays(days));

        List<Map<String, Object>> rows = new ArrayList<>();
        int total = 0;

        if ("hq".equals(role)) {
            // 总店：全网已售车辆，按配置聚合
            String sql = """
                    SELECT v.sku_id, s.model_name, s.body_type, s.color, COUNT(*) AS qty
                      FROM vehicle v
                      JOIN sku s ON s.id = v.sku_id
                     WHERE v.status = '已售'
                       AND COALESCE(v.sale_date, DATE(v.outbound_at), DATE(v.updated_at)) >= ?
                     GROUP BY v.sku_id, s.model_name, s.body_type, s.color
                     ORDER BY qty DESC LIMIT 15
                    """;
            for (Map<String, Object> r : jdbc.queryForList(sql, cutoff.toLocalDateTime().toLocalDate())) {
                Map<String, Object> row = new LinkedHashMap<>();
                row.put("sku_id", r.get("sku_id"));
                row.put("model_name", r.get("model_name"));
                row.put("body_type", r.get("body_type"));
                row.put("color", r.get("color"));
                int qty = r.get("qty") instanceof Number n ? n.intValue() : 0;
                row.put("qty", qty);
                rows.add(row);
                total += qty;
            }
        } else {
            // 二网：只看自己网点卖出的（流水里 from_holder 是自己）
            if (dealerId == null) {
                return ToolResult.fail("query_sales_recent", "当前账号未绑定网点，查不到销量");
            }
            String sql = """
                    SELECT m.sku_id, s.model_name, s.body_type, s.color, SUM(m.qty) AS qty
                      FROM stock_movement m
                      LEFT JOIN sku s ON s.id = m.sku_id
                     WHERE m.biz_type = 'sale' AND m.created_at >= ?
                       AND m.from_holder_type = 'dealer' AND m.from_holder_id = ?
                     GROUP BY m.sku_id, s.model_name, s.body_type, s.color
                     ORDER BY qty DESC LIMIT 15
                    """;
            for (Map<String, Object> r : jdbc.queryForList(sql, cutoff, dealerId)) {
                Map<String, Object> row = new LinkedHashMap<>();
                row.put("sku_id", r.get("sku_id"));
                row.put("model_name", r.get("model_name") == null ? "历史配置" : r.get("model_name"));
                row.put("body_type", r.get("body_type"));
                row.put("color", r.get("color"));
                int qty = r.get("qty") instanceof Number n ? n.intValue() : 0;
                row.put("qty", qty);
                rows.add(row);
                total += qty;
            }
        }

        Map<String, Object> facts = new LinkedHashMap<>();
        facts.put("days", days);
        facts.put("scope", "hq".equals(role) ? "全网" : "本网点");
        facts.put("total_qty", total);
        facts.put("rows", rows);
        facts.put("note", rows.isEmpty()
                ? "近" + days + "天没有零售出库记录，销量为 0"
                : "按配置统计的零售台数，已按销量从高到低排序");
        return ToolResult.ok("query_sales_recent", facts);
    }

    private ToolResult queryDealerOrder(Map<String, Object> params, String role, Integer dealerId) {
        String status = asString(params.get("status"));
        int days = asInt(params.get("days"), 30);

        var query = Wrappers.lambdaQuery(Order.class)
                .ge(Order::getCreatedAt, LocalDateTime.now().minusDays(days));
        // 行级权限：二网只能看自己的单
        if (!"hq".equals(role)) {
            if (dealerId == null) {
                return ToolResult.fail("query_dealer_order", "当前账号未绑定网点");
            }
            query.eq(Order::getDealerId, dealerId.longValue());
        }
        if (status != null) {
            query.eq(Order::getStatus, status);
        }
        List<Order> orders = orderMapper.selectList(query);
        List<Map<String, Object>> rows = new ArrayList<>();
        for (Order o : orders) {
            Map<String, Object> row = new LinkedHashMap<>();
            row.put("order_id", o.getId());
            row.put("order_no", o.getOrderNo());
            row.put("status", o.getStatus());
            row.put("dealer_id", o.getDealerId());
            row.put("created_at", o.getCreatedAt());
            rows.add(row);
        }
        return ToolResult.ok("query_dealer_order", rows);
    }

    private static String asString(Object v) {
        if (v == null) return null;
        String s = String.valueOf(v).trim();
        return s.isEmpty() ? null : s;
    }

    private static Long asLong(Object v) {
        if (v == null) return null;
        if (v instanceof Number n) return n.longValue();
        try {
            return Long.parseLong(String.valueOf(v).trim());
        } catch (NumberFormatException e) {
            return null;
        }
    }

    private static int asInt(Object v, int fallback) {
        if (v == null) return fallback;
        if (v instanceof Number n) return n.intValue();
        try {
            return Integer.parseInt(String.valueOf(v).trim());
        } catch (NumberFormatException e) {
            return fallback;
        }
    }
}
