"""修订评测集的结构守门：数据集字段/枚举合法、夹具可解析为 TripPlan、打分逻辑正确。

全部离线，不调 LLM——保证评测集本身的演进（加用例、改预期）受离线套件保护。
"""

from __future__ import annotations

import json
import unittest

from app.models.patch import PatchOperationType
from evaluation.revision_eval import DEFAULT_DATASET, grade_case, load_fixture

REQUIRED_FIELDS = {"id", "category", "instruction", "expected_route"}
VALID_CATEGORIES = {"direct", "contextual", "ambiguous", "regenerate_target", "anti_escalation", "out_of_scope"}


def _load_cases() -> list[dict]:
    return [json.loads(line) for line in DEFAULT_DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]


class RevisionEvalDatasetTests(unittest.TestCase):
    def test_dataset_schema_and_enums(self):
        cases = _load_cases()
        self.assertGreaterEqual(len(cases), 25, f"评测用例过少：{len(cases)}，无法支撑改动前后对比")
        ids = [case["id"] for case in cases]
        self.assertEqual(len(ids), len(set(ids)), "用例 id 重复")
        for case in cases:
            missing = REQUIRED_FIELDS - set(case)
            self.assertFalse(missing, f"{case.get('id')} 缺字段: {missing}")
            self.assertIn(case["category"], VALID_CATEGORIES, f"{case['id']} 非法 category")
            self.assertIn(
                case["expected_route"], {"ops", "clarify", "out_of_scope", "regenerate", "composite"},
                f"{case['id']} 非法 expected_route",
            )
            for field in ("expected_ops", "expected_ops_any", "forbid_ops"):
                for op in case.get(field) or []:
                    self.assertIn(op, PatchOperationType.__args__, f"{case['id']} 非法 op: {op}")
            # contextual 用例必须自带摘要上下文与降级预期
            if case["category"] == "contextual":
                self.assertTrue(case.get("summary_context"), f"{case['id']} contextual 用例缺少 summary_context")
                self.assertTrue(case.get("degraded_route"), f"{case['id']} contextual 用例缺少 degraded_route")

    def test_category_coverage(self):
        """六类用例都要有覆盖——缺类 = 词表演进的盲区。"""
        categories = {case["category"] for case in _load_cases()}
        self.assertEqual(categories, VALID_CATEGORIES, f"缺少类别: {VALID_CATEGORIES - categories}")

    def test_fixture_plan_loads_with_stable_ids(self):
        plan = load_fixture((DEFAULT_DATASET.parent / "revision_fixture.json"))
        self.assertEqual(len(plan.days), 2)
        for day in plan.days:
            self.assertGreaterEqual(len(day.attractions), 2)
            for attraction in day.attractions:
                self.assertTrue(attraction.stable_id, f"{day.day_index}天 {attraction.name} 缺 stable_id")

    def test_grade_case_route_and_ops(self):
        case = {"id": "t", "category": "direct", "instruction": "x",
                "expected_route": "ops", "expected_ops": ["remove_place"]}
        outcome = {"route": "ops", "ops": ["remove_place", "change_pace"]}
        self.assertTrue(grade_case(case, outcome)["passed"])

        wrong_route = grade_case(case, {"route": "clarify", "ops": []})
        self.assertFalse(wrong_route["passed"])
        self.assertFalse(wrong_route["checks"]["route"])

        missing_op = grade_case(case, {"route": "ops", "ops": ["change_pace"]})
        self.assertFalse(missing_op["passed"])

    def test_grade_case_forbid_and_any(self):
        case = {"id": "t2", "category": "anti_escalation", "instruction": "x",
                "expected_route": "ops", "expected_ops_any": ["move_place", "reorder_day"],
                "forbid_routes": ["regenerate"]}
        self.assertTrue(grade_case(case, {"route": "ops", "ops": ["move_place"]})["passed"])
        # 该走 op 却被升级为 regenerate：expected_ops_any 通过但 forbid_routes 拦截
        escalated = grade_case(case, {"route": "regenerate", "ops": []})
        self.assertFalse(escalated["passed"])
        self.assertFalse(escalated["checks"]["forbid_routes"])

    def test_grade_case_degraded_route(self):
        """--no-summary 模式下，contextual 用例按 degraded_route 判定。"""
        case = {"id": "t3", "category": "contextual", "instruction": "还是太赶了",
                "summary_context": "用户偏好慢节奏", "expected_route": "ops", "degraded_route": "clarify"}
        self.assertTrue(grade_case(case, {"route": "ops", "ops": []}, no_summary=False)["passed"])
        self.assertFalse(grade_case(case, {"route": "ops", "ops": []}, no_summary=True)["passed"])
        self.assertTrue(grade_case(case, {"route": "clarify", "ops": []}, no_summary=True)["passed"])
