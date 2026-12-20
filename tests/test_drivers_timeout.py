import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub.drivers import _stream_proc, resolve_idle_timeout, resolve_wall_timeout
from hub.errors import error_summary
from hub.vision_acp import send_images


class DriverTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_active_stdout_outlives_idle_timeout(self):
        """An actively streaming agent must not be killed just because wall time exceeds idle timeout."""
        seen: list[str] = []

        async def collect(line: str) -> None:
            seen.append(line)

        script = (
            "import sys, time\n"
            "for i in range(8):\n"
            "    print(f'tick-{i}', flush=True)\n"
            "    time.sleep(0.1)\n"
        )
        rc, lines, _ = await _stream_proc(
            [sys.executable, "-c", script],
            Path.cwd(),
            0.45,  # total run is ~0.8s (> 0.45s), gap is only 0.1s
            collect,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen), 8)
        self.assertEqual(lines, [f"tick-{i}" for i in range(8)])

    async def test_active_stderr_resets_idle_timeout(self):
        async def ignore(line: str) -> None:
            pass

        script = (
            "import sys, time\n"
            "for i in range(8):\n"
            "    print(f'err-{i}', file=sys.stderr, flush=True)\n"
            "    time.sleep(0.1)\n"
        )
        rc, _, err = await _stream_proc(
            [sys.executable, "-c", script],
            Path.cwd(),
            0.45,
            ignore,
        )
        self.assertEqual(rc, 0)
        self.assertIn("err-7", err)

    async def test_prolonged_silence_triggers_idle_timeout_and_omits_args(self):
        async def ignore(line: str) -> None:
            pass

        script = (
            "import time\n"
            "print('started', flush=True)\n"
            "time.sleep(10)\n"
        )
        with self.assertRaises(TimeoutError) as raised:
            await _stream_proc(
                [sys.executable, "-c", script, "secret-token"],
                Path.cwd(),
                0.2,
                ignore,
            )
        msg = str(raised.exception)
        self.assertIn("Command idle timed out", msg)
        self.assertNotIn("secret-token", msg)

    async def test_optional_wall_timeout_caps_noisy_loop(self):
        async def ignore(line: str) -> None:
            pass

        script = (
            "import time\n"
            "while True:\n"
            "    print('busy', flush=True)\n"
            "    time.sleep(0.03)\n"
        )
        with self.assertRaises(TimeoutError) as raised:
            await _stream_proc(
                [sys.executable, "-c", script],
                Path.cwd(),
                1.0,
                ignore,
                max_wall_timeout_s=0.25,
            )
        self.assertIn("Command wall-clock timed out", str(raised.exception))

    async def test_zero_or_none_idle_timeout_disables_idle_watchdog(self):
        async def ignore(line: str) -> None:
            pass

        rc, lines, _ = await _stream_proc(
            [sys.executable, "-c", "import time; time.sleep(0.15); print('done', flush=True)"],
            Path.cwd(),
            0.0,
            ignore,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(lines, ["done"])

    async def test_cancel_event_stops_process_cleanly(self):
        cancel = asyncio.Event()

        async def ignore(line: str) -> None:
            pass

        async def trigger_cancel() -> None:
            await asyncio.sleep(0.1)
            cancel.set()

        canceller = asyncio.create_task(trigger_cancel())
        try:
            with self.assertRaises(asyncio.CancelledError):
                await _stream_proc(
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    Path.cwd(),
                    5.0,
                    ignore,
                    cancel_event=cancel,
                )
        finally:
            await canceller

    async def test_vision_acp_active_stream_outlives_idle_timeout(self):
        """Mock an ACP server emitting chunks slower in total than idle timeout, but with short gaps."""
        fake_acp = (
            f"#!{sys.executable}\n"
            "import json, sys, time\n"
            "for raw in sys.stdin:\n"
            "    req = json.loads(raw)\n"
            "    rid = req.get('id')\n"
            "    m = req.get('method')\n"
            "    if m == 'initialize':\n"
            "        res = {'agentCapabilities': {'promptCapabilities': {'image': True}}}\n"
            "    elif m == 'session/new':\n"
            "        res = {'sessionId': 'sid-1'}\n"
            "    elif m in ('session/set_mode', 'session/set_model', 'session/load'):\n"
            "        res = {}\n"
            "    elif m == 'session/prompt':\n"
            "        for i in range(12):\n"
            "            upd = {'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {\n"
            "                'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': f'p{i} '}\n"
            "            }}}\n"
            "            print(json.dumps(upd), flush=True)\n"
            "            time.sleep(0.12)\n"
            "        res = {'stopReason': 'end_turn'}\n"
            "    else:\n"
            "        res = {}\n"
            "    print(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': res}), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin = td_path / "fake_agy.py"
            fake_bin.write_text(fake_acp, encoding="utf-8")
            fake_bin.chmod(0o755)
            img = td_path / "a.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

            res = await send_images(
                str(fake_bin), td_path, None, None, None, False,
                "describe", (img,), 0.8, None, None, None,
            )
            self.assertEqual(res.session_id, "sid-1")
            self.assertIn("p11", res.text)

    async def test_vision_acp_silence_triggers_idle_timeout(self):
        fake_acp = (
            f"#!{sys.executable}\n"
            "import sys, time\n"
            "time.sleep(10)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin = td_path / "fake_agy_hang.py"
            fake_bin.write_text(fake_acp, encoding="utf-8")
            fake_bin.chmod(0o755)
            img = td_path / "a.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

            with self.assertRaises(TimeoutError) as raised:
                await send_images(
                    str(fake_bin), td_path, None, None, None, False,
                    "describe", (img,), 0.2, None, None, None,
                )
            self.assertIn("Gemini ACP idle timed out", str(raised.exception))

    def test_timeout_env_resolution(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HARNEST_IDLE_TIMEOUT_S", None)
            os.environ.pop("HARNEST_MAX_TURN_TIMEOUT_S", None)
            self.assertEqual(resolve_idle_timeout(None), 900.0)
            self.assertIsNone(resolve_wall_timeout(None))

        with mock.patch.dict(os.environ, {"HARNEST_IDLE_TIMEOUT_S": "1200", "HARNEST_MAX_TURN_TIMEOUT_S": "7200"}):
            self.assertEqual(resolve_idle_timeout(None), 1200.0)
            self.assertEqual(resolve_wall_timeout(None), 7200.0)
            self.assertIsNone(resolve_idle_timeout(0))

        with mock.patch.dict(os.environ, {"HARNEST_IDLE_TIMEOUT_S": "not-a-number"}):
            self.assertEqual(resolve_idle_timeout(None), 900.0)

    def test_error_summary_timeout_variants(self):
        self.assertEqual(
            error_summary("Command idle timed out after 900s (no output)"),
            "连续无输出超时（900 秒无新进展）",
        )
        self.assertEqual(
            error_summary("Command wall-clock timed out after 7200s"),
            "单轮总时长超限（7200 秒）",
        )
        self.assertEqual(
            error_summary("Gemini ACP idle timed out after 900s (no output)"),
            "连续无输出超时（900 秒无新进展）",
        )
        self.assertEqual(
            error_summary("Command timed out after 600s"),
            "调用超时（600 秒）",
        )

    async def test_claude_session_locked_aborts_hung_cli_fast(self):
        import time
        from hub.drivers import ClaudeDriver

        fake_claude = (
            f"#!{sys.executable}\n"
            "import json, sys, time\n"
            'ev = {"type": "assistant", "message": {"content": [{"type": "text", "text": '
            '"API Error: test-primary-model can\'t help with this. Start a new session to continue.\\n'
            'Learn more: https://www.anthropic.com/legal/aup\\nDetails: [frontier_llm]"}]}}\n'
            "print(json.dumps(ev), flush=True)\n"
            "time.sleep(30)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin = td_path / "claude"
            fake_bin.write_text(fake_claude, encoding="utf-8")
            fake_bin.chmod(0o755)
            drv = ClaudeDriver(primary_model="test-primary-model", fallback_model="test-fallback-model", retries_per_model=2)
            env = {**os.environ, "PATH": f"{td_path}:{os.environ.get('PATH', '')}"}
            t0 = time.monotonic()
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(RuntimeError) as raised:
                    await drv.send(
                        "hello",
                        cwd=td_path,
                        session_id="locked-sid-1",
                        model="test-primary-model",
                        timeout_s=15.0,
                    )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 4.0)
            self.assertIn("会话被上游拒绝/锁定", str(raised.exception))

    async def test_claude_conn_lost_filtered_and_resumes_seen_session(self):
        from hub.drivers import ClaudeDriver

        # Attempt 1: runs a tool, gets session_id 'sid-live-99', then hits Connection lost mid-response and exits 1.
        # Attempt 2: must receive `--resume sid-live-99`, also emits a transient conn-lost line followed by final answer.
        fake_claude = (
            f"#!{sys.executable}\n"
            "import json, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "state = pathlib.Path(args[0]).parent if False else pathlib.Path('calls.log')\n"
            "with state.open('a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(args) + '\\n')\n"
            "if '--resume' not in args:\n"
            "    print(json.dumps({'type':'assistant','session_id':'sid-live-99','message':{'content':[{'type':'tool_use','name':'Bash','input':{'command':'ls'}}]}}), flush=True)\n"
            "    print(json.dumps({'type':'assistant','session_id':'sid-live-99','message':{'content':[{'type':'text','text':'API Error: Connection lost mid-response. The response above may be incomplete.'}]}}), flush=True)\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'type':'assistant','session_id':'sid-live-99','message':{'content':[{'type':'text','text':'API Error: Connection lost mid-response. The response above may be incomplete.'}]}}), flush=True)\n"
            "print(json.dumps({'type':'assistant','session_id':'sid-live-99','message':{'content':[{'type':'text','text':'最终评审结论完成'}]}}), flush=True)\n"
            "print(json.dumps({'type':'result','session_id':'sid-live-99','is_error':False,'result':'最终评审结论完成'}), flush=True)\n"
        )
        statuses = []
        streams = []

        async def on_status(code, detail):
            statuses.append((code, detail))

        async def on_stream(text, note):
            streams.append((text, note))

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin = td_path / "claude"
            fake_bin.write_text(fake_claude, encoding="utf-8")
            fake_bin.chmod(0o755)
            drv = ClaudeDriver(primary_model="test-primary-model", fallback_model="test-fallback-model", retries_per_model=2)
            env = {**os.environ, "PATH": f"{td_path}:{os.environ.get('PATH', '')}"}
            with mock.patch.dict(os.environ, env, clear=True):
                res = await drv.send(
                    "original prompt",
                    cwd=td_path,
                    session_id=None,
                    model="test-primary-model",
                    on_status=on_status,
                    on_stream=on_stream,
                    timeout_s=10.0,
                )
            calls = [json.loads(line) for line in (td_path / "calls.log").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 2)
            self.assertIn("--resume", calls[1])
            self.assertIn("sid-live-99", calls[1])
            self.assertEqual(res.text, "最终评审结论完成")
            self.assertEqual(res.session_id, "sid-live-99")
            self.assertTrue(res.meta["had_actions"])
            self.assertTrue(all("Connection lost" not in txt for txt, _ in streams))
            self.assertTrue(any(code == "retrying" and "连接中断" in det for code, det in statuses))

    async def test_claude_max_tokens_continuation_preserves_all_final_segments(self):
        from hub.drivers import ClaudeDriver

        # Emits narration -> tool_use -> part1 (max_tokens) -> part2 (end_turn),
        # while result_obj.result only contains part2 (matching real Claude CLI behavior).
        fake_claude = (
            f"#!{sys.executable}\n"
            "import json\n"
            "events = [\n"
            "  {'type':'assistant','session_id':'sid-cont','message':{'content':[{'type':'text','text':'先检查一下文件'}]}},\n"
            "  {'type':'assistant','session_id':'sid-cont','message':{'content':[{'type':'tool_use','name':'Bash','input':{'command':'ls'}}]}},\n"
            "  {'type':'assistant','session_id':'sid-cont','message':{'content':[{'type':'text','text':'## 一、前半截长评审'}]}},\n"
            "  {'type':'assistant','session_id':'sid-cont','message':{'content':[{'type':'text','text':'## 二、后半截续写'}]}},\n"
            "  {'type':'result','session_id':'sid-cont','is_error':False,'result':'## 二、后半截续写'},\n"
            "]\n"
            "for ev in events:\n"
            "  print(json.dumps(ev, ensure_ascii=False), flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin = td_path / "claude"
            fake_bin.write_text(fake_claude, encoding="utf-8")
            fake_bin.chmod(0o755)
            drv = ClaudeDriver(primary_model="test-primary-model", fallback_model=None, retries_per_model=1)
            env = {**os.environ, "PATH": f"{td_path}:{os.environ.get('PATH', '')}"}
            with mock.patch.dict(os.environ, env, clear=True):
                res = await drv.send("review", cwd=td_path, model="test-primary-model", timeout_s=10.0)
        self.assertIn("## 一、前半截长评审", res.text)
        self.assertIn("## 二、后半截续写", res.text)
        self.assertNotIn("先检查一下文件", res.text)

    async def test_claude_continuation_handles_result_and_snapshot_variants(self):
        from hub.drivers import ClaudeDriver

        async def run(parts, result):
            async def emit(*args, on_stdout_line, **kwargs):
                for i, text in enumerate(parts):
                    message = {"content": [{"type": "text", "text": text}],
                               "stop_reason": "max_tokens" if i == 0 else "end_turn"}
                    await on_stdout_line(json.dumps({"type": "assistant", "message": message}))
                await on_stdout_line(json.dumps({"type": "result", "result": result, "is_error": False}))
                return 0, [], ""

            with mock.patch("hub.drivers._stream_proc", emit):
                driver = ClaudeDriver(primary_model="test", fallback_model=None, retries_per_model=1)
                return await driver.send("review", cwd=Path.cwd())

        for parts, result, expected in [
            (["第一段", "第二段"], "第一段\n第二段", "第一段\n第二段"),
            (["前半", "后半"], "前半后半", "前半后半"),
            (["第一段", "第一段\n第二段"], "第一段\n第二段", "第一段\n第二段"),
            (["第一段", "第二段"], "第二段", "第一段\n\n第二段"),
            (["第一段", "第二段"], "", "第一段\n\n第二段"),
            (["第一段"], "第二段", "第一段\n\n第二段"),
            (["第一段", "第二段"], "第三段", "第一段\n\n第二段\n\n第三段"),
            (["开头", "中间", "结尾"], "中间\n结尾", "开头\n\n中间\n\n结尾"),
        ]:
            with self.subTest(parts=parts, result=result):
                self.assertEqual((await run(parts, result)).text, expected)

    async def test_claude_ignores_nested_session_and_quoted_error(self):
        from hub.drivers import ClaudeDriver

        answer = "日志示例：API Error: Connection lost mid-response"
        async def emit(*args, on_stdout_line, **kwargs):
            for text, sid, parent in [(answer, "outer", None), ("子任务内容", "child", "tool-1")]:
                await on_stdout_line(json.dumps({
                    "type": "assistant", "session_id": sid, "parent_tool_use_id": parent,
                    "message": {"content": [{"type": "text", "text": text}]},
                }))
            await on_stdout_line(json.dumps({"type": "result", "result": answer, "is_error": False}))
            return 0, [], ""

        with mock.patch("hub.drivers._stream_proc", emit):
            driver = ClaudeDriver(primary_model="test", fallback_model=None, retries_per_model=1)
            result = await driver.send("review", cwd=Path.cwd())
        self.assertEqual(result.text, answer)
        self.assertEqual(result.session_id, "outer")
