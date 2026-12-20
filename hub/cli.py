"""Harnest CLI entrypoint (`harnest`).

Running `harnest` with no arguments starts the local Web UI on an available port
and opens it automatically in your default browser.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

from hub.config import DATA_DIR, DEFAULT_HOST, DEFAULT_PORT, SERVER_URL
from hub.db import Store
from hub.drivers import build_drivers
from hub.orchestrator import Orchestrator
from hub.squads import SquadRegistry


def pick_port(host: str, preferred: int, *, strict: bool = False, span: int = 35) -> int:
    """Return `preferred` if bindable, else scan upward for a free port (unless `strict`)."""
    candidates = [preferred] if strict else range(preferred, preferred + span)
    for port in candidates:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
                return port
            except OSError:
                if strict:
                    raise
    raise RuntimeError(f"未找到可用端口（已尝试 {preferred}–{preferred + span - 1}）")


def _open_browser_when_ready(host: str, port: int, url: str, timeout_s: float = 12.0) -> None:
    deadline = time.monotonic() + timeout_s
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.25)
            if sock.connect_ex((connect_host, port)) == 0:
                webbrowser.open(url)
                return
        time.sleep(0.15)


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn
    from hub import registry

    host = args.host
    explicit_port = args.port is not None
    port = pick_port(host, args.port if explicit_port else DEFAULT_PORT, strict=explicit_port)
    url = f"http://{host}:{port}"

    store = Store()
    unlocked = registry.unlocked_agents(store, refresh=True)
    names = ", ".join(a["name"] for a in unlocked) if unlocked else "暂未检测到（可在网页「AI 角色库」查看安装指引）"

    print(f"✨ Harnest Local Hub : {url}")
    print(f"   数据目录          : {DATA_DIR}")
    print(f"   已解锁 AI ({len(unlocked)})     : {names}", flush=True)

    if getattr(args, "open_browser", False):
        threading.Thread(
            target=_open_browser_when_ready,
            args=(host, port, url),
            daemon=True,
        ).start()

    uvicorn.run("hub.server:app", host=host, port=port, reload=False, log_level="info")
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    from hub import registry

    store = Store()
    entries = registry.catalog_entries(store, refresh=True)
    unlocked_cnt = sum(1 for e in entries if e["unlocked"])
    print(f"Harnest 环境体检 · 数据目录: {DATA_DIR}")
    print(f"已解锁角色: {unlocked_cnt} / {len(entries)}\n")
    for e in entries:
        mark = "✓ 已解锁" if e["unlocked"] else ("○ 已停用" if e["installed"] else "✗ 未安装")
        proto = "ACP" if e["driver_type"] == "acp" else "原生"
        detail = e["version"] or e["binary_path"] or (f"安装: {e['install_cmd']}" if e["install_cmd"] else f"命令: {e['binary']}")
        print(f"  {mark}  {e['name']:<12s} [{proto:2s}]  {detail}")
    return 0


def cmd_run_room(args: argparse.Namespace, mode: str) -> int:
    store = Store()
    drivers = build_drivers(
        claude_model=args.claude_model,
        claude_fallback=None if args.no_claude_fallback else args.claude_fallback,
        claude_effort=args.claude_effort,
        gemini_model=args.gemini_model,
        store=store,
    )
    orch = Orchestrator(store=store, drivers=drivers, server_url=args.server_url)
    asyncio.run(
        orch.run_room(
            topic=args.topic,
            mode=mode,
            title=args.title,
            repo_path=getattr(args, "repo", None),
            max_turns=args.max_turns,
            first_speaker=args.first,
            verbose=True,
        )
    )
    return 0


def cmd_squad(args: argparse.Namespace) -> int:
    reg = SquadRegistry()
    if args.squad_cmd == "list":
        squads = reg.list_all()
        if not squads:
            print("No squads configured yet.")
            return 0
        for sq in squads:
            a = sq.get("agents", {})
            g_sid = (a.get("gpt", {}).get("session_id") or a.get("gpt", {}).get("attach_session_id") or "-")[:10]
            m_sid = (a.get("gemini", {}).get("session_id") or f"bridge:{(a.get('gemini', {}).get('hydrate_agy_desktop_id') or '')[:8]}")
            c_sid = (a.get("claude", {}).get("session_id") or "new")[:10]
            print(f"{sq['id']:12s} | {sq['name']} | workspace={sq['workspace']}")
            print(f"             gpt={g_sid} | gemini={m_sid} | claude={a.get('claude', {}).get('model')}({a.get('claude', {}).get('effort')})[{c_sid}]")
        return 0

    if args.squad_cmd == "show":
        print(json.dumps(reg.load(args.squad_id), ensure_ascii=False, indent=2))
        return 0

    if args.squad_cmd == "run":
        store = Store()
        orch = Orchestrator(store=store, server_url=args.server_url)
        asyncio.run(
            orch.run_squad(
                squad_id=args.squad_id,
                topic=args.topic,
                title=args.title,
                room_id=args.room,
                run_mode=("direct" if args.one_shot else "auto"),
                max_turns=args.max_turns,
                first_speaker=args.first,
                claude_policy=("disabled" if args.claude_max_turns == 0 else "on_demand"),
                claude_max_turns=args.claude_max_turns,
                allow_edits_override=(True if args.allow_edits else (False if args.read_only else None)),
                registry=reg,
                verbose=True,
            )
        )
        return 0

    return 1


def cmd_list(_args: argparse.Namespace) -> int:
    store = Store()
    rooms = store.list_rooms(limit=25)
    if not rooms:
        print("No rooms yet.")
        return 0
    for r in rooms:
        print(f"{r['id']}  [{r['mode']:7s}] [{r['status']:9s}] ({r['turn_count']} turns)  {r['title']}")
    return 0


def build_parser(*, default_open_browser: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harnest",
        description="Harnest · 本地多 AI CLI 协作工作台（直接运行 `harnest` 启动服务并打开浏览器）",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"监听地址（默认 {DEFAULT_HOST}）")
    parser.add_argument("--port", type=int, default=None, help=f"监听端口（默认自动从 {DEFAULT_PORT} 寻找空闲端口）")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        default=not default_open_browser,
        help="启动后不自动打开浏览器",
    )
    parser.add_argument(
        "--open",
        dest="force_open",
        action="store_true",
        help="启动后自动打开浏览器",
    )

    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="启动本地 Web UI 与 WebSocket 服务")
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--no-browser", action="store_true", default=not default_open_browser)
    p_serve.add_argument("--open", dest="force_open", action="store_true")

    sub.add_parser("doctor", help="检测本机已安装的官方 AI CLI 与解锁状态")

    def add_common_run_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--title", default=None)
        p.add_argument("--max-turns", type=int, default=9)
        p.add_argument("--first", default="gpt")
        p.add_argument("--claude-model", default="default")
        p.add_argument("--claude-fallback", default=None)
        p.add_argument("--no-claude-fallback", action="store_true")
        p.add_argument("--claude-effort", default="default")
        p.add_argument("--gemini-model", default=None)
        p.add_argument("--server-url", default=SERVER_URL)

    p_discuss = sub.add_parser("discuss", help="从命令行发起群聊讨论房间")
    p_discuss.add_argument("topic", help="讨论主题或问题")
    p_discuss.add_argument("--repo", default=None, help="可选工作目录")
    add_common_run_args(p_discuss)

    p_dev = sub.add_parser("dev", help="从命令行发起 Git Worktree 并行开发房间")
    p_dev.add_argument("topic", help="开发需求")
    p_dev.add_argument("--repo", required=True, help="目标 Git 仓库路径")
    add_common_run_args(p_dev)

    p_squad = sub.add_parser("squad", help="管理并运行持久化执行群组")
    sq_sub = p_squad.add_subparsers(dest="squad_cmd", required=True)
    sq_sub.add_parser("list", help="列出已配置群组")
    p_sq_show = sq_sub.add_parser("show", help="查看群组配置")
    p_sq_show.add_argument("squad_id")
    p_sq_run = sq_sub.add_parser("run", help="在群组中发起一轮协作")
    p_sq_run.add_argument("squad_id")
    p_sq_run.add_argument("topic")
    p_sq_run.add_argument("--title", default=None)
    p_sq_run.add_argument("--room", default=None)
    p_sq_run.add_argument("--max-turns", type=int, default=8)
    p_sq_run.add_argument("--first", default="gpt")
    p_sq_run.add_argument("--claude-max-turns", type=int, default=1)
    p_sq_run.add_argument("--one-shot", action="store_true")
    p_sq_run.add_argument("--allow-edits", action="store_true")
    p_sq_run.add_argument("--read-only", action="store_true")
    p_sq_run.add_argument("--server-url", default=SERVER_URL)

    sub.add_parser("list", help="列出所有已记录的协作房间")
    return parser


def main(argv: list[str] | None = None, *, default_open_browser: bool = True) -> int:
    parser = build_parser(default_open_browser=default_open_browser)
    args = parser.parse_args(argv)
    if args.command in (None, "serve"):
        args.open_browser = bool(args.force_open or not args.no_browser)
        return cmd_serve(args)
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "discuss":
        return cmd_run_room(args, mode="discuss")
    if args.command == "dev":
        return cmd_run_room(args, mode="dev")
    if args.command == "squad":
        return cmd_squad(args)
    if args.command == "list":
        return cmd_list(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
