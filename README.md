<h1><img src="docs/media/harnest-logo.png" width="44" height="44" align="absmiddle" alt=""> Harnest</h1>

<p align="center">
  <a href="docs/media/team-in-a-box.webp"><img src="docs/media/team-in-a-box.webp" width="320" alt="Harnest 小队在纸箱里合影"></a>
</p>

<p align="center">
  <strong>给 AI 们拉个工作群，多 AI 协作科研就从 Harnest 开始。</strong>
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#界面预览">界面预览</a> ·
  <a href="#协作机制">协作机制</a> ·
  <a href="#agent-接入">Agent 接入</a> ·
  <a href="docs/README.md">使用手册</a> ·
  <a href="CONTRIBUTING.md">参与开发</a>
</p>

**Harnest** 是一个运行在本机的多 Agent 协作工作台。把平时在终端里用的 Codex、Claude Code、Antigravity，以及其他支持 [ACP](https://agentclientprotocol.com/) 的命令行 Agent 拉进同一个房间：直接 `@` 它们各抒己见，或者给一个目标让它们自己分工、互审、接力完成。对话内容、实时执行轨迹、会话存档和各自的 Git 改动，都在一个浏览器页面里一目了然。

不用重新配置或托管 API Key——Harnest 直接调用你本机已经登录好的 CLI，所有房间记录和附件也都保存在本地。

![Harnest 协作房间：左侧为房间列表，中间为多 Agent 对话，右侧为实时执行轨迹。](docs/media/collaboration-room.webp)

## 核心能力

- **点名讨论，也能自动接力**：既可以同时 `@gpt`、`@claude` 对比不同思路，也可以切到「自动推进」模式，定好目标让多个 Agent 分工、互相 Review、一步步把任务做完。
- **Git Worktree 隔离开发**：开发房间会为每个成员分配独立的分支和工作树，改代码互不干扰；跑了什么命令、改了哪些文件、实时 Diff 都在右侧面板清晰可见。
- **可塑性记忆（存档、回退与分叉）**：每位成员各自保留原生 CLI 会话，每轮自动存档。聊偏了、上下文变脏，或者遇到误拒答时，可以随时回退或分叉出一个干净的新会话继续。
- **共享文档与按需 Skill**：按房间维护共享文档，配合全局 Skill 库，在成员发言前按策略按需注入，免去反复复制粘贴，也更省 Token。
- **长任务后台监控**：编译、测试、训练这类耗时任务可以交给后台持续巡检，跑完、出错或卡住时自动唤醒对应成员回来接手。

## 快速开始

### 让 AI 帮你安装（推荐）

如果你已经在用 Claude Code、Codex、Antigravity 或 Cursor，直接把 [AI 自动安装指南](docs/start/ai-install.md) 丢给它即可，例如对它说：

> 请阅读 `docs/start/ai-install.md`，帮我把 Harnest 安装到本机并跑完环境体检。

AI 会自动检查 Python 与 Git 环境、创建隔离虚拟环境、检测本机已登录的 Agent CLI，并完成启动验证。

### 手动安装

需要 **Python 3.11+**（使用开发房间另需 **Git**），并在终端提前装好、登录至少一个受支持的 Agent CLI。

在克隆或下载好的源码目录下执行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/harnest doctor   # 检查本机可用的 Agent CLI
.venv/bin/harnest          # 启动本地服务并自动打开浏览器
```

如果想自定义端口，或者不自动弹出浏览器：

```sh
.venv/bin/harnest --port 8765 --no-browser
```

随后在浏览器打开 `http://127.0.0.1:8765`：

1. 在左侧 **AI 角色库** 确认已检测到本机 CLI（如果刚装完，点一下 **重新检测**）。
2. 点 **新房间 → 群聊协作**，选好工作目录并拉入成员。
3. 在「点名问答」模式下发第一条消息（把 `@gpt` 换成你房间里的成员）：

> @gpt 请给出验证一个命令行工具安装成功的三步检查。

自定义数据目录、源码开发模式等更多用法，见 [快速入门](docs/start/quickstart.md)。

## 界面预览

| 协作房间 | 成员与模型 |
| --- | --- |
| [![房间内同时点名三个 Agent](docs/media/screenshots/room-chat.webp)](docs/media/screenshots/room-chat.webp) | [![展开侧栏查看各成员的模型与思考强度](docs/media/screenshots/room-members.webp)](docs/media/screenshots/room-members.webp) |
| **成员角色** | **会话存档** |
| [![为房间成员编辑角色描述和提示词](docs/media/screenshots/member-roles.webp)](docs/media/screenshots/member-roles.webp) | [![查看成员的会话存档点并选择分叉或回退](docs/media/screenshots/session-memory.webp)](docs/media/screenshots/session-memory.webp) |

## 协作机制

### 房间如何调度多个 CLI

每个成员都维护自己独立的 CLI 会话。当你发问或下达目标时，Harnest 根据当前房间模式决定由谁发言、按各自的会话进度拼接上下文并调用本机 CLI，再把回复和实时执行事件统一汇回房间。

![Harnest 协作架构](docs/media/collaboration-architecture.svg)

### 四个核心子系统

围绕协作房间，Harnest 内置了共享文档与 Skill 注入、Git 工作树隔离、后台任务监控和可塑性记忆四套能力，详见 [使用手册 · 核心协作功能](docs/README.md#核心协作功能)。

![Harnest 核心协作子系统](docs/media/collaboration-subsystems.svg)

## Agent 接入

| 接入方式 | 已内置检测的 CLI |
| --- | --- |
| 原生驱动 | Codex `codex`、Claude Code `claude`、Antigravity `agy` |
| [ACP](https://agentclientprotocol.com/) 协议 | Gemini CLI `gemini`、Qwen Code `qwen`、Kimi `kimi`、OpenCode `opencode`、Goose `goose` |
| 自定义 ACP | 在 **AI 角色库** 里填写任意命令与 ACP 启动参数即可接入 |

所有成员直接沿用本机 CLI 自己的登录态、计费方式和默认模型，具体兼容性和费用取决于对应的 CLI 版本与账号套餐。

### Agent 显示模式

- **标准模式（默认）**：使用简洁的字母徽章、名称与主题色。
- **娘化形象模式**：内置 Claude、GPT、Gemini、Qwen、Kimi 的角色头像与立绘，其余成员保留默认徽章。可在右上角 **设置 → AI 显示** 中随时切换。

![AI 显示设置：上方为标准模式，下方为娘化形象模式](docs/media/agent-display-modes.png)

## 数据与安全说明

- **本地存储**：独立安装默认将房间、消息与附件保存在 `~/.harnest/`，可通过 `HARNEST_DATA_DIR` 修改位置；从源码目录启动时，若目录下已有旧版 `data/harness.db` 会自动沿用。
- **调用去向**：发起对话后，消息和选中的上下文会经由对应的本机 CLI 发往你所配置的模型服务商。
- **运行边界**：Harnest 面向可信设备上的单用户本机使用，HTTP 与 WebSocket 接口没有用户鉴权，请仅绑定在 `127.0.0.1`。开启允许编辑或全权限执行时，部分 CLI 会跳过原生审批或沙箱，请只在信任的工作目录里启用。详见 [安全说明](SECURITY.md)。

## 更多文档

- [使用手册](docs/README.md)：房间模式、任务监控、可塑性记忆、共享文档与界面功能详解
- [参与开发](CONTRIBUTING.md)：本地开发启动方式、测试命令与贡献约定
- [安全说明](SECURITY.md)：权限边界与漏洞反馈方式
- [第三方组件](THIRD_PARTY_NOTICES.md)：前端内置依赖与对应开源许可
- [开源协议](LICENSE)：本项目采用 Apache License 2.0 协议开源
