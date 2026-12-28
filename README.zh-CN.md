<!-- 图标用 raw 绝对 URL：PyPI 项目页不解析仓库相对路径；GitHub 亮暗主题
     经 picture 双源切换（currentColor 版经 img 加载会落成黑色，暗色下隐身，
     所以这里用写死填充色的两个变体；registry 权威副本在 docs/acp-registry/） -->
# <picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/feather-dark.svg"><img src="https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/feather-light.svg" width="30" alt=""></picture> 小羽 · Xiaoyu

[![ci](https://github.com/pholex/zhinu/actions/workflows/ci.yml/badge.svg)](https://github.com/pholex/zhinu/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/xiaoyu-agent)](https://pypi.org/project/xiaoyu-agent/)
[![website](https://img.shields.io/badge/website-xiaoyu.openapi.click-1f6feb)](https://xiaoyu.openapi.click)

[English](README.md) · **简体中文**

[![小羽终端启动横幅，显示上手提示、当前模型和工作目录](docs/assets/banner.zh-CN.png)](docs/assets/banner.zh-CN.png)

**小羽是你的 AI 助手。** 你可以和她聊想法、改方案、写程序，也可以让她从你授权的业务系统里查数据，跟手头的报表逐笔核对，把对不上的记录列出来。如果你给小羽开通了相应的写入权限，还可以让她直接在业务系统里更新订单状态、修改库存记录。

**企业可以把小羽作为 Agent 内核，嵌入自己的产品。** 员工在熟悉的业务系统里就能使用这些能力，企业可以沿用现有的权限和审批流程。

## 样例问题：订单量只涨了 5%，配送费怎么涨了 30%？

你在一家跨境电商公司做财务。11 月，美国海外仓比上月多发了 500 单，物流商的账单却从 10 万美元涨到了 13 万美元。

发货订单在 ERP 里，包裹的重量、尺寸和配送方式记在海外仓系统里，物流商的报价表和账单都在邮件里。

**这 3 万美元多花在哪儿了？哪些订单需要找物流商核对？**

[![小羽核对 ERP 订单、海外仓包裹和物流商邮件，找出 300 笔待核费用，合计 4,500 美元](docs/assets/shipping-review.zh-CN.png)](docs/assets/shipping-review.zh-CN.png)

## 安装与使用

在已安装 [Python 3.12 或更高版本](https://www.python.org/downloads/) 的电脑上，直接运行下面的命令即可。

### 1. 安装小羽

这条命令也会装好读取 PDF、Word（`.docx`）和 Excel（`.xlsx`）所需的组件。

```bash
pip install "xiaoyu-agent[tui,pdf,docx,spreadsheet]"
```

### 2. 连接一个 AI 模型

不用注册小羽账号。你可以到[支持的模型服务商](docs/configuration.md#直连厂商)网站申请 API 密钥，服务商可能按用量收费。

```bash
xiaoyu config
```

- 看到你用的服务商时，记下提示里的模型名，粘贴密钥。
- 「主模型」和「摘要/检索用便宜模型」可以填同一个模型名。
- 对于你不清楚意义的选项，可以回车跳过。

小羽会在保存前发一条简短的请求测试连接。

### 3. 开始新对话

进入你的工作目录，运行下面的命令。

```bash
xiaoyu
```

> **默认情况下，小羽可以直接改文件。** 模型服务商可能会收到文件内容。详见[权限与数据访问](docs/security.md)。

## 常用命令

### 在对话里

你可以随时补充要求。想中断当前任务，按 <kbd>Esc</kbd> 或 <kbd>Ctrl</kbd> + <kbd>C</kbd>，已经做完的修改会保留。

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="40%">你想做的事</th>
      <th align="left" width="600">在对话里输入</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>查看帮助</td><td><code>/help</code></td></tr>
    <tr><td>换模型</td><td><code>/model</code></td></tr>
    <tr><td>退出</td><td><code>/exit</code></td></tr>
  </tbody>
</table>

### 回到终端后

在原来的文件夹里运行以下命令。

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="40%">你想做的事</th>
      <th align="left" width="600">在终端里输入</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>继续上次对话</td><td><code>xiaoyu resume --last</code></td></tr>
    <tr><td>选择历史对话</td><td><code>xiaoyu resume</code></td></tr>
    <tr><td>只做一件事，做完退出</td><td><code>xy "把这周的笔记整理成周报草稿"</code></td></tr>
    <tr><td>检查安装和配置</td><td><code>xiaoyu doctor</code></td></tr>
    <tr><td>更新小羽</td><td><code>xiaoyu update</code></td></tr>
    <tr><td>卸载小羽</td><td><code>xiaoyu uninstall</code></td></tr>
  </tbody>
</table>

`xy` 是 `xiaoyu` 的简写。遇到问题可以查看[模型配置](docs/configuration.md)或[排查某次对话](docs/session-inspection.md)。

## 想多了解一点？

- **日常使用** · [在命令行随手提问](docs/terminal-integration.md) · [查看和管理记忆](docs/durable-work-memory.md) · [让多个小羽协作](docs/multi-agent.md)
- **工具与扩展** · [内置工具](docs/builtin-tools.md) · [扩展和插件](docs/plugins/README.md) · [浏览器操作](docs/browser-bridge.md)
- **开发与集成** · [接入指南](docs/platform.md) · [自动化](docs/ci.md)
- **参与项目** · [报告安全问题](SECURITY.md) · [参与开发](AGENTS.md) · [MIT 许可](LICENSE)

## 为什么做小羽？

> **Zhinu Coding Agent | Token Weaver of the Universe**<br>
> Weaving code, connecting dots, and showing you the best harness architecture.
>
> **织女（Zhinu）是织坊里的一群织手，小羽（Xiaoyu）是其中一员。**
>
> 织机上的提综装置，英文叫 *harness*。它提起经线，让梭子带着纬线穿过。在小羽的织机上，纬线就是 token。
>
> **小羽既是织手（Agent），也带着自己的织机（Platform）。** 你可以请她帮你做事，也可以用她的织机搭建自己的产品。

### 作为你的 AI 助手

小羽是我们从头写的 coding agent。你可以在终端里和她对话，也可以让她在无人值守时执行任务。她支持多个会话并行，依赖很少，能在 Windows、macOS 和 Linux 上运行。

**用哪个模型？** 有些 coding agent 和模型、账号、订阅绑在一起。我们把小羽的内核和模型服务分开。你不用注册小羽账号，也不用订阅小羽。用自己的 API 密钥，模型自己挑，随时换。

**什么时候停下来问你？** 你可以逐项确认，也可以用 `--yolo` 跳过常规文件修改和命令执行的确认。这不会关闭沙箱或不可逆命令拦截。如果需要在沙箱外执行命令，或修改可执行配置，小羽默认仍会先问你。详见[安全模型](docs/security.md)。

### 作为企业应用的 Agent 内核

我们相信，**每个行业、每家企业最终都会需要自己的 Agent。** 它得懂你的业务、你的代码库、你的规范和工具链，还得知道哪些事可以直接做，哪些事需要谁来批准。

**它得懂你的业务，你也得了解它。** 当你把企业的业务系统和数据交给一个 Agent 时，你需要知道它能访问什么、会把数据发往哪里、能执行哪些操作。小羽是开源的，你可以审计她的每一行代码，按照自己的安全要求修改和部署她，在充分了解她的基础上，决定赋予她多大的信任和权限。

拿前面的配送费对账来说，企业可以在财务系统的账单页加一个「核对配送费」按钮。财务点一下，小羽就按授权查询订单、包裹和报价，把有疑问的收费列在原账单旁。是否向物流商提出异议，仍由财务按公司流程决定。

小羽提供底层的执行内核（harness），负责会话和上下文管理、工具调用、沙箱与审批，支持 MCP 和技能。企业选择模型，接入自己的业务系统和流程，无需从零搭建这套内核。

你可以用 [Python SDK](docs/sdk.md) 把小羽嵌入自己的程序，也可以把她部署为独立服务，通过 [HTTP API](docs/http-api.md) 调用。

## 小羽产品家族

| 产品 | 是什么 | 状态 |
|---|---|---|
| 小羽 Xiaoyu | 命令行 agent，自带 HTTP 服务、MCP 服务与编辑器接入 | 已发布 |
| 小羽 Python SDK | 把小羽嵌入你自己的程序 | 已发布 |
| 电脑操作 Xiaoyu Computer Use | 让小羽读本机应用的界面并点按、键入（仅 macOS）。[下载安装包](https://github.com/pholex/zhinu/releases/tag/computer-use-v0.2.0) | 已发布 |
| 羽瞳 Xiaoyu Live | 用语音或打字下指令，小羽看着屏幕，实时在你的 Mac 应用里点按、键入（仅 macOS）。[下载安装包](https://github.com/pholex/zhinu/releases/tag/live-v0.2.1) · [说明](labs/live/README.md#独立安装版) | 已发布 |
| 羽案 Xiaoyu Desktop | 桌面工作台（仅 macOS）。[下载安装包](https://github.com/pholex/zhinu/releases/tag/desktop-v0.13.4) · [说明](labs/desktop/macos/README.md) | 已发布 |
| 小羽 Chrome 扩展 | 在浏览器侧栏把任务交给本机小羽 | 已发布 |

---

<p align="center"><sub>天羽织造 · 凤凰出品<br>woven by Xiaoyu · a Pholex (凤凰) production</sub></p>
