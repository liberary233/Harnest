from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Awaitable

from hub import images
from hub.config import resolve_agy_bin, resolve_agy_model_flag


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# Outer watchdog defaults:
# - Native CLIs (codex exec, claude -p, agy --print-timeout=0) do not enforce a short
#   wall-clock turn cap; they enforce inner per-API/per-tool timeouts.
# - Harnest tracks live stdout/stderr activity and only times out after prolonged silence
#   (default 900s = 15m, covering high-effort thinking and long foreground commands).
# - An optional hard wall-clock ceiling can be enabled via HARNEST_MAX_TURN_TIMEOUT_S (>0).
DEFAULT_IDLE_TIMEOUT_S = 900.0
DEFAULT_MAX_WALL_TIMEOUT_S = 0.0


def resolve_idle_timeout(timeout_s: float | None) -> float | None:
    val = _env_float("HARNEST_IDLE_TIMEOUT_S", DEFAULT_IDLE_TIMEOUT_S) if timeout_s is None else float(timeout_s)
    return val if val > 0 else None


def resolve_wall_timeout(max_wall_timeout_s: float | None) -> float | None:
    val = (
        _env_float("HARNEST_MAX_TURN_TIMEOUT_S", DEFAULT_MAX_WALL_TIMEOUT_S)
        if max_wall_timeout_s is None
        else float(max_wall_timeout_s)
    )
    return val if val > 0 else None


async def _terminate_proc(proc: asyncio.subprocess.Process, grace_s: float = 3.0) -> None:
    """Gracefully terminate a subprocess (and its process group) before escalating to SIGKILL."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except ProcessLookupError:
            return
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_s)
        return
    except asyncio.TimeoutError:
        pass
    if proc.returncode is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except ProcessLookupError:
                return
        await proc.wait()


@dataclass
class DriverResult:
    agent_id: str
    session_id: str
    text: str
    elapsed_s: float
    meta: dict[str, Any] = field(default_factory=dict)
    output_images: list[str] = field(default_factory=list, repr=False)


StatusCallback = Callable[[str, str], Awaitable[None]]
ActivityCallback = Callable[..., Awaitable[None]]  # kind, title, detail, status, optional tool id
StreamCallback = Callable[[str, str], Awaitable[None]]  # (live_text_so_far, current_step_note)


async def _stream_proc(
    cmd: list[str],
    cwd: Path,
    timeout_s: float | None,
    on_stdout_line: Callable[[str], Awaitable[None]],
    cancel_event: asyncio.Event | None = None,
    stdin_data: bytes | None = None,
    *,
    max_wall_timeout_s: float | None = None,
    abort_event: asyncio.Event | None = None,
) -> tuple[int, list[str], str]:
    """Run a CLI subprocess with streaming stdout, activity-based idle watchdog, optional wall cap, and cancellation."""
    idle_limit = timeout_s if (timeout_s is not None and timeout_s > 0) else None
    wall_limit = max_wall_timeout_s if (max_wall_timeout_s is not None and max_wall_timeout_s > 0) else None

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        stdin=asyncio.subprocess.PIPE if stdin_data else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=32 * 1024 * 1024,
        start_new_session=True,
    )
    stdout_lines: list[str] = []
    stderr_chunks: list[bytes] = []
    start_ts = time.monotonic()
    last_activity = start_ts
    timeout_kind: str | None = None

    async def read_stderr() -> None:
        nonlocal last_activity
        assert proc.stderr is not None
        while True:
            chunk = await proc.stderr.read(8192)
            if not chunk:
                break
            last_activity = time.monotonic()
            stderr_chunks.append(chunk)

    async def read_stdout() -> None:
        nonlocal last_activity
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            last_activity = time.monotonic()
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            stdout_lines.append(line)
            await on_stdout_line(line)
            last_activity = time.monotonic()

    async def watch_cancel() -> None:
        if not cancel_event:
            return
        await cancel_event.wait()
        await _terminate_proc(proc)

    async def watch_abort() -> None:
        if not abort_event:
            return
        await abort_event.wait()
        await _terminate_proc(proc)

    async def watch_timeout() -> None:
        nonlocal timeout_kind
        limits = [x for x in (idle_limit, wall_limit) if x is not None]
        if not limits:
            return
        poll_s = min(0.5, max(0.02, min(limits) / 4.0))
        while proc.returncode is None:
            now = time.monotonic()
            if idle_limit is not None and (now - last_activity) >= idle_limit:
                timeout_kind = "idle"
                await _terminate_proc(proc)
                return
            if wall_limit is not None and (now - start_ts) >= wall_limit:
                timeout_kind = "wall"
                await _terminate_proc(proc)
                return
            await asyncio.sleep(poll_s)

    async def write_input() -> None:
        if stdin_data and proc.stdin:
            try:
                proc.stdin.write(stdin_data)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

    stderr_task = asyncio.create_task(read_stderr())
    stdout_task = asyncio.create_task(read_stdout())
    input_task = asyncio.create_task(write_input())
    cancel_task = asyncio.create_task(watch_cancel()) if cancel_event else None
    abort_task = asyncio.create_task(watch_abort()) if abort_event else None
    watchdog_task = asyncio.create_task(watch_timeout()) if (idle_limit is not None or wall_limit is not None) else None

    try:
        await proc.wait()
        # Drain remaining buffered pipe output briefly, then cancel any lingering reader.
        pending_io = [t for t in (stdout_task, stderr_task, input_task) if not t.done()]
        if pending_io:
            try:
                await asyncio.wait_for(asyncio.gather(*pending_io), timeout=2.0)
            except asyncio.TimeoutError:
                for t in pending_io:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*pending_io, return_exceptions=True)
        else:
            await asyncio.gather(stdout_task, stderr_task, input_task)
    finally:
        for t in (cancel_task, abort_task, watchdog_task):
            if t and not t.done():
                t.cancel()
        extra = [t for t in (cancel_task, abort_task, watchdog_task) if t is not None]
        if extra:
            await asyncio.gather(*extra, return_exceptions=True)

    if cancel_event and cancel_event.is_set():
        raise asyncio.CancelledError("Task paused/stopped by user")
    if timeout_kind == "idle" and idle_limit is not None:
        raise TimeoutError(f"Command idle timed out after {idle_limit:.0f}s (no output)") from None
    if timeout_kind == "wall" and wall_limit is not None:
        raise TimeoutError(f"Command wall-clock timed out after {wall_limit:.0f}s") from None

    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    return proc.returncode or 0, stdout_lines, stderr_text


def _short(text: str, limit: int = 160) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


class BaseDriver:
    agent_id: str = ""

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
        raise NotImplementedError


_CLAUDE_SESSION_LOCKED_RE = re.compile(
    r"^API Error:.*?(?:can't help with this|Start a new session to continue)"
    r"|^Start a new session to continue.*?anthropic\.com/legal/aup",
    re.IGNORECASE | re.DOTALL,
)
_CLAUDE_CONN_LOST_RE = re.compile(
    r"API Error:\s*(?:Connection lost mid-response|ECONNRESET|stream disconnected)[^\n]*",
    re.IGNORECASE,
)


def _claude_final_text(segments: list[str], result: str, truncated: bool) -> str:
    """Reconcile continuation chunks with a final CLI snapshot or a last-chunk result."""
    if not segments or (len(segments) == 1 and result and not truncated):
        return result

    # Compare whitespace-normalized copies only. Preserve Markdown in the chosen source.
    text = segments[0]
    key = " ".join(text.split())
    for chunk in segments[1:]:
        part = " ".join(chunk.split())
        if part == key or part.startswith(key + " "):
            text, key = chunk, part
        else:
            text += "\n\n" + chunk
            key += " " + part

    final = " ".join(result.split())
    if final.replace(" ", "") == key.replace(" ", "") or final.startswith(key + " "):
        return result
    if not final or key.endswith(" " + final):
        return text
    return text + "\n\n" + result


class ClaudeDriver(BaseDriver):
    """Claude Code CLI streaming driver (`stream-json --verbose`) with full-permission mode and live mid-turn updates."""

    agent_id = "claude"

    def __init__(
        self,
        primary_model: str = "default",
        fallback_model: str | None = None,
        effort: str | None = None,
        retries_per_model: int = 2,
        binary: str = "claude",
    ) -> None:
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        self.effort = effort
        self.retries_per_model = retries_per_model
        self.binary = binary or "claude"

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
        chosen_primary = model or self.primary_model
        chosen_effort = effort or self.effort
        models = [chosen_primary]
        if self.fallback_model and self.fallback_model != chosen_primary:
            models.append(self.fallback_model)

        last_err = "Claude invocation failed"
        resume_sid = session_id
        resume_after_disconnect = False
        carried_trace: list[str] = []
        for model_idx, mdl in enumerate(models):
            for attempt in range(1, self.retries_per_model + 1):
                if attempt > 1 or model_idx > 0:
                    if on_status:
                        note = f"连接中断，续接进度重试 {mdl} ({attempt}/{self.retries_per_model})" if resume_after_disconnect else f"重试 {mdl} ({attempt}/{self.retries_per_model})"
                        await on_status("retrying", note)
                    await asyncio.sleep(1.5 * attempt)

                active_prompt = (
                    "The previous response was interrupted by a mid-response network disconnect. "
                    "Continue directly from your existing tool results in this session without repeating completed read-only checks, "
                    "and provide your complete final response."
                    if (resume_after_disconnect and resume_sid)
                    else prompt
                )
                cmd = [self.binary, "-p", active_prompt, "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
                if mdl != "default":
                    cmd.extend(["--model", mdl])
                stdin_data = None
                if image_paths and not (resume_after_disconnect and resume_sid):
                    cmd[2:3] = ["--input-format", "stream-json"]
                    blocks = [{"type": "image", "source": {"type": "base64", "media_type": images.mime(path),
                               "data": images.encoded(path)}} for path in image_paths]
                    blocks.append({"type": "text", "text": active_prompt})
                    stdin_data = (json.dumps({"type": "user", "message": {"role": "user", "content": blocks}},
                                             ensure_ascii=False) + "\n").encode()
                if chosen_effort and chosen_effort != "default":
                    cmd.extend(["--effort", chosen_effort])
                if allow_edits:
                    cmd.append("--dangerously-skip-permissions")
                elif read_only_tools:
                    cmd.extend(["--tools", "Read,Grep,Glob", "--allowedTools", "Read,Grep,Glob"])
                else:
                    # Lightweight chat mode: disable built-in tools & MCP servers to avoid 10k+ schema overhead
                    cmd.extend(["--tools", "", "--strict-mcp-config"])
                if resume_sid:
                    cmd.extend(["--resume", resume_sid])

                result_obj: dict[str, Any] | None = None
                seen_sid = resume_sid or ""
                observed_model = ""
                live_texts: list[str] = []
                partial = ""
                last_delta = 0.0
                tools = {}
                final_segments: list[str] = []
                truncated = False
                pictures = []
                trace: list[str] = []
                abort_event = asyncio.Event()
                session_locked_msg = ""
                conn_lost_seen = False
                last_text_was_conn_lost = False

                async def handle_line(line: str) -> None:
                    nonlocal result_obj, seen_sid, observed_model, partial, last_delta
                    nonlocal session_locked_msg, truncated
                    nonlocal conn_lost_seen, last_text_was_conn_lost
                    s = line.strip()
                    if not (s.startswith("{") and s.endswith("}")):
                        return
                    try:
                        ev = json.loads(s)
                    except json.JSONDecodeError:
                        return
                    etype = ev.get("type")
                    if ev.get("parent_tool_use_id"):
                        return
                    if ev.get("session_id"):
                        seen_sid = ev["session_id"]

                    if etype == "stream_event":
                        delta = (ev.get("event") or {}).get("delta") or {}
                        if delta.get("type") == "text_delta":
                            partial += delta.get("text", "")
                            now = time.monotonic()
                            if on_stream and now - last_delta >= .1 and not partial.lstrip().startswith("API Error:"):
                                last_delta = now
                                await on_stream("\n\n".join([*live_texts, partial]), "正在输出内容…")
                    elif etype == "user":
                        for block in (ev.get("message") or {}).get("content") or []:
                            if not isinstance(block, dict) or block.get("type") != "tool_result":
                                continue
                            key = block.get("tool_use_id")
                            title = tools.pop(key, "工具")
                            failed = block.get("is_error")
                            if on_activity:
                                await on_activity("tool", title, "执行失败" if failed else "已返回结果",
                                                  "error" if failed else "done", key)
                    elif etype == "assistant":
                        message = ev.get("message") or {}
                        msg_model = str(message.get("model") or "").strip()
                        if msg_model and msg_model != "<synthetic>":
                            observed_model = msg_model
                        if message.get("stop_reason") == "max_tokens":
                            truncated = True
                        for blk in message.get("content") or []:
                            if not isinstance(blk, dict):
                                continue
                            btype = blk.get("type")
                            if btype == "image" and (blk.get("source") or {}).get("type") == "base64":
                                pictures.append(blk["source"]["data"])
                            elif btype == "tool_use":
                                last_text_was_conn_lost = False
                                final_segments.clear()
                                truncated = False
                                tname = blk.get("name", "Tool")
                                inp = blk.get("input") or {}
                                summary = (
                                    inp.get("command")
                                    or inp.get("file_path")
                                    or inp.get("path")
                                    or inp.get("pattern")
                                    or json.dumps(inp, ensure_ascii=False)[:160]
                                )
                                step_note = f"{tname}: {_short(summary, 70)}"
                                trace.append(f"TOOL {step_note}")
                                if on_status:
                                    await on_status("working", _short(step_note, 56))
                                if on_activity:
                                    tools[blk.get("id")] = tname
                                    await on_activity("tool", tname, _short(summary, 320), "running", blk.get("id"))
                                if on_stream:
                                    await on_stream("\n\n".join(live_texts), step_note)
                            elif btype == "text" and blk.get("text"):
                                partial = ""
                                txt = str(blk["text"]).strip()
                                if txt:
                                    if _CLAUDE_SESSION_LOCKED_RE.search(txt):
                                        session_locked_msg = _short(txt, 220)
                                        abort_event.set()
                                        return
                                    if _CLAUDE_CONN_LOST_RE.match(txt):
                                        conn_lost_seen = True
                                        last_text_was_conn_lost = True
                                        if on_status:
                                            await on_status("retrying", "连接中断，等待恢复/重试…")
                                        if on_stream:
                                            await on_stream("\n\n".join(live_texts), "连接中断，等待恢复/重试…")
                                        continue
                                    last_text_was_conn_lost = False
                                    live_texts.append(txt)
                                    final_segments.append(txt)
                                    if on_stream:
                                        await on_stream("\n\n".join(live_texts), "正在输出内容…")
                            elif btype == "thinking" and blk.get("thinking"):
                                if on_activity:
                                    await on_activity("thought", "推理思考", _short(blk["thinking"], 260), "done")
                    elif etype == "result":
                        result_obj = ev
                        if not observed_model and isinstance(ev.get("modelUsage"), dict):
                            real_models = [str(k).strip() for k in ev["modelUsage"] if str(k).strip() and str(k).strip() != "<synthetic>"]
                            if real_models:
                                observed_model = real_models[0]
                        res_txt = str(ev.get("result") or "")
                        if ev.get("is_error") and _CLAUDE_SESSION_LOCKED_RE.search(res_txt):
                            session_locked_msg = _short(res_txt, 220)
                            abort_event.set()
                        elif _CLAUDE_CONN_LOST_RE.match(res_txt.strip()):
                            conn_lost_seen = True

                t0 = time.monotonic()
                rc, lines, err = await _stream_proc(
                    cmd, cwd=cwd, timeout_s=resolve_idle_timeout(timeout_s),
                    on_stdout_line=handle_line, cancel_event=cancel_event,
                    stdin_data=stdin_data, max_wall_timeout_s=resolve_wall_timeout(max_wall_timeout_s),
                    abort_event=abort_event,
                )
                elapsed = time.monotonic() - t0

                if session_locked_msg:
                    last_err = f"Claude {mdl} 会话被上游拒绝/锁定：{session_locked_msg}"
                    if session_id:
                        raise RuntimeError(last_err)
                    break

                res_text_raw = str((result_obj or {}).get("result") or "").strip()
                res_is_conn_lost = bool(
                    last_text_was_conn_lost
                    or (res_text_raw and _CLAUDE_CONN_LOST_RE.match(res_text_raw))
                )
                if rc == 0 and result_obj and not result_obj.get("is_error") and not res_is_conn_lost:
                    final_text = _claude_final_text(final_segments, res_text_raw, truncated)
                    merged_trace = carried_trace + trace
                    return DriverResult(
                        agent_id=self.agent_id,
                        session_id=result_obj.get("session_id") or seen_sid,
                        text=final_text,
                        output_images=pictures,
                        elapsed_s=elapsed,
                        meta={
                            "model": observed_model or mdl,
                            "requested_model": mdl,
                            "effort": chosen_effort,
                            "cost_usd": result_obj.get("total_cost_usd"),
                            "fallback_used": model_idx > 0,
                            "usage": result_obj.get("usage"),
                            "trace": merged_trace,
                            "had_actions": len(merged_trace) > 0,
                        },
                    )
                if conn_lost_seen or res_is_conn_lost or _CLAUDE_CONN_LOST_RE.search(err):
                    if seen_sid and (trace or live_texts):
                        resume_sid = seen_sid
                        resume_after_disconnect = True
                        carried_trace.extend(trace)
                reason = "Connection lost mid-response" if conn_lost_seen else "no result"
                last_err = f"Claude {mdl} error (rc={rc}): {res_text_raw or err[:220] or reason}"
        raise RuntimeError(last_err)


class CodexDriver(BaseDriver):
    """OpenAI Codex CLI streaming driver with full-permission execution, live mid-turn narration, and auto-fork."""

    agent_id = "gpt"

    def __init__(
        self,
        default_model: str | None = None,
        default_effort: str | None = None,
        retries: int = 2,
        binary: str = "codex",
    ) -> None:
        self.default_model = default_model
        self.default_effort = default_effort
        self.retries = retries
        self.binary = binary or "codex"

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
        last_err = "Codex invocation failed"
        use_fork = False

        for attempt in range(1, self.retries + 2):
            if attempt > 1 and not use_fork:
                if on_status:
                    await on_status("retrying", f"重试 Codex ({attempt}/{self.retries})")
                await asyncio.sleep(1.5 * attempt)

            extra_flags: list[str] = []
            if chosen_model and chosen_model != "default":
                extra_flags.extend(["-m", chosen_model])
            if chosen_effort and chosen_effort != "default":
                extra_flags.extend(["-c", f'model_reasoning_effort="{chosen_effort}"'])
            if allow_edits:
                extra_flags.append("--dangerously-bypass-approvals-and-sandbox")
            elif not read_only_tools:
                # Lightweight chat mode: disable apps/plugins/shell_tool & project docs
                extra_flags.extend([
                    "-c", "project_doc_max_bytes=0",
                    "--disable", "apps",
                    "--disable", "plugins",
                    "--disable", "remote_plugin",
                    "--disable", "shell_tool",
                ])

            for path in image_paths:
                extra_flags.append(f"--image={path}")
            if session_id and use_fork:
                cmd = [self.binary, "exec", "fork", "--skip-git-repo-check", "--json", *extra_flags, session_id, prompt]
            elif session_id:
                cmd = [self.binary, "exec", "resume", "--skip-git-repo-check", "--json", *extra_flags, session_id, prompt]
            else:
                cmd = [self.binary, "exec", "--skip-git-repo-check", "--json", *extra_flags]
                if not allow_edits:
                    cmd.extend(["-s", "read-only"])
                cmd.append(prompt)

            tid = session_id or ""
            messages: list[str] = []
            phases = []
            pictures = []
            trace: list[str] = []
            usage: dict[str, Any] = {}

            async def handle_line(line: str) -> None:
                nonlocal tid, usage
                s = line.strip()
                if not s.startswith("{"):
                    return
                try:
                    ev = json.loads(s)
                except json.JSONDecodeError:
                    return
                etype = ev.get("type")
                if etype == "thread.started" and ev.get("thread_id"):
                    tid = ev["thread_id"]
                elif etype in {"item.started", "item.completed", "item.updated"} and (
                        (ev.get("item") or {}).get("type") in {"mcp_tool_call", "web_search", "todo_list", "plan_update"}):
                    item = ev["item"]
                    kind = item["type"]
                    label = {"web_search":"网页搜索", "mcp_tool_call":"MCP 工具"}.get(kind, "执行计划")
                    detail = item.get("query") or item.get("tool") or json.dumps(item.get("items", []), ensure_ascii=False)
                    status = "done" if etype == "item.completed" else "running"
                    if item.get("error") or item.get("status") in ("failed", "error"):
                        status = "error"
                    if status != "running":
                        trace.append(f"{label} [{status}]: {_short(str(detail), 180)}")
                    if on_activity:
                        await on_activity("tool", label, _short(str(detail), 600), status, item.get("id"))
                elif etype == "item.started":
                    item = ev.get("item") or {}
                    if item.get("type") == "command_execution":
                        cmd_str = item.get("command") or ""
                        step_note = f"正在执行: $ {_short(cmd_str, 70)}"
                        if on_status:
                            await on_status("working", f"$ {_short(cmd_str, 48)}")
                        if on_activity:
                            await on_activity("command", f"$ {_short(cmd_str, 180)}", "", "running", item.get("id"))
                        if on_stream:
                            await on_stream("\n\n".join(messages), step_note)
                elif etype == "item.completed":
                    item = ev.get("item") or {}
                    itype = item.get("type")
                    if itype in ("image_generation", "image_generation_call") and isinstance(item.get("result"), str):
                        pictures.append(item["result"])
                    elif itype == "agent_message" and item.get("text"):
                        txt = str(item["text"]).strip()
                        messages.append(txt)
                        phases.append(item.get("phase"))
                        if on_activity:
                            await on_activity("progress", "阶段汇报", _short(txt, 280), "done")
                        if on_stream:
                            await on_stream("\n\n".join(messages), "已产出阶段汇报，继续执行中…")
                    elif itype == "command_execution":
                        cmd_str = item.get("command") or ""
                        exit_code = item.get("exit_code")
                        out_tail = (item.get("aggregated_output") or "")[-700:]
                        st = "done" if exit_code in (0, None) else "error"
                        trace.append(f"CMD (exit={exit_code}): {_short(cmd_str, 120)}")
                        if on_activity:
                            await on_activity("command", f"$ {_short(cmd_str, 160)} (exit={exit_code})", out_tail, st, item.get("id"))
                        if on_stream:
                            await on_stream("\n\n".join(messages), f"命令完成 (exit={exit_code}): {_short(cmd_str, 55)}")
                    elif itype == "file_change":
                        changes = item.get("changes") or []
                        summary = ", ".join(f"{c.get('kind','edit')} {c.get('path','')}" for c in changes[:5])
                        trace.append(f"FILE: {summary}")
                        if on_status:
                            await on_status("working", f"修改文件: {_short(summary, 46)}")
                        if on_activity:
                            await on_activity("file", "文件变更", summary or str(item)[:200], "done")
                        if on_stream:
                            await on_stream("\n\n".join(messages), f"文件变更: {_short(summary, 60)}")
                    elif itype == "reasoning" and item.get("text"):
                        if on_activity:
                            await on_activity("thought", "推理进展", _short(item["text"], 260), "done")
                elif etype == "turn.completed" and ev.get("usage"):
                    usage = ev["usage"]

            t0 = time.monotonic()
            rc, lines, err = await _stream_proc(
                cmd, cwd=cwd, timeout_s=resolve_idle_timeout(timeout_s),
                on_stdout_line=handle_line, cancel_event=cancel_event,
                max_wall_timeout_s=resolve_wall_timeout(max_wall_timeout_s),
            )
            elapsed = time.monotonic() - t0

            combined_err = "\n".join(lines[-8:]) + "\n" + err
            if rc != 0 and session_id and not use_fork and "already has an active writer" in combined_err:
                use_fork = True
                if on_status:
                    await on_status("retrying", "原线程被桌面端占用，自动 fork 继承上下文…")
                if on_activity:
                    await on_activity("system", "Codex 自动 Fork", f"从 {session_id[:12]}… 继承完整历史并解除写锁", "running")
                continue

            if rc == 0 and (messages or pictures):
                # Keep unlabelled events in the answer unless an explicit final phase exists.
                separated = "final_answer" in phases
                progress = [m for m, phase in zip(messages, phases)
                            if phase == "commentary" or (separated and phase != "final_answer")]
                answer = [m for m, phase in zip(messages, phases)
                          if phase == "final_answer" or (not separated and phase != "commentary")]
                return DriverResult(
                    agent_id=self.agent_id,
                    session_id=tid,
                    output_images=pictures,
                    text="\n\n".join(answer or messages).strip(),
                    elapsed_s=elapsed,
                    meta={
                        "model": chosen_model,
                        "effort": chosen_effort,
                        "usage": usage,
                        "progress": progress if answer else [],
                        "forked_from": session_id if use_fork else None,
                        "trace": trace,
                        "had_actions": len(trace) > 0,
                    },
                )
            last_err = f"Codex failed (rc={rc}): {combined_err[-320:]}"
        raise RuntimeError(last_err)


class AntigravityDriver(BaseDriver):
    """Google Antigravity CLI (`agy`) streaming driver with full-permission mode and live token streaming."""

    agent_id = "gemini"

    def __init__(
        self,
        default_model: str | None = None,
        default_effort: str | None = None,
        retries: int = 2,
        binary: str | None = None,
    ) -> None:
        self._explicit_binary = binary
        try:
            self.agy_bin = binary or resolve_agy_bin()
        except FileNotFoundError:
            self.agy_bin = ""
        self.default_model = default_model
        self.default_effort = default_effort
        self.retries = retries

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
        if chosen_effort == "default":
            chosen_effort = None
        agy_bin = self.agy_bin or self._explicit_binary or resolve_agy_bin()
        cli_model, cli_effort = resolve_agy_model_flag(chosen_model, chosen_effort)
        idle_timeout = resolve_idle_timeout(timeout_s)
        wall_timeout = resolve_wall_timeout(max_wall_timeout_s)
        if image_paths:
            from hub.vision_acp import send_images
            return await send_images(agy_bin, cwd, session_id, cli_model, chosen_effort, allow_edits,
                                     prompt, image_paths, idle_timeout, cancel_event, on_stream, on_activity,
                                     max_wall_timeout_s=wall_timeout)
        last_err = "Antigravity CLI invocation failed"

        for attempt in range(1, self.retries + 1):
            if attempt > 1:
                if on_status:
                    await on_status("retrying", f"重试 Antigravity ({attempt}/{self.retries})")
                await asyncio.sleep(1.5 * attempt)

            cmd = [agy_bin, "-p", prompt, "--output-format", "stream-json"]
            if cli_model:
                cmd.extend(["--model", cli_model])
            if cli_effort:
                cmd.extend(["--effort", cli_effort])
            if allow_edits:
                cmd.extend(["--mode", "auto", "--dangerously-skip-permissions"])
            else:
                cmd.extend(["--mode", "plan"])
                if not read_only_tools:
                    # Lightweight chat mode: skip slash command / skill expansion overhead
                    cmd.append("--disable-slash-commands")
            if session_id:
                cmd.extend(["--resume", session_id])

            result_obj: dict[str, Any] | None = None
            conv_id = session_id or ""
            announced_steps: set[tuple[int, str]] = set()
            live_buf: list[str] = []
            trace: list[str] = []
            last_stream_ts = 0.0

            async def handle_line(line: str) -> None:
                nonlocal result_obj, conv_id, last_stream_ts
                s = line.strip()
                if not (s.startswith("{") and s.endswith("}")):
                    return
                try:
                    ev = json.loads(s)
                except json.JSONDecodeError:
                    return
                etype = ev.get("event")
                if ev.get("conversation_id"):
                    conv_id = ev["conversation_id"]

                if etype == "step_update":
                    su = ev.get("step_update") or {}
                    st_type = su.get("step_type") or ""
                    st_state = su.get("state") or ""
                    st_idx = int(su.get("step_index") or 0)
                    if st_type and st_type not in ("user_input", "agent_response"):
                        key = (st_idx, st_state)
                        if key not in announced_steps:
                            announced_steps.add(key)
                            detail = su.get("summary") or su.get("title") or su.get("tool_name") or su.get("command") or ""
                            if not detail:
                                extra = {
                                    k: v
                                    for k, v in su.items()
                                    if k not in ("conversation_id", "step_index", "state", "step_type", "usage") and v
                                }
                                detail = _short(json.dumps(extra, ensure_ascii=False), 240) if extra else ""
                            act_status = ("error" if st_state in ("FAILED", "ERROR", "CANCELLED") or su.get("error")
                                          else "done" if st_state == "DONE" else "running")
                            if act_status != "running":
                                trace.append(f"TOOL {st_type}: {_short(detail, 100)}")
                            if on_status and st_state != "DONE":
                                await on_status("working", f"{st_type}: {_short(detail, 42)}")
                            if on_activity:
                                await on_activity("tool", st_type, str(detail), act_status, str(st_idx))
                            if on_stream:
                                await on_stream("".join(live_buf), f"执行 {st_type}: {_short(detail, 60)}")
                    elif st_type == "agent_response":
                        delta = su.get("text_delta")
                        if delta:
                            live_buf.append(str(delta))
                            now = time.monotonic()
                            if on_stream and (now - last_stream_ts > 0.2 or st_state == "DONE"):
                                last_stream_ts = now
                                await on_stream("".join(live_buf), "正在流式输出…")
                        elif st_state == "ACTIVE" and (st_idx, "responding") not in announced_steps:
                            announced_steps.add((st_idx, "responding"))
                            if on_status:
                                await on_status("thinking", "正在生成回复…")
                elif etype == "result":
                    result_obj = ev.get("result") or ev

            t0 = time.monotonic()
            rc, lines, err = await _stream_proc(
                cmd, cwd=cwd, timeout_s=idle_timeout, on_stdout_line=handle_line, cancel_event=cancel_event,
                max_wall_timeout_s=wall_timeout,
            )
            elapsed = time.monotonic() - t0

            if rc == 0 and result_obj and result_obj.get("status") == "SUCCESS":
                return DriverResult(
                    agent_id=self.agent_id,
                    session_id=result_obj.get("conversation_id") or conv_id,
                    text=str(result_obj.get("response", "")).strip() or "".join(live_buf).strip(),
                    elapsed_s=elapsed,
                    meta={
                        "model": cli_model or chosen_model,
                        "effort": chosen_effort,
                        "usage": result_obj.get("usage"),
                        "trace": trace,
                        "had_actions": len(trace) > 0,
                    },
                )
            error_output = err or "\n".join(lines[-5:])
            last_err = f"agy failed (rc={rc}): {error_output[-320:]}"
        raise RuntimeError(last_err)


def build_driver(
    profile: Any,
    *,
    binary_path: str | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> BaseDriver:
    """Instantiate the right driver (native CLI or universal ACP) for any AgentProfile."""
    aid = profile.id
    resolved_bin = (binary_path or "").strip() or profile.binary
    if profile.driver_type == "native":
        if aid == "claude":
            return ClaudeDriver(
                primary_model=model or profile.default_model,
                effort=effort or profile.default_effort,
                binary=resolved_bin or "claude",
            )
        if aid == "gpt":
            return CodexDriver(
                default_model=model or profile.default_model,
                default_effort=effort or profile.default_effort,
                binary=resolved_bin or "codex",
            )
        if aid == "gemini":
            return AntigravityDriver(
                default_model=model or profile.default_model,
                default_effort=effort or profile.default_effort,
                binary=resolved_bin or None,
            )
    from hub.acp_driver import AcpDriver

    return AcpDriver(
        agent_id=aid,
        binary=resolved_bin or aid,
        acp_args=profile.acp_args or ("acp",),
        acp_edit_args=profile.acp_edit_args,
        default_model=model or profile.default_model,
        default_effort=effort or profile.default_effort,
        display_name=profile.name,
    )


def build_drivers(
    claude_model: str = "default",
    claude_fallback: str | None = None,
    claude_effort: str | None = None,
    gpt_model: str | None = None,
    gpt_effort: str | None = None,
    gemini_model: str | None = None,
    gemini_effort: str | None = None,
    *,
    store: Any | None = None,
) -> dict[str, BaseDriver]:
    drivers: dict[str, BaseDriver] = {
        "claude": ClaudeDriver(
            primary_model=claude_model,
            fallback_model=claude_fallback,
            effort=claude_effort,
        ),
        "gpt": CodexDriver(default_model=gpt_model, default_effort=gpt_effort),
        "gemini": AntigravityDriver(default_model=gemini_model, default_effort=gemini_effort),
    }
    if store is not None:
        from hub import registry

        profiles, _ = registry.all_profiles(store)
        prefs = store.get_agent_preferences() if hasattr(store, "get_agent_preferences") else {}
        cfgs = store.get_agent_configs() if hasattr(store, "get_agent_configs") else {}
        for aid, prof in profiles.items():
            pref = prefs.get(aid) or {}
            custom_bin = str(pref.get("custom_binary") or "").strip() or None
            if aid in drivers and not custom_bin:
                continue
            cfg = cfgs.get(aid) or {}
            drivers[aid] = build_driver(
                prof,
                binary_path=custom_bin,
                model=cfg.get("model"),
                effort=cfg.get("effort"),
            )
    return drivers
