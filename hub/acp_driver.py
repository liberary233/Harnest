from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from hub import images
from hub.drivers import (
    ActivityCallback,
    BaseDriver,
    DriverResult,
    StatusCallback,
    StreamCallback,
    _short,
    _terminate_proc,
    resolve_idle_timeout,
    resolve_wall_timeout,
)


def _pick_permission_option(params: dict[str, Any], allow_edits: bool) -> dict[str, Any]:
    """Choose an ACP permission response matching allow_edits."""
    if not allow_edits:
        return {"outcome": {"outcome": "cancelled"}}
    options = params.get("options") or []
    for preferred in ("allow_always", "allow_once", "allow"):
        for opt in options:
            if not isinstance(opt, dict):
                continue
            kind = str(opt.get("kind") or "").lower()
            opt_id = opt.get("optionId") or opt.get("id")
            if opt_id and preferred in kind:
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
    for opt in options:
        if isinstance(opt, dict):
            opt_id = opt.get("optionId") or opt.get("id")
            if opt_id and "reject" not in str(opt.get("kind") or "").lower():
                return {"outcome": {"outcome": "selected", "optionId": opt_id}}
    return {"outcome": {"outcome": "cancelled"}}


class AcpDriver(BaseDriver):
    """Universal Agent Client Protocol (ACP) JSON-RPC 2.0 over stdio driver.

    Works with any ACP-compliant coding CLI (Gemini CLI, OpenCode, Goose, Qwen Code,
    Kimi CLI, or user-defined custom ACP commands) without per-CLI output parsers.
    """

    def __init__(
        self,
        agent_id: str,
        binary: str,
        *,
        acp_args: tuple[str, ...] = ("acp",),
        acp_edit_args: tuple[str, ...] = (),
        default_model: str | None = None,
        default_effort: str | None = None,
        display_name: str | None = None,
    ) -> None:
        self.agent_id = agent_id
        self.binary = binary
        self.acp_args = tuple(acp_args)
        self.acp_edit_args = tuple(acp_edit_args)
        self.default_model = default_model
        self.default_effort = default_effort
        self.display_name = display_name or agent_id

    async def send(
        self,
        prompt: str,
        *,
        cwd: Path,
        image_paths: tuple[Path, ...] = (),
        session_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        allow_edits: bool = True,
        read_only_tools: bool = False,
        timeout_s: float | None = None,
        max_wall_timeout_s: float | None = None,
        on_status: StatusCallback | None = None,
        on_activity: ActivityCallback | None = None,
        on_stream: StreamCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> DriverResult:
        chosen_model = model or self.default_model
        chosen_effort = effort or self.default_effort
        args = [self.binary, *self.acp_args]
        if allow_edits and self.acp_edit_args:
            args.extend(self.acp_edit_args)

        idle_limit = resolve_idle_timeout(timeout_s)
        wall_limit = resolve_wall_timeout(max_wall_timeout_s)
        start = time.monotonic()
        last_activity = start

        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(cwd),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=48 * 1024 * 1024,
            start_new_session=True,
        )

        chunks: list[str] = []
        trace: list[str] = []
        pictures: list[str] = []
        stderr_chunks: list[bytes] = []
        sequence = 0
        last_stream_ts = 0.0

        async def drain_stderr() -> None:
            nonlocal last_activity
            if not proc.stderr:
                return
            while True:
                data = await proc.stderr.read(8192)
                if not data:
                    break
                last_activity = time.monotonic()
                if len(stderr_chunks) < 32:
                    stderr_chunks.append(data)

        async def write(**fields: Any) -> None:
            assert proc.stdin is not None
            payload = (json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False) + "\n").encode("utf-8")
            proc.stdin.write(payload)
            await proc.stdin.drain()

        async def rpc(method: str, **params: Any) -> dict[str, Any]:
            nonlocal sequence, last_activity, last_stream_ts
            assert proc.stdout is not None
            sequence += 1
            req_id = sequence
            await write(id=req_id, method=method, params=params)
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    err_tail = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()[-240:]
                    raise RuntimeError(
                        f"{self.display_name} ACP 在 {method} 时退出" + (f"：{err_tail}" if err_tail else "")
                    )
                last_activity = time.monotonic()
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if "method" in event:
                    ev_method = event["method"]
                    if "id" in event:
                        if ev_method == "session/request_permission":
                            await write(
                                id=event["id"],
                                result=_pick_permission_option(event.get("params") or {}, allow_edits),
                            )
                        else:
                            await write(id=event["id"], error={"code": -32601, "message": "Unsupported"})
                    if method != "session/prompt" or ev_method != "session/update":
                        continue
                    update = (event.get("params") or {}).get("update") or {}
                    kind = update.get("sessionUpdate")
                    if kind == "agent_message_chunk":
                        block = update.get("content") or {}
                        btype = block.get("type")
                        if btype == "image" and block.get("data"):
                            pictures.append(block["data"])
                        elif btype == "text" and block.get("text"):
                            chunks.append(str(block["text"]))
                            now = time.monotonic()
                            if on_stream and (now - last_stream_ts >= 0.15):
                                last_stream_ts = now
                                await on_stream("".join(chunks), "正在流式输出…")
                    elif kind == "agent_thought_chunk":
                        block = update.get("content") or {}
                        txt = block.get("text")
                        if txt and on_activity:
                            await on_activity("thought", "推理思考", _short(txt, 260), "done")
                    elif kind in ("tool_call", "tool_call_update"):
                        title = _short(update.get("title") or update.get("toolCallId") or "工具调用", 160)
                        st_raw = str(update.get("status") or "").lower()
                        act_status = (
                            "error"
                            if st_raw in ("failed", "error", "cancelled")
                            else "done"
                            if st_raw in ("completed", "done")
                            else "running"
                        )
                        if act_status != "running":
                            trace.append(f"TOOL: {title}")
                        if on_status and act_status == "running":
                            await on_status("working", _short(title, 48))
                        if on_activity:
                            await on_activity(
                                "tool",
                                title,
                                _short(update.get("rawInput") or "", 240),
                                act_status,
                                str(update.get("toolCallId") or ""),
                            )
                elif event.get("id") == req_id:
                    if "error" in event:
                        err = event["error"]
                        msg = err.get("message") if isinstance(err, dict) else str(err)
                        raise RuntimeError(f"{self.display_name} ACP {method} 失败：{msg}")
                    return event.get("result") or {}

        async def run() -> DriverResult:
            init = await rpc("initialize", protocolVersion=1, clientCapabilities={})
            prompt_caps = ((init.get("agentCapabilities") or {}).get("promptCapabilities") or {})
            options: dict[str, Any] = {"cwd": str(cwd.resolve()), "mcpServers": []}

            sid = session_id or ""
            if sid:
                try:
                    await rpc("session/load", sessionId=sid, **options)
                except RuntimeError:
                    sid = (await rpc("session/new", **options)).get("sessionId") or ""
            else:
                sid = (await rpc("session/new", **options)).get("sessionId") or ""

            try:
                await rpc("session/set_mode", sessionId=sid, modeId="auto" if allow_edits else "plan")
            except RuntimeError:
                pass

            if chosen_model and chosen_model != "default":
                try:
                    await rpc("session/set_model", sessionId=sid, modelId=chosen_model)
                except RuntimeError:
                    pass

            blocks: list[dict[str, Any]] = []
            if image_paths and prompt_caps.get("image"):
                for p in image_paths:
                    blocks.append({"type": "image", "mimeType": images.mime(p), "data": images.encoded(p)})
            blocks.append({"type": "text", "text": prompt})

            if on_status:
                await on_status("thinking", f"{self.display_name} 思考中…")

            result = await rpc("session/prompt", sessionId=sid, prompt=blocks)
            text = "".join(chunks).strip()
            if not text and not pictures:
                raise RuntimeError(f"{self.display_name} ACP 未返回有效输出 (stopReason={result.get('stopReason')})")
            return DriverResult(
                agent_id=self.agent_id,
                session_id=sid,
                text=text,
                output_images=pictures,
                elapsed_s=time.monotonic() - start,
                meta={
                    "model": chosen_model or "default",
                    "effort": chosen_effort or "default",
                    "usage": result.get("usage"),
                    "trace": trace[-20:],
                    "had_actions": bool(trace),
                    "protocol": "acp",
                },
            )

        async def watch_timeout() -> str | None:
            limits = [x for x in (idle_limit, wall_limit) if x is not None]
            if not limits:
                return None
            poll_s = min(0.5, max(0.02, min(limits) / 4.0))
            while True:
                now = time.monotonic()
                if idle_limit is not None and (now - last_activity) >= idle_limit:
                    return "idle"
                if wall_limit is not None and (now - start) >= wall_limit:
                    return "wall"
                await asyncio.sleep(poll_s)

        stderr_task = asyncio.create_task(drain_stderr())
        turn = asyncio.create_task(run())
        stop = asyncio.create_task(cancel_event.wait()) if cancel_event else None
        watchdog = asyncio.create_task(watch_timeout()) if (idle_limit is not None or wall_limit is not None) else None
        waiters = [t for t in (turn, stop, watchdog) if t is not None]
        try:
            done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if stop and stop in done:
                raise asyncio.CancelledError("Task paused/stopped by user")
            if watchdog and watchdog in done:
                kind = watchdog.result()
                if kind == "idle" and idle_limit is not None:
                    raise TimeoutError(f"{self.display_name} ACP idle timed out after {idle_limit:.0f}s (no output)")
                if kind == "wall" and wall_limit is not None:
                    raise TimeoutError(f"{self.display_name} ACP wall-clock timed out after {wall_limit:.0f}s")
                raise TimeoutError(f"{self.display_name} ACP timed out")
            return await turn
        finally:
            for task in (turn, stop, watchdog, stderr_task):
                if task and not task.done():
                    task.cancel()
            await _terminate_proc(proc)
            await asyncio.gather(
                *(t for t in (turn, stop, watchdog, stderr_task) if t is not None),
                return_exceptions=True,
            )
