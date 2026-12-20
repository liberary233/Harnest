# 共享文档与 Skill 库

Harnest 提供跨 AI 的**共享文档与 Skill 库**，把不同 AI CLI 各自孤立的 Skill 与房间内沉淀的活文档统一管理，并采用标准 `SKILL.md` 的**渐进式披露（Progressive Disclosure）**机制，让任意一家 AI（Claude / Codex / Antigravity 等）都能把共享内容当成自己的 Skill 按需调用，同时避免每轮对话撑爆 Token。

---

## 入口位置

点击左下角 **「设置」→「文档与 Skill」** 即可打开管理面板（使用指南也已统一收纳在「设置 → 使用指南」中）。

---

## 两个作用域

| 作用域 | 适用场景 | 落盘位置 |
| --- | --- | --- |
| **当前房间文档** | 仅对当前房间生效，适合沉淀本房间的方案定稿、实验结论、约束清单 | `<数据目录>/rooms/<room_id>/docs/<slug>.md` |
| **全局共享 Skill 库** | 对所有房间生效，一次导入或编写，所有房间的 AI 都能按需调用 | `<数据目录>/shared_skills/<slug>/SKILL.md` |

所有文档均以带 YAML frontmatter（`name` + `description`）的标准 Markdown 格式落盘，三家原生 CLI 均可在需要时直接按路径读取。

---

## 三种低 Token 加载模式

每份共享文档 / Skill 可随时在编辑器右上角切换加载模式：

1. **按需 Skill（默认，推荐）**
   - 仅在房间首轮向 AI 注入精简目录（`名称 + 一句话触发描述 + 本地路径`，每条约 20～30 tokens）。
   - 当 AI 判断当前任务与某条描述匹配时，再自行按路径读取正文——**不用时不占上下文，用时像自带 Skill 一样生效**。
2. **常驻（每轮必带）**
   - 每次发言都将完整正文直接注入 Prompt，适合篇幅短、必须严格遵守的核心规范。
3. **手动（`@doc:<slug>`）**
   - 平时完全不注入（零 Token 开销）。
   - 只有当你在群聊消息中显式写上 `@doc:<slug>`（可在编辑器元信息栏一键「复制 @引用」）时，才会在本轮展开正文。

---

## 从本机 AI 一键导入 Skill

点击工具栏右上角 **「导入本机 Skill」**，Harnest 会自动扫描本机以下目录中的 `SKILL.md`：

- `~/.claude/skills/*/SKILL.md`（Claude Code）
- `~/.codex/skills/*/SKILL.md`（Codex）
- `~/.gemini/antigravity/skills/*/SKILL.md`（Antigravity）
- `~/.agents/skills/*/SKILL.md`（通用 Agent Skills 标准目录）

勾选任意一条即可一键导入到「全局共享 Skill 库」或「当前房间文档」，导入后其他几家 AI 立刻就能发现并按需使用。

---

## 版本历史与一键回退

- 每次保存修改都会自动在 `shared_doc_versions` 中记录新版本（`v1`、`v2`…）。
- 点击编辑器中的 **「历史版本」** 可查看历次修改记录，并随时点击 **「回退到此版」** 恢复内容（同时自动同步更新落盘文件）。

---

## 相关模块与接口（开发参考）

- `hub/docs.py`：`SKILL.md` YAML frontmatter 解析/渲染、落盘同步、本机多 CLI Skill 扫描。
- `hub/db.py`：`shared_docs` 与 `shared_doc_versions` 持久化、CRUD 与版本回退。
- `hub/orchestrator.py`：`_build_prompt()` 中的三模式渐进式注入与 `@doc:<slug>` 按需展开。
- `hub/server.py`：`/api/shared-docs*` 与 `/api/local-skills*` REST 接口。

[返回手册首页](../README.md)
