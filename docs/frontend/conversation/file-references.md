# 文件引用

[手册首页](../../README.md) / [前端](../README.md) / [对话](README.md) / 文件引用

AI 回复里出现文件名时，点击即可查看或下载。PDF 在侧栏预览，DOCX、XLSX、PPTX 作为附件下载。只有文件名或一段普通路径时，可以请成员补发明确的 Markdown 链接。

## 同一份文件，两种写法

假设房间项目目录为 `/project`。下面两条回复都指向同一份报告。

```text
[实验报告](file:///project/results/report.pdf)
:codex-file-citation{path="/project/results/report.pdf" purpose="output"}
```

第一行是 Markdown，第二行是 Codex 文件引用标记。Harnest 按写法识别引用，不依赖发言者名称，也不需要唤起 Codex 桌面端。

## 从消息到文件

1. **识别** · `hub/references.py` 将已注册的标记转换成 Markdown，保留数据库中的原始回复。代码示例和未知标记按原文显示。
2. **校验** · 点击本地文件时，服务端按房间和消息 ID 核对原文中的引用。`hub/artifacts.py` 解析实际路径并检查项目边界、敏感路径和文件类型。
3. **展示** · `web/app.js` 根据文件类型选择预览或下载。普通网页链接仍交给浏览器打开。

## 为什么提示「文件不可用」

历史引用记录的是路径。文件被移走、改名或超出房间允许的范围后，旧链接就可能失效。点击提示可查看、复制原路径。确认新位置后让成员发新链接，系统不会自动替换为相似文件。

新增格式时，先看[开发导览](../../development/README.md)。新增引用写法与开放文件类型是两项独立改动。
