"""三级梯子专项测试：扩词表 op 的确定性应用、change_budget 请求层生效、
regenerate_days 逃生舱的路由 / 节点 / finalize 接线与 stable_id 复用。全部离线。"""

from __future__ import annotations

import json
import unittest
from unittest import mock

from app.graphs import revision_graph as graph
from app.models.patch import PlanPatch, PatchOperation, PatchOperationType
from app.services.day_pipeline_service import DayCapacity, DaySkeleton, DayPipelineError
from app.services.patch_service import apply_plan_patch, ensure_stable_ids
from tests.test_revision_graph import _plan, _request, _attraction


class SwapDaysTests(unittest.TestCase):
    def setUp(self):
        self.plan = _plan()
        self.day0_names = [a.name for a in self.plan.days[0].attractions]
        self.day1_names = [a.name for a in self.plan.days[1].attractions]

    def test_swap_days_contents_excluding_date_slots(self):
        patch = PlanPatch(base_version=1, operations=[
            PatchOperation(op="swap_days", day_index=0, swap_with_day_index=1, reason="对调"),
        ], affected_day_indexes=[0, 1], explanation="对调两天")
        new_plan, issues = apply_plan_patch(self.plan, patch)
        self.assertFalse([i for i in issues if i.severity == "error"])
        self.assertEqual([a.name for a in new_plan.days[0].attractions], self.day1_names)
        self.assertEqual([a.name for a in new_plan.days[1].attractions], self.day0_names)
        # 日期槽位固定：第1天还是原日期
        self.assertEqual(new_plan.days[0].date, self.plan.days[0].date)
        self.assertEqual(new_plan.days[0].day_index, 0)

    def test_swap_days_same_day_rejected(self):
        patch = PlanPatch(base_version=1, operations=[
            PatchOperation(op="swap_days", day_index=0, swap_with_day_index=0),
        ], affected_day_indexes=[0], explanation="x")
        _, issues = apply_plan_patch(self.plan, patch)
        self.assertTrue(any(i.severity == "error" for i in issues))

    def test_swap_days_out_of_range_rejected(self):
        patch = PlanPatch(base_version=1, operations=[
            PatchOperation(op="swap_days", day_index=0, swap_with_day_index=5),
        ], affected_day_indexes=[0, 5], explanation="x")
        _, issues = apply_plan_patch(self.plan, patch)
        self.assertTrue(any(i.severity == "error" for i in issues))


class ChangeHotelTests(unittest.TestCase):
    def setUp(self):
        self.plan = _plan()
        self.plan.days[0].hotel = None

    def test_change_hotel_replaces_name_and_flags_model_named(self):
        patch = PlanPatch(base_version=1, operations=[
            PatchOperation(op="change_hotel", day_index=0, replacement_name="北京贵宾楼饭店"),
        ], affected_day_indexes=[0], explanation="换酒店")
        new_plan, issues = apply_plan_patch(self.plan, patch)
        self.assertFalse([i for i in issues if i.severity == "error"])
        hotel = new_plan.days[0].hotel
        self.assertIsNotNone(hotel)
        self.assertEqual(hotel.name, "北京贵宾楼饭店")
        self.assertEqual(hotel.source, "model_named")
        self.assertFalse(hotel.location)  # 未核实，不带坐标

    def test_change_hotel_requires_name(self):
        with self.assertRaises(ValueError):
            PatchOperation(op="change_hotel", day_index=0)


class ChangeBudgetTests(unittest.TestCase):
    def setUp(self):
        self.plan = _plan()
        self.request = _request()

    def _state(self, patch):
        return dict(plan=self.plan, request=self.request, plan_patch=patch,
                    base_version=1, revision_instruction="改预算")

    def test_change_budget_updates_request_not_plan(self):
        patch = PlanPatch(base_version=1, operations=[
            PatchOperation(op="change_budget", budget_amount=2000),
        ], affected_day_indexes=[], explanation="改预算")
        updates = graph.apply_patch_node(self._state(patch), {})
        self.assertIn("patched_plan", updates)
        self.assertEqual(updates["request"].budget_limit, 2000)
        # 原请求对象不被就地修改
        self.assertEqual(self.request.budget_limit, 5000)
        ops_in_diff = [c.op for c in updates["patched_plan"].revision_diff]
        self.assertIn("change_budget", ops_in_diff)

    def test_change_budget_requires_amount(self):
        with self.assertRaises(ValueError):
            PatchOperation(op="change_budget")

    def test_new_ops_in_type_enum(self):
        for op in ("change_hotel", "change_budget", "swap_days"):
            self.assertIn(op, PatchOperationType.__args__)


class RegenerateParseTests(unittest.TestCase):
    """解析层的 regenerate 分支：产出、上限、op 优先由提示词约束（评测集验证）。"""

    def setUp(self):
        self.plan = _plan()
        ensure_stable_ids(self.plan)

    def _node(self, raw):
        llm = mock.Mock()
        llm.invoke.return_value = raw
        with mock.patch.object(graph, "_get_patch_llm", return_value=llm):
            return graph.parse_patch_node(dict(
                plan=self.plan, revision_instruction="第二天整体换文艺路线", base_version=1), {})

    def test_regenerate_request_parsed(self):
        state = self._node(json.dumps({
            "regenerate_days": [1], "keep_stable_ids": ["d1-a1-xxxx"],
            "pace_hint": "relaxed", "explanation": "重排第二天",
        }))
        self.assertIsNone(state.get("plan_patch"))
        regen = state["regenerate_request"]
        self.assertEqual(regen["day_indexes"], [1])
        self.assertEqual(regen["keep_stable_ids"], ["d1-a1-xxxx"])
        self.assertEqual(regen["pace_hint"], "relaxed")

    def test_regenerate_over_cap_clarifies(self):
        state = self._node(json.dumps({
            "regenerate_days": [0, 1, 2, 3], "explanation": "x",
        }))
        self.assertTrue(state["patch_error"].startswith("clarify:"))

    def test_regenerate_empty_days_clarifies(self):
        state = self._node(json.dumps({"regenerate_days": [], "explanation": "x"}))
        self.assertTrue(state["patch_error"].startswith("clarify:"))


class RegenerateNodeTests(unittest.TestCase):
    """节点与图级接线：monkeypatch 单日重排实现，验证 diff、保留标记与 finalize 守卫。"""

    def setUp(self):
        self.plan = _plan()
        ensure_stable_ids(self.plan)
        self.request = _request()
        self.kept_id = self.plan.days[1].attractions[0].stable_id

    def _fake_regenerate(self, request, plan, day_index, instruction, context, keep_stable_ids, pace_hint):
        from tests.test_revision_graph import _attraction
        new_plan = plan.model_copy(deep=True)
        kept = plan.days[day_index].attractions[0].model_copy(deep=True)  # 名称与 stable_id 都保留
        fresh = _attraction("新开的美术馆")
        new_plan.days[day_index].attractions = [kept, fresh]
        ensure_stable_ids(new_plan)
        return new_plan

    def _run_node(self):
        state = dict(plan=self.plan, request=self.request,
                     regenerate_request={"day_indexes": [1], "keep_stable_ids": [self.kept_id],
                                         "pace_hint": "", "explanation": "重排第二天"},
                     revision_instruction="第二天整体换文艺路线", base_version=1)
        with mock.patch.object(graph, "_regenerate_single_day", side_effect=self._fake_regenerate):
            return graph.regenerate_days_node(state, {})

    def test_regenerate_node_produces_diff_and_plan(self):
        updates = self._run_node()
        self.assertIn("patched_plan", updates)
        new_plan = updates["patched_plan"]
        names = [a.name for a in new_plan.days[1].attractions]
        self.assertIn("新开的美术馆", names)
        # 保留景点的 stable_id 不变
        self.assertEqual(new_plan.days[1].attractions[0].stable_id, self.kept_id)
        diff = new_plan.revision_diff
        self.assertTrue(any(c.op == "regenerate_day" for c in diff))
        entry = next(c for c in diff if c.op == "regenerate_day")
        self.assertIn("保留", entry.detail)
        self.assertIn("新开的美术馆", entry.detail)

    def test_regenerate_node_failure_preserves_plan(self):
        state = dict(plan=self.plan, request=self.request,
                     regenerate_request={"day_indexes": [1], "keep_stable_ids": [],
                                         "pace_hint": "", "explanation": "x"},
                     revision_instruction="x", base_version=1)
        with mock.patch.object(graph, "_regenerate_single_day",
                               side_effect=DayPipelineError("地图物化失败")):
            updates = graph.regenerate_days_node(state, {})
        self.assertIn("result", updates)
        # 失败时显式清空 patched_plan：复合意图下路由边据此终止，不进 finalize
        self.assertIsNone(updates.get("patched_plan"))
        self.assertEqual(updates["result"].days[1].attractions[0].name,
                         self.plan.days[1].attractions[0].name)

    def test_full_graph_regenerate_route_reaches_finalize(self):
        """解析出 regenerate_request → 路由进 regenerate 节点 → finalize 守卫（patch=None）不崩。"""
        llm = mock.Mock()
        llm.invoke.return_value = json.dumps({
            "regenerate_days": [1], "keep_stable_ids": [self.kept_id],
            "explanation": "重排第二天",
        })
        with mock.patch.object(graph, "_get_patch_llm", return_value=llm), \
             mock.patch.object(graph, "_regenerate_single_day", side_effect=self._fake_regenerate), \
             mock.patch("app.services.road_route_service.RoadRouteResolver", return_value=None):
            result = graph.run_revision_graph(self.request, self.plan, "第二天整体换文艺路线")
        self.assertEqual(result.revision_status, "draft_ready")
        self.assertIn("新开的美术馆", [a.name for a in result.days[1].attractions])
        # 第一天不被波及
        self.assertEqual([a.name for a in result.days[0].attractions],
                         [a.name for a in self.plan.days[0].attractions])

    def test_day_regenerate_prompt_contains_keep_marks(self):
        from app.services.day_pipeline_service import build_day_capacities, build_day_regenerate_prompt
        capacity = build_day_capacities(self.request)[1]
        prompt = build_day_regenerate_prompt(
            self.request, self.plan, 1, capacity,
            "换文艺路线", conversation_context="之前聊过博物馆",
            keep_stable_ids=[self.kept_id], pace_hint="relaxed",
        )
        self.assertIn("【保留】", prompt)
        self.assertIn("换文艺路线", prompt)
        self.assertIn("之前聊过博物馆", prompt)
        self.assertIn(self.plan.days[1].attractions[0].name, prompt)


class CompositeIntentTests(unittest.TestCase):
    """复合意图：operations 与 regenerate_days 同发，先 op 后重排，diff 合并、失败原子回滚。"""

    _COMPOSITE_RAW = json.dumps({
        "base_version": 1,
        "operations": [{"op": "change_budget", "budget_amount": 2000, "reason": "压预算"}],
        "affected_day_indexes": [],
        "regenerate_days": [1],
        "explanation": "压低预算并重排第二天",
    })

    def setUp(self):
        self.plan = _plan()
        ensure_stable_ids(self.plan)
        self.request = _request()
        self.kept_id = self.plan.days[1].attractions[0].stable_id

    def _fake_regenerate(self, request, plan, day_index, instruction, context, keep_stable_ids, pace_hint):
        from tests.test_revision_graph import _attraction
        new_plan = plan.model_copy(deep=True)
        kept = plan.days[day_index].attractions[0].model_copy(deep=True)
        fresh = _attraction("新开的美术馆")
        new_plan.days[day_index].attractions = [kept, fresh]
        ensure_stable_ids(new_plan)
        return new_plan

    def _parse(self, raw):
        llm = mock.Mock()
        llm.invoke.return_value = raw
        with mock.patch.object(graph, "_get_patch_llm", return_value=llm):
            return graph.parse_patch_node(dict(
                plan=self.plan, revision_instruction="预算压到2000，重新安排第二天", base_version=1), {})

    def test_parse_node_outputs_patch_and_regenerate(self):
        state = self._parse(self._COMPOSITE_RAW)
        self.assertIsNone(state.get("patch_error"))
        self.assertIsNotNone(state.get("plan_patch"))
        self.assertEqual([op.op for op in state["plan_patch"].operations], ["change_budget"])
        self.assertEqual(state["regenerate_request"]["day_indexes"], [1])

    def test_ops_on_regenerated_days_are_stripped(self):
        raw = json.dumps({
            "base_version": 1,
            "operations": [
                {"op": "remove_place", "target_stable_id": "d1-a1-xxxx", "reason": "x"},
                {"op": "change_budget", "budget_amount": 2000},
            ],
            "affected_day_indexes": [1],
            "regenerate_days": [1],
            "explanation": "x",
        })
        state = self._parse(raw)
        # 重排日上的 remove_place 被剔除（重排整日覆盖），change_budget 保留
        self.assertEqual([op.op for op in state["plan_patch"].operations], ["change_budget"])
        self.assertEqual(state["plan_patch"].affected_day_indexes, [])
        self.assertEqual(state["regenerate_request"]["day_indexes"], [1])

    def test_all_ops_on_regenerated_days_degrades_to_pure_regen(self):
        raw = json.dumps({
            "base_version": 1,
            "operations": [{"op": "remove_place", "target_stable_id": "d1-a1-xxxx"}],
            "affected_day_indexes": [1],
            "regenerate_days": [1],
            "explanation": "x",
        })
        state = self._parse(raw)
        self.assertIsNone(state.get("plan_patch"))
        self.assertIsNotNone(state["regenerate_request"])

    def test_full_graph_composite_applies_ops_then_regenerates(self):
        llm = mock.Mock()
        llm.invoke.return_value = self._COMPOSITE_RAW
        with mock.patch.object(graph, "_get_patch_llm", return_value=llm), \
             mock.patch.object(graph, "_regenerate_single_day", side_effect=self._fake_regenerate), \
             mock.patch("app.services.road_route_service.RoadRouteResolver", return_value=None):
            result = graph.run_revision_graph(self.request, self.plan, "预算压到2000，重新安排第二天")
        self.assertEqual(result.revision_status, "draft_ready")
        diff_ops = [c.op for c in result.revision_diff]
        self.assertIn("change_budget", diff_ops)
        self.assertIn("regenerate_day", diff_ops)
        self.assertIn("新开的美术馆", [a.name for a in result.days[1].attractions])
        # 未重排的天不被波及
        self.assertEqual([a.name for a in result.days[0].attractions],
                         [a.name for a in self.plan.days[0].attractions])

    def test_regenerate_failure_after_apply_rolls_back_atomically(self):
        llm = mock.Mock()
        llm.invoke.return_value = self._COMPOSITE_RAW
        with mock.patch.object(graph, "_get_patch_llm", return_value=llm), \
             mock.patch.object(graph, "_regenerate_single_day",
                               side_effect=DayPipelineError("地图物化失败")):
            result = graph.run_revision_graph(self.request, self.plan, "预算压到2000，重新安排第二天")
        # 原子回滚：重排失败则 op 阶段的改动也不作为可确认结果呈现
        self.assertEqual(result.revision_status, "rejected")
        self.assertEqual([a.name for a in result.days[1].attractions],
                         [a.name for a in self.plan.days[1].attractions])
        self.assertFalse(result.revision_diff)


class SingleDaySkeletonTests(unittest.TestCase):
    def setUp(self):
        self.plan = _plan()
        self.request = _request()

    def test_parse_single_day_skeleton_validates_date(self):
        from app.services.day_pipeline_service import parse_single_day_skeleton
        capacity = DayCapacity(date=self.plan.days[1].date, day_index=1,
                               available_minutes=480, suggested_count_min=1, suggested_count_max=4)
        raw = json.dumps({"days": [{"date": self.plan.days[1].date, "theme": "文艺",
                                    "places": ["798艺术区"], "hotel_name": ""}]})
        skeleton = parse_single_day_skeleton(raw, capacity)
        self.assertEqual(skeleton.theme, "文艺")
        self.assertEqual(skeleton.place_names, ["798艺术区"])
        with self.assertRaises(DayPipelineError):
            parse_single_day_skeleton(json.dumps({"days": [{"date": "2030-01-01", "places": ["x"]}]}), capacity)


class MaterializeIdentityTests(unittest.TestCase):
    """重排后同名景点继承旧 stable_id：diff 视为"保留"而非"移除+新增"。"""

    def setUp(self):
        self.plan = _plan()
        self.request = _request()

    def test_coincidentally_retained_place_inherits_old_id(self):
        from app.services.day_pipeline_service import materialize_single_day
        old_day = self.plan.days[1]
        old_ids = {a.name: a.stable_id for a in old_day.attractions}
        # 骨架保留"南锣鼓巷"（未点名保留）+ 换上新地点
        skeleton = DaySkeleton(date=old_day.date, theme="休闲",
                               place_names=["南锣鼓巷", "五道营胡同"])
        made = {"南锣鼓巷": _attraction("南锣鼓巷"), "五道营胡同": _attraction("五道营胡同")}
        with mock.patch("app.services.day_pipeline_service._materialize_place",
                        side_effect=lambda name, city, idx: (made[name], "候选池")):
            new_day = materialize_single_day(self.request, skeleton, old_day, keep_stable_ids=[])
        by_name = {a.name: a.stable_id for a in new_day.attractions}
        # 没点名保留，但同名景点身份保留
        self.assertEqual(by_name["南锣鼓巷"], old_ids["南锣鼓巷"])
        self.assertFalse(by_name["五道营胡同"])

    def test_explicit_keep_still_inherits_id(self):
        from app.services.day_pipeline_service import materialize_single_day
        old_day = self.plan.days[1]
        old_ids = {a.name: a.stable_id for a in old_day.attractions}
        skeleton = DaySkeleton(date=old_day.date, theme="休闲",
                               place_names=["什刹海", "雍和宫"])
        made = {"什刹海": _attraction("什刹海"), "雍和宫": _attraction("雍和宫")}
        with mock.patch("app.services.day_pipeline_service._materialize_place",
                        side_effect=lambda name, city, idx: (made[name], "候选池")):
            new_day = materialize_single_day(self.request, skeleton, old_day,
                                             keep_stable_ids=[old_ids["什刹海"]])
        by_name = {a.name: a.stable_id for a in new_day.attractions}
        self.assertEqual(by_name["什刹海"], old_ids["什刹海"])
        self.assertEqual(by_name["雍和宫"], old_ids["雍和宫"])


class RegenerateDiffAnnotationTests(unittest.TestCase):
    """diff 精度：保留景点时长变化显式标注。"""

    def test_duration_change_annotated_in_kept(self):
        before = _plan()
        target = before.days[1].attractions[0]  # 南锣鼓巷 90 分钟
        sid = target.stable_id
        after = before.model_copy(deep=True)
        moved = next(a for a in after.days[1].attractions if a.stable_id == sid)
        moved.visit_duration = 120
        changes = graph._build_regenerate_diff(before, after, [1], [])
        detail = changes[0].detail
        self.assertIn("南锣鼓巷（90→120分钟）", detail)
        self.assertIn("保留：", detail)

    def test_same_duration_not_annotated(self):
        before = _plan()
        after = before.model_copy(deep=True)
        changes = graph._build_regenerate_diff(before, after, [1], [])
        self.assertNotIn("分钟）", changes[0].detail)
        self.assertIn("保留：", changes[0].detail)


if __name__ == "__main__":
    unittest.main()
