import asyncio
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from hub import registry, server
from hub.acp_driver import AcpDriver
from hub.db import Store
from hub.orchestrator import extract_mentions


class RosterAndNewRoomTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = Store(self.tmp_path / "test.db")
        self._orig_store = server.store
        server.store = self.store
        registry.clear_probe_cache()

    def tearDown(self) -> None:
        server.store = self._orig_store
        registry.clear_probe_cache()
        self._tmp.cleanup()

    def _fake_probe(self, installed_bins: set[str]):
        def _probe(binary: str, *, custom_path: str = "", version_args=("--version",), refresh: bool = False):
            target = (custom_path or binary).strip()
            if target in installed_bins:
                return {
                    "installed": True,
                    "binary_path": f"/mock/bin/{target}",
                    "version": f"{target} 1.0.0",
                    "probe_status": "ready",
                    "probe_note": f"{target} 1.0.0",
                }
            return {
                "installed": False,
                "binary_path": None,
                "version": "",
                "probe_status": "missing",
                "probe_note": f"未检测到 `{target}` 命令",
            }
        return _probe

    def test_catalog_shows_only_installed_and_enabled_as_unlocked(self) -> None:
        with mock.patch.object(registry, "probe_binary", side_effect=self._fake_probe({"codex", "gemini"})):
            data = asyncio.run(server.api_agents_catalog(refresh=False))
            unlocked_ids = [a["id"] for a in data["agents"]]
            self.assertEqual(unlocked_ids, ["gpt", "gemini_cli"])
            self.assertEqual(data["unlocked_count"], 2)
            self.assertEqual(data["installed_count"], 2)
            self.assertGreaterEqual(data["total_count"], 8)

            # Bench gpt via preference toggle -> immediately removed from unlocked list
            patch_res = asyncio.run(
                server.api_update_agent_preference("gpt", server.AgentPreferencePatch(enabled=False))
            )
            self.assertEqual([a["id"] for a in patch_res["agents"]], ["gemini_cli"])

            # Unlock claude via custom binary path
            unlock_res = asyncio.run(
                server.api_update_agent_preference("claude", server.AgentPreferencePatch(custom_binary="codex"))
            )
            self.assertIn("claude", [a["id"] for a in unlock_res["agents"]])

    def test_create_new_room_with_selected_unlocked_agents(self) -> None:
        with mock.patch.object(registry, "probe_binary", side_effect=self._fake_probe({"codex", "gemini"})):
            payload = asyncio.run(
                server.api_create_room(
                    server.CreateRoomReq(
                        title="新房间测试",
                        mode="discuss",
                        repo_path=str(self.tmp_path),
                        agent_ids=["gpt", "gemini_cli"],
                    )
                )
            )
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["room"]["title"], "新房间测试")
            self.assertEqual(payload["room"]["status"], "idle")
            self.assertEqual([a["id"] for a in payload["agents"]], ["gpt", "gemini_cli"])

            # Room detail preserves the selected party
            detail = asyncio.run(server.api_room_detail(payload["room"]["id"]))
            self.assertEqual([a["id"] for a in detail["agents"]], ["gpt", "gemini_cli"])

            # Invite another agent into the existing room
            inv = asyncio.run(server.api_add_room_agent(payload["room"]["id"], "claude"))
            self.assertIn("claude", [a["id"] for a in inv["agents"]])

            # Toggle on_demand for multiple agents (gpt + claude)
            asyncio.run(
                server.api_update_room_config(
                    payload["room"]["id"],
                    server.RoomConfigPatch(agent_id="gpt", on_demand=True),
                )
            )
            asyncio.run(
                server.api_update_room_config(
                    payload["room"]["id"],
                    server.RoomConfigPatch(agent_id="claude", on_demand=True),
                )
            )
            cfgs = self.store.room_configs(payload["room"]["id"])
            self.assertTrue(cfgs["gpt"]["on_demand"])
            self.assertTrue(cfgs["claude"]["on_demand"])
            self.assertFalse(cfgs["gemini_cli"]["on_demand"])

            # Remove agent from room
            rem = asyncio.run(server.api_remove_room_agent(payload["room"]["id"], "claude"))
            self.assertEqual([a["id"] for a in rem["agents"]], ["gpt", "gemini_cli"])
            rem2 = asyncio.run(server.api_remove_room_agent(payload["room"]["id"], "gemini_cli"))
            self.assertEqual([a["id"] for a in rem2["agents"]], ["gpt"])

            # Cannot remove the last remaining member
            with self.assertRaises(HTTPException) as last_err:
                asyncio.run(server.api_remove_room_agent(payload["room"]["id"], "gpt"))
            self.assertEqual(last_err.exception.status_code, 422)

    def test_create_room_validation_errors(self) -> None:
        with self.assertRaises(HTTPException) as ctx1:
            asyncio.run(server.api_create_room(server.CreateRoomReq(repo_path=str(self.tmp_path / "does-not-exist"))))
        self.assertEqual(ctx1.exception.status_code, 422)

        with self.assertRaises(HTTPException) as ctx2:
            asyncio.run(server.api_create_room(server.CreateRoomReq(agent_ids=["nonexistent"])))
        self.assertEqual(ctx2.exception.status_code, 422)

        with self.assertRaises(HTTPException) as ctx3:
            asyncio.run(server.api_create_room(server.CreateRoomReq(agent_ids=["gpt"], standby_agents=["gpt"])))
        self.assertEqual(ctx3.exception.status_code, 422)

    def test_custom_acp_agent_crud_and_mentions(self) -> None:
        with mock.patch.object(registry, "probe_binary", side_effect=self._fake_probe({"my-acp-cli"})):
            create_res = asyncio.run(
                server.api_create_custom_agent(
                    server.CustomAgentCreateReq(
                        id="mybot",
                        name="MyBot",
                        binary="my-acp-cli",
                        acp_args=["acp"],
                        role="专项审计",
                        accent="#ff922b",
                    )
                )
            )
            unlocked_ids = [a["id"] for a in create_res["agents"]]
            self.assertIn("mybot", unlocked_ids)

            # Dynamic mention extraction recognizes the custom agent
            alias_map = registry.alias_to_agent(self.store)
            mentions = extract_mentions("请 @mybot 和 @gpt 看看这个方案", "human", alias_map=alias_map)
            self.assertEqual(mentions, ["mybot", "gpt"])

            # Builtin conflict rejected
            with self.assertRaises(HTTPException) as conflict:
                asyncio.run(
                    server.api_create_custom_agent(
                        server.CustomAgentCreateReq(id="claude", name="Dup", binary="x")
                    )
                )
            self.assertEqual(conflict.exception.status_code, 409)

            # Delete custom agent
            del_res = asyncio.run(server.api_delete_custom_agent("mybot"))
            self.assertNotIn("mybot", [a["id"] for a in del_res["agents"]])

    def test_acp_driver_jsonrpc_roundtrip(self) -> None:
        fake_acp = self.tmp_path / "fake_acp.py"
        fake_acp.write_text(
            textwrap.dedent(
                """\
                import json, sys
                for raw in sys.stdin:
                    req = json.loads(raw)
                    mid = req.get("id")
                    method = req.get("method")
                    if method == "initialize":
                        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"agentCapabilities": {"promptCapabilities": {"image": False}}}}), flush=True)
                    elif method == "session/new":
                        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "acp-sess-123"}}), flush=True)
                    elif method in ("session/set_mode", "session/set_model"):
                        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)
                    elif method == "session/prompt":
                        print(json.dumps({"jsonrpc": "2.0", "id": 99, "method": "session/request_permission", "params": {"options": [{"optionId": "allow-1", "kind": "allow_once"}]}}), flush=True)
                        perm_resp = json.loads(sys.stdin.readline())
                        assert perm_resp["result"]["outcome"]["optionId"] == "allow-1"
                        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Read README.md", "status": "completed"}}}), flush=True)
                        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Hello from "}}}}), flush=True)
                        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ACP!"}}}}), flush=True)
                        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
                """
            ),
            encoding="utf-8",
        )

        driver = AcpDriver(
            agent_id="custom_acp",
            binary=sys.executable,
            acp_args=(str(fake_acp),),
            display_name="FakeACP",
        )
        activities = []

        async def on_act(kind, title, detail, status, tool_id=""):
            activities.append((kind, title, status))

        result = asyncio.run(
            driver.send(
                "Say hi",
                cwd=self.tmp_path,
                allow_edits=True,
                timeout_s=10.0,
                on_activity=on_act,
            )
        )
        self.assertEqual(result.agent_id, "custom_acp")
        self.assertEqual(result.session_id, "acp-sess-123")
        self.assertEqual(result.text, "Hello from ACP!")
        self.assertEqual(result.meta.get("protocol"), "acp")
        self.assertTrue(any(t == "Read README.md" for _, t, _ in activities))


if __name__ == "__main__":
    unittest.main()
