import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from hub.db import ANNOUNCEMENT_LIMIT, AnnouncementConflict, Store
from hub.drivers import DriverResult
from hub.orchestrator import Orchestrator


class AnnouncementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.store = Store(self.path / "test.db")
        self.room = self.store.create_room("first", "discuss", "topic")["id"]
        self.text = "Wait for my review before pushing."
        self.other = self.store.create_room("second", "discuss", "topic")["id"]

    def test_announcement_without_messages_and_concurrent_edits(self):
        for text in ["  ", "字" * (ANNOUNCEMENT_LIMIT + 1)]:
            with self.assertRaises(ValueError):
                self.store.set_announcement(self.room, text, 0)
        announcement = self.store.set_announcement(self.room, self.text, 0)
        with self.assertRaises(AnnouncementConflict):
            self.store.set_announcement(self.room, "stale", 0)
        self.assertEqual(Store(self.store.db_path).get_announcement(self.room), announcement)
        self.assertIsNone(self.store.get_announcement(self.other)["text"])
        self.assertEqual(self.store.list_messages(self.room), [])
        self.store.set_announcement(self.room, None, 1)
        with self.assertRaises(AnnouncementConflict):
            self.store.set_announcement(self.room, "stale", 1)

    def test_room_order_is_independent_of_announcement(self):
        self.store.set_announcement(self.room, self.text, 0)
        self.store.pin_room(self.room, True)
        self.store.add_message(self.other, "human", "newer")
        self.assertEqual(self.store.list_rooms(limit=1)[0]["id"], self.room)
        self.store.pin_room(self.room, False)
        self.assertEqual(self.store.list_rooms(limit=1)[0]["id"], self.other)
        self.assertEqual(self.store.get_announcement(self.room)["text"], self.text)

    async def test_delivery_to_new_and_resumed_sessions(self):
        drivers = {}
        for name in ("gpt", "gemini", "claude"):
            result = DriverResult(name, f"session-{name}", "ok", 0)
            drivers[name] = Mock(send=AsyncMock(return_value=result))
        orch = Orchestrator(self.store, drivers=drivers, on_event=AsyncMock())

        async def run(topic, mode="direct"):
            await orch.run_room(
                room_id=self.room, topic=topic, run_mode=mode, repo_path=str(self.path),
                max_turns=1, verbose=False,
            )

        self.store.set_announcement(self.room, self.text, 0)
        await run("Review this.")
        for driver in drivers.values():
            prompt = driver.send.call_args.args[0]
            self.assertIn("Group announcement", prompt)
            self.assertEqual(prompt.count(self.text), 1)
        await run("Review again.")
        for name, driver in drivers.items():
            self.assertEqual(driver.send.call_args.kwargs["session_id"], f"session-{name}")
            self.assertEqual(driver.send.call_args.args[0].count(self.text), 1)

        self.store.set_announcement(self.room, "Check with @claude", 1)
        await run("@gpt next", "auto")
        prompt = drivers["gpt"].send.call_args.args[0]
        self.assertIn("v2 (supersedes", prompt)
        self.assertIn("Check with @claude", prompt)
        self.assertNotIn(self.text, prompt)
        self.assertEqual(drivers["claude"].send.await_count, 2)
        self.store.set_announcement(self.room, None, 2)
        await run("@gpt next")
        prompt = drivers["gpt"].send.call_args.args[0]
        self.assertIn("Group announcement withdrawn", prompt)
        self.assertNotIn("Check with @claude", prompt)
