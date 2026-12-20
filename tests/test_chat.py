import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from hub import artifacts
from hub.drivers import ClaudeDriver, CodexDriver, AntigravityDriver
from hub.server import ConnectionManager


class Events(unittest.IsolatedAsyncioTestCase):
    async def replay(self, driver, frames):
        self.live, self.acts = AsyncMock(), AsyncMock()

        async def fake(cmd, **kw):
            if cmd[0] == "claude":
                self.assertIn("--include-partial-messages", cmd)
            for frame in frames:
                await kw["on_stdout_line"](json.dumps(frame))
            return 0, [], ""

        with patch("hub.drivers._stream_proc", fake):
            return await driver.send("test", cwd=Path.cwd(), on_stream=self.live, on_activity=self.acts)

    async def test_claude(self):
        res = await self.replay(ClaudeDriver(), [
            dict(type="stream_event", event=dict(delta=dict(type="text_delta", text="hel"))),
            dict(type="assistant", message=dict(content=[dict(type="text",text="hello"),
                 dict(type="tool_use", id="x", name="Read", input=dict(file_path="x"))])),
            dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="x", is_error=True)])),
            dict(type="result", result="hello", usage=dict(input_tokens=9))
        ])
        self.assertEqual(res.text,"hello")
        self.assertEqual(res.meta["usage"]["input_tokens"],9)
        self.assertEqual(self.live.await_args_list[0].args[0],"hel")
        self.assertEqual(self.acts.await_args.args[-2:],("error","x"))

    async def test_codex(self):
        items = [dict(type=t,id=t) for t in ["web_search","mcp_tool_call","todo_list"]]
        items += [dict(type="agent_message",text="starting",phase="commentary"),
                  dict(type="agent_message",text="done",phase="final_answer")]
        res = await self.replay(CodexDriver(), [dict(type="item.completed",item=i) for i in items])
        self.assertEqual(res.text,"done")
        self.assertEqual(res.meta["progress"],["starting"])
        self.assertEqual(len(res.meta["trace"]),3)

    async def test_agy(self):
        await self.replay(AntigravityDriver(binary="agy"), [
            dict(event="step_update",step_update=dict(step_type="Read",state="FAILED",step_index=3)),
            dict(event="result",result=dict(status="SUCCESS",response="handled"))])
        self.assertEqual(self.acts.await_args.args[-2:],("error","3"))

    async def test_reconnect(self):
        manager=ConnectionManager()
        for done in [False,True]:
            await manager.broadcast(dict(type="turn_stream",room_id="r",data=dict(done=done,text="a")))
            self.assertEqual("r" in manager.streams,not done)

    def test_project_files(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("x.py",".config.py","passwords.json"):
                (Path(root)/name).write_text("sample")
            self.assertEqual(artifacts.resolve(root,"x.py:32")[1],"py")
            for ref in (".config.py","passwords.json","https://example.com/x.py","/etc/hosts"):
                with self.assertRaises(ValueError):
                    artifacts.resolve(root,ref)

class Conversation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from hub.db import Store
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root/"store.db")
        self.room = self.store.create_room("source","discuss","topic",repo_path=tmp.name)["id"]

    def test_fork(self):
        from hub import images
        from types import SimpleNamespace
        folder = images.directory(self.store,self.room)
        files = artifacts.store_files(folder/"files",[SimpleNamespace(name="a.txt",data="YWJj")])
        self.store.set_announcement(self.room,"test",0)
        first = self.store.add_message(self.room,"human","first",meta={"files":files})
        last = self.store.add_message(self.room,"gpt","second",session_id="old",
                                      meta={"quote":{"id":first["id"]}})
        self.store.add_message(self.room,"human","third")
        copy = self.store.fork_discussion(self.room,last["id"])["id"]
        msgs = self.store.list_messages(copy)
        self.assertEqual(len(msgs),2)
        self.assertNotEqual(first["id"],msgs[0]["id"])
        self.assertEqual(msgs[1]["meta"]["quote"]["id"],msgs[0]["id"])
        self.assertIsNone(msgs[1]["session_id"])
        self.assertEqual(self.store.get_announcement(copy)["text"],"test")
        self.assertEqual((images.directory(self.store,copy)/"files"/files[0]["key"]).read_text(),"abc")
        with self.assertRaises(ValueError):
            self.store.fork_discussion(copy,first["id"])

    async def test_reference_scope(self):
        from hub import server
        from fastapi import HTTPException
        target=self.store.add_message(self.room,"gemini","@claude hi")
        other=self.store.create_room("other","discuss","hi")["id"]
        body=server.ContinueRoomReq(message="@gpt investigate",quote_id=target["id"])
        with patch.object(server,"store",self.store), patch.object(server,"start_turn") as start:
            with self.assertRaises(HTTPException):
                await server.api_continue_room(other,body)
            start.assert_not_called()
            await server.api_continue_room(self.room,body)
            self.assertEqual(start.call_args.kwargs["quote"]["sender"],"gemini")
            self.assertEqual(body.message,"@gpt investigate")

    async def test_tool_lifecycle(self):
        from hub.orchestrator import Orchestrator
        from hub.drivers import DriverResult
        from unittest.mock import Mock

        async def send(prompt, **opts):
            notify = opts["on_activity"]
            await notify("tool","Read","source","running","read-1")
            await notify("tool","Read","complete","done","read-1")
            return DriverResult("gpt","mock","ok",0)
        orch=Orchestrator(self.store,drivers={"gpt":Mock(send=send)},on_event=AsyncMock())
        await orch.run_room(topic="@gpt test",room_id=self.room,mode="discuss",run_mode="direct",verbose=False)
        tools=[a for a in self.store.list_activities(self.room) if a["kind"]=="tool"]
        self.assertEqual([a["status"] for a in tools],["done"])
