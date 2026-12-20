import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from hub import roles, server
from hub.config import AGENTS, agents_public_list
from hub.db import Store
from hub.drivers import DriverResult
from hub.orchestrator import Orchestrator


class RoleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)
        self.store = Store(self.path / "test.db")
        self.room, self.other = [self.store.create_room(i, "discuss", "", str(self.path))["id"]
                                 for i in ("a", "b")]
        self.patch = patch.object(server, "store", self.store)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_structured_output(self):
        data = dict(prompt="Challenge weak evidence.", keywords=["质疑", " 实证 ", "质疑"], note="")
        self.assertEqual(roles.parse_draft(json.dumps(data))["role"], "质疑 · 实证")
        for change in ({"keywords": []}, {"keywords": ["A", "B", "C", "D"]},
                       {"prompt": ""}, {"prompt": "非英文"}, {"keywords": "wrong type"}):
            with self.assertRaises(ValueError):
                roles.parse_draft(json.dumps(dict(data, **change)))

    async def test_room_scope_revision_and_resume(self):
        driver = Mock(send=AsyncMock(return_value=DriverResult("claude", "same", "ok", 0)))
        orch = Orchestrator(self.store, drivers={"claude": driver}, on_event=AsyncMock())
        async def turn():
            await orch.run_room(room_id=self.room, topic="@claude test", run_mode="direct", verbose=False)
            return driver.send.call_args.args[0]
        self.assertIn(AGENTS["claude"].system_prompt_hint, await turn())
        edit = server.RoleEdit(notes="raw notes", prompt="Test competing hypotheses.",
                               keywords=["科研", "独立验证"], revision=0)
        await server.save_role(self.room, "claude", edit)
        with self.assertRaises(HTTPException) as conflict:
            await server.save_role(self.room, "claude", edit)
        self.assertEqual(conflict.exception.status_code, 409)
        reopened = Store(self.store.db_path)
        profile = lambda room: next(a for a in agents_public_list(reopened.room_configs(room)) if a["id"] == "claude")
        self.assertEqual(profile(self.room)["role"], "科研 · 独立验证")
        self.assertEqual(profile(self.other)["role"], AGENTS["claude"].role)
        prompt = await turn()
        self.assertIn(edit.prompt, prompt)
        self.assertNotIn(edit.notes, prompt)
        self.assertNotIn(AGENTS["claude"].system_prompt_hint, prompt)
        self.assertEqual(driver.send.call_args.kwargs["session_id"], "same")

    async def test_draft_only_and_standby(self):
        body = server.RoleInput(notes="分析")
        with patch.object(roles, "draft", new=AsyncMock(return_value={"prompt": "Analyze."})) as draft:
            await server.role_draft(self.room, "claude", body)
            self.assertEqual(self.store.room_configs(self.room)["claude"]["role_revision"], 0)
            self.assertFalse(self.store.list_messages(self.room))
            self.store.patch_room_config(self.room, "gpt", standby=True)
            with self.assertRaises(HTTPException):
                await server.role_draft(self.room, "claude", body)
            draft.assert_awaited_once()

    async def test_draft_uses_terra_low_independent_of_room(self):
        self.store.patch_room_config(self.room, "gpt", model="gpt-6.3-astra", effort="xhigh")
        async def run(*args, **kwargs):
            self.assertEqual(args[args.index("-m") + 1], "gpt-6.1-terra")
            self.assertIn('model_reasoning_effort="low"', args)
            Path(args[args.index("-o") + 1]).write_text(json.dumps(
                {"prompt": "Verify results.", "keywords": ["复核"], "note": ""}))
            return Mock(returncode=0, communicate=AsyncMock())
        with patch("hub.roles.asyncio.create_subprocess_exec", side_effect=run) as cli:
            await server.role_draft(self.room, "claude", server.RoleInput(notes="复核"))
            cli.assert_awaited_once()
        gpt = self.store.room_configs(self.room)["gpt"]
        self.assertEqual((gpt["model"], gpt["effort"]), ("gpt-6.3-astra", "xhigh"))
