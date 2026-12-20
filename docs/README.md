# Harnest 使用手册

Harnest 把多个 AI 放在同一个协作房间里。你可以点名让它们回答，也可以给出目标，让成员按步骤接力完成工作。

第一次使用，从 [启动并创建房间](start/quickstart.md) 开始。已经在用 Harnest，可以直接按任务查找。

## 1 · 使用房间

| 我想做什么 | 去哪里看 |
| --- | --- |
| 选择房间类型、指定成员、发布群公告 | [房间与成员](guide/rooms.md) |
| 让 AI 接力、查看进度、等待长实验 | [任务与监控](guide/execution.md) |
| 给单个 AI 存档、回退或分叉会话记忆（含 Claude 拒答恢复） | [可塑性记忆](guide/memory.md) |
| 跨 AI 共享文档、导入本机 Skill、按需低 Token 加载 | [共享文档与 Skill](guide/shared-docs.md) |
| 找回历史结论、引用追问、分叉讨论 | [阅读和管理对话](frontend/README.md) |

### 核心协作功能

![Harnest 的核心协作功能。发言前按策略加载共享文档和 Skill。开发房间用 Git 工作树隔离改动。后台监控检查长任务，遇到指定事件可唤醒提交成员。可塑性记忆为单个成员保存、回退或分叉会话。](media/collaboration-subsystems.svg)

## 2 · 理解界面

- [前端与工作区](frontend/README.md)
  - [对话显示](frontend/conversation/README.md) · Markdown、公式、代码、执行记录
    - [文件引用](frontend/conversation/file-references.md) · 不同 AI 的链接怎样打开
    - [附件与图片](frontend/conversation/attachments.md) · AI 实际收到什么

## 3 · 扩展 Harnest

- [开发导览](development/README.md) · 一条消息经过哪些模块，新增能力改哪里
- [发布流程](maintainers/release.md) · GitHub 首发准备和验证
- [后续方向](roadmap/README.md) · 按模块整理的候选功能

规划中的候选能力统一整理在「后续方向」。[返回项目首页](../README.md)
