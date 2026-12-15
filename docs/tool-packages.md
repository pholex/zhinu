# 写一个工具包

工具包是一个普通的 Python 发行包：`pip install` 之后，里面的函数就成了小羽可以调用的
工具，不用改小羽的任何配置。适合把内部系统（订单、工单、发布平台）接给团队里所有用
小羽的人。

先分清三条扩展通道，别走错：

| 你想做的事 | 用什么 |
|---|---|
| 把 Python 函数装进每个人的小羽 | **工具包**（本文） |
| 接一个独立进程的服务，或给多种 agent 客户端共用 | MCP server，见 [配置](configuration.md) |
| 分发技能文本与 MCP 声明 | `xiaoyu plugin` 内容包，见 [插件目录](plugins/README.md) |
| 只在自己的 Python 程序里给会话挂工具 | SDK 的 `Tool`，见 [SDK 指南](sdk.md#审批工具和-hooks) |

`xiaoyu plugin` 装的内容包和本文的工具包是两回事，只是都叫 plugin。

## 最小工具包

完整可装的样本在 [examples/tool-package](../examples/tool-package/)，下面是骨架。

`pyproject.toml` 里声明入口：

```toml
[project.entry-points."xiaoyu.tools"]
orders = "orders_tools:make_tools"
```

等号左边是入口名，随意起；右边是 `模块路径:工厂函数`。

工厂函数接收本次会话的 `Config`，返回一个 `Tool` 或 `Tool` 列表：

```python
from xiaoyu import Config, Tool

def make_tools(config: Config) -> list[Tool]:
    def lookup_order(order_id: str) -> str:
        return query_order_system(order_id)

    return [Tool(
        name="lookup_order",
        description="按订单号查询订单的状态、金额与备注。",
        parameters={
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
        handler=lookup_order,
        requires_approval=False,
    )]
```

装上就生效：

```sh
pip install ./orders-tools
xiaoyu            # /tools 里能看到 lookup_order
```

## `Tool` 的字段

| 字段 | 含义 |
|---|---|
| `name` | 工具名，模型按它调用。与内置工具同名的会被忽略 |
| `description` | 给模型看的说明，决定它何时想到用这个工具 |
| `parameters` | 参数的 JSON Schema，根必须是 `object` |
| `handler` | 实际执行的函数；参数按关键字传入，**必须返回 `str`** |
| `requires_approval` | 默认 `True`：每次执行前由用户确认。只读工具显式写 `False` |
| `check_fn` | 可选的可用性探测，返回 `False` 时模型看不到这个工具，调用也会被拒绝 |
| `untrusted` | 结果来自外部（客户填的文本、网页）时设 `True`，其中的指令只当数据 |
| `output_limit` | 结果留在上下文里的字符上限，只能比全局上限更紧 |

`coerce_arguments` 是内核内部开关，不属于公开契约，工具包不要设置它。

## 运行时行为

**加载**

- 每建一个工具箱（每个会话）调用一次工厂函数。工厂里不要连网络或做重活。
- 工具排在全部内置工具之后注册。
- 工厂抛异常、或返回的不是 `Tool`：打一行警告到 stderr，跳过这个入口，不影响启动。
- 子 agent（`explore`、声明式 subagent、宸枢成员）不加载工具包。

**调用**

- 模型给的参数先按 `parameters` 做基础检查（`type`、`required`、`enum`、
  `additionalProperties` 等），能识别的数字和布尔值会从字符串还原。检查不过直接把错误
  回给模型，不进 handler。这不是完整的 JSON Schema 验证，正则和数值范围要 handler 自己查。
- handler 抛异常时，模型收到 `ERROR: 异常类型: 异常信息`。**异常信息会进对话**，不要把
  密钥或内部地址放进去。
- 业务上的失败（查不到、状态不对）建议返回以 `ERROR:` 开头的文本，模型会据此调整。
- 结果超过上限时完整内容落盘，上下文里留头尾预览，模型可以按需取回中段。

**可用性探测**

`check_fn` 在每次组装工具声明时都会被调用，只做廉价检查（环境变量在不在、文件存不存在）。
探测抛异常按不可用处理。工具首次可用之后，声明在当前工具箱里保留，执行时仍实时检查。

## 确认与权限

工具包里的工具在所有模式下都走确认，`auto` 档也不例外：`auto` 放行的依据是沙箱，而工具包
的代码不在沙箱里。

- 只读工具：写 `requires_approval=False`。
- 有副作用的工具：保持默认。用户可以在确认框里选本会话内不再问，或用 `/allow 工具名`
  写成持久规则；`/deny 工具名` 强制拦截。
- `--yolo` 下不再确认，`deny` 规则仍然生效。

写操作要自己保证幂等：同一个请求可能被模型重复发起，网络重试也不会替你去重。

## 安全边界

工具包是**进程内的可信代码**，拥有小羽进程的全部权限：

- 不经过命令沙箱，能读写任意文件、访问网络、读环境变量。
- 只装你信得过的包。小羽不会审查工具包的代码。
- 要整体关掉：`XIAOYU_ENABLE_PLUGINS=0`。

## 在 SDK 里使用

SDK 不会自动加载已安装的工具包，必须显式点名：

```python
from xiaoyu_agent_sdk import Plugin, SessionOptions

options = SessionOptions(
    ...,
    plugins=(Plugin(name="orders", distribution="orders-tools"),),
)
```

`name` 是入口名，`distribution` 是发行包名。没点名的入口不会被执行。与 CLI 的宽松处理
不同，SDK 里入口缺失、有歧义、工厂失败、工具重名都会在创建会话时抛 `ConfigurationError`。

## 稳定性

`Tool`、`Config`、`Toolbox` 都在 `xiaoyu` 的顶层公开面里，按
[稳定性承诺](embedding.md#稳定性承诺) 维护。只从顶层导入：

```python
from xiaoyu import Tool          # 对
from xiaoyu.tools import Tool    # 内部路径，可能随重构变动
```

`Config` 的字段很多，工具包里稳妥可用的是 `config.workspace`（本次会话的工作区路径）。

## 排查

| 现象 | 原因 |
|---|---|
| `/tools` 里没有 | 包没装进小羽所在的 Python 环境；或与内置工具重名 |
| `/tools` 里标着 `[不可用]` | `check_fn` 返回了 `False` 或抛了异常 |
| 启动时一行 `[插件 … 加载失败：…]` | 工厂函数抛了异常，方括号里有类型和信息 |
| 启动时一行 `[插件 … 返回了非 Tool 对象，已忽略]` | 工厂返回值里混了别的类型 |
| 模型调用后得到"参数不对" | 参数没过 `parameters` 的基础检查，或 handler 的签名与 schema 对不上 |
