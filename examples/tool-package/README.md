# 工具包样本：订单查询与取消

一个可以直接 `pip install` 的工具包，给小羽加两个工具：

| 工具 | 作用 | 确认 |
|---|---|---|
| `lookup_order` | 按订单号查询 | 只读，免确认 |
| `cancel_order` | 取消订单并记录原因 | 每次执行前确认 |

"订单系统"是 `ORDERS_FILE` 指向的一个 JSON 文件，方便离线试。接真实系统时只改
[`src/orders_tools/__init__.py`](src/orders_tools/__init__.py) 里两个 handler 的读写。

## 试一下

```sh
pip install ./examples/tool-package          # 装进小羽所在的 Python 环境
echo '{"A1001": {"status": "paid", "amount": 128.5, "note": ""}}' > /tmp/orders.json
ORDERS_FILE=/tmp/orders.json xiaoyu
```

进去后 `/tools` 能看到两个工具；让它"查一下 A1001，然后取消，原因是重复下单"，
取消那一步会弹确认框。

没设 `ORDERS_FILE` 时两个工具在 `/tools` 里标着 `[不可用]`，模型看不到它们：这是 `check_fn` 的作用。

## 做成自己的

1. 改 `pyproject.toml` 的包名，和 `[project.entry-points."xiaoyu.tools"]` 下的入口。
2. 改 `make_tools` 里的工具定义与 handler。
3. 发到内部包索引，团队成员 `pip install` 即可。

字段含义、运行时行为、确认与安全边界见 [写一个工具包](../../docs/tool-packages.md)。
