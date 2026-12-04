"""4b 记忆蒸馏测试：事件驱动抽取、显式冲突过滤、畸形输入容错、状态流转。"""
import json
import unittest
import uuid

from app.services import memory_store, memory_distill_service as distill
from tests.test_revision_graph import _plan, _request


class FakeLLM:
    """脚本化蒸馏 LLM：invoke 返回预设文本，记录收到的 messages。"""

    def __init__(self, raw):
        self.raw = raw
        self.calls = []

    def invoke(self, messages, max_tokens=None, **kwargs):
        self.calls.append({"messages": messages, "max_tokens": max_tokens})
        return self.raw


def distill_payload(entries):
    return json.dumps(entries, ensure_ascii=False)


class SemanticDistillTests(unittest.TestCase):
    def setUp(self):
        from tests import use_temp_db
        use_temp_db(self)
        memory_store.initialize()
        self.user = f"u_distill_{uuid.uuid4().hex[:10]}"

    def test_semantic_happy_path(self):
        llm = FakeLLM(distill_payload([
            {"layer": "semantic", "content": "偏爱海滨路线", "confidence": 0.7, "city": ""},
        ]))
        written = distill.distill_semantic(self.user, _request(), _plan(), llm=llm)
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0]["content"], "偏爱海滨路线")
        self.assertEqual(written[0]["layer"], "semantic")
        self.assertTrue(llm.calls[0]["messages"][0]["content"].startswith("你只输出 JSON"))

    def test_episodic_gets_trip_pointer_and_expiry(self):
        llm = FakeLLM(distill_payload([
            {"layer": "episodic", "content": "12月去过威海住海景民宿", "confidence": 0.8, "city": "威海"},
        ]))
        written = distill.distill_episodic(self.user, _request(), _plan(),
                                           ["故宫博物院", "景山公园"], "有点赶",
                                           llm=llm, trip_id="trip-42")
        self.assertEqual(written[0]["trip_id"], "trip-42")
        self.assertIsNotNone(written[0]["expires_at"], "情景记忆必须带时效")

    def test_episodic_expiry_capped_at_90_days(self):
        llm = FakeLLM(distill_payload([
            {"layer": "episodic", "content": "某次行程经历", "confidence": 0.6, "city": ""},
        ]))
        written = distill.distill_episodic(self.user, _request(), _plan(), [], llm=llm)
        import time
        expected_cap = int(time.time()) + distill.MAX_EPISODIC_AGE_DAYS * 86400
        self.assertLessEqual(written[0]["expires_at"], expected_cap + 5)

    def _add_explicit_pref(self, content):
        """显式偏好真身在 preference_memories 表（与推断记忆分表存储）。"""
        import time as _time
        import uuid as _uuid
        from app.infrastructure.database import application_database
        with application_database.connection() as db:
            db.execute(
                "INSERT INTO preference_memories (id, user_id, content, city, enabled, "
                "updated_at, category, value, polarity, expires_at, revision) "
                "VALUES (?, ?, ?, '', 1, ?, 'general', '', 'prefer', NULL, 0)",
                (f"pref_{_uuid.uuid4().hex[:12]}", self.user, content, int(_time.time())))

    def test_explicit_conflict_filtered_by_code(self):
        # 显式偏好已有"不吃辣"；模型不听话输出了同义条目 → 代码层丢弃
        self._add_explicit_pref("不吃辣")
        llm = FakeLLM(distill_payload([
            {"layer": "semantic", "content": "不吃辣", "confidence": 0.9},
            {"layer": "semantic", "content": "喜欢海鲜", "confidence": 0.6},
        ]))
        written = distill.distill_semantic(self.user, _request(), _plan(), llm=llm)
        contents = [w["content"] for w in written]
        self.assertEqual(contents, ["喜欢海鲜"])

    def test_prompt_warns_about_explicit_prefs(self):
        self._add_explicit_pref("不吃辣")
        llm = FakeLLM(distill_payload([]))
        distill.distill_semantic(self.user, _request(), _plan(), llm=llm)
        user_prompt = llm.calls[0]["messages"][1]["content"]
        self.assertIn("不吃辣", user_prompt, "显式偏好清单必须进入提示词")
        self.assertIn("矛盾或重复的条目一律不要输出", user_prompt)

    def test_malformed_json_silent(self):
        for raw in ("不是JSON", '{"a": 1}', '["格式错误"', ""):
            llm = FakeLLM(raw)
            self.assertEqual(distill.distill_semantic(self.user, _request(), _plan(), llm=llm), [])

    def test_max_five_entries_clamped(self):
        llm = FakeLLM(distill_payload([
            {"layer": "semantic", "content": f"偏好倾向{i}", "confidence": 0.5}
            for i in range(9)
        ]))
        written = distill.distill_semantic(self.user, _request(), _plan(), llm=llm)
        self.assertEqual(len(written), distill.MAX_ENTRIES_PER_DISTILL)

    def test_wrong_layer_entries_dropped(self):
        llm = FakeLLM(distill_payload([
            {"layer": "procedural", "content": "程序记忆不该走蒸馏", "confidence": 0.9},
            {"layer": "semantic", "content": "合法条目", "confidence": 0.5},
        ]))
        written = distill.distill_semantic(self.user, _request(), _plan(), llm=llm)
        self.assertEqual([w["content"] for w in written], ["合法条目"])


class TripStatusFlowTests(unittest.TestCase):
    """拍板/回访的状态机：planned → committed → completed/cancelled。"""

    def setUp(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path as _Path
        from unittest import mock as _mock
        from app.infrastructure.database import application_database
        from app.services.trip_store_service import trip_store_service
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = _mock.patch.object(application_database, "path",
                                     _Path(self.temp.name) / "trip_flow.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = trip_store_service
        from app.services.trip_store_service import TripStoreService
        from app.services.auth_service import auth_service
        auth_service.initialize()  # resource_owners 表由 auth 初始化
        self.store = TripStoreService(_Path(self.temp.name) / "trip_flow.db")
        from app.models.schemas import SavedTripCreate
        from tests.test_trip_quality import make_request, make_day
        plan = make_plan_stub()
        self.trip = self.store.create_trip(
            SavedTripCreate(request=make_request(), plan=plan), owner_id="owner-1")
        self.assertEqual(self.trip.trip_status, "planned")

    def test_commit_then_completed(self):
        committed = self.store.commit_trip(self.trip.id)
        self.assertEqual(committed.trip_status, "committed")
        done = self.store.trip_feedback(self.trip.id, went=True, note="有点赶")
        self.assertEqual(done.trip_status, "completed")

    def test_feedback_cancelled(self):
        done = self.store.trip_feedback(self.trip.id, went=False)
        self.assertEqual(done.trip_status, "cancelled")
        with self.assertRaises(ValueError):
            self.store.commit_trip(self.trip.id)  # 取消后不允许重新落地

    def test_commit_unknown_trip_404(self):
        with self.assertRaises(KeyError):
            self.store.commit_trip("no-such-trip")


def make_plan_stub():
    """构造最小可入库计划（复用既有 fixture 零件）。"""
    from app.models.schemas import TripPlan, Budget
    from tests.test_revision_graph import _plan
    return _plan()


if __name__ == "__main__":
    unittest.main()


class ProceduralHarvestTests(unittest.TestCase):
    """4d 程序记忆：版本 diff 提取动作、两次才升格、证据带具体例子。"""

    def setUp(self):
        from tests import use_temp_db
        use_temp_db(self)
        memory_store.initialize()
        self.user = f"u_proc_{uuid.uuid4().hex[:10]}"

    def _plans(self):
        from app.models.schemas import TripPlan, Budget
        from tests.test_revision_graph import _plan
        base = _plan()
        # 两个历史文化类景点分别在不同版本被删 → del:历史文化 跨 2 次 diff，可升格
        base.days[0].attractions[0].category = "历史文化"  # 故宫博物院
        base.days[1].attractions[0].category = "历史文化"  # 南锣鼓巷
        plan_b = base.model_copy(deep=True)
        plan_b.days[0].attractions = [a for a in plan_b.days[0].attractions
                                      if a.name != "故宫博物院"]
        plan_c = plan_b.model_copy(deep=True)
        plan_c.days[1].attractions = [a for a in plan_c.days[1].attractions
                                      if a.name != "南锣鼓巷"]
        return base, plan_b, plan_c

    def test_actions_extracted_and_promoted_on_second_trip(self):
        from app.services.memory_distill_service import harvest_procedural
        base, plan_b, plan_c = self._plans()
        versions = [(1, base, "初始"), (2, plan_b, "删故宫"), (3, plan_c, "再删一处")]

        class FakeStore:
            def iter_version_plans(self, trip_id):
                return versions

        written = harvest_procedural(self.user, "trip-x", store=FakeStore())
        contents = {w["content"] for w in written}
        self.assertTrue(any("历史文化" in c for c in contents),
                        "删除故宫（历史文化类）应升格为倾向")
        stats = {s["action_key"]: s for s in memory_store.action_stats(self.user)}
        self.assertGreaterEqual(stats["del:历史文化"]["count"], 2)

    def test_density_action_extracted(self):
        from app.services.memory_distill_service import _extract_actions
        base, plan_b, _ = self._plans()
        # 一次修订共删两个景点 → 总密度 -2，应识别为 density:reduce
        plan_b.days[0].attractions = plan_b.days[0].attractions[:1]
        plan_b.days[1].attractions = plan_b.days[1].attractions[:2]
        keys = [k for k, _ in _extract_actions(base, plan_b, "删掉几个")]
        self.assertIn("density:reduce", keys)

    def test_single_occurrence_not_promoted(self):
        from app.services.memory_distill_service import harvest_procedural
        base, plan_b, _ = self._plans()
        versions = [(1, base, "初始"), (2, plan_b, "删故宫")]

        class FakeStore:
            def iter_version_plans(self, trip_id):
                return versions

        written = harvest_procedural(self.user, "trip-y", store=FakeStore())
        self.assertEqual(written, [], "单次动作不写倾向（防偶然污染）")

    def test_budget_action_detected(self):
        from app.services.memory_distill_service import _extract_actions
        from app.models.schemas import Budget
        base, plan_b, _ = self._plans()
        plan_a2 = base.model_copy(update={"budget": Budget(total=5000, per_person=5000, over_budget=False)})
        plan_b2 = plan_b.model_copy(update={"budget": Budget(total=3000, per_person=3000, over_budget=False)})
        keys = [k for k, _ in _extract_actions(plan_a2, plan_b2, "砍预算")]
        self.assertIn("budget:reduce", keys)
