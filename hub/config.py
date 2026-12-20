from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

ROOT_DIR = Path(__file__).resolve().parent.parent


def resolve_data_dir(root_dir: Path | None = None, home_dir: Path | None = None) -> Path:
    """Resolve Harnest persistent data directory.

    Priority:
    1. Explicit HARNEST_DATA_DIR environment variable.
    2. Repo-local `<root>/data` if an existing `harness.db` is already present (legacy checkout continuity).
    3. User home `~/.harnest` (upgrade-safe default for packaged `harnest` / `uvx` / `pipx` installs).
    """
    env_dir = os.environ.get("HARNEST_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    base = root_dir if root_dir is not None else ROOT_DIR
    legacy = base / "data"
    if (legacy / "harness.db").exists():
        return legacy
    home = home_dir if home_dir is not None else Path.home()
    return home / ".harnest"


def resolve_web_dir(root_dir: Path | None = None) -> Path:
    """Resolve static Web UI directory for both git checkouts and installed wheels."""
    base = root_dir if root_dir is not None else ROOT_DIR
    repo_web = base / "web"
    if (repo_web / "index.html").exists():
        return repo_web
    pkg_web = Path(__file__).resolve().parent / "web"
    if (pkg_web / "index.html").exists():
        return pkg_web
    return repo_web


DATA_DIR = resolve_data_dir()
DB_PATH = DATA_DIR / "harness.db"
WEB_DIR = resolve_web_dir()
ASSETS_DIR = WEB_DIR / "assets"

DEFAULT_HOST = os.environ.get("HARNESS_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("HARNESS_PORT", "8765"))
SERVER_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"


def make_svg_avatar(name: str, accent: str = "#64748b") -> str:
    """Minimal, understated monogram SVG avatar for custom agents without a brand logo."""
    label = (name or "?").strip()[:2].upper()
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96">'
        f'<rect width="96" height="96" rx="22" fill="#f3f3f1"/>'
        f'<rect x="1.5" y="1.5" width="93" height="93" rx="20.5" fill="none" stroke="{accent}" stroke-opacity="0.28" stroke-width="2"/>'
        f'<text x="48" y="57" text-anchor="middle" fill="{accent}" '
        f'font-family="system-ui,-apple-system,sans-serif" font-size="31" font-weight="700" letter-spacing="0.5">{label}</text>'
        f'</svg>'
    )
    return "data:image/svg+xml;utf8," + quote(svg)


def make_svg_card(name: str, monogram: str, accent: str = "#64748b", subtitle: str = "") -> str:
    """Clean, minimal 3:4 monogram card for custom agents without imported artwork."""
    label = (monogram or name or "AI").strip()[:2].upper()
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 400">'
        f'<rect width="300" height="400" fill="#f5f5f3"/>'
        f'<rect x="28" y="28" width="244" height="344" rx="20" fill="#ffffff" stroke="{accent}" stroke-opacity="0.18" stroke-width="1.5"/>'
        f'<text x="150" y="196" text-anchor="middle" fill="{accent}" '
        f'font-family="system-ui,-apple-system,sans-serif" font-size="64" font-weight="700" letter-spacing="2">{label}</text>'
        f'</svg>'
    )
    return "data:image/svg+xml;utf8," + quote(svg)


@dataclass(frozen=True)
class ModelOption:
    id: str
    label: str


@dataclass(frozen=True)
class AgentProfile:
    id: str
    name: str
    harness: str
    auth_mode: str
    role: str
    accent: str
    accent_soft: str
    avatar_url: str
    card_url: str
    character_url: str
    aliases: tuple[str, ...]
    default_model: str
    default_effort: str
    model_options: tuple[ModelOption, ...]
    effort_options: tuple[str, ...]
    system_prompt_hint: str
    driver_type: str = "native"               # 'native' | 'acp'
    binary: str = ""
    acp_args: tuple[str, ...] = ()
    acp_edit_args: tuple[str, ...] = ()
    install_cmd: str = ""
    auth_cmd: str = ""
    docs_url: str = ""
    version_args: tuple[str, ...] = ("--version",)
    builtin: bool = True
    description: str = ""
    logo_url: str = ""
    has_gijinka: bool = False
    usage_guide: str = ""


AGENTS: dict[str, AgentProfile] = {
    "claude": AgentProfile(
        id="claude",
        name="Claude",
        harness="Claude Code CLI",
        auth_mode="API",
        role="架构评审 · 代码精修 · 门控把关",
        accent="#D97757",
        accent_soft="rgba(217, 119, 87, 0.16)",
        avatar_url="/assets/claude_avatar.webp?v=1",
        card_url="/assets/claude_card.webp?v=1",
        character_url="/assets/claude_character.webp?v=1",
        logo_url=make_svg_avatar("Claude", "#D97757"),
        has_gijinka=True,
        aliases=("claude",),
        default_model="default",
        default_effort="default",
        model_options=(
            ModelOption("default", "CLI 默认模型"),
            ModelOption("opus", "Opus"),
            ModelOption("sonnet", "Sonnet"),
            ModelOption("fable", "Fable"),
            ModelOption("haiku", "Haiku"),
        ),
        effort_options=("default", "low", "medium", "high", "xhigh", "max"),
        system_prompt_hint=(
            "You are Claude (in a multi-AI engineering team). "
            "Focus on crisp design clarity, edge cases, clean code quality, and rigorous architectural review."
        ),
        driver_type="native",
        binary="claude",
        install_cmd="npm install -g @anthropic-ai/claude-code",
        auth_cmd="claude login",
        docs_url="https://docs.anthropic.com/en/docs/claude-code",
        description="Anthropic 官方命令行编程 Agent，支持原生流式工具调用与断线续接。",
        usage_guide=(
            "定位：Anthropic 官方终端编码 Agent，擅长复杂架构评审、边界条件排查与高质量代码精修。\n"
            "适用场景：关键设计把关、重构审查、疑难 Bug 深度诊断；支持订阅（Pro/Max）或 API Key 计费。\n"
            "协作建议：若使用 API 计费，建议在自动推进模式下设为「按需 @点名」，在高价值评审环节再唤起。"
        ),
    ),
    "gpt": AgentProfile(
        id="gpt",
        name="GPT",
        harness="Codex CLI",
        auth_mode="订阅",
        role="系统架构 · 工程实现 · 脚本执行",
        accent="#10A37F",
        accent_soft="rgba(16, 163, 127, 0.16)",
        avatar_url="/assets/gpt_avatar.webp?v=1",
        card_url="/assets/gpt_card.webp?v=1",
        character_url="/assets/gpt_character.webp?v=1",
        logo_url=make_svg_avatar("GPT", "#10A37F"),
        has_gijinka=True,
        aliases=("gpt", "codex"),
        default_model="default",
        default_effort="default",
        model_options=(
            ModelOption("default", "CLI 默认模型"),
            ModelOption("gpt-6.3-astra", "GPT-6.3 Astra"),
            ModelOption("gpt-6.2-sol", "GPT-6.2 Sol"),
            ModelOption("gpt-6.2-astra", "GPT-6.2 Astra"),
            ModelOption("gpt-6.1-terra", "GPT-6.1 Terra"),
            ModelOption("gpt-6.1-sol", "GPT-6.1 Sol"),
            ModelOption("gpt-6-astra", "GPT-6 Astra"),
        ),
        effort_options=("default", "low", "medium", "high", "xhigh"),
        system_prompt_hint=(
            "You are GPT/Codex (in a multi-AI engineering team). "
            "Focus on pragmatic architecture, concrete implementation, running diagnostics, and engineering reliability."
        ),
        driver_type="native",
        binary="codex",
        install_cmd="npm install -g @openai/codex",
        auth_cmd="codex login",
        docs_url="https://github.com/openai/codex",
        description="OpenAI 官方 Codex CLI，支持线程续接、自动 Fork 与完整沙箱控制。",
        usage_guide=(
            "定位：OpenAI 官方 Codex 命令行引擎，工程执行稳健，适合做主力编码、运行测试与排障脚本。\n"
            "适用场景：功能落地、自动化脚本、回归测试与日志诊断；支持 ChatGPT 订阅账号或 OpenAI API。\n"
            "特性：当桌面端同时占用原会话线程时，Harnest 会自动为其 Fork 新分支继承完整历史。"
        ),
    ),
    "gemini": AgentProfile(
        id="gemini",
        name="Gemini",
        harness="Antigravity CLI",
        auth_mode="订阅",
        role="全局视角 · 实验分析 · 方案迭代",
        accent="#6C5CE7",
        accent_soft="rgba(108, 92, 231, 0.16)",
        avatar_url="/assets/gemini_avatar.webp?v=1",
        card_url="/assets/gemini_card.webp?v=1",
        character_url="/assets/gemini_character.webp?v=1",
        logo_url=make_svg_avatar("Gemini", "#6C5CE7"),
        has_gijinka=True,
        aliases=("gemini", "antigravity", "agy"),
        default_model="default",
        default_effort="default",
        model_options=(
            ModelOption("default", "CLI 默认模型"),
            ModelOption("gemini-4-neon", "Gemini 4 Neon"),
            ModelOption("gemini-4-carbon", "Gemini 4 Carbon"),
            ModelOption("gemini-4-hydrogen", "Gemini 4 Hydrogen"),
            ModelOption("gemini-pro-orchestrator-neon", "Orchestrator Neon"),
        ),
        effort_options=("default", "low", "medium", "high", "xhigh"),
        system_prompt_hint=(
            "You are Gemini/Antigravity (in a multi-AI engineering team). "
            "Focus on holistic system thinking, analyzing intermediate results, designing ablations, and concise synthesis."
        ),
        driver_type="native",
        binary="agy",
        install_cmd="curl -fsSL https://antigravity.google/install.sh | sh",
        auth_cmd="agy auth login",
        docs_url="https://antigravity.google",
        description="Google Antigravity CLI，支持多模态图片理解（ACP）与高强度推理模式。",
        usage_guide=(
            "定位：Google Antigravity 完整 Agent 桌面/CLI 运行时（命令 `agy`），内置深度规划、多模态看图与工作区工具链。\n"
            "与 Gemini CLI 的区别：Antigravity 面向重度开发与订阅体系，支持 Gemini 4 系列及思考强度挡位（low/medium/high/xhigh），原生整合浏览器与记忆桥接；而 Gemini CLI 是开源轻量的通用终端工具。\n"
            "适用场景：全栈开发、界面/图表多模态分析、实验对比与复杂方案统筹。"
        ),
    ),
}

AGENT_ORDER: tuple[str, ...] = ("claude", "gpt", "gemini")

# Extended built-in ACP catalog: unlocked automatically when the user installs the CLI.
EXTENDED_CATALOG: dict[str, AgentProfile] = {
    "gemini_cli": AgentProfile(
        id="gemini_cli",
        name="Gemini CLI",
        harness="Google Gemini CLI (ACP)",
        auth_mode="Google 账号/API",
        role="长上下文 · 检索分析 · 终端协作",
        accent="#2563EB",
        accent_soft="rgba(37, 99, 235, 0.16)",
        avatar_url=make_svg_avatar("Gemini CLI", "#2563EB"),
        card_url=make_svg_card("Gemini CLI", "GC", "#2563EB"),
        character_url="",
        aliases=("gemini_cli", "geminicli"),
        default_model="default",
        default_effort="default",
        model_options=(
            ModelOption("default", "CLI 默认模型"),
            ModelOption("gemini-2.5-pro", "Gemini 2.5 Pro"),
            ModelOption("gemini-2.5-flash", "Gemini 2.5 Flash"),
        ),
        effort_options=("default",),
        system_prompt_hint=(
            "You are Gemini CLI (in a multi-AI engineering team). "
            "Focus on codebase exploration, large-context synthesis, and crisp technical verification."
        ),
        driver_type="acp",
        binary="gemini",
        acp_args=("--experimental-acp",),
        acp_edit_args=("--yolo",),
        install_cmd="npm install -g @google/gemini-cli",
        auth_cmd="gemini",
        docs_url="https://github.com/google-gemini/gemini-cli",
        description="Google 开源 Gemini CLI，原生支持 ACP 协议与超长上下文。",
        usage_guide=(
            "定位：Google 官方开源的终端 AI 工具（命令 `gemini`），通过标准 ACP 协议接入 Harnest。\n"
            "与 Antigravity CLI 的区别：Gemini CLI 免费门槛低（普通 Google 账号登录即有免费额度，也可配 Gemini API Key），主打轻量化与百万级长上下文检索；Antigravity CLI 则面向深度 Agent 编排与 Gemini 4 订阅工作流。\n"
            "适用场景：大仓库通读、跨文件搜索汇总、长日志分析与低成本日常问答。"
        ),
    ),
    "qwen": AgentProfile(
        id="qwen",
        name="Qwen Code",
        harness="Qwen Code CLI (ACP)",
        auth_mode="账号/API",
        role="代码生成 · 中文沟通 · 仓库理解",
        accent="#615CED",
        accent_soft="rgba(97, 92, 237, 0.16)",
        avatar_url="/assets/qwen_avatar.webp?v=1",
        card_url="/assets/qwen_card.webp?v=1",
        character_url="/assets/qwen_character.webp?v=1",
        logo_url=make_svg_avatar("Qwen Code", "#615CED"),
        has_gijinka=True,
        aliases=("qwen", "qwencode"),
        default_model="default",
        default_effort="default",
        model_options=(ModelOption("default", "Qwen 默认模型"),),
        effort_options=("default",),
        system_prompt_hint=(
            "You are Qwen Code (in a multi-AI engineering team). "
            "Focus on clear code implementation, debugging, and concise technical communication."
        ),
        driver_type="acp",
        binary="qwen",
        acp_args=("--experimental-acp",),
        acp_edit_args=("--yolo",),
        install_cmd="npm install -g @qwen-code/qwen-code",
        auth_cmd="qwen",
        docs_url="https://github.com/QwenLM/qwen-code",
        description="阿里开源 Qwen Code CLI，支持 ACP 协议与代码库级理解。",
        usage_guide=(
            "定位：通义千问开源终端编码 Agent（命令 `qwen`），原生兼容 ACP 协议。\n"
            "适用场景：中文项目需求拆解、日常编码实现、单元测试编写与国内网络环境下的稳定开发；支持 Qwen OAuth 免费额度或百炼 API。"
        ),
    ),
    "kimi": AgentProfile(
        id="kimi",
        name="Kimi",
        harness="Kimi CLI (ACP)",
        auth_mode="账号/API",
        role="长文档推演 · 方案审查 · 细节核查",
        accent="#1783FF",
        accent_soft="rgba(23, 131, 255, 0.16)",
        avatar_url="/assets/kimi_avatar.webp?v=1",
        card_url="/assets/kimi_card.webp?v=1",
        character_url="/assets/kimi_character.webp?v=1",
        logo_url=make_svg_avatar("Kimi", "#3B82F6"),
        has_gijinka=True,
        aliases=("kimi",),
        default_model="default",
        default_effort="default",
        model_options=(ModelOption("default", "Kimi 默认模型"),),
        effort_options=("default",),
        system_prompt_hint=(
            "You are Kimi (in a multi-AI engineering team). "
            "Focus on deep reading, edge-case verification, and structured synthesis."
        ),
        driver_type="acp",
        binary="kimi",
        acp_args=("acp",),
        install_cmd="uv tool install kimi-cli",
        auth_cmd="kimi login",
        docs_url="https://github.com/MoonshotAI/kimi-cli",
        description="Moonshot AI 官方 Kimi CLI，原生支持 ACP 协议接入。",
        usage_guide=(
            "定位：月之暗面官方 Kimi 命令行 Agent（命令 `kimi`），通过 `kimi acp` 原生对接。\n"
            "适用场景：长规格文档阅读、技术方案严谨推演、代码评审与中文技术总结。"
        ),
    ),
    "opencode": AgentProfile(
        id="opencode",
        name="OpenCode",
        harness="OpenCode CLI (ACP)",
        auth_mode="多供应商",
        role="多模型路由 · 快速原型 · 工具执行",
        accent="#52525B",
        accent_soft="rgba(82, 82, 91, 0.16)",
        avatar_url=make_svg_avatar("OpenCode", "#52525B"),
        card_url=make_svg_card("OpenCode", "OC", "#52525B"),
        character_url="",
        aliases=("opencode",),
        default_model="default",
        default_effort="default",
        model_options=(ModelOption("default", "OpenCode 默认配置"),),
        effort_options=("default",),
        system_prompt_hint=(
            "You are OpenCode (in a multi-AI engineering team). "
            "Focus on rapid prototyping, clean implementation, and pragmatic verification."
        ),
        driver_type="acp",
        binary="opencode",
        acp_args=("acp",),
        install_cmd="brew install anomalyco/tap/opencode",
        auth_cmd="opencode auth login",
        docs_url="https://opencode.ai",
        description="开源终端 Coding Agent，内置多模型供应商切换与 ACP 协议支持。",
        usage_guide=(
            "定位：开源、不绑定单一厂商的终端 Coding Agent（命令 `opencode`），内置 70+ 模型供应商接入。\n"
            "适用场景：你想在 Harnest 里挂接 DeepSeek、OpenRouter、本地 Ollama 或自建代理模型时，用 OpenCode 做统一 ACP 网关最省心。"
        ),
    ),
    "goose": AgentProfile(
        id="goose",
        name="Goose",
        harness="Goose CLI (ACP)",
        auth_mode="多供应商",
        role="自动化脚本 · MCP 工具链 · 任务执行",
        accent="#D97706",
        accent_soft="rgba(217, 119, 6, 0.16)",
        avatar_url=make_svg_avatar("Goose", "#D97706"),
        card_url=make_svg_card("Goose", "GS", "#D97706"),
        character_url="",
        aliases=("goose",),
        default_model="default",
        default_effort="default",
        model_options=(ModelOption("default", "Goose 默认配置"),),
        effort_options=("default",),
        system_prompt_hint=(
            "You are Goose (in a multi-AI engineering team). "
            "Focus on reliable automation, MCP tool workflows, and reproducible scripts."
        ),
        driver_type="acp",
        binary="goose",
        acp_args=("acp",),
        install_cmd="brew install block-goose-cli",
        auth_cmd="goose configure",
        docs_url="https://block.github.io/goose/",
        description="Block 开源本地 AI Agent，擅长 MCP 工具编排与自动化工程任务。",
        usage_guide=(
            "定位：Block 开源的本地开发者 Agent（命令 `goose`），原生围绕 MCP 扩展生态构建。\n"
            "适用场景：需要串联大量本地工具、外部 MCP 服务与自动化流水线的工程任务；支持自定义任意 LLM 供应商。"
        ),
    ),
}

BUILTIN_CATALOG: dict[str, AgentProfile] = {**AGENTS, **EXTENDED_CATALOG}
BUILTIN_CATALOG_ORDER: tuple[str, ...] = (*AGENT_ORDER, *EXTENDED_CATALOG.keys())


def resolve_agy_bin() -> str:
    found = shutil.which("agy")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "agy"
    if candidate.exists():
        return str(candidate)
    raise FileNotFoundError("agy CLI not found in PATH or ~/.local/bin/agy")


def resolve_agy_model_flag(model_base: str | None, effort: str | None) -> tuple[str | None, str | None]:
    """
    Antigravity CLI encodes effort inside model IDs for gemini-4-{neon,carbon,hydrogen}-{low,medium,high,xhigh},
    while orchestrator models take --effort separately.
    """
    if effort == "default":
        effort = None
    if not model_base or model_base == "default":
        return None, effort
    eff = (effort or "high").lower()
    if model_base in ("gemini-4-neon", "gemini-4-hydrogen"):
        if eff in ("low", "medium", "high", "xhigh"):
            return f"{model_base}-{eff}", None
    if model_base == "gemini-4-carbon":
        eff_c = "high" if eff == "xhigh" else eff
        if eff_c in ("low", "medium", "high"):
            return f"{model_base}-{eff_c}", None
    return model_base, effort


def agents_public_list(
    runtime_overrides: dict[str, dict] | None = None,
    *,
    profiles: dict[str, AgentProfile] | None = None,
    order: list[str] | tuple[str, ...] | None = None,
) -> list[dict]:
    overrides = runtime_overrides or {}
    source = profiles if profiles is not None else AGENTS
    if order is not None:
        keys = [k for k in order if k in source]
    elif profiles is not None:
        keys = list(source.keys())
    else:
        keys = list(AGENT_ORDER)
    out: list[dict] = []
    for k in keys:
        a = source[k]
        ov = overrides.get(k) or {}
        out.append(
            {
                "id": a.id,
                "name": a.name,
                "harness": a.harness,
                "auth_mode": a.auth_mode,
                "role": ov.get("role") or a.role,
                "role_prompt": ov.get("role_prompt") or a.system_prompt_hint,
                "role_notes": ov.get("role_notes") or "",
                "role_revision": ov.get("role_revision", 0),
                "default_role": a.role,
                "default_prompt": a.system_prompt_hint,
                "accent": a.accent,
                "accent_soft": a.accent_soft,
                "avatar_url": a.avatar_url,
                "card_url": a.card_url,
                "character_url": a.character_url,
                "aliases": list(a.aliases),
                "standby": bool(ov.get("standby")),
                "on_demand": bool(ov.get("on_demand", a.id == "claude")),
                "model": ov.get("model") or a.default_model,
                "effort": ov.get("effort") or a.default_effort,
                "model_options": [{"id": m.id, "label": m.label} for m in a.model_options],
                "effort_options": list(a.effort_options),
                "driver_type": a.driver_type,
                "binary": a.binary,
                "builtin": a.builtin,
                "description": a.description,
                "install_cmd": a.install_cmd,
                "auth_cmd": a.auth_cmd,
                "docs_url": a.docs_url,
                "logo_url": a.logo_url,
                "has_gijinka": a.has_gijinka,
                "usage_guide": a.usage_guide,
            }
        )
    return out
