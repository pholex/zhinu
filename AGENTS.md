# 给在本仓库里工作的 agent

你在 `xiaoyu`（PyPI 包名 `xiaoyu-agent`，导入名 `xiaoyu`）的源码仓里。开工前读这几处：

- **开发者文档**：`docs/internal/DEVELOPMENT.md`（本机内部文档，不入库；没有它就看
  `docs/` 下各篇与本文件）。
- **安全模型**：[docs/security.md](docs/security.md)——改审批 / 沙箱 / 权限推导前必读。
- **公开 API 冻结面**：[docs/embedding.md](docs/embedding.md)。顶层 `xiaoyu.__all__`
  的名字受 semver 承诺保护，加公开名必须同步那份清单（有测试拦）。

## 测试

```bash
.venv/bin/python -P -m unittest discover -s tests -t .      # 全量，约 2–3 分钟，不打网络
.venv/bin/python -P -m unittest tests.test_xxx -v             # 单个文件
```

- 用 venv 自带的 unittest，**仓库刻意不装 pytest**，别引入。
- 在仓库根目录跑，并带 `PYTHONPATH=<仓库绝对路径>`（`-P` 不把 cwd 放进 sys.path）。
- `tests_ai/`（markdown 不变量审计、第一人称自测清单）和 `experiments/` **真调模型，
  不进 CI**；只在本机按需跑。
- `tests/wheel_smoke.py` 不是 unittest 用例：要先 `python -m build`，CI 的 build job 调它。
- 改了会话 / 工具 / 权限相关代码，跑一遍全量；只改文档可以不跑。
- **改动弄红了已有测试，不直接改测试让它过**：是回归就修代码；像是无意的行为变化就先
  报给维护者；契约确实有意变了才改测试，并在提交正文写明为什么变。
- **新测试先确认在修复前是红的**：把修复撤掉跑一遍（或先写测试再写修复），看到它失败
  再提交。一个从没红过的测试证明不了它在拦什么。
- 提交前想把 CI 那一套在本地过一遍：`.venv/bin/python scripts/verify.py`（与 ci.yml 同序：
  全量单测 → build → twine → wheel 冒烟 → pip-audit → 密钥扫描；`--list` 看计划、
  `--only <step>` 只跑一步，缺工具的步骤 SKIP 并告诉你怎么装）。

## 分析用户的会话

用户给出会话 id（开场和退出时那行 `接回本会话：xiaoyu resume <id>` 里的 id，即会话文件名）
时，用它取这场会话的完整记录，别去猜目录：

```bash
xiaoyu sessions export <id> --format json   # 对话正文 + 工具调用摘要，不含 system 提示
xiaoyu sessions inspect <id> --errors       # 执行时间线：请求、工具错误、拒绝、压缩；--raw 展开记录、--json 结构化
xiaoyu sessions analyze <id>                # 整场的聚合数字：计划占比、并行批次、缓存未命中、回答长度、放行与护栏
xiaoyu sessions review                      # 复盘最近的会话，出改进清单；要调模型，发送前会确认
```

id 精确到文件，在哪个目录跑都找得到；记录可能含用户隐私，只用于分析问题。

## 提交纪律

- **不在 `main` 上直接提交**：改动在 feature 分支上提交，默认不主动合入 `main`。
  维护者在当前会话明确授权将指定分支或提交合入本地 `main` 后，agent 可代为执行，无需重复确认。
  若待合入内容自授权后发生变化、无法按约定方式合并或出现冲突，停止并报告，不自行扩大范围或解决冲突。
  本地合并授权不包含推送或发布。
- commit message 中文，`type(scope): 说明` 风格（feat / fix / docs / chore / refactor /
  test）；正文说清"为什么"，不复述 diff。
- **不加 `Co-Authored-By` 之类的 trailer。**
- **不在代码、注释、commit、文档里出现任何同类产品的名字**：外来的思路写成自己的
  设计理由。pre-commit hook 有词表，命中会拒绝提交——被拒就改措辞，不要跳过检查。
  用户批准的精确例外：`https://api.githubcopilot.com/mcp/`，仅用于 GitHub 官方
  MCP 服务地址。只豁免完整地址，不豁免域名、其他路径、查询参数或同一行的其他内容；
  暂存内容和提交说明使用同一例外规则。
- 不用 `git stash`（worktree 之间共享）；不 push，push 由人做。
- **每轮验收完成就做本地提交**：在 feature 分支按可独立解释、可验证的改动边界提交，
  不把已验收的多轮成果长期留在工作区。提交正文记录目的、验证结果与已知限制，
  交付时报告 commit ID；本地 commit 不代表获准 push、合并或发布。
- 版本号与构建编号不能替代提交记录。补录历史积累时建立真实的当前基线，
  不伪造中间版本提交或历史验收；日志与安装包仍不入库。
- 生成产物、`docs/internal/`、`.env`、本机数据不入库（见 `.gitignore`）。

## 风格与边界

- 单进程、不并发、零非必要依赖：运行期核心依赖只有 pyproject `dependencies` 里那几个，
  加依赖要有不得不加的理由并同步 `tests/wheel_smoke.py` 的计数。
- 工具输出、配置、会话文件的解码一律有 `errors="replace"` 兜底；外部字节不裸抛
  `UnicodeDecodeError`（`tests_ai/test_encoding.md` 守着）。
- 核心模块不 import `rich` / `prompt_toolkit`，TUI 只住在 `xiaoyu/tui.py` 与
  `xiaoyu/tui_live.py`（常驻输入区前端，默认启用；`--classic` 回到前者）
  （`tests_ai/test_layering.md` 守着）。
- 新护栏先问能不能关、怎么关（`xiaoyu/guardrails.py` 一张表）；硬红线那层刻意无开关。
- 改了 `.github/workflows/`：action 一律钉 commit SHA 并注释版本号。

## 单一事实源

下面这些东西各只在一处声明，别处都从它渲染或与它对账；改之前先找到那一处，
再看最后一列有没有测试替你拦漂移（写「无」的要靠自己核对）。

| 关注点 | 声明在哪 | 谁消费 | 哪个测试拦 |
|---|---|---|---|
| 护栏开关层（`--unguarded` 能关哪几层、怎么单独关） | `xiaoyu/guardrails.py` 的 `LAYERS` / `KEPT` | `cli.py` 解析与横幅（`guardrails.notice`）；`docs/security.md`「放开护栏」 | `tests/test_guardrails.py::TableTest`（每层是 `Config` 字段且关值≠出厂值、横幅列全 `KEPT`）；文档一节无对账 |
| 公开 API | `xiaoyu/__init__.py` 的 `_EXPORTS` / `__all__` ↔ `docs/embedding.md`「公开面清单」 | 嵌入宿主、SDK | `tests/test_public_api.py::TestDocContract`（**双向**：漏写文档或表里多出没承诺的名字都失败） |
| 运行期依赖数、wheel 体积上限 | `pyproject.toml` 的 `dependencies` ↔ `tests/wheel_smoke.py` 的 `RUNTIME_DEPENDENCY_COUNT` / `WHEEL_SIZE_CAP` | `pip install xiaoyu-agent` 的用户 | `tests/wheel_smoke.py` 第 0 步（CI build job 调，本地 `scripts/verify.py`） |
| CI 装哪些可选扩展 | `pyproject.toml` 的 `optional-dependencies` ↔ `.github/workflows/ci.yml` 的安装行 | CI 的 test job（缺扩展时依赖它的用例是跳过而不是失败） | `tests/test_ci_extras.py`（新增扩展漏装、安装行写了不存在的扩展都失败；有意不装的登记在它的 `NOT_INSTALLED_IN_CI`） |
| 命令 wrapper 与透传运行器名单 | `xiaoyu/command_check.py` 的 `WRAPPER_NAMES` / `RUNNER_SUBCOMMANDS` / `RUNNER_HEADS` | `permissions.py`（授权范围、allow 规则按内层命令判、会话授权探针） | `tests/test_command_check.py`（运行器剥开、注入看穿）、`tests/test_permissions.py`（runner 规则按内层命令判）；本机下游 channels 仓另有回归 |
| 按键表 | `xiaoyu/keys.py` 的 `BINDINGS` | `tui.py` 按表注册按键、首屏速览 `hint_line`、轮播 `tips`、菜单提示；`cli.py` 的 `/keys` 打 `help_text` | `tests/test_keys.py`（注册只能来自表、`/keys` 覆盖每个 `show` 项、速览行覆盖前缀） |
| hooks 事件表 | `xiaoyu/hooks.py` 的 `EVENTS`（带工具名的子集 `TOOL_EVENTS`） | `hooks.toml` 的准入校验；`docs/configuration.md`「生命周期钩子」事件表 | `tests/test_hooks.py::test_events_table_covers_every_event_the_kernel_fires`（扫源码里每个 `fire("X")` 字面量）；文档表无对账 |
| 斜杠命令 | `xiaoyu/cli.py` 的 `SLASH_COMMANDS` | `/help`、TUI 补全、ACP `available_commands_update`（`acp.py` 只列名字、描述从这里取，缺键直接 KeyError） | `tests/test_goal.py`（登记即出现在 /help 与补全）、`tests/test_e2e_acp.py`（广告载荷） |
| 环境变量与开关 | `docs/configuration.md`「变量总表」；读取点散在 `xiaoyu/config.py` 等处 | 用户、`xiaoyu doctor` 的提示 | `tests/test_env_table.py`（**双向**：代码读了表里没有、表里有代码没人读都失败；不给用户设的登记在它的 `NOT_USER_FACING`）。测试隔离不在它管的范围：新开关仍要自己在 `tests/test_e2e_scripted.py` 的 `env_for`、`tests/wheel_smoke.py` 的 `clean_env` 里关掉 |
| serve 的响应与事件形状 | `xiaoyu/serve_models.py`（只进 OpenAPI schema，运行期不校验；内核事件的模型从 `events.py` 的 dataclass 生成） | `/openapi.json`、`--print-openapi`；`docs/http-api.md`「响应形状与类型生成」 | `tests/test_serve_models.py`（真实响应逐个按模型校验，多出未声明字段即失败；每个操作须登记为已挂模型 / 无响应体 / 待补；代码发得出的事件 kind 与有模型的 kind 完全一致）；文档里的模型对照表无对账 |
| 内置技能（随包分发的 SKILL.md） | `xiaoyu/builtin_skills/<名字>/SKILL.md` ↔ `pyproject.toml` 的 `package-data`、`tests/wheel_smoke.py` 的 `RUNTIME_DATA`、`scripts/build_sdk.py` 的 `RUNTIME_ASSETS` | 技能扫描（`skills.BUILTIN_DIR`，排在所有来源之后，用户同名的胜出）；提示词里点名 playbook 的几处 | `tests/test_skills.py::BuiltinSkillsTest`（在场、垫底、被盖时不报撞名、隔离开关下不混入）；`tests/wheel_smoke.py`（装出来的包里有这个文件）；`tests/test_sdk_release.py`（冒烟要求的数据文件，发布校验都放行） |
| 发版说明 | `docs/releases/<版本>.md`，由 `scripts/release_notes.py` 生成 | `release.yml` 的 `gh release create`（文件不存在退回自动生成） | `tests/test_release_notes.py`（分组与退化路径）；`scripts/release.py --dry-run` 查文件在不在 |

常见改动的食谱：

- **加一个 env 开关**：在 `config.py` 照现有 `XIAOYU_ENABLE_*` 的读法加读取 →
  `docs/configuration.md` 变量总表加一行（漏了 `tests.test_env_table` 会失败）→ 若它是一层护栏，登记到 `guardrails.LAYERS`
  → 测试隔离里关掉它（上表「环境变量」一行）。
- **加一个公开名**：`xiaoyu/__init__.py` 的 `_EXPORTS` 加一项（懒导出，别在顶层急切
  import）→ `docs/embedding.md`「公开面清单」加同名一行 → 跑 `tests.test_public_api`。
- **加一个运行期依赖**：先问能不能不加；要加就在 `pyproject.toml` 精确锁版本 →
  `tests/wheel_smoke.py` 的 `RUNTIME_DEPENDENCY_COUNT` 同步 +1 → commit 正文写为什么
  不得不加。可选能力走 `optional-dependencies` 的 extra，不动计数。
- **加一个 hook 事件**：`hooks.py` 的 `EVENTS` 加名字（带工具名就同时进 `TOOL_EVENTS`）
  → 内核里 `engine.fire("新事件", payload)` → `docs/configuration.md` 事件表加一行
  （时机、拦截语义、payload 字段）→ `tests/test_hooks.py` 补用例。
- **给 serve 加端点或改响应字段**：响应形状写进 `xiaoyu/serve_models.py`，路由上挂
  `responses=shape.ok(shape.模型名)` → `tests/test_serve_models.py` 的 `TYPED` 登记一行并在
  流程用例里真实请求一次（暂不建模就登记进 `BACKLOG`）。serve 新 publish 一种事件 kind，
  要在 `serve_models.py` 加对应模型，否则 kind 对账用例失败。
- **加一个斜杠命令**：`cli.py` 的 `SLASH_COMMANDS` 加键值 → `handle_slash` 实现 →
  要给 ACP 客户端用就进 `acp.py` 的 `_ACP_COMMANDS` → 日常高频的才进两份 README
  的「常用命令」表（`README.md` 与 `README.zh-CN.md` 各补一行）。

## 发版

一条命令 + 一次 push，之后无人值守（细节见 `.agents/skills/release-checklist/SKILL.md`）：

```bash
.venv/bin/python scripts/release.py 0.72.0      # 或 --bump patch / minor；先 --dry-run 看预检
git push --atomic origin main v0.72.0           # 推 main 与 tag 一次走，由人做
```

`release.py` 预检（在 main、干净、HEAD == origin/main、版本号大于当前 / 所有 tag / PyPI
已发布、自上版有提交、公开文档没有「尚未发布」、父提交 CI 绿）→ 改 `__version__` →
同步 SDK 子包的版本号副本
（`packages/xiaoyu-agent-sdk/src/xiaoyu_agent_sdk/_version.py`，有测试拦它与主包不一致）→
`scripts/release_notes.py` 生成发版说明（「行为变化」从 commit 正文 `行为变化:` footer 抽，
「本版验证」取最近一次 nightly 自测）→ 同步 `docs/acp-registry/agent.json` 钉版本 →
提交 `chore(release): X.Y.Z` → 打带注释的 tag。它绝不 push。
推上去后 release.yml 等同一提交的 ci.yml / sdk.yml 结论（`scripts/ci_gate.py`，不重跑），
绿了就发 PyPI、建 GitHub Release；红了版本号烧掉，换个号再来。

- **写提交时**把升级后用户会感知的变化放进正文 footer：`行为变化: …`（到空行为止），
  发版说明的「行为变化（升级前看一眼）」一节就自动有了；subject 带 `!` 也算。
- **第一人称自测**不再按版跑：`scripts/self_test.py` 每晚跑（macOS 用
  `--install-launchd` 装定时），记录在用户配置目录 `self-test/latest.json`，发版说明引用它。
- 旧 tag 与 GitHub Release 不删。
