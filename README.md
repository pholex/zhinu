<!-- The icon uses absolute raw URLs: the PyPI project page does not resolve
     repo-relative paths. Light and dark variants are switched with <picture>
     because a currentColor SVG loaded through <img> renders black. -->
# <picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/feather-dark.svg"><img src="https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/feather-light.svg" width="30" alt=""></picture> Xiaoyu

[![ci](https://github.com/pholex/zhinu/actions/workflows/ci.yml/badge.svg)](https://github.com/pholex/zhinu/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/xiaoyu-agent)](https://pypi.org/project/xiaoyu-agent/)
[![website](https://img.shields.io/badge/website-xiaoyu.openapi.click-1f6feb)](https://xiaoyu.openapi.click)

**English** · [简体中文](https://github.com/pholex/zhinu/blob/main/README.zh-CN.md)

[![Xiaoyu’s terminal welcome screen with quick tips, the current model, and the working directory](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.en.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.en.png)

**Xiaoyu is your AI assistant.** Talk through an idea, revise a draft, or write code. Connect Xiaoyu to the systems you use at work, and she can look up records, compare them with your spreadsheets, and flag discrepancies. With write access, she can also update orders and inventory on your behalf.

**Companies can embed the same agent runtime in their own products.** Employees can work in the apps they already use, with the same permissions and approval process.

## Orders rose 5%. Why did shipping costs jump 30%?

You work in finance at a cross-border e-commerce company. In November, your US warehouse shipped 500 more orders than in October. Your carrier’s bill jumped from $100,000 to $130,000.

The orders are in your ERP. Your warehouse system records each package’s weight, dimensions, and shipping service. The carrier’s invoices and rate sheet are in your inbox.

**Where did the extra $30,000 go? Which charges should you question?**

[![After checking orders, warehouse records, and carrier emails, Xiaoyu flags $4,500 in charges across 300 orders.](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/shipping-review.en.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/shipping-review.en.png)

## Get started

If you have [Python 3.12 or later](https://www.python.org/downloads/) installed, run the commands below.

### 1. Install Xiaoyu

This command includes support for PDF, Word (`.docx`), and Excel (`.xlsx`) files.

```bash
pip install "xiaoyu-agent[tui,pdf,docx,spreadsheet]"
```

### 2. Connect an AI model

You don’t need a Xiaoyu account. Get an API key from a [supported model provider](https://github.com/pholex/zhinu/blob/main/docs/configuration.md#直连厂商). Your provider may charge for usage.

```bash
xiaoyu config
```

The setup prompts are in Chinese. If you’re using one provider, follow these steps.

- At your provider’s `直连 key` prompt, note a model name and paste your API key. The key is visible as you type, so stop screen sharing first.
- Press Enter to skip other providers and the gateway (`网关端点`).
- Enter the model name at `主模型` (main model). You can use the same name for `摘要/检索用便宜模型` (summaries and search).

Press Enter to skip any other options you’re unsure about. Xiaoyu sends a short test request before saving your settings.

### 3. Start a conversation

In the folder where you want to work, run the following command.

```bash
xiaoyu
```

You can ask questions in English. Some prompts and keyboard hints appear in Chinese.

> **By default, Xiaoyu can edit files without asking first.** Your model provider may receive file contents. See [permissions and data access](https://github.com/pholex/zhinu/blob/main/docs/security.md).

## Common commands

### During a conversation

You can add instructions while Xiaoyu works. Press <kbd>Esc</kbd> or <kbd>Ctrl</kbd> + <kbd>C</kbd> to interrupt a task. Changes already made stay in place.

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="40%">What you want to do</th>
      <th align="left" width="600">Type in chat</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>Get help</td><td><code>/help</code></td></tr>
    <tr><td>Switch models</td><td><code>/model</code></td></tr>
    <tr><td>Exit</td><td><code>/exit</code></td></tr>
  </tbody>
</table>

### From the terminal

Run these commands in the same folder.

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="40%">What you want to do</th>
      <th align="left" width="600">Type in the terminal</th>
    </tr>
  </thead>
  <tbody>
    <tr><td>Resume your last chat</td><td><code>xiaoyu resume --last</code></td></tr>
    <tr><td>Choose an earlier chat</td><td><code>xiaoyu resume</code></td></tr>
    <tr><td>Run one task and exit</td><td><code>xy "Draft a weekly report from my notes"</code></td></tr>
    <tr><td>Check your setup</td><td><code>xiaoyu doctor</code></td></tr>
    <tr><td>Update Xiaoyu</td><td><code>xiaoyu update</code></td></tr>
    <tr><td>Uninstall Xiaoyu</td><td><code>xiaoyu uninstall</code></td></tr>
  </tbody>
</table>

`xy` is short for `xiaoyu`. If something goes wrong, check your [model settings](https://github.com/pholex/zhinu/blob/main/docs/configuration.md) or [inspect a conversation](https://github.com/pholex/zhinu/blob/main/docs/session-inspection.md).

## Xiaoyu speaks your language

Xiaoyu’s terminal welcome screen supports 12 languages. It uses your system language when available and defaults to English otherwise.

Select a language to preview the welcome screen.

<details>
<summary><strong>日本語</strong></summary>

[![Xiaoyu’s terminal banner in Japanese](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.ja.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.ja.png)

</details>

<details>
<summary><strong>한국어</strong></summary>

[![Xiaoyu’s terminal banner in Korean](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.ko.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.ko.png)

</details>

<details>
<summary><strong>Français</strong></summary>

[![Xiaoyu’s terminal banner in French](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.fr.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.fr.png)

</details>

<details>
<summary><strong>Deutsch</strong></summary>

[![Xiaoyu’s terminal banner in German](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.de.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.de.png)

</details>

<details>
<summary><strong>Español</strong></summary>

[![Xiaoyu’s terminal banner in Spanish](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.es.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.es.png)

</details>

<details>
<summary><strong>Italiano</strong></summary>

[![Xiaoyu’s terminal banner in Italian](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.it.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.it.png)

</details>

<details>
<summary><strong>Русский</strong></summary>

[![Xiaoyu’s terminal banner in Russian](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.ru.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.ru.png)

</details>

<details>
<summary><strong>Bahasa Indonesia</strong></summary>

[![Xiaoyu’s terminal banner in Indonesian](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.id.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.id.png)

</details>

<details>
<summary><strong>Tiếng Việt</strong></summary>

[![Xiaoyu’s terminal banner in Vietnamese](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.vi.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.vi.png)

</details>

<details>
<summary><strong>ไทย</strong></summary>

[![Xiaoyu’s terminal banner in Thai](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.th.png)](https://raw.githubusercontent.com/pholex/zhinu/main/docs/assets/banner.th.png)

</details>

## Learn more

The detailed guides are in Chinese.

- **Everyday use** · [Ask questions from the terminal](https://github.com/pholex/zhinu/blob/main/docs/terminal-integration.md) · [Manage memories](https://github.com/pholex/zhinu/blob/main/docs/durable-work-memory.md) · [Work with multiple assistants](https://github.com/pholex/zhinu/blob/main/docs/multi-agent.md)
- **Tools and extensions** · [Built-in tools](https://github.com/pholex/zhinu/blob/main/docs/builtin-tools.md) · [Plugins](https://github.com/pholex/zhinu/blob/main/docs/plugins/README.md) · [Browser integration](https://github.com/pholex/zhinu/blob/main/docs/browser-bridge.md)
- **For developers** · [Integration guide](https://github.com/pholex/zhinu/blob/main/docs/platform.md) · [Automation](https://github.com/pholex/zhinu/blob/main/docs/ci.md)
- **Get involved** · [Report a vulnerability](https://github.com/pholex/zhinu/blob/main/SECURITY.md) · [Contribute](https://github.com/pholex/zhinu/blob/main/AGENTS.md) · [MIT license](https://github.com/pholex/zhinu/blob/main/LICENSE)

## Why we built Xiaoyu

> **Zhinu Coding Agent | Token Weaver of the Universe**<br>
> Weaving code, connecting dots, and showing you the best harness architecture.
>
> **Zhinu (织女) is the name we give to the weavers in our workshop. Xiaoyu (小羽) is one of them.**
>
> On a loom, the *harness* lifts the warp threads so the shuttle can carry the weft across. On Xiaoyu’s loom, tokens are the weft.
>
> **Xiaoyu is a weaver (the agent) who brings her own loom (the platform).** You can ask her to do the work or use her loom to build your own product.

### Xiaoyu as your AI assistant

We built Xiaoyu from the ground up as a coding agent. You can chat with her in the terminal or let her run tasks unattended. Xiaoyu supports parallel sessions, has few dependencies, and runs on Windows, macOS, and Linux.

**Which model do you use?** Some coding agents come bundled with a model and a subscription. Xiaoyu gives you the full harness without requiring a Xiaoyu account or subscription. Bring your own API key, choose a model, and switch whenever you like.

**When should Xiaoyu stop and ask?** You can review each action or use `--yolo` to skip routine prompts for file edits and commands. This option leaves the sandbox and safeguards against irreversible commands in place. By default, Xiaoyu still asks for approval to run commands outside the sandbox or edit executable configuration files. See [how permissions work](https://github.com/pholex/zhinu/blob/main/docs/security.md).

### Xiaoyu as an agent runtime for enterprise applications

We believe **every industry and every company will eventually need its own agent.** It needs to understand your business, codebase, conventions, and tools. It also needs to know what it can do on its own and whose approval it needs for everything else.

**Your agent needs to understand your business. You need to understand your agent.** Before you connect an agent to your systems, you need to know what it can access, where it sends your data, and what actions it can take. Because Xiaoyu is open source, your team can audit every line of her code, make changes, and deploy her to meet your security requirements. You can then decide which tasks to trust her with and what permissions to grant.

Take the shipping example above. Your team could add a **Check shipping charges** button to the invoice page in your finance system. With one click, Xiaoyu could check orders, package records, and rates against the invoice and flag questionable charges beside each line. The finance team would still decide which charges to dispute through its usual approval process.

Xiaoyu provides the underlying agent runtime, or *harness*. It manages sessions, context, tool calls, sandboxing, and approvals, with support for MCP and skills. Your team chooses the models and connects its own systems and workflows.

Embed Xiaoyu in your application with the [Python SDK](https://github.com/pholex/zhinu/blob/main/docs/sdk.md) or run her as a separate service and use the [HTTP API](https://github.com/pholex/zhinu/blob/main/docs/http-api.md).

## The Xiaoyu family

| Product | What it is | Status |
|---|---|---|
| Xiaoyu | Command-line agent with a built-in HTTP service, MCP service, and editor integration | Released |
| Xiaoyu Python SDK | Embed Xiaoyu in your own application | Released |
| Xiaoyu Computer Use | Lets Xiaoyu read the interface of apps on your machine, then click and type (macOS only). [Download the installer](https://github.com/pholex/zhinu/releases/tag/computer-use-v0.2.0) | Released |
| Xiaoyu Live | Give instructions by voice or text, and Xiaoyu watches the screen and clicks, types, and navigates your Mac apps in real time (macOS only). [Download the installer](https://github.com/pholex/zhinu/releases/tag/live-v0.2.1) · [User guide](https://github.com/pholex/zhinu/blob/main/labs/live/GUIDE.en.md) | Released |
| Xiaoyu Desktop | Desktop workspace (macOS only). [Download the installer](https://github.com/pholex/zhinu/releases/tag/desktop-v0.13.4) | Released |
| Xiaoyu for Chrome | Hand tasks to your local Xiaoyu from the browser side panel | Released |

---

<p align="center"><sub>woven by Xiaoyu · a Pholex (凤凰) production</sub></p>
