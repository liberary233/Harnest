import sys
import tempfile
import unittest
from pathlib import Path

from hub.db import Store
from hub.drivers import _stream_proc
from hub.errors import error_summary


class ErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_omits_arguments(self):
        async def ignore(line):
            pass

        with self.assertRaises(TimeoutError) as raised:
            await _stream_proc(
                [sys.executable, "-c", "import time; time.sleep(10)", "private"],
                Path.cwd(), 0.1, ignore,
            )
        self.assertNotIn("private", str(raised.exception))

    def test_legacy_nested_error_only_changes_system_messages(self):
        prefix = "[Claude] ⚠️ 调用失败："
        raw = prefix + "Command timed out after 600s: claude -p private\nRESOURCE_EXHAUSTED"
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "test.db")
            room = store.create_room("test", "discuss", "test")
            for sender in ("system", "human"):
                store.add_message(room["id"], sender=sender, content=raw)
            system, human = store.list_messages(room["id"])
            self.assertEqual(system["content"], prefix + "调用超时（600 秒）")
            self.assertEqual(human["content"], raw)

    def test_quota(self):
        summary = error_summary("agy failed (rc=3): Resets in 17m24s.\nRESOURCE_EXHAUSTED")
        self.assertEqual(summary, "额度已用尽（429），预计 17m24s 后重置")

    def test_connection(self):
        self.assertEqual(error_summary("Connection lost mid-response"), "连接中断，请稍后重试")
