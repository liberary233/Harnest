"""Antigravity image turns via ACP. Never replay an uncertain turn as text."""
import asyncio
import json
import time

from hub import images
from hub.drivers import DriverResult, _terminate_proc


async def send_images(binary, cwd, session_id, model, effort, edits, prompt, paths,
                      timeout, cancel, stream, activity, *, max_wall_timeout_s=None):
    args = [binary, "acp"]
    if edits:
        args.append("--dangerously-skip-permissions")
    idle_limit = timeout if (timeout is not None and timeout > 0) else None
    wall_limit = max_wall_timeout_s if (max_wall_timeout_s is not None and max_wall_timeout_s > 0) else None
    start = time.monotonic()
    last_activity = start
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=48 * 1024 * 1024, start_new_session=True,
    )
    chunks, trace, pictures = [], [], []
    sequence = 0
    tools = {}

    async def write(**fields):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False) + "\n").encode())
        await proc.stdin.drain()

    async def rpc(method, **params):
        nonlocal sequence, last_activity
        sequence += 1
        await write(id=sequence, method=method, params=params)
        while line := await proc.stdout.readline():
            last_activity = time.monotonic()
            event = json.loads(line)
            if "method" in event:
                if "id" in event:
                    if event["method"] == "session/request_permission":
                        await write(id=event["id"], result={"outcome": {"outcome": "cancelled"}})
                    else:
                        await write(id=event["id"], error={"code": -32601, "message": "Unsupported"})
                if method != "session/prompt" or event["method"] != "session/update":
                    continue  # session/load also replays history
                update = event["params"]["update"]
                kind = update.get("sessionUpdate")
                if kind == "agent_message_chunk":
                    block = update["content"]
                    if block.get("type") == "image" and block.get("data"):
                        pictures.append(block["data"])
                    if block.get("type") == "text":
                        chunks.append(block["text"])
                        if stream:
                            await stream("".join(chunks), "正在分析图片")
                elif kind in ("tool_call", "tool_call_update"):
                    key = update.get("toolCallId")
                    title = str(update.get("title") or tools.get(key, "工具调用"))[:160]
                    tools[key] = title
                    status = {"completed":"done", "failed":"error", "cancelled":"error"}.get(update.get("status"), "running")
                    detail = "\n".join(str((c.get("content") or {}).get("text", ""))[:300]
                                       for c in update.get("content") or [] if c.get("type") == "content")
                    if kind == "tool_call":
                        trace.append(title)
                    if activity:
                        await activity("tool", title, detail[:600], status, key)
                elif kind == "plan" and activity:
                    await activity("progress", "执行计划", "\n".join(
                        str(entry.get("content", "")) for entry in update.get("entries", []))[:600], "done")
            elif event.get("id") == sequence:
                if "error" in event:
                    raise RuntimeError(f"Gemini ACP {method} 失败 ({event['error'].get('code')})")
                return event.get("result") or {}
        raise RuntimeError(f"Gemini ACP 在 {method} 时退出")

    async def run():
        init = await rpc("initialize", protocolVersion=1, clientCapabilities={})
        if not init["agentCapabilities"]["promptCapabilities"].get("image"):
            raise RuntimeError("当前 agy 不支持图像输入，请升级 CLI")
        options = dict(cwd=str(cwd.resolve()), mcpServers=[])
        sid = session_id
        if sid:
            await rpc("session/load", sessionId=sid, **options)
        else:
            sid = (await rpc("session/new", **options))["sessionId"]
        await rpc("session/set_mode", sessionId=sid, modeId="auto" if edits else "plan")
        if model:
            await rpc("session/set_model", sessionId=sid, modelId=model)
        blocks = [dict(type="image", mimeType=images.mime(p), data=images.encoded(p)) for p in paths]
        blocks.append(dict(type="text", text=prompt))
        result = await rpc("session/prompt", sessionId=sid, prompt=blocks)
        if result.get("stopReason") != "end_turn" or not (chunks or pictures):
            raise RuntimeError("Gemini 图片轮次未正常完成，未自动重发")
        return DriverResult("gemini", sid, "".join(chunks).strip(), time.monotonic() - start,
                            {"model": model, "effort": effort, "trace": trace,
                             "had_actions": bool(trace), "usage": result.get("usage")}, output_images=pictures)

    async def watch_timeout():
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

    turn = asyncio.create_task(run())
    stop = asyncio.create_task(cancel.wait()) if cancel else None
    watchdog = asyncio.create_task(watch_timeout()) if (idle_limit is not None or wall_limit is not None) else None
    waiters = [t for t in (turn, stop, watchdog) if t is not None]
    try:
        done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        if stop and stop in done:
            raise asyncio.CancelledError()
        if watchdog and watchdog in done:
            kind = watchdog.result()
            if kind == "idle" and idle_limit is not None:
                raise TimeoutError(f"Gemini ACP idle timed out after {idle_limit:.0f}s (no output)")
            if kind == "wall" and wall_limit is not None:
                raise TimeoutError(f"Gemini ACP wall-clock timed out after {wall_limit:.0f}s")
            raise TimeoutError("Gemini ACP timed out")
        return await turn
    finally:
        for task in (turn, stop, watchdog):
            if task and not task.done():
                task.cancel()
        await _terminate_proc(proc)
        await asyncio.gather(*(t for t in (turn, stop, watchdog) if t is not None), return_exceptions=True)
