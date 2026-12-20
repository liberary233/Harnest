import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from hub import images
from hub.db import Store
from hub.drivers import ClaudeDriver, CodexDriver, DriverResult, _stream_proc
from hub.orchestrator import Orchestrator
from hub.vision_acp import send_images


class ImageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.pic = self.repo / "pic.png"
        Image.new("RGB", (3000, 100), "blue").save(self.pic)
        self.db = Store(self.root / "test.db")
        self.room = self.db.create_room("sample", "discuss", "", repo_path=str(self.repo))["id"]
        self.folder = images.directory(self.db, self.room)

    def test_validation_and_scope(self):
        name = images.uploads(self.folder, [images.encoded(self.pic)])[0]
        with Image.open(self.folder / name) as img:
            self.assertEqual(img.width, 2048)
        self.assertFalse(images.paths(images.directory(self.db, "other"), [name]))
        self.assertFalse(images.paths(self.folder, ["../pic.png"]))
        with self.assertRaises(ValueError):
            images.uploads(self.folder, ["YWJj"])
        (self.root / "outside.png").write_bytes(self.pic.read_bytes())
        (self.repo / "sym.png").symlink_to(self.root / "outside.png")
        for ref in ("../outside.png", "sym.png", "https://example.com/pic.png"):
            self.assertEqual(images.output_images(self.folder, self.repo, f"![x]({ref})"), [])

    async def test_delivery_to_peers_and_cursor(self):
        drivers = {a: Mock(send=AsyncMock(return_value=DriverResult(a, a, "ok", 0)))
                   for a in ("gpt", "gemini", "claude")}
        drivers["gpt"].send.return_value = DriverResult("gpt", "g", f"![diagram]({self.pic})", 0)
        orch = Orchestrator(self.db, drivers=drivers, on_event=AsyncMock())
        name = images.uploads(self.folder, [images.encoded(self.pic)])[0]
        for agent in ("gpt", "claude", "gemini", "claude"):
            await orch.run_room(room_id=self.room, topic="@"+agent, run_mode="direct", verbose=False,
                                image_names=[name] if agent == "gpt" else [])
        for driver in drivers.values():
            self.assertEqual(driver.send.call_args_list[0].kwargs["image_paths"], (self.folder / name,))
        self.assertNotIn("image_paths", drivers["claude"].send.call_args.kwargs)
        self.assertEqual(self.db.list_messages(self.room)[1]["meta"]["images"], [name])

    async def test_cli_inputs(self):
        async def run(cmd, **kw):
            if cmd[0] == "claude":
                self.assertNotIn("--model", cmd)
                self.assertNotIn("--effort", cmd)
                blocks = json.loads(kw["stdin_data"])["message"]["content"]
                self.assertEqual(blocks[0]["source"]["data"], images.encoded(self.pic))
                self.assertEqual(blocks[1]["text"], "question")
                event = dict(type="result", result="ok")
            else:
                self.assertIn("--image=" + str(self.pic), cmd)
                self.assertIn("resume", cmd)
                event = dict(type="item.completed", item={"type": "agent_message", "text": "ok"})
            await kw["on_stdout_line"](json.dumps(event))
            return 0, [], ""
        with patch("hub.drivers._stream_proc", run):
            for driver in (CodexDriver(), ClaudeDriver()):
                res = await driver.send("question", cwd=self.repo, session_id="test", image_paths=(self.pic,))
                self.assertEqual(res.text, "ok")

    async def test_stdin_large(self):
        cmd = [sys.executable, "-c", "import sys;print(len(sys.stdin.buffer.read()))"]
        _, lines, _ = await _stream_proc(cmd, self.root, 5, AsyncMock(), stdin_data=b"x"*500000)
        self.assertEqual(lines, ["500000"])

    async def test_acp_resume(self):
        script = self.root / "fake-agy"
        script.write_text("""#!/usr/bin/env python3
import sys,json
for line in sys.stdin:
    req=json.loads(line)
    method=req["method"]
    result={}
    if method=="initialize":
        result={"agentCapabilities":{"promptCapabilities":{"image":True}}}
    if method=="session/load":
        assert req["params"]["sessionId"]=="existing"
    if method=="session/prompt":
        image,text=req["params"]["prompt"]
        assert image["mimeType"]=="image/png" and image["data"] and text["text"]=="hello"
        print(json.dumps({"method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"ok"}}}}))
        result={"stopReason":"end_turn"}
    print(json.dumps({"id":req["id"],"result":result}),flush=True)
""")
        script.chmod(0o700)
        res = await send_images(str(script), self.repo, "existing", "gemini-4-neon-high", "high",
                                False, "hello", [self.pic], 5, asyncio.Event(), None, None)
        self.assertEqual(res.text, "ok")
