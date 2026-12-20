# 开发导览

[手册首页](../README.md) / 扩展开发

## 跟踪一次发言

浏览器把请求交给 `hub/server.py`。`hub/orchestrator.py` 选择成员，按各自的会话进度组装消息、公告与附件。驱动调用原生 CLI，执行事件通过 WebSocket 更新页面，正式回复由 `hub/db.py` 保存。重新打开房间时，前端从历史记录恢复对话。

## 新功能应该改哪里

| 想增加的能力 | 从这里开始 | 需要验证 |
| --- | --- | --- |
| 新的 AI 成员 | `hub/config.py`、`hub/drivers.py`，图片轮次还可参考 `hub/vision_acp.py` | 会话续接、事件格式、取消和错误反馈 |
| 接力与后台等待 | `hub/orchestrator.py`、`hub/progress.py`、`hub/watch.py` | 谁被唤醒、何时停止、是否重复调用 |
| 对话展示 | `web/app.js`、`web/styles.css` | 实时与历史显示一致，代码和公式不被误解析 |
| 文件引用写法 | `hub/references.py` | 格式转换、原文保留、无效输入 |
| 文件类型 | `hub/artifacts.py`、`hub/server.py`、`web/app.js` | 项目边界、预览或下载、失效提示 |

## 新增一种文件标记

对于已有的 `:名称{属性="值"}` 指令语法，在 `ADAPTERS` 注册标记名，把属性映射成 `Reference(path)`。如果新成员已经输出标准 Markdown，就沿用现有流程。其他语法需要单独的识别规则。

在 `tests/test_references.py` 补充正常路径、代码示例和越界路径用例，再执行以下检查。

```sh
.venv/bin/python -m unittest discover -s tests -p test_references.py
node tests/test_markdown.cjs
```

参见[文件引用示例](../frontend/conversation/file-references.md)和[后续方向](../roadmap/README.md)。
