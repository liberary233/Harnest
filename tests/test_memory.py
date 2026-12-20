import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from hub import memory, server
from hub.db import Store
from hub.drivers import DriverResult
from hub.orchestrator import Orchestrator
from hub.squads import SquadRegistry


def _write_claude_jsonl(root: Path, slug: str, sid: str, entries: list[dict]) -> Path:
    path = root / slug / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"sessionId": sid, **entry}, ensure_ascii=False) for entry in entries]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_codex_jsonl(root: Path, sid: str, messages: list[dict]) -> Path:
    path = root / "2026" / "12" / "16" / f"rollout-2026-12-16T12-00-00-{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "type": "session_meta",
        "payload": {"id": sid, "session_id": sid, "cwd": "/tmp/demo"},
    }
    lines = [json.dumps(meta, ensure_ascii=False)] + [
        json.dumps(msg, ensure_ascii=False) for msg in messages
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class PlasticMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.cp_root = self.tmp / "checkpoints"
        self.claude_root = self.tmp / "claude_projects"
        self.codex_root = self.tmp / "codex_sessions"
        self.squads_root = self.tmp / "squads"
        self.env_patch = patch.dict(
            os.environ,
            {
                "HARNEST_CHECKPOINT_DIR": str(self.cp_root),
                "HARNEST_CLAUDE_PROJECTS_DIR": str(self.claude_root),
                "HARNEST_CODEX_SESSIONS_DIR": str(self.codex_root),
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.store = Store(self.tmp / "test.db")
        self.registry = SquadRegistry(self.squads_root)
        self.registry.save(
            {
                "id": "sq-demo",
                "name": "Demo Squad",
                "repo_path": str(self.tmp),
                "agents": {
                    "claude": {"session_id": "11111111-1111-4111-8111-111111111111"},
                    "gpt": {"session_id": "22222222-2222-4222-8222-222222222222"},
                    "gemini": {"session_id": "33333333-3333-4333-8333-333333333333"},
                },
            }
        )
        self.room = self.store.create_room(
            "3dvLoop", "squad", "Keep PSNR >= 30", repo_path=str(self.tmp), squad_id="sq-demo"
        )["id"]

    def test_claude_capture_dedup_fork_and_inplace_restore(self):
        old_sid = "11111111-1111-4111-8111-111111111111"
        src = _write_claude_jsonl(
            self.claude_root,
            "-Users-demo-project",
            old_sid,
            [
                {"type": "user", "text": "hello"},
                {"type": "assistant", "text": "clean reply turn 1"},
            ],
        )
        m1 = self.store.add_message(self.room, "human", "Run baseline")
        m2 = self.store.add_message(
            self.room,
            "claude",
            "Baseline PSNR=31.2",
            session_id=old_sid,
            meta={"step": {"finding": "Baseline PSNR=31.2", "evidence": "val.log"}},
        )
        self.store.update_room(self.room, turn_count=1)
        self.store.set_agent_state(
            self.room, "claude", status="idle", detail="ok", session_id=old_sid, cursor_msg_id=m2["id"]
        )

        cp1 = memory.capture_checkpoint(
            self.store, self.room, "claude", kind="auto", summary="Baseline clean"
        )
        self.assertEqual(cp1["snapshot_kind"], "claude_jsonl")
        self.assertTrue(Path(cp1["snapshot_path"]).is_file())
        self.assertTrue((Path(cp1["snapshot_path"]).parent / "bridge.md").is_file())
        self.assertTrue((Path(cp1["snapshot_path"]).parent / "manifest.json").is_file())

        # Identical consecutive auto checkpoint is deduplicated.
        cp_dup = memory.capture_checkpoint(self.store, self.room, "claude", kind="auto")
        self.assertEqual(cp_dup["id"], cp1["id"])

        # Simulate later AUP corruption appended to live transcript.
        corrupted_line = json.dumps({"sessionId": old_sid, "type": "assistant", "text": "AUP refusal"})
        src.write_text(src.read_text(encoding="utf-8") + corrupted_line + "\n", encoding="utf-8")
        m3 = self.store.add_message(self.room, "human", "Next step")
        self.store.set_agent_state(
            self.room, "claude", status="idle", detail="refused", session_id=old_sid, cursor_msg_id=m3["id"]
        )

        # Fork restore creates a fresh UUID + rewritten JSONL, preserves original file, creates safety backup, syncs squad.
        res = memory.apply_checkpoint(
            self.store, self.room, "claude", cp1["id"], mode="fork", registry=self.registry
        )
        new_sid = res["new_session_id"]
        self.assertEqual(res["strategy"], "claude_fork_jsonl")
        self.assertIsNotNone(new_sid)
        self.assertNotEqual(new_sid, old_sid)
        self.assertIsNotNone(res["safety_checkpoint"])
        self.assertEqual(res["safety_checkpoint"]["kind"], "pre_restore")

        forked_path = src.parent / f"{new_sid}.jsonl"
        self.assertTrue(forked_path.is_file())
        forked_rows = [json.loads(line) for line in forked_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(forked_rows), 2)
        self.assertTrue(all(row["sessionId"] == new_sid for row in forked_rows))
        self.assertIn("AUP refusal", src.read_text(encoding="utf-8"))
        self.assertEqual(self.registry.load("sq-demo")["agents"]["claude"]["session_id"], new_sid)
        self.assertEqual(self.store.get_agent_states(self.room)["claude"]["cursor_msg_id"], m2["id"])

        # In-place restore overwrites live source back to exact clean snapshot bytes.
        res_inplace = memory.apply_checkpoint(
            self.store, self.room, "claude", cp1["id"], mode="restore", registry=self.registry
        )
        self.assertEqual(res_inplace["strategy"], "claude_jsonl_restore")
        self.assertEqual(res_inplace["new_session_id"], old_sid)
        self.assertNotIn("AUP refusal", src.read_text(encoding="utf-8"))
        self.assertEqual(src.read_bytes(), Path(cp1["snapshot_path"]).read_bytes())
        self.assertEqual(m1["id"] < m2["id"], True)

    def test_codex_fork_rewrites_session_meta(self):
        old_sid = "22222222-2222-4222-8222-222222222222"
        src = _write_codex_jsonl(self.codex_root, old_sid, [{"type": "event", "text": "step 1"}])
        m1 = self.store.add_message(self.room, "gpt", "Done step 1", session_id=old_sid)
        self.store.set_agent_state(
            self.room, "gpt", status="idle", detail="ok", session_id=old_sid, cursor_msg_id=m1["id"]
        )
        cp = memory.capture_checkpoint(self.store, self.room, "gpt", kind="manual", pinned=True, label="Good GPT")
        self.assertEqual(cp["snapshot_kind"], "codex_jsonl")

        res = memory.apply_checkpoint(
            self.store, self.room, "gpt", cp["id"], mode="fork", registry=self.registry
        )
        new_sid = res["new_session_id"]
        self.assertEqual(res["strategy"], "codex_fork_jsonl")
        self.assertNotEqual(new_sid, old_sid)
        forked_files = list(src.parent.glob(f"rollout-*-{new_sid}.jsonl"))
        self.assertEqual(len(forked_files), 1)
        first_line = json.loads(forked_files[0].read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(first_line["payload"]["id"], new_sid)
        self.assertEqual(first_line["payload"]["session_id"], new_sid)
        self.assertEqual(first_line["payload"]["forked_from_id"], old_sid)

    def test_gemini_bridge_only_fork_and_rebind(self):
        old_sid = "33333333-3333-4333-8333-333333333333"
        m1 = self.store.add_message(self.room, "gemini", "Analysis complete", session_id=old_sid)
        self.store.set_agent_state(
            self.room, "gemini", status="idle", detail="ok", session_id=old_sid, cursor_msg_id=m1["id"]
        )
        cp = memory.capture_checkpoint(self.store, self.room, "gemini", kind="manual", pinned=True, label="Gemini v1")
        self.assertEqual(cp["snapshot_kind"], "bridge_only")

        fork_res = memory.apply_checkpoint(
            self.store, self.room, "gemini", cp["id"], mode="fork", registry=self.registry
        )
        self.assertEqual(fork_res["strategy"], "bridge_fork")
        self.assertIsNone(fork_res["new_session_id"])
        st = self.store.get_agent_states(self.room)["gemini"]
        self.assertIn("Plastic Memory Bridge", st["memory_bridge"])

        rebind_res = memory.apply_checkpoint(
            self.store, self.room, "gemini", cp["id"], mode="restore", registry=self.registry
        )
        self.assertEqual(rebind_res["strategy"], "session_rebind")
        self.assertEqual(rebind_res["new_session_id"], old_sid)

    def test_prune_auto_keeps_pinned_and_manual(self):
        old_sid = "44444444-4444-4444-8444-444444444444"
        pinned_cp = memory.capture_checkpoint(
            self.store, self.room, "claude", kind="manual", pinned=True, label="Golden", session_id=old_sid, cursor_msg_id=0
        )
        auto_ids = []
        for idx in range(1, memory.DEFAULT_AUTO_KEEP + 5):
            msg = self.store.add_message(self.room, "claude", f"turn {idx}", session_id=old_sid)
            cp = memory.capture_checkpoint(
                self.store,
                self.room,
                "claude",
                kind="auto",
                session_id=old_sid,
                cursor_msg_id=msg["id"],
                turn_count=idx,
            )
            auto_ids.append(cp["id"])

        remaining = self.store.list_checkpoints(self.room, agent_id="claude", limit=100)
        rem_ids = {row["id"] for row in remaining}
        self.assertIn(pinned_cp["id"], rem_ids)
        unpinned_auto = [row for row in remaining if not row["pinned"] and row["kind"] != "manual"]
        self.assertEqual(len(unpinned_auto), memory.DEFAULT_AUTO_KEEP)
        # Oldest unpinned auto checkpoint should have been pruned from DB and disk.
        self.assertNotIn(auto_ids[0], rem_ids)
        self.assertFalse((self.cp_root / self.room / "claude" / auto_ids[0]).exists())

    async def test_reset_and_orchestrator_injects_clears_bridge_and_auto_captures(self):
        old_sid = "55555555-5555-4555-8555-555555555555"
        _write_claude_jsonl(self.claude_root, "-Users-demo-project", old_sid, [{"type": "user", "text": "hi"}])
        msgs = [self.store.add_message(self.room, "human", f"msg {i}") for i in range(1, 6)]
        self.store.add_message(self.room, "system", "sys note")
        self.store.set_agent_state(
            self.room, "claude", status="idle", detail="old", session_id=old_sid, cursor_msg_id=msgs[-1]["id"]
        )

        reset_res = memory.reset_agent_memory(
            self.store, self.room, "claude", rollback_messages=2, with_bridge=True, registry=self.registry
        )
        self.assertIsNotNone(reset_res["safety_checkpoint"])
        # 5 non-system messages, rollback 2 -> cursor placed at message #3 so #4 and #5 are replayed.
        self.assertEqual(reset_res["cursor_msg_id"], msgs[2]["id"])
        st = self.store.get_agent_states(self.room)["claude"]
        self.assertIsNone(st["session_id"])
        self.assertIn("Plastic Memory Bridge", st["memory_bridge"])

        new_sid = "66666666-6666-4666-8666-666666666666"
        _write_claude_jsonl(self.claude_root, "-Users-demo-project", new_sid, [{"type": "assistant", "text": "fresh"}])
        drivers = {
            "claude": Mock(send=AsyncMock(return_value=DriverResult("claude", new_sid, "Recovered cleanly.", 0.2))),
            "gpt": Mock(send=AsyncMock(return_value=DriverResult("gpt", "g1", "ok", 0.1))),
            "gemini": Mock(send=AsyncMock(return_value=DriverResult("gemini", "m1", "ok", 0.1))),
        }
        events = []

        async def capture_event(payload):
            events.append(payload)

        orch = Orchestrator(self.store, drivers=drivers, on_event=capture_event)
        await orch.run_room(
            room_id=self.room,
            topic="@claude please continue from bridge",
            run_mode="direct",
            repo_path=str(self.tmp),
            max_turns=1,
            verbose=False,
        )

        sent_prompt = drivers["claude"].send.call_args.args[0]
        self.assertIn("Plastic Memory Bridge", sent_prompt)
        self.assertIsNone(drivers["claude"].send.call_args.kwargs["session_id"])
        # After successful turn, memory_bridge is cleared and auto checkpoint is captured + event emitted.
        after_st = self.store.get_agent_states(self.room)["claude"]
        self.assertEqual(after_st["memory_bridge"], "")
        self.assertEqual(after_st["session_id"], new_sid)
        cps = self.store.list_checkpoints(self.room, agent_id="claude", limit=10)
        self.assertTrue(any(c["kind"] == "auto" and c["session_id"] == new_sid for c in cps))
        self.assertTrue(
            any(ev.get("type") == "memory_updated" and (ev.get("data") or {}).get("agent_id") == "claude" for ev in events)
        )

    async def test_server_api_guards_and_crud(self):
        old_sid = "77777777-7777-4777-8777-777777777777"
        _write_claude_jsonl(self.claude_root, "-Users-demo-project", old_sid, [{"type": "user", "text": "ok"}])
        m1 = self.store.add_message(self.room, "claude", "checkpoint me", session_id=old_sid)
        self.store.set_agent_state(
            self.room, "claude", status="idle", detail="ok", session_id=old_sid, cursor_msg_id=m1["id"]
        )

        with (
            patch.object(server, "store", self.store),
            patch.object(server, "squad_registry", self.registry),
            patch.object(server.ws_manager, "broadcast", new=AsyncMock()),
            patch.object(server.runner, "is_running", return_value=True),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await server.api_create_checkpoint(self.room, "claude", server.CheckpointCreateReq(label="Blocked"))
            self.assertEqual(ctx.exception.status_code, 409)

        with (
            patch.object(server, "store", self.store),
            patch.object(server, "squad_registry", self.registry),
            patch.object(server.ws_manager, "broadcast", new=AsyncMock()),
            patch.object(server.runner, "is_running", return_value=False),
        ):
            created = await server.api_create_checkpoint(
                self.room, "claude", server.CheckpointCreateReq(label="Milestone 1", pinned=True)
            )
            cp_id = created["checkpoint"]["id"]
            self.assertEqual(created["checkpoint"]["label"], "Milestone 1")

            patched = await server.api_patch_checkpoint(
                self.room, cp_id, server.CheckpointPatchReq(label="Milestone 1 (verified)", pinned=False)
            )
            self.assertEqual(patched["checkpoint"]["label"], "Milestone 1 (verified)")
            self.assertFalse(patched["checkpoint"]["pinned"])

            restored = await server.api_restore_checkpoint(
                self.room, "claude", server.CheckpointRestoreReq(checkpoint_id=cp_id, mode="fork")
            )
            self.assertTrue(restored["ok"])
            sys_msgs = [m for m in self.store.list_messages(self.room) if m["sender"] == "system"]
            self.assertTrue(any((m.get("meta") or {}).get("memory_event") for m in sys_msgs))

            reset_out = await server.api_reset_memory(
                self.room, "claude", server.MemoryResetReq(rollback_messages=2, with_bridge=True)
            )
            self.assertTrue(reset_out["ok"])
            self.assertIsNone(self.store.get_agent_states(self.room)["claude"]["session_id"])

            snap_dir = Path(created["checkpoint"]["snapshot_path"]).parent
            self.assertTrue(snap_dir.exists())
            deleted = await server.api_delete_checkpoint(self.room, cp_id)
            self.assertTrue(deleted["ok"])
            self.assertFalse(snap_dir.exists())

    def test_legacy_db_migrates_memory_schema(self):
        legacy_db = self.tmp / "legacy.db"
        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            """
            CREATE TABLE rooms (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                mode TEXT NOT NULL,
                topic TEXT NOT NULL,
                repo_path TEXT,
                squad_id TEXT,
                status TEXT NOT NULL,
                turn_count INTEGER NOT NULL DEFAULT 0,
                max_turns INTEGER NOT NULL DEFAULT 12,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE agent_states (
                room_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                session_id TEXT,
                cursor_msg_id INTEGER NOT NULL DEFAULT 0,
                worktree_path TEXT,
                branch TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (room_id, agent_id)
            );
            """
        )
        conn.commit()
        conn.close()

        migrated = Store(legacy_db)
        with migrated._conn() as conn:
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(agent_states)").fetchall()
            }
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        self.assertIn("memory_bridge", cols)
        self.assertIn("memory_checkpoints", tables)


if __name__ == "__main__":
    unittest.main()
