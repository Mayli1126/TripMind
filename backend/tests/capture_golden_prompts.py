"""金样生成脚本：用当前实现对静态 fixtures 跑一遍五个组装点，落盘 golden_prompts.json。

用法（提示词有意变更后重新生成）：
    cd backend && ./venv/Scripts/python.exe tests/capture_golden_prompts.py
生成后 diff golden_prompts.json，变更原因写进 commit message。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.graphs.revision_graph import _build_revision_parse_prompt
from app.services.day_pipeline_service import build_day_regenerate_prompt, build_skeleton_prompt
from app.services.planner_arrangement_service import build_planner_messages, build_repair_instruction
from tests.golden_fixtures import (
    GOLDEN_ATTRACTIONS_CONTEXT, GOLDEN_EXAMPLE, GOLDEN_HOTELS_CONTEXT,
    GOLDEN_INSTRUCTION, GOLDEN_PAYLOAD, GOLDEN_SUMMARY,
    golden_capacity, golden_capacities, golden_plan, golden_request,
)


def main():
    plan = golden_plan()
    request = golden_request()
    goldens = {
        # C 单日重排：带摘要+保留标记 / 不带摘要 两个分支
        "day_regenerate_with_summary": build_day_regenerate_prompt(
            request, plan, 0, golden_capacity(), GOLDEN_INSTRUCTION,
            conversation_context=GOLDEN_SUMMARY,
            keep_stable_ids=["d0-a1"], pace_hint="relaxed"),
        "day_regenerate_plain": build_day_regenerate_prompt(
            request, plan, 0, golden_capacity(), GOLDEN_INSTRUCTION),
        # D 单日骨架
        "day_skeleton": build_skeleton_prompt(
            request, golden_capacities(), GOLDEN_ATTRACTIONS_CONTEXT, GOLDEN_HOTELS_CONTEXT),
        # B 修订解析：带摘要 / 不带摘要
        "revision_parse_with_summary": _build_revision_parse_prompt(
            plan, GOLDEN_INSTRUCTION, 1, GOLDEN_SUMMARY),
        "revision_parse_plain": _build_revision_parse_prompt(plan, GOLDEN_INSTRUCTION, 1, ""),
        # E 修复轮指令
        "repair_instruction": build_repair_instruction(),
        # A 结构化规划 messages：带示例 / 不带示例
        "planner_messages_with_example": build_planner_messages(
            "你是编排助手", GOLDEN_PAYLOAD, GOLDEN_EXAMPLE),
        "planner_messages_plain": build_planner_messages("你是编排助手", GOLDEN_PAYLOAD),
    }
    # 4b 记忆蒸馏 messages
    from app.harness.context import build_memory_distill_messages
    goldens["memory_distill_with_explicit"] = build_memory_distill_messages(
        {"city": "威海", "user_stated": "想看海和吃海鲜"}, ["不吃辣", "节奏适中"], "semantic")
    goldens["memory_distill_plain"] = build_memory_distill_messages(
        {"city": "威海"}, [], "episodic")

    out = Path(__file__).resolve().parents[1] / "tests" / "golden_prompts.json"
    out.write_text(json.dumps(goldens, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"captured {len(goldens)} goldens -> {out}")
    for key, value in goldens.items():
        print(f"  {key}: {len(value) if isinstance(value, str) else len(json.dumps(value, ensure_ascii=False))} chars")


if __name__ == "__main__":
    main()
