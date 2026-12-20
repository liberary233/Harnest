# AI 自动安装指南（给你的 AI 助手）

本文件专门写给 **Claude Code、Codex、Antigravity、Cursor** 等具备终端执行能力的 AI 助手阅读。用户把这份文件交给你时，请按以下步骤一步步在本机完成 Harnest 的安装、体检与验证。

---

## 执行原则

1. **只使用独立虚拟环境**：默认在仓库根目录创建 `.venv`，不要污染用户系统的全局 Python 环境。
2. **仅绑定本机回环地址**：Harnest 面向单用户本机使用，无用户鉴权，启动或验证时只能绑定 `127.0.0.1`（切勿使用 `0.0.0.0`）。
3. **不擅自安装第三方付费 CLI 或伪造凭据**：检测到缺少 Agent CLI 时，先列出可选安装命令由用户确认。
4. **先验证再交付**：安装完成后必须运行 `harnest doctor` 并验证本地服务可以正常响应 `/api/health`，再向用户汇报结果。

---

## 第 1 步：检查本机环境与源码目录

先确认操作系统、Python 版本（需要 **3.11+**）、Git，以及当前目录是否已经在 Harnest 源码仓库内：

```sh
python3 --version
git --version
ls pyproject.toml hub/cli.py 2>/dev/null
```

- **若 Python < 3.11**：先检查本机是否有其他 3.11+ 解释器（如 `which python3.12 python3.13`、`uv`、`pyenv` 或 Homebrew `brew --prefix python@3.12`）。若均未安装，向用户说明需要 Python 3.11+ 并询问是否允许通过 `uv` / Homebrew / 系统包管理器安装。
- **若当前目录不是 Harnest 源码目录**：询问用户希望把仓库放到哪个目录（例如 `~/Projects/Harnest`），确认后再 `git clone` 并 `cd` 进去。
- **若缺少 Git**：提示用户「群聊协作房间可用，但使用 Git Worktree 隔离的开发房间需要安装 Git」。

---

## 第 2 步：安装 Harnest

优先使用标准虚拟环境安装（如果系统自带的 `python3` 版本低于 3.11，把下面命令中的 `python3` 替换为已找到的 `python3.11` / `python3.12` / `python3.13`）：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install .
```

> - 若用户明确表示要二次开发 Harnest，将最后一行改为 `.venv/bin/python -m pip install -e .`。
> - 若用户本机已安装 `uv` 且网络较慢，也可以用 `uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python .` 加速。

安装完成后确认入口命令可用：

```sh
.venv/bin/harnest --help
```

---

## 第 3 步：检测本机已有的 Agent CLI

运行内置环境体检：

```sh
.venv/bin/harnest doctor
```

体检会列出所有内置支持的原生 CLI（`claude`、`codex`、`agy`）与 ACP CLI（`gemini`、`qwen`、`kimi`、`opencode`、`goose`）的解锁状态：

- **至少有 1 个 `✓ 已解锁`**：环境已经就绪，进入第 4 步。
- **全部显示 `✗ 未安装`**：不要替用户擅自安装，列出以下常用选项让用户挑选 1–2 个安装并完成登录：
  - Claude Code：`npm install -g @anthropic-ai/claude-code && claude login`
  - Codex CLI：`npm install -g @openai/codex && codex login`
  - Antigravity CLI：`curl -fsSL https://antigravity.google/install.sh | sh && agy auth login`
  - Gemini CLI（ACP）：`npm install -g @google/gemini-cli && gemini`
  - Qwen Code（ACP）：`npm install -g @qwen-code/qwen-code && qwen`
  - Kimi CLI（ACP）：`uv tool install kimi-cli && kimi login`
- **用户表示已经装过某个 CLI，但 `doctor` 显示未安装**：检查终端 `PATH`（常见于 `nvm`、`fnm`、`mise`、`uv`、`~/.local/bin` 未在非交互 shell 中加载），用 `which -a <cmd>` 定位真实路径并提示用户把对应目录加入 shell 配置。

---

## 第 4 步：冒烟验证服务可启动

用一个临时数据目录启动一次本地服务，确认 `/api/health` 返回 `200` 后立刻关闭验证进程（不要占着用户的正式端口或污染 `~/.harnest/`）：

```sh
TMP_DIR="$(mktemp -d)"
HARNEST_DATA_DIR="$TMP_DIR" .venv/bin/harnest --port 18765 --no-browser >"$TMP_DIR/server.log" 2>&1 &
PID=$!
for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:18765/api/health >/dev/null 2>&1; then
    echo "HEALTH_OK"
    break
  fi
  sleep 0.3
done
kill "$PID" 2>/dev/null || true
wait "$PID" 2>/dev/null || true
rm -rf "$TMP_DIR"
```

如果输出 `HEALTH_OK`，说明安装和运行环境完全正常；如果失败，读取 `$TMP_DIR/server.log` 定位报错后再处理。

---

## 第 5 步：交付给用户

安装与验证通过后，向用户简明汇报：

1. **安装位置**：仓库目录与 `.venv/bin/harnest` 路径。
2. **已解锁的 AI 成员**：直接列出 `harnest doctor` 检测到的可用 CLI。
3. **启动命令**：
   - 自动打开浏览器：`.venv/bin/harnest`
   - 仅启动服务端（指定端口）：`.venv/bin/harnest --port 8765 --no-browser`（默认访问 `http://127.0.0.1:8765`，若 `8765` 被占用，不加 `--port` 时 Harnest 会自动顺延寻找空闲端口）
4. **如果用户希望现在就启动**：询问用户是否要直接启动并在浏览器打开，确认后再执行 `.venv/bin/harnest`。

---

## 常见故障速查

| 现象 | 排查与处理 |
| --- | --- |
| `Python 3.11+ required` | 改用 `python3.12 -m venv .venv` 或 `uv venv --python 3.12 .venv` |
| `pip install .` 下载慢或超时 | 确认网络代理，或按用户所在网络环境指定镜像源 |
| `harnest doctor` 找不到已安装的 CLI | 检查 `echo "$PATH"`，在加载了 `nvm` / Homebrew / `~/.local/bin` 的终端里重试 |
| 端口被占用 | 直接运行 `.venv/bin/harnest`（自动挑选空闲端口），或显式指定 `--port 8766` |
