"""金样等价性测试：Harness ContextBuilder 的组装输出必须与迁移前逐字节一致。

金样由 scripts/capture_golden_prompts.py 从迁移前实现生成（tests/golden_prompts.json）。
有意变更提示词时：改模板 → 重跑 capture → 金样 diff 写进 commit 并注明原因。
"""
import json
import unittest
from pathlib import Path

from app.harness.context import ContextBuilder
from tests.golden_fixtures import (
    GOLDEN_ATTRACTIONS_CONTEXT, GOLDEN_EXAMPLE, GOLDEN_HOTELS_CONTEXT,
    GOLDEN_INSTRUCTION, GOLDEN_PAYLOAD, GOLDEN_SUMMARY,
    golden_capacity, golden_capacities, golden_plan, golden_request,
)

GOLDENS = json.loads(
    (Path(__file__).resolve().parent / "golden_prompts.json").read_text(encoding="utf-8"))
BUILDER = ContextBuilder()


class GoldenEquivalenceTests(unittest.TestCase):
    """每个组装点：Harness 输出 == 迁移前金样。"""

    def test_day_regenerate_with_summary(self):
        prompt = BUILDER.build_day_regenerate(
            golden_request(), golden_plan(), 0, golden_capacity(), GOLDEN_INSTRUCTION,
            conversation_context=GOLDEN_SUMMARY,
            keep_stable_ids=["d0-a1"], pace_hint="relaxed")
        self.assertEqual(prompt, GOLDENS["day_regenerate_with_summary"])

    def test_day_regenerate_plain(self):
        prompt = BUILDER.build_day_regenerate(
            golden_request(), golden_plan(), 0, golden_capacity(), GOLDEN_INSTRUCTION)
        self.assertEqual(prompt, GOLDENS["day_regenerate_plain"])

    def test_day_skeleton(self):
        prompt = BUILDER.build_skeleton(
            golden_request(), golden_capacities(),
            GOLDEN_ATTRACTIONS_CONTEXT, GOLDEN_HOTELS_CONTEXT)
        self.assertEqual(prompt, GOLDENS["day_skeleton"])

    def test_revision_parse_with_summary(self):
        prompt = BUILDER.build_revision_parse(
            golden_plan(), GOLDEN_INSTRUCTION, 1, GOLDEN_SUMMARY)
        self.assertEqual(prompt, GOLDENS["revision_parse_with_summary"])

    def test_revision_parse_plain(self):
        prompt = BUILDER.build_revision_parse(golden_plan(), GOLDEN_INSTRUCTION, 1, "")
        self.assertEqual(prompt, GOLDENS["revision_parse_plain"])

    def test_repair_instruction(self):
        self.assertEqual(BUILDER.build_repair_instruction(), GOLDENS["repair_instruction"])

    def test_planner_messages_with_example(self):
        messages = BUILDER.build_planner_messages("你是编排助手", GOLDEN_PAYLOAD, GOLDEN_EXAMPLE)
        self.assertEqual(messages, GOLDENS["planner_messages_with_example"])

    def test_planner_messages_plain(self):
        messages = BUILDER.build_planner_messages("你是编排助手", GOLDEN_PAYLOAD)
        self.assertEqual(messages, GOLDENS["planner_messages_plain"])


class MemoryDistillGoldenTests(unittest.TestCase):
    """4b 蒸馏 prompt 金样：显式偏好块与资料块渲染逐字节一致。"""

    def test_with_explicit_prefs(self):
        messages = BUILDER.build_memory_distill_messages(
            {"city": "威海", "user_stated": "想看海和吃海鲜"}, ["不吃辣", "节奏适中"], "semantic")
        self.assertEqual(messages, GOLDENS["memory_distill_with_explicit"])

    def test_plain(self):
        messages = BUILDER.build_memory_distill_messages({"city": "威海"}, [], "episodic")
        self.assertEqual(messages, GOLDENS["memory_distill_plain"])


class SummaryIronRuleTests(unittest.TestCase):
    """摘要注入铁律：背景只消解指代，不得扩大修改范围。"""

    def test_summary_block_contains_iron_rule(self):
        prompt = BUILDER.build_revision_parse(golden_plan(), GOLDEN_INSTRUCTION, 1, GOLDEN_SUMMARY)
        self.assertIn("会话背景（仅供消解指代", prompt)
        self.assertIn("一律以修改要求为准", prompt)
        self.assertIn("不得据此增加、删除或变更修改操作", prompt)

    def test_summary_truncated_to_3000(self):
        prompt = BUILDER.build_revision_parse(
            golden_plan(), GOLDEN_INSTRUCTION, 1, "背" * 5000)
        self.assertIn("背" * 3000, prompt)
        self.assertNotIn("背" * 3001, prompt)

    def test_empty_summary_no_block(self):
        prompt = BUILDER.build_revision_parse(golden_plan(), GOLDEN_INSTRUCTION, 1, "   ")
        self.assertNotIn("会话背景", prompt)


if __name__ == "__main__":
    unittest.main()
