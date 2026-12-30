# 会话诊断

`xiaoyu sessions inspect` 只读扫描本地 JSONL，按追加顺序列出用户输入、模型请求、
工具调用与结果、拒绝和压缩事件。不连接模型，不恢复执行，也不修改会话。

```bash
xiaoyu sessions inspect 1
xiaoyu sessions inspect my-session --kind request --errors
xiaoyu sessions inspect ./saved-session.jsonl --turn 2 --raw
xiaoyu sessions inspect 1 --request 3 --json
xiaoyu sessions inspect 1 --tool-call call_123 --raw
xiaoyu sessions inspect 1 --kind compact --kind approval --limit 50
```

引用支持历史列表序号、命名会话、文件名和直接文件路径。`--all` 跨工作区查找。
默认返回过滤后的最后 200 条，可用 `--limit` 调整；表头区分命中总数和实际显示数。

每条记录标出 `L` 物理行号和 `R` 请求序号。请求编号在整个文件中递增，每次重试
独立编号。工具结果按调用 ID 关联到产生它的请求。一个 assistant 记录含多个工具时，
各工具占一条展示行，但 `L` 指向同一个原始记录。没有请求记录的旧日志显示 `R?`。

`--turn` 按非系统注入的用户消息划分输入段，0 是会话前言，1 是首段。
运行中插话也会另起输入段，因此这个编号不是 SDK `run_id`。系统注入消息不增加编号。
诊断展示的是完整追加历史：压缩、清空和回退不会从视图中删除早期记录。

`--kind` 可重复，支持精确事件名和类别：`tool` 匹配调用与结果，`request` 匹配
模型请求，`approval` 匹配放行记录与可识别的拒绝，`compact` 同时匹配开始、结果与结束。
`--errors` 显示失败请求、空补全、以 `ERROR` 开头的工具结果、非零 shell 退出码、
可识别的拒绝以及损坏记录。没有统一错误标志的第三方工具自然语言结果不作猜测。

需要审批的工具调用被放行时记一条 `approval`，`via` 说明凭什么放行：`user`（审批回调
点了头）、`rule`（allow 规则或会话授权）、`auto_mode`（auto 档在沙箱兜得住的范围内
免确认）、`auto_approve`（全自动批准）、`plan_file`（规划态写计划文件）。记录只有
工具名和调用 ID，命令原文在对应的工具调用里。免确认的只读调用不记；旧日志没有这类
记录。`request` 记录的 `cached_tokens` 是该次请求命中服务端前缀缓存的输入量，
端点不报时为 0。

摘要压缩的 `compact_end` 新记录带 `outcome`（`committed` / `skipped` / `failed`）
和 `reason`：`no_history`（无可压历史）、`below_overhead`（压缩开销不划算）、
`would_grow`（候选更大）、`summary_error`（摘要调用失败）、`empty_summary`、
`exception` 或 `reduced`（已生效）。`--errors` 只筛出其中的失败，不把正常跳过当报错；
旧记录没有 `outcome` 时仍按 `ok=false` 判断。
`tokens_before` / `tokens_after` / `tokens_reclaimed` 是本地估算（`token_count_method=estimate`），
表示该次摘要尝试实际返回的历史；放弃候选时回收量为零。`duration_ms` 包含摘要调用与
候选构造，不含后续日志写入。这些新增字段不包含正文、路径或异常原文。

进入摘要调用后还记录转写文本的 `transcript_chars`、`transcript_sampled_chars`、
`transcript_omitted_chars`，以及 `transcript_records`、`transcript_sampled_records`、
`transcript_partial_records`、`transcript_omitted_records`。字符数包含记录间的换行，
不含新插入的省略标记；记录是非空消息转写，上轮摘要另算一条。缩短输入重试时这些数字
对应最后一次尝试。它们衡量的是**已转写文本的二次截取**，不包括工具输出在转写时
已经省掉的内容，也不是完整原始会话的覆盖率。`summary_input_mode` 区分 `transcript`
（使用这份转写）与 `prefix`（主模型成功使用历史前缀，转写覆盖率不适用于实际输入），
`summary_route` 标出该次摘要路由。以上字段可用 `--raw` 或 `--json` 查看。

`explore` 检索子 agent 的历史用完即弃，父会话里只有问题与结论。它每一步的事实
另外旁录成四种事件，`--kind explore` 一次筛出，同一次检索共用一个 `run`：

- `explore_start`：模型、轮数上限 `budget`、问题（截到 300 字符）；
- `explore_request`：第几次请求 `step`、耗时 `ms`、首字延迟、`prompt_tokens` /
  `completion_tokens` / `cached_tokens`，出错时带 `error` 分类；
- `explore_tool`：所属 `step`、工具名、参数（每个值截到 200 字符）、`ok`、耗时 `ms`、
  输出字数 `output_chars`；被拦下的调用带 `denied`；
- `explore_end`：`outcome`（`done` / `no_answer` / `interrupted` / `error`）、请求数、
  工具调用数与失败数、token 合计、总秒数。用户中断时同样写入。

工具输出正文不记，只留字数。这些请求不计入 `R` 请求序号。`--errors` 会筛出失败的
工具调用、出错的请求和没有正常收尾的检索。声明式委托的子 agent 有自己的运行记录，
不走这组事件。

默认摘要至多 240 字符；`--raw` 添加完整记录字段，仍做凭据脱敏与终端控制字符
清理。它会包含记录中的对话、参数与工具正文，不等于仅含运行指标的报告。
`--json` 输出相同结构，适合宿主进一步处理。读取使用固定文件大小边界，检查正在
运行的会话不会持续追随新数据；末尾半行与中段损坏分别报告。外部字节无法解码时
使用替换字符继续读取。

当前持久化日志没有完整审批生命周期，也没有每个流式参数分片。拒绝只按已知
工具结果格式识别；不推断批准时间、审批等待时长、缺失的模型请求或工具耗时。
实时参数生成进度由 `tool.preparing` 事件提供，见[事件契约](embedding.md#事件消费)。

## 聚合一场会话

`xiaoyu sessions analyze` 同样只读，回答的是"整场下来比例如何"。输出只有计数、
用量和工具名，不含对话正文、命令或路径，`--json` 给结构化结果。

```bash
xiaoyu sessions analyze 1
xiaoyu sessions analyze 20261227-002603-58882 --json
```

| 分组 | 看什么 |
|---|---|
| 请求 | 各模型的请求数与输入输出量、失败与重试、首次 / 最后 / 最大的上下文 |
| 缓存 | 整场命中比例，以及整段没命中的请求（输入不少于 20,000 tokens 而命中为 0）各自距上一次请求多久 |
| 工具 | 各工具调用次数、一条回复里发多个调用的条数、异常与被拒的结果、最大的几条结果 |
| 计划 | `update_plan` 次数，以及只改计划、不干别的请求占全部请求的比例 |
| 回答 | 正文收尾的条数、输出总量、中位数与最长一条 |
| 放行与护栏 | 各放行原因的次数，产物对账追问与认作回顾的次数，其他护栏事件计数 |

逐请求的缓存命中和放行原因是后来才开始记的，旧日志对应的分组显示"未记录"。
端点从不报缓存命中时不列"整段没命中"的请求：全是 0 分不清没命中还是不报。

## 复盘历史会话

`xiaoyu sessions review` 从你的追问、质疑和纠正里，找出小羽做得不好的地方。
与上面两个命令不同，它**要调模型**，会把对话内容发给模型供应商。

```bash
xiaoyu sessions review                    # 当前工作区最近 30 天，最多 20 场
xiaoyu sessions review --all --days 90    # 全部工作区，放宽时间
xiaoyu sessions review <会话> <会话>       # 只看点名的几场
xiaoyu sessions review --dry-run          # 只把将要发送的内容写成文件，不发请求
```

每场会话问两次：先只看你说的话，归纳可能的问题；再把那一处前后的原文摆出来，
逐条挑归纳的错，判成立、存疑或不成立。引文对不上原话的直接作废。复核没跑成的
条目算存疑，不算成立。复核同样是模型做的，动手改之前请自己看一眼原会话。

成立的条目还会标一个"落点"，说明这类问题该在哪一层解决。四层按能否根治排：
改工具或默认行为、加自动检查（测试、钩子、护栏）、写进提示词或技能或项目说明、
靠人当场把关。越靠前越不依赖模型下次还记得照做；同一类问题里，落点靠前的排在前面。
落点后面还带两样：要改的是小羽本身还是你这边的脚本、技能或项目说明，以及一句选这一层
的理由。落点也是模型判的，没给或给错就不标；不同模型对同一条的判断可能不一样，理由
站不住就别照着改。

复盘只看历史会话，不知道后来改了什么。每条出处都带会话最后一次写入的日期，日期早的
问题可能已经修过，动手前先核对现状。

清单按"出现在几场会话里"排序，写到用户配置目录的 `reviews/`（`-o` 可改）。它只
产出清单：不改代码、不写记忆、不改提示词。只出现在一场里的问题多半是偶然。

**会发送什么**：你的消息、小羽的回复正文、工具名与参数摘要。工具输出不发。凭据、
IP、邮箱、网址、云资源号、本机用户名在发送前遮盖；项目名、机器名和业务描述会保留。
遮盖靠模式匹配，不保证干净，所以发送前要确认一次，没有终端时必须显式加 `--yes`。

自动挑选时会跳过：用户说话少于 3 句的、同一开头的分叉会话（只留最长的一场），
以及一场里同一开头反复出现的消息（多半是定时任务或脚本发的）。
默认用主模型，`--model` 可换。
