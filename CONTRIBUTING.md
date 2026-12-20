# 参与开发

小改动可以直接提交 PR。讨论涉及存储、权限或多 Agent 调度的改动前，先开 Issue 记录场景和预期。报告问题时请附上操作系统、Python 和相关 Agent CLI 的版本，并用可分享的测试数据重现。

## 开发与检查

从项目根目录启动开发版。使用单独的数据目录测试房间写入和升级。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
HARNEST_DATA_DIR="$(mktemp -d)" .venv/bin/harnest --no-browser
```

```sh
.venv/bin/python -m py_compile hub/*.py run.py
.venv/bin/python -m unittest discover -s tests
node --test tests/*.cjs
```

Python 和 JavaScript 测试使用本地夹具或模拟调用，无需配置模型账户。涉及原生 CLI 或 ACP 的改动，请补充实际验证的 CLI 版本与模式。

结构见[开发导览](docs/development/README.md)，前端检查见[设计说明](docs/frontend/design-system.md)。提交前确认数据库、真实 Squad 配置、凭据和私有会话信息留在本地。
