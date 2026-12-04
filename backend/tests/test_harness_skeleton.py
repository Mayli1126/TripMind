"""Agent Harness 骨架（阶段一）单元测试。

验收口径：五件套为薄门面，行为零变化；预算计数与原 SimpleAgent 默认一致。
"""
import unittest
from unittest.mock import Mock

from app.harness import (
    BudgetController, BudgetExceeded, BudgetPolicy,
    ContextBuilder, RecoveryPolicy, RecoveryAction,
    ToolDispatcher, ActVerifier, Verdict,
)
from app.harness.protocol import ToolCallRecord


class BudgetControllerTests(unittest.TestCase):
    def test_counts_iterations_and_calls(self):
        budget = BudgetController(BudgetPolicy(max_iterations=3, max_tool_calls=12))
        budget.begin_iteration()
        budget.charge(ToolCallRecord(tool="maps_weather"))
        self.assertEqual(budget.state.used_iterations, 1)
        self.assertEqual(budget.state.used_tool_calls, 1)
        self.assertIsNone(budget.exhausted_reason)

    def test_iteration_limit_raises_and_records(self):
        budget = BudgetController(BudgetPolicy(max_iterations=2, max_tool_calls=None))
        budget.begin_iteration()
        budget.begin_iteration()
        with self.assertRaises(BudgetExceeded) as ctx:
            budget.begin_iteration()
        self.assertIn("2", str(ctx.exception))
        # 触顶记录已留痕
        self.assertEqual(len(budget.state.records), 1)
        self.assertEqual(budget.state.records[0].tool, "__budget__")

    def test_tool_call_limit(self):
        budget = BudgetController(BudgetPolicy(max_iterations=None, max_tool_calls=2))
        budget.charge(ToolCallRecord(tool="a"))
        budget.charge(ToolCallRecord(tool="b"))
        self.assertEqual(budget.exhausted_reason, "tool_calls=2/2")
        with self.assertRaises(BudgetExceeded):
            budget.charge(ToolCallRecord(tool="c"))


class ToolDispatcherTests(unittest.TestCase):
    def test_delegates_to_agent_and_charges_budget(self):
        from app.harness.protocol import ToolCallRecord
        agent = Mock()
        agent.run.return_value = "ok"
        dispatcher = ToolDispatcher(agent, BudgetController())
        result = dispatcher.run("查询威海天气")
        self.assertEqual(result, "ok")
        agent.run.assert_called_once()
        # 未显式传 max_tool_iterations 时取预算策略默认（3）
        self.assertEqual(agent.run.call_args.kwargs["max_tool_iterations"], 3)

    def test_explicit_iterations_not_overridden(self):
        agent = Mock()
        agent.run.return_value = "ok"
        dispatcher = ToolDispatcher(agent, BudgetController())
        dispatcher.run("x", max_tool_iterations=7)
        self.assertEqual(agent.run.call_args.kwargs["max_tool_iterations"], 7)

    def test_list_tools_delegates(self):
        agent = Mock()
        agent.list_tools.return_value = ["maps_weather", "maps_text_search"]
        dispatcher = ToolDispatcher(agent, BudgetController())
        self.assertEqual(dispatcher.list_tools(), ["maps_weather", "maps_text_search"])


class ContextBuilderTests(unittest.TestCase):
    def test_describe_known_tasks(self):
        builder = ContextBuilder()
        ctx = builder.describe("revision_parse", payload_keys=("plan_skeleton", "instruction"),
                               summary="用户之前要求海鲜优先", preferences_count=2)
        self.assertEqual(ctx.task, "revision_parse")
        self.assertEqual(ctx.template, "revision_parse")
        self.assertEqual(ctx.summary_chars, len("用户之前要求海鲜优先"))
        self.assertEqual(ctx.preferences_count, 2)

    def test_unknown_task_rejected(self):
        with self.assertRaises(ValueError):
            ContextBuilder().describe("nonexistent")


class RecoveryPolicyTests(unittest.TestCase):
    def test_default_chain_order(self):
        chain = RecoveryPolicy().chain_for("any")
        self.assertEqual([s.action for s in chain],
                         [RecoveryAction.REPAIR, RecoveryAction.ROLLBACK,
                          RecoveryAction.CLARIFY, RecoveryAction.DEGRADE,
                          RecoveryAction.ABORT])
        # 降级必须标记用户可见（可信原则：降级不悄悄发生）
        degrade = [s for s in chain if s.action is RecoveryAction.DEGRADE][0]
        self.assertTrue(degrade.user_visible)


class ActVerifierTests(unittest.TestCase):
    def test_delegates_to_quality_service(self):
        quality = Mock()
        quality.finalize.return_value = "plan"
        verifier = ActVerifier(quality)
        self.assertEqual(verifier.finalize_plan("p", "r"), "plan")
        quality.finalize.assert_called_once_with("p", "r")

    def test_verdict_from_warnings(self):
        verdict = ActVerifier(Mock()).verdict_from_warnings(["安排偏紧", "交通占比高"])
        self.assertTrue(verdict.passed)
        self.assertEqual(verdict.warnings, ["安排偏紧", "交通占比高"])


if __name__ == "__main__":
    unittest.main()
