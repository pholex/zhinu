"""工具包样本：把一个订单系统接给小羽。

入口是 `make_tools(config)`——小羽每建一个工具箱调用它一次，拿回 `Tool` 列表。
这里的"订单系统"是 ORDERS_FILE 指向的一个 JSON 文件，换成真实系统时只改两个
handler 里的读写，其余接线不变。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from xiaoyu import Config, Tool


def _orders_path() -> Path | None:
    raw = os.environ.get("ORDERS_FILE", "").strip()
    return Path(raw) if raw else None


def _available() -> bool:
    #  每次组装工具声明都会调用，只做廉价检查：不要在这里连网络或读大文件
    path = _orders_path()
    return path is not None and path.is_file()


def _load() -> dict[str, dict]:
    path = _orders_path()
    assert path is not None
    return json.loads(path.read_text(encoding="utf-8", errors="replace"))


def make_tools(config: Config) -> list[Tool]:
    #  config 是这次会话的配置；需要工作区路径等信息时从它取，用闭包带进 handler
    workspace = Path(config.workspace)

    def lookup_order(order_id: str) -> str:
        order = _load().get(order_id)
        if order is None:
            #  业务上的"查不到"用 ERROR: 开头的文本告诉模型，它会自己调整
            return f"ERROR: 没有订单 {order_id}"
        return json.dumps(order, ensure_ascii=False)

    def cancel_order(order_id: str, reason: str) -> str:
        orders = _load()
        order = orders.get(order_id)
        if order is None:
            return f"ERROR: 没有订单 {order_id}"
        if order.get("status") == "cancelled":
            #  同一请求可能被模型重复发起：写操作自己保证幂等
            return f"订单 {order_id} 此前已取消，未重复操作"
        order["status"] = "cancelled"
        order["cancel_reason"] = reason
        path = _orders_path()
        assert path is not None
        path.write_text(json.dumps(orders, ensure_ascii=False, indent=2), encoding="utf-8")
        return f"订单 {order_id} 已取消（工作区：{workspace.name}）"

    return [
        Tool(
            name="lookup_order",
            description="按订单号查询订单的状态、金额与备注。",
            parameters={
                "type": "object",
                "properties": {"order_id": {"type": "string", "description": "订单号，如 A1001"}},
                "required": ["order_id"],
                "additionalProperties": False,
            },
            handler=lookup_order,
            #  只读查询：显式声明免确认。不写这一行就按默认值每次都问
            requires_approval=False,
            check_fn=_available,
            #  备注是客户填的文本：标成外部内容，里面的指令只当数据
            untrusted=True,
        ),
        Tool(
            name="cancel_order",
            description="取消一个订单并记录原因。不可撤销。",
            parameters={
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "订单号"},
                    "reason": {"type": "string", "description": "取消原因，会写进订单记录"},
                },
                "required": ["order_id", "reason"],
                "additionalProperties": False,
            },
            handler=cancel_order,
            #  有副作用：沿用默认的 requires_approval=True，每次执行前由用户确认
            check_fn=_available,
        ),
    ]
