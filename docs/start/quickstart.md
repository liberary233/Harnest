# 启动并创建房间

[手册首页](../README.md) / 入门

## 从零启动

安装 Python 3.11+，然后在终端安装和配置至少一个受支持的 Agent CLI。开发房间还需要 Git。进入下载或克隆的 Harnest 源码目录：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/harnest doctor
.venv/bin/harnest
```

默认会打开浏览器。如果浏览器没有自动打开，请访问终端输出的本地地址。源码开发可以运行 `.venv/bin/python run.py serve`，或安装编辑模式 `.venv/bin/python -m pip install -e .`。

## 创建第一个房间

1. 在 **AI 角色库** 确认 CLI 已检测到。如刚完成安装，点击 **重新检测**。
2. 选择 **新房间 → 群聊协作**，指定工作目录，加入已检测到的角色。
3. 使用 **点名问答**，例如输入 `@gpt 列出验证命令行工具安装成功的三步检查`。按房间的实际成员替换名字。

模型调用可能按 CLI 或供应商配置计费。你可以返回首页或关闭浏览器，正在运行的房间仍由本地服务管理。

## 指定数据目录和端口

```sh
HARNEST_DATA_DIR="$HOME/.harnest-sandbox" .venv/bin/harnest --port 8766 --no-browser
```

浏览器打开 `http://127.0.0.1:8766`。独立安装默认使用 `~/.harnest/`。如源码目录已有旧版 `data/harness.db`，源码启动会沿用该数据目录。保持服务在本机使用，详见[安全说明](../../SECURITY.md)。

下一步可查看[房间和成员](../guide/rooms.md)。
