import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from hub.db import Store
from hub.drivers import DriverResult
from hub.orchestrator import Orchestrator
from hub.progress import decide


def reply(finding, task="", target="gpt", evidence="", action="advance"):
    return "讨论 @gemini\n[STEP] " + json.dumps(dict(
        finding=finding, next=task, to=target, evidence=evidence, action=action), ensure_ascii=False)


class ProgressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = Store(self.root / "test.db")
        self.room = self.store.create_room("Lab", "discuss", "topic", str(self.root))["id"]
        self.calls = []
        self.responses = []
        def driver(agent):
            async def send(prompt, **kwargs):
                self.calls.append((agent, prompt))
                item = self.responses.pop(0)
                if isinstance(item, tuple):
                    result, meta = item
                else:
                    result, meta = item, {}
                return DriverResult(agent, "thread", result, 0, dict(meta))
            return Mock(send=AsyncMock(side_effect=send))
        self.orch = Orchestrator(self.store, drivers={a: driver(a) for a in ("claude", "gpt", "gemini")},
                                 on_event=AsyncMock())

    async def auto(self, *responses, topic="@gpt verify", limit=10):
        self.responses = list(responses)
        result = await self.orch.run_room(room_id=self.room, topic=topic, run_mode="auto",
                                          max_turns=limit, allow_edits=False, verbose=False)
        self.assertFalse(self.responses)
        self.assertTrue(all("[STEP]" not in m["content"] for m in self.store.list_messages(self.room)))
        return result["status"]

    async def test_real_debate_and_worklog(self):
        status = await self.auto(reply("推导要求可逆", "找一个反例", "claude"),
                                 reply("零矩阵不可逆", "修订推导"),
                                 reply("引入正则项", "核对边界", "claude"),
                                 reply("正则项满足条件", action="done"))
        self.assertEqual(status, "done")
        self.assertEqual([a for a, _ in self.calls], ["gpt", "claude", "gpt", "claude"])
        self.assertIn("Assigned next action", self.calls[1][1])
        log = (self.root / ".collab" / self.room / "WORKLOG.md").read_text()
        self.assertIn("零矩阵不可逆", log)
        self.assertIn("修订推导", log)

    async def test_repeated_result_and_action(self):
        same = reply("基线没有变化", "复查 A 的基线", "claude", "metrics.csv")
        self.assertEqual(await self.auto(same, reply("协议未变化", "核对 A 的定义"), same), "stalled")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(await self.auto(same, topic=""), "stalled")
        self.assertEqual(await self.auto(same, reply("复核完成", action="done"), topic="@gpt new"), "done")

    async def test_self_continuation_and_metric_change(self):
        self.assertEqual(await self.auto(reply("误差下降", "验证下一组", evidence="1.05"),
                                         reply("误差下降", "验证下一组", evidence="1.04"),
                                         reply("等待数据授权", action="blocked")), "blocked")
        self.assertEqual(len(self.calls), 3)

    async def test_no_implicit_dispatch_or_extra_model(self):
        self.assertEqual(await self.auto("我同意 @claude 的建议。"), "idle")
        self.assertEqual(await self.auto("无有效安排\n[STEP] {bad}"), "idle")
        self.assertEqual(await self.auto(reply("无进展", "复查同一份日志")), "stalled")
        self.assertEqual(await self.auto(reply("存在偏差", "继续讨论")), "idle")
        self.assertEqual(len(self.calls), 4)

    async def test_fuse_and_standby(self):
        self.assertEqual(await self.auto(reply("新假设", "验证误差"), limit=1), "paused")
        self.assertIn("安全上限", self.store.list_messages(self.room)[-1]["content"])
        self.store.patch_room_config(self.room, "claude", standby=True)
        self.assertEqual(await self.auto(reply("新假设", "查证误差", "claude")), "blocked")

    def test_quoted_control_inert(self):
        original = "```\n" + reply("结论", "采取行动") + "\n```"
        text, step = decide(original, [], [], {"gpt"})
        self.assertEqual(text, original)
        self.assertEqual(step["action"], "idle")

    async def test_user_queue_takes_precedence(self):
        self.assertEqual(await self.auto(reply("一个假设", "继续核对", "gpt"),
                                         reply("已知结论已足够", action="done"),
                                         topic="@gpt @claude review"), "done")
        self.assertEqual([a for a, _ in self.calls], ["gpt", "claude"])

    async def test_distinct_proposals_preserve_existing_file(self):
        path = self.root / ".collab" / self.room / "WORKLOG.md"
        path.parent.mkdir(parents=True)
        path.write_text("notes")
        status = await self.auto(reply("证据相同", "核对时间同步"),
                                 reply("证据相同", "调整阈值"),
                                 reply("证据相同", "执行消融"),
                                 reply("完成验证", action="done"))
        self.assertEqual(status, "done")
        self.assertEqual(path.read_text(), "notes")
        self.assertIn("执行消融", (path.parent / "WORKLOG.generated.md").read_text())

    async def test_legacy_and_direct_human_goal_and_bare_nudge(self):
        # Simulate a legacy/direct-mode room whose topic is stale and latest directive lacks meta.goal.
        self.store.add_message(self.room, sender="human", content="旧的一轮三方对齐", meta={})
        self.store.add_message(self.room, sender="human", content="@gemini 制定接下来的短期分工并攻坚核心算法", meta={})
        self.store.add_message(self.room, sender="human", content="@gpt", meta={})
        status = await self.auto(reply("已核对现状", action="done"), topic="")
        self.assertEqual(status, "done")
        self.assertIn('"goal": "@gemini 制定接下来的短期分工并攻坚核心算法"', self.calls[0][1])
        log = (self.root / ".collab" / self.room / "WORKLOG.md").read_text()
        self.assertIn("## 目标\n\n@gemini 制定接下来的短期分工并攻坚核心算法", log)

    async def test_unilateral_action_done_triggers_independent_review(self):
        # Reproduces 3dvLoop Turn 66: GPT runs commands & addresses @claude @gemini then emits done.
        gpt_reply = (
            "@claude @gemini K=4 分段误差降 74%，推翻纯全局假设。\n"
            '[STEP] {"action":"done","finding":"完成前提核验","evidence":"round61/local.csv"}'
        )
        gemini_review = (
            "确认假设修正，等待人工授权 Stage 2。\n"
            '[STEP] {"action":"blocked","finding":"需人工授权是否启动 Stage 2 AT-Loop MVP","evidence":"round61/local.csv"}'
        )
        status = await self.auto((gpt_reply, {"had_actions": True}), gemini_review, topic="@gpt 核验前提")
        self.assertEqual(status, "blocked")
        # Subscription peer gemini is preferred ahead of on-demand claude when both are addressed.
        self.assertEqual([a for a, _ in self.calls], ["gpt", "gemini"])
        self.assertIn("Independent review", self.calls[1][1])

    async def test_manual_resume_after_done_filters_stop_banner_and_avoids_death_spiral(self):
        # First close cleanly as done
        self.assertEqual(await self.auto(reply("初版对齐", action="done"), topic="@gpt 制定短期分工"), "done")
        self.calls.clear()
        # User manually clicks Continue (empty topic) after premature done:
        # 1) stop_reason banner must not leak into delta_msgs
        # 2) prompt carries manual resume notice
        # 3) if opener still tries to re-close as done, peer reviews once instead of immediate shutdown
        status = await self.auto(
            reply("仍认为已对齐", action="done"),
            reply("仍有缺口，已补充验收", action="goal_done", evidence="metrics.csv"),
            topic="",
        )
        self.assertEqual(status, "done")
        self.assertEqual([a for a, _ in self.calls], ["gpt", "gemini"])
        self.assertNotIn("成员确认目标已完成，已归档工作记录", self.calls[0][1])
        self.assertIn("Manual resume", self.calls[0][1])
        self.assertIn("独立复核", self.store.list_messages(self.room)[-1]["content"])

    async def test_step_done_and_solo_room_and_alias_normalization(self):
        # step_done without next hands off once and never closes as done if reviewer also returns step_done
        partial = '[STEP]{"action":"step_done","finding":"我的步骤已完成","evidence":"log.txt"}'
        self.assertEqual(await self.auto(partial, partial, topic="@gpt 推进核心算法"), "idle")
        self.assertEqual([a for a, _ in self.calls], ["gpt", "gemini"])
        self.calls.clear()

        # Alias & @-prefix normalization plus compact [STEP]{...} without space
        compact_step = '推进中\n[STEP]{"action":"advance","finding":"需要复核","evidence":"a.csv","to":"@Gemini","next":"核对深度"}'
        self.assertEqual(await self.auto(compact_step, reply("核对完毕", action="done"), topic="@gpt 验证深度"), "done")
        self.assertEqual([a for a, _ in self.calls], ["gpt", "gemini"])
        self.calls.clear()

        # Solo room (no other peer available) can still close cleanly as done even with had_actions=True
        self.store.patch_room_config(self.room, "gemini", standby=True)
        self.assertEqual(
            await self.auto((reply("单人完成验证", action="goal_done", evidence="out.csv"), {"had_actions": True}),
                            topic="@gpt 单人验证"),
            "done",
        )
        self.assertEqual([a for a, _ in self.calls], ["gpt"])

    async def test_resume_restores_pending_advance_task(self):
        # Stop at fuse right after GPT hands off to Gemini
        self.assertEqual(await self.auto(reply("找到新方向", "核对 128 帧深度", "gemini"), limit=1), "paused")
        self.calls.clear()
        self.responses = [reply("深度复核完成", action="done")]
        res = await self.orch.run_room(
            room_id=self.room, topic="", run_mode="auto", first_speaker="gemini",
            max_turns=4, allow_edits=False, verbose=False,
        )
        self.assertEqual(res["status"], "done")
        self.assertIn('Assigned next action: "核对 128 帧深度"', self.calls[0][1])

    async def test_fresh_session_mid_room_receives_hydration_and_worklog_pointer(self):
        # Advance room past turn 0 so base_turns > 0
        self.store.update_room(self.room, turn_count=5)
        self.responses = [reply("已重新建立上下文并完成评审", action="done")]
        res = await self.orch.run_room(
            room_id=self.room,
            topic="@claude 复核最新实验",
            run_mode="auto",
            allow_edits=False,
            hydration_blocks={"claude": "### Workspace Executive Brief\nAGENTS_SUMMARY"},
            verbose=False,
        )
        self.assertEqual(res["status"], "done")
        prompt = self.calls[0][1]
        self.assertIn("AGENTS_SUMMARY", prompt)
        self.assertIn(f".collab/{self.room}/WORKLOG.md", prompt)

    def test_pipe_key_value_step_fallback(self):
        msg = (
            "完整评审正文。\n\n"
            "[STEP] action=advance | finding=手设偏置净收益为负 | evidence=paired.csv | to=gpt | next=先做 0-GPU 局部测量独立性检验"
        )
        text, step = decide(msg, [], [], {"gpt", "gemini", "claude"})
        self.assertEqual(text, "完整评审正文。")
        self.assertEqual(step["action"], "advance")
        self.assertEqual(step["to"], "gpt")
        self.assertEqual(step["finding"], "手设偏置净收益为负")
        self.assertEqual(step["next"], "先做 0-GPU 局部测量独立性检验")

    def test_ambiguous_control_fields_cannot_schedule_or_finish(self):
        for payload in (
            'action=advance | finding=结果不明 | to=gpt | next=核对数据 | ACTION=done',
            'action=advance | finding=结果不明 | to=gpt | next=核对数据 | to=claude',
            '{"action":"advance","finding":"结果不明","action":"done"}',
        ):
            for tags in ([], ["DONE"]):
                with self.subTest(payload=payload, tags=tags):
                    text, step = decide("正文\n[STEP] " + payload, tags, [], {"gpt", "claude"})
                    self.assertEqual(text, "正文")
                    self.assertEqual(step["action"], "idle")
                    self.assertNotIn("to", step)

    def test_pipe_values_keep_pipes_and_equals(self):
        msg = '正文\n[STEP] action=advance | finding="A | B" | to=gpt | next=核对 x=42 | sort'
        _, step = decide(msg, [], [], {"gpt"})
        self.assertEqual(step["finding"], "A | B")
        self.assertEqual(step["next"], "核对 x=42 | sort")
        self.assertEqual(step["action"], "advance")
