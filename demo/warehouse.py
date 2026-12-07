"""假的库存和写库入口。

真实系统里这些操作都在 Java 侧，模型只能经只读工具看到数据。
这里用内存字典模拟，目的只有一个：让测试能明确看到「确认前没写库」。
"""
from __future__ import annotations

from typing import Any

STOCK = {
    1: {"name": "车型A / 平板 / 蓝", "in_stock": 4, "safety": 2},
    2: {"name": "车型B / 平板 / 蓝", "in_stock": 0, "safety": 2},
    3: {"name": "车型C / 平板 / 蓝", "in_stock": 1, "safety": 1},
}


class Warehouse:
    def __init__(self) -> None:
        self.write_count = 0
        self.orders: list[dict[str, Any]] = []

    def query(self, sku_id: int) -> dict:
        row = STOCK.get(sku_id)
        if not row:
            return {"ok": False, "message": f"没有配置 {sku_id}"}
        available = max(row["in_stock"] - row["safety"], 0)
        return {
            "ok": True,
            "sku_id": sku_id,
            "name": row["name"],
            "in_stock": row["in_stock"],
            "safety_stock": row["safety"],
            "available": available,
        }

    def submit(self, items: list[dict]) -> dict:
        """唯一有副作用的入口。测试会盯着 write_count。"""
        self.write_count += 1
        no = f"BH{len(self.orders) + 1:04d}"
        self.orders.append({"no": no, "items": list(items)})
        return {"ok": True, "order_no": no, "item_count": len(items)}
