import asyncio
import base64
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from hub.db import Store
from hub.drivers import DriverResult
from hub.orchestrator import Orchestrator
from hub.watch import (
    MAX_CHECKUPS,
    ProbeResult,
    WatchEvent,
    Watcher,
    format_wake_message,
    inspect_job,
    parse_keep_wait,
    parse_wait,
    poll_delay,
    probe,
    scan_anomalies,
    submission_meta,
)


class WatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("hub.watch.HOSTS", ("local", "test-worker")))
        self.enterContext(patch("hub.launch_job.HOSTS", ("local", "test-worker")))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "test.db")
        self.room = self.store.create_room("A", "discuss", "", str(self.root))["id"]
        self.token = "1" * 32
        self.wake = Mock()
        self.runner = Mock()
        self.runner.is_running.return_value = False
        self.watcher = Watcher(self.store, self.runner, self.wake, AsyncMock())

    def register(self):
        self.store.add_watch(self.room, self.token, "local", "gpt", True, "disabled", 4, 0)
        return self.store.get_watch(self.room)

    def test_protocol(self):
        self.assertEqual(parse_wait(f"started\n[WAIT test-worker {self.token}]", self.token), "test-worker")
        self.assertIsNone(parse_wait("ordinary discussion of [WAIT] here", self.token))
        for host in ["unknown", "test-worker;id", "-V", "../foo"]:
            with self.assertRaises(ValueError):
                parse_wait(f"[WAIT {host} {self.token}]", self.token)
        with self.assertRaises(ValueError):
            parse_wait("[WAIT local old]", self.token)

    async def test_local_exit_and_restart(self):
        job = self.register()
        self.watcher.store = Store(self.store.db_path)
        self.watcher.store.recover_watches()
        with patch("hub.watch.Path.home", return_value=self.root):
            self.assertEqual(self.watcher.store.due_watches(), [job])
            await self.watcher.check(job)
            self.assertFalse(self.wake.called)
            self.assertFalse(self.store.due_watches())
            self.assertFalse(self.store.list_messages(self.room))
            marker = self.root / ".harnest" / "jobs" / (self.token + ".exit")
            marker.parent.mkdir(parents=True)
            marker.write_text("17\n")
            next_job = self.store.get_watch(self.room)
            await asyncio.gather(self.watcher.check(next_job), self.watcher.check(next_job))
            self.wake.assert_called_once_with(next_job, 17)
            self.store.recover_watches()
            self.assertEqual(self.store.get_watch(self.room)["phase"], "paused")

    async def test_pause_in_flight(self):
        job = self.register()
        async def delayed(*args):
            self.store.change_watch(job, "paused", "manual")
            return 0
        with patch("hub.watch.probe", delayed):
            await self.watcher.check(job)
        self.wake.assert_not_called()
        self.assertEqual(self.store.get_room(self.room)["status"], "paused")
        self.assertTrue(self.store.watch_action(self.room, self.token, "cancel", ""))
        self.assertIsNone(self.store.get_watch(self.room))

    async def test_remote_errors_and_standby(self):
        job = self.register()
        with patch("hub.watch.probe", side_effect=ConnectionError):
            await self.watcher.check(job)
        self.assertEqual(self.store.get_watch(self.room)["phase"], "waiting")
        self.store.patch_room_config(self.room, "gpt", standby=True)
        with patch("hub.watch.probe", return_value=0):
            await self.watcher.check(self.store.get_watch(self.room))
        self.wake.assert_not_called()
        self.assertEqual(self.store.get_watch(self.room)["phase"], "paused")

    async def test_remote_probe(self):
        for rc, raw, expected in [(44, b"", None), (0, b"0\n", 0), (0, b"137", 137)]:
            proc = Mock(returncode=rc, communicate=AsyncMock(return_value=(raw, None)))
            with patch("asyncio.create_subprocess_exec", return_value=proc):
                self.assertEqual(await probe("test-worker", self.token), expected)

    async def test_end_to_end_resume(self):
        drivers = {k: Mock(send=AsyncMock()) for k in ("gpt", "claude", "gemini")}
        orch = Orchestrator(self.store, drivers=drivers, on_event=AsyncMock())

        async def start(prompt, **opts):
            token = re.search(r"\[WAIT host ([a-f0-9]{32})\]", prompt)[1]
            return DriverResult("gpt", "original", f"@gemini queued\n[WAIT local {token}]", 0,
                                {"had_actions": True})
        drivers["gpt"].send.side_effect = start
        await orch.run_room(topic="@gpt run", room_id=self.room, max_turns=4, verbose=False)
        job = self.store.get_watch(self.room)
        self.assertEqual(job["remaining"], 3)
        self.assertEqual(self.store.get_room(self.room)["status"], "waiting")
        self.assertTrue(self.store.change_watch(job, "claimed", "ready"))
        drivers["gpt"].send.side_effect = None
        drivers["gpt"].send.return_value = DriverResult("gpt", "original", "done [ALL_DONE]", 0)
        await orch.run_room(topic="exit 0", room_id=self.room, wake_token=job["token"],
                            max_turns=job["remaining"], verbose=False)
        self.assertEqual(drivers["gpt"].send.call_args.kwargs["session_id"], "original")
        self.assertEqual(drivers["gpt"].send.await_count, 2)
        drivers["gemini"].send.assert_not_awaited()
        self.assertEqual(self.store.list_messages(self.room)[-3]["sender"], "system")

    async def test_failed_wake_keeps_watch_for_manual_retry(self):
        from hub import server
        job = self.register()
        self.assertTrue(self.store.change_watch(job, "claimed", "ready"))
        with patch.object(server, "store", self.store), patch.object(server, "runner", server.RoomRunner()), \
                patch.object(Orchestrator, "run_room", new=AsyncMock(return_value={"status": "paused"})):
            server.wake(job, 0)
            await server.runner._tasks[self.room]
        self.assertEqual(self.store.get_watch(self.room)["phase"], "paused")

    async def test_default_without_wait_tag(self):
        for member in ("gpt", "claude", "gemini"):
            drivers = {k: Mock(send=AsyncMock()) for k in ("gpt", "claude", "gemini")}
            orch = Orchestrator(self.store, drivers=drivers, on_event=AsyncMock())

            async def submit(prompt, **opts):
                self.assertIn("launch_job.py", prompt)
                return DriverResult(member, "sid", "experiment launched [ALL_DONE]", 0)
            drivers[member].send.side_effect = submit
            with patch("hub.orchestrator.submission", return_value=("test-worker", False)):
                await orch.run_room(topic=f"@{member} run", room_id=self.room, verbose=False)
            job = self.store.get_watch(self.room)
            self.assertEqual((job["phase"], job["agent"], job["host"]), ("waiting", member, "test-worker"))
            self.store.change_watch(job, "cancel", "")

    async def test_unconfirmed_submission_blocks_handoff(self):
        drivers = {k: Mock(send=AsyncMock()) for k in ("gpt", "claude", "gemini")}
        drivers["gpt"].send.return_value = DriverResult("gpt", "sid", "@gemini", 0)
        orch = Orchestrator(self.store, drivers=drivers, on_event=AsyncMock())
        with patch("hub.orchestrator.submission", return_value=(None, True)):
            await orch.run_room(topic="@gpt run", room_id=self.room, verbose=False)
        self.assertEqual(self.store.get_room(self.room)["status"], "paused")
        drivers["gemini"].send.assert_not_awaited()

    async def test_no_registration_in_direct_or_read_only(self):
        gpt = Mock(send=AsyncMock(return_value=DriverResult("gpt", "sid", "ok", 0)))
        orch = Orchestrator(self.store, drivers={"gpt": gpt}, on_event=AsyncMock())
        for mode, edits in (("direct", True), ("auto", False)):
            await orch.run_room(topic="@gpt test", room_id=self.room, run_mode=mode,
                                allow_edits=edits, verbose=False)
            self.assertNotIn("launch_job.py", gpt.send.call_args.args[0])
            self.assertIsNone(self.store.get_watch(self.room))

    def test_launcher_receipt_and_duplicate_guard(self):
        from hub.launch_job import launch
        from hub.watch import submission
        with patch("pathlib.Path.home", return_value=self.root), patch("subprocess.run") as run:
            launch("test-worker", self.token, "echo ok")
            self.assertEqual(submission(self.token), ("test-worker", False))
            self.assertEqual(run.call_args.args[0][0], "ssh")
            with self.assertRaises(RuntimeError):
                launch("test-worker", self.token, "echo duplicate")
            run.assert_called_once()

    async def test_cancellation_during_submission(self):
        driver = Mock(send=AsyncMock(side_effect=asyncio.CancelledError()))
        orch = Orchestrator(self.store, drivers={"claude": driver}, on_event=AsyncMock())
        with patch("hub.orchestrator.submission", return_value=(None, True)):
            await orch.run_room(topic="@claude run", room_id=self.room, verbose=False)
        self.assertIn("勿重复启动", self.store.list_messages(self.room)[-1]["content"])
        with patch("hub.orchestrator.submission", return_value=("local", False)):
            await orch.run_room(topic="@claude run", room_id=self.room, claude_max_turns=2, verbose=False)
        job = self.store.get_watch(self.room)
        self.assertEqual((job["phase"], job["claude_left"]), ("paused", 1))

    def test_backoff_and_keep_wait_parser(self):
        self.assertEqual(poll_delay(5), 10)
        self.assertEqual(poll_delay(90), 20)
        self.assertEqual(poll_delay(400), 45)
        self.assertEqual(poll_delay(1000), 90)
        self.assertEqual(poll_delay(2400), 180)
        self.assertEqual(poll_delay(4000), 300)
        # Capped when approaching expected_after or stall_after deadline
        self.assertEqual(poll_delay(4000, expected_after=4025), 26)
        self.assertEqual(poll_delay(4000, stall_after=900, quiet_s=870), 31)

        self.assertEqual(parse_keep_wait(f"looks good\n[KEEP_WAIT {self.token}]", self.token), {})
        self.assertEqual(
            parse_keep_wait(f"ok\n[KEEP_WAIT {self.token} stall=30 expected=90]", self.token),
            {"stall_after": 1800, "expected_after": 5400},
        )
        # Quoted inside code fence stays inert
        self.assertIsNone(parse_keep_wait(f"```\n[KEEP_WAIT {self.token}]\n```", self.token))
        with self.assertRaises(ValueError):
            parse_keep_wait("[KEEP_WAIT " + "2" * 32 + "]", self.token)
        with self.assertRaises(ValueError):
            parse_keep_wait(f"[KEEP_WAIT {self.token} bad=1]", self.token)

    def test_anomaly_scanner(self):
        self.assertIsNone(scan_anomalies("epoch 1 loss=0.4123 ok\n"))
        hit = scan_anomalies("step 10\nRuntimeError: CUDA out of memory. Tried to allocate 2.0 GiB\n")
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "cuda_oom")
        hit_nan = scan_anomalies("step=50 loss=nan grad_norm=inf\n")
        self.assertEqual(hit_nan[0], "nan_inf")
        hit_tb = scan_anomalies("info\nTraceback (most recent call last):\n  File 'a.py', line 1\n")
        self.assertEqual(hit_tb[0], "traceback")

    async def test_vanished_tmux_two_strike_confirmation(self):
        job = self.register()
        vanished = ProbeResult(exit_code=None, managed=True, alive=False, log_size=120, log_tail="Killed")
        with patch("hub.watch.inspect_job", AsyncMock(return_value=vanished)):
            await self.watcher.check(job)
            # 1st strike waits 10s to re-confirm (no premature wakeup)
            self.wake.assert_not_called()
            mid = self.store.get_watch(self.room)
            self.assertEqual((mid["phase"], mid["vanish_strikes"]), ("waiting", 1))
            await self.watcher.check(mid)
            # 2nd strike fires terminal vanished wakeup
            self.assertEqual(self.wake.call_count, 1)
            _, code, ev = self.wake.call_args.args
            self.assertIsNone(code)
            self.assertTrue(ev.terminal)
            self.assertEqual(ev.kind, "vanished")
            self.assertIn("tmux 会话", format_wake_message(mid, ev))

    async def test_anomaly_stall_milestone_slow_and_cap(self):
        # 1) Incremental anomaly detection with GPU snapshot & offset advancement
        self.store.add_watch(
            self.room, self.token, "test-worker", "gpt", True, "disabled", 6, 0,
            stall_after=60, expected_after=120, label="AT-Loop v2",
        )
        job = self.store.get_watch(self.room)
        anom_probe = ProbeResult(
            managed=True, alive=True, log_size=200, log_mtime=time.time(),
            log_delta="step 4\nRuntimeError: CUDA out of memory\n",
            log_tail="RuntimeError: CUDA out of memory",
        )
        with patch("hub.watch.inspect_job", AsyncMock(return_value=anom_probe)), \
                patch("hub.watch.probe_gpu_snapshot", AsyncMock(return_value="GPU0: 0% util, 140000/141000 MiB, 55°C")):
            await self.watcher.check(job)
        self.assertEqual(self.wake.call_count, 1)
        _, code, ev = self.wake.call_args.args
        self.assertIsNone(code)
        self.assertFalse(ev.terminal)
        self.assertEqual(ev.kind, "anomaly")
        self.assertIn("GPU0", ev.gpu_summary)
        claimed = self.store.get_watch(self.room)
        self.assertEqual((claimed["wake_mode"], claimed["log_offset"], claimed["checkup_count"]), ("checkup", 200, 1))
        self.assertIn("KEEP_WAIT", format_wake_message(claimed, ev))

        # 2) Milestone event fires immediately even during anomaly cooldown
        self.assertTrue(self.store.rearm_watch(self.room, self.token, delay=1, cooldown=600))
        rearmed = self.store.get_watch(self.room)
        ms_probe = ProbeResult(
            managed=True, alive=True, log_size=300, log_mtime=time.time(),
            event_size=40, event_delta="step=600 val_ate=1.92m\n", log_tail="step=600",
        )
        self.wake.reset_mock()
        with patch("hub.watch.inspect_job", AsyncMock(return_value=ms_probe)):
            await self.watcher.check(rearmed)
        self.assertEqual(self.wake.call_count, 1)
        self.assertEqual(self.wake.call_args.args[2].kind, "milestone")
        self.assertEqual(self.store.get_watch(self.room)["event_offset"], 40)

        # 3) Stall alert after quiet_s >= stall_after
        self.assertTrue(self.store.rearm_watch(self.room, self.token, delay=1, cooldown=0))
        rearmed = self.store.get_watch(self.room)
        old_ts = time.time() - 120
        self.store.change_watch(rearmed, "waiting", "running", delay=0, last_log_change=old_ts, alert_cooldown=0)
        rearmed = self.store.get_watch(self.room)
        quiet_probe = ProbeResult(managed=True, alive=True, log_size=300, log_mtime=old_ts, log_tail="still at step 600")
        self.wake.reset_mock()
        with patch("hub.watch.inspect_job", AsyncMock(return_value=quiet_probe)), \
                patch("hub.watch.probe_gpu_snapshot", AsyncMock(return_value="GPU0: 0% util, 100/141000 MiB, 31°C")):
            await self.watcher.check(rearmed)
        self.assertEqual(self.wake.call_count, 1)
        self.assertEqual(self.wake.call_args.args[2].kind, "stall")

        # 4) Expected SLA slow alert
        self.assertTrue(self.store.rearm_watch(self.room, self.token, delay=1, cooldown=0))
        rearmed = self.store.get_watch(self.room)
        with self.store._conn() as conn:
            conn.execute("UPDATE job_watches SET created=?, alert_cooldown=0 WHERE room_id=?",
                         (time.time() - 200, self.room))
        rearmed = self.store.get_watch(self.room)
        active_probe = ProbeResult(managed=True, alive=True, log_size=450, log_mtime=time.time(), log_tail="step 700")
        self.wake.reset_mock()
        with patch("hub.watch.inspect_job", AsyncMock(return_value=active_probe)), \
                patch("hub.watch.probe_gpu_snapshot", AsyncMock(return_value="GPU0: 99% util, 40000/141000 MiB, 68°C")):
            await self.watcher.check(rearmed)
        self.assertEqual(self.wake.call_count, 1)
        self.assertEqual(self.wake.call_args.args[2].kind, "slow")

        # 5) Re-arming after 'slow' without extending expected_after clears SLA so it won't nag every cooldown
        self.assertTrue(self.store.rearm_watch(self.room, self.token, delay=1, cooldown=0))
        rearmed = self.store.get_watch(self.room)
        self.assertEqual(rearmed["expected_after"], 0)
        # 6) Checkup cap pauses watch instead of burning tokens forever
        self.store.change_watch(rearmed, "waiting", "running", delay=0, checkup_count=MAX_CHECKUPS, alert_cooldown=0)
        rearmed = self.store.get_watch(self.room)
        self.wake.reset_mock()
        with patch("hub.watch.inspect_job", AsyncMock(return_value=ms_probe)):
            await self.watcher.check(rearmed)
        self.wake.assert_not_called()
        self.assertEqual(self.store.get_watch(self.room)["phase"], "paused")

    async def test_checkup_keep_wait_rearms_and_abort_finishes(self):
        from hub import server
        # Setup active checkup watch
        self.store.add_watch(self.room, self.token, "test-worker", "gpt", True, "disabled", 5, 0, stall_after=900)
        job = self.store.get_watch(self.room)
        self.assertTrue(self.store.change_watch(job, "claimed", "anomaly", wake_mode="checkup", checkup_count=1))
        claimed = self.store.get_watch(self.room)

        # Case A: agent inspects and replies with [KEEP_WAIT <token> stall=30 expected=90]
        keep_driver = Mock(send=AsyncMock(return_value=DriverResult(
            "gpt", "sid1", f"短暂重试后恢复正常，继续观察。\n[KEEP_WAIT {self.token} stall=30 expected=90]", 0,
        )))
        orch_factory = lambda **kw: Orchestrator(self.store, drivers={"gpt": keep_driver, "claude": Mock(), "gemini": Mock()},
                                                 on_event=kw.get("on_event"))
        ev = WatchEvent(kind="anomaly", terminal=False, summary="Traceback", detail="Transient error")
        with patch.object(server, "store", self.store), patch.object(server, "runner", server.RoomRunner()), \
                patch.object(server, "Orchestrator", side_effect=orch_factory), \
                patch.object(server.ws_manager, "broadcast", AsyncMock()):
            server.wake(claimed, None, ev)
            await server.runner._tasks[self.room]

        # Watch must survive finish_watch and be re-armed in 'waiting' with updated thresholds!
        rearmed = self.store.get_watch(self.room)
        self.assertIsNotNone(rearmed)
        self.assertEqual((rearmed["phase"], rearmed["wake_mode"]), ("waiting", ""))
        self.assertEqual((rearmed["stall_after"], rearmed["expected_after"]), (1800, 5400))
        self.assertIn("KEEP_WAIT", keep_driver.send.call_args.args[0])
        self.assertNotIn("KEEP_WAIT", self.store.list_messages(self.room)[-1]["content"])

        # Case B: next checkup, agent aborts job and stops with blocked (no KEEP_WAIT) -> watch cleanly removed
        self.assertTrue(self.store.change_watch(rearmed, "claimed", "stall", wake_mode="checkup", checkup_count=2))
        claimed2 = self.store.get_watch(self.room)
        abort_driver = Mock(send=AsyncMock(return_value=DriverResult(
            "gpt", "sid1", '已终止死锁进程，需确认是否改用小 batch。\n[STEP] {"action":"blocked","finding":"需确认小 batch"}', 0,
        )))
        orch_factory2 = lambda **kw: Orchestrator(self.store, drivers={"gpt": abort_driver, "claude": Mock(), "gemini": Mock()},
                                                  on_event=kw.get("on_event"))
        with patch.object(server, "store", self.store), patch.object(server, "runner", server.RoomRunner()), \
                patch.object(server, "Orchestrator", side_effect=orch_factory2), \
                patch.object(server.ws_manager, "broadcast", AsyncMock()):
            server.wake(claimed2, None, WatchEvent(kind="stall", terminal=False, summary="静默 30m"))
            await server.runner._tasks[self.room]
        self.assertIsNone(self.store.get_watch(self.room))
        self.assertEqual(self.store.get_room(self.room)["status"], "blocked")

    async def test_remote_inspect_job_parses_b64_payloads(self):
        ld = base64.b64encode(b"step 5 loss=0.21\n").decode("ascii")
        lt = base64.b64encode(b"step 4\nstep 5 loss=0.21\n").decode("ascii")
        ed = base64.b64encode(b"milestone:step5\n").decode("ascii")
        out = f"H1 1 1 512 1797400000 16 \nLD {ld}\nLT {lt}\nED {ed}\n".encode("utf-8")
        proc = Mock(returncode=0, communicate=AsyncMock(return_value=(out, None)))
        with patch("asyncio.create_subprocess_exec", return_value=proc):
            res = await inspect_job("test-worker", self.token, log_offset=100, event_offset=0)
        self.assertEqual((res.managed, res.alive, res.exit_code), (True, True, None))
        self.assertEqual((res.log_size, res.event_size), (512, 16))
        self.assertIn("loss=0.21", res.log_delta)
        self.assertIn("milestone:step5", res.event_delta)

    def test_launcher_meta_and_legacy_db_migration(self):
        from hub.launch_job import launch
        with patch("pathlib.Path.home", return_value=self.root), patch("subprocess.run"):
            launch("test-worker", self.token, "echo ok", stall_after=1200, expected_after=3600, label="pilot-v2")
            meta = submission_meta(self.token)
        self.assertEqual(meta, {"stall_after": 1200, "expected_after": 3600, "label": "pilot-v2"})

        # Verify legacy job_watches table (13 columns) migrates seamlessly on Store init
        legacy_db = self.root / "legacy.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript("""
            CREATE TABLE rooms (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, mode TEXT NOT NULL, topic TEXT NOT NULL,
                repo_path TEXT, status TEXT NOT NULL, max_turns INTEGER NOT NULL DEFAULT 12,
                turn_count INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE job_watches (
                room_id TEXT PRIMARY KEY, token TEXT UNIQUE NOT NULL, host TEXT NOT NULL,
                agent TEXT NOT NULL, phase TEXT NOT NULL, note TEXT NOT NULL, created REAL NOT NULL,
                next_check REAL NOT NULL, revision INTEGER DEFAULT 0, allow_edits INTEGER NOT NULL,
                policy TEXT NOT NULL, remaining INTEGER NOT NULL, claude_left INTEGER
            );
            INSERT INTO rooms VALUES ('r1','T','discuss','t',NULL,'waiting',4,1,100,100);
            INSERT INTO job_watches VALUES ('r1','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','test-worker','gpt',
                'waiting','old',100,200,0,1,'on_demand',3,NULL);
        """)
        conn.commit()
        conn.close()
        migrated = Store(legacy_db)
        row = migrated.get_watch("r1")
        self.assertEqual((row["stall_after"], row["expected_after"], row["checkup_count"], row["last_tail"]),
                         (900, 0, 0, ""))

    async def test_interject_preserves_watch_and_supports_keep_wait_and_replace(self):
        from hub import server
        # Active waiting watch
        self.store.add_watch(self.room, self.token, "test-worker", "gpt", True, "disabled", 6, 0, stall_after=900)

        # 1) Direct-mode status question preserves active watch & room status='waiting'
        direct_driver = Mock(send=AsyncMock(return_value=DriverResult("gpt", "sid1", "已跑到第 18 层，约剩 3 分钟。", 0)))
        orch = Orchestrator(self.store, drivers={"gpt": direct_driver, "claude": Mock(), "gemini": Mock()},
                            on_event=AsyncMock())
        res = await orch.run_room(
            topic="@gpt 实验好慢啊，现在情况怎么样了",
            room_id=self.room,
            run_mode="direct",
            interject_watch_token=self.token,
            verbose=False,
        )
        self.assertEqual(res["status"], "waiting")
        self.assertIn(self.token, direct_driver.send.call_args.args[0])
        self.assertEqual(self.store.get_watch(self.room)["phase"], "waiting")

        # 2) Auto-mode interjection where agent returns action="idle" keeps the existing watch alive
        auto_idle = Mock(send=AsyncMock(return_value=DriverResult(
            "gpt", "sid1", '进度正常。\n[STEP] {"action":"idle","finding":"已核对进度，等待原任务退出"}', 0,
        )))
        orch2 = Orchestrator(self.store, drivers={"gpt": auto_idle, "claude": Mock(), "gemini": Mock()},
                             on_event=AsyncMock())
        res2 = await orch2.run_room(
            topic="@gpt 再看一眼进度",
            room_id=self.room,
            run_mode="auto",
            interject_watch_token=self.token,
            verbose=False,
        )
        self.assertEqual(res2["status"], "waiting")
        self.assertIn("Current Harnest monitor status: ACTIVE", auto_idle.send.call_args.args[0])
        self.assertEqual(self.store.get_watch(self.room)["token"], self.token)

        # 3) Auto-mode interjection with [KEEP_WAIT token stall=25] updates threshold cleanly
        auto_keep = Mock(send=AsyncMock(return_value=DriverResult(
            "gpt", "sid1", f"继续等并放宽静默阈值。\n[KEEP_WAIT {self.token} stall=25]", 0,
        )))
        orch3 = Orchestrator(self.store, drivers={"gpt": auto_keep, "claude": Mock(), "gemini": Mock()},
                             on_event=AsyncMock())
        res3 = await orch3.run_room(
            topic="@gpt 放宽静默告警",
            room_id=self.room,
            run_mode="auto",
            interject_watch_token=self.token,
            verbose=False,
        )
        self.assertEqual(res3["status"], "waiting")
        self.assertEqual(self.store.get_watch(self.room)["stall_after"], 1500)

        # 4) Auto-mode interjection launching a new experiment replaces the old watch atomically
        new_sub = Mock(send=AsyncMock(return_value=DriverResult("gpt", "sid1", "已终止旧实验并提交新版", 0)))
        orch4 = Orchestrator(self.store, drivers={"gpt": new_sub, "claude": Mock(), "gemini": Mock()},
                             on_event=AsyncMock())
        with patch("hub.orchestrator.submission", return_value=("test-worker", False)):
            res4 = await orch4.run_room(
                topic="@gpt 换新版重跑",
                room_id=self.room,
                run_mode="auto",
                interject_watch_token=self.token,
                verbose=False,
            )
        self.assertEqual(res4["status"], "waiting")
        self.assertNotEqual(self.store.get_watch(self.room)["token"], self.token)

        # 5) Manual cancel posts an explicit system notice and API rejects empty continue while waiting
        new_job = self.store.get_watch(self.room)
        with patch.object(server, "store", self.store), patch.object(server, "runner", server.RoomRunner()), \
                patch.object(server.ws_manager, "broadcast", AsyncMock()):
            with self.assertRaises(server.HTTPException) as ctx:
                await server.api_continue_room(self.room, server.ContinueRoomReq(message="", run_mode="auto"))
            self.assertEqual(ctx.exception.status_code, 409)
            await server.watch_control(self.room, new_job["token"], "cancel")
        self.assertIsNone(self.store.get_watch(self.room))
        self.assertIn("已手动取消后台任务", self.store.list_messages(self.room)[-1]["content"])

    async def test_reattach_existing_harnest_job_via_wait_tag(self):
        from hub.launch_job import launch
        old_token = "a" * 32
        with patch("pathlib.Path.home", return_value=self.root), patch("hub.watch.Path.home", return_value=self.root), \
                patch("subprocess.run"):
            launch("test-worker", old_token, "echo running", stall_after=1200, expected_after=3600, label="round92")
            reattach_driver = Mock(send=AsyncMock(return_value=DriverResult(
                "gpt", "sid1", f"重新接管旧任务监控。\n[WAIT test-worker {old_token}]", 0,
            )))
            orch = Orchestrator(self.store, drivers={"gpt": reattach_driver, "claude": Mock(), "gemini": Mock()},
                                on_event=AsyncMock())
            res = await orch.run_room(topic="@gpt 接管旧实验", room_id=self.room, verbose=False)
        self.assertEqual(res["status"], "waiting")
        self.assertIn("Current Harnest monitor status: NONE", reattach_driver.send.call_args.args[0])
        job = self.store.get_watch(self.room)
        self.assertEqual((job["token"], job["host"], job["stall_after"], job["expected_after"], job["label"]),
                         (old_token, "test-worker", 1200, 3600, "round92"))

        # Fabricated/unverified existing token must still be rejected
        self.store.change_watch(job, "cancel", "")
        bad_driver = Mock(send=AsyncMock(return_value=DriverResult(
            "gpt", "sid1", f"伪造接管。\n[WAIT test-worker {'b' * 32}]", 0,
        )))
        orch_bad = Orchestrator(self.store, drivers={"gpt": bad_driver, "claude": Mock(), "gemini": Mock()},
                                on_event=AsyncMock())
        with patch("hub.watch.Path.home", return_value=self.root):
            res_bad = await orch_bad.run_room(topic="@gpt 接管", room_id=self.room, verbose=False)
        self.assertEqual(res_bad["status"], "paused")
        self.assertIsNone(self.store.get_watch(self.room))
