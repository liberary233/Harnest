import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from hub.db import Store
from hub.drivers import DriverResult
from hub.orchestrator import Orchestrator


class RoomSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)
        self.db = Store(self.path / "test.db")
        self.room = self.db.create_room("A", "discuss", "")["id"]
        self.other = self.db.create_room("B", "discuss", "")["id"]
        self.drivers = {a: Mock(send=AsyncMock(return_value=DriverResult(a, a, "ok", 0)))
                        for a in ("gpt", "gemini", "claude")}
        self.orch = Orchestrator(self.db, drivers=self.drivers, on_event=AsyncMock())

    async def send(self, topic="", mode="direct"):
        await self.orch.run_room(room_id=self.room, topic=topic, run_mode=mode,
                                 repo_path=str(self.path), max_turns=4, verbose=False)

    def test_isolated_snapshot_and_partial_updates(self):
        before = self.db.room_configs(self.other)
        self.db.patch_room_config(self.room, "gpt", effort="low", standby=True)
        self.db.patch_room_config(self.room, "gpt", model="gpt-6.1-terra")
        self.db.set_agent_config("gpt", effort="medium")
        reopened = Store(self.db.db_path)
        self.assertEqual(reopened.room_configs(self.other), before)
        gpt = reopened.room_configs(self.room)["gpt"]
        self.assertEqual((gpt["model"], gpt["effort"], gpt["standby"]), ("gpt-6.1-terra", "low", True))
        new = reopened.create_room("C", "discuss", "")["id"]
        self.assertEqual(reopened.room_configs(new)["gpt"]["effort"], "medium")
        with self.assertRaises(ValueError):
            reopened.patch_room_config(new, "gpt", model="wrong")

    def test_legacy_standby_migrated_once(self):
        with self.db._conn() as conn:
            conn.execute("DROP TABLE room_agent_configs")
            conn.execute("UPDATE rooms SET squad_id='example' WHERE id=?", (self.room,))
        with patch("hub.db.SquadRegistry.load", return_value={"agents": {"gemini": {"role_mode": "standby"}}}):
            db = Store(self.db.db_path)
            self.assertTrue(db.room_configs(self.room)["gemini"]["standby"])
            db.patch_room_config(self.room, "gemini", standby=False)
            self.assertFalse(Store(self.db.db_path).room_configs(self.room)["gemini"]["standby"])

    async def test_standby_blocks_target_and_handoff(self):
        self.db.patch_room_config(self.room, "gemini", standby=True)
        await self.send("@gemini", "auto")
        self.drivers["gpt"].send.assert_not_awaited()
        self.drivers["gpt"].send.return_value = DriverResult("gpt", "g", "@gemini", 0, {"had_actions": True})
        await self.send("@gpt", "auto")
        self.drivers["gemini"].send.assert_not_awaited()
        for aid in self.drivers:
            self.db.patch_room_config(self.room, aid, standby=True)
            self.drivers[aid].send.reset_mock()
        await self.send("", "auto")
        for driver in self.drivers.values():
            driver.send.assert_not_awaited()

    async def test_next_turn_rechecks_queue_and_driver_options(self):
        async def change(prompt, **kwargs):
            self.db.patch_room_config(self.room, "gemini", standby=True)
            self.db.patch_room_config(self.room, "claude", model="sonnet", effort="low")
            return DriverResult("gpt", "session", "ok", 0)
        self.drivers["gpt"].send.side_effect = change
        await self.send("@gpt @gemini @claude")
        self.drivers["gemini"].send.assert_not_awaited()
        opts = self.drivers["claude"].send.await_args.kwargs
        self.assertEqual((opts["model"], opts["effort"]), ("sonnet", "low"))
