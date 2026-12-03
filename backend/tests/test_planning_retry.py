"""重试接断点回归。

背景：任务失败会退避重试，但旧实现把原始请求原样放回延迟队列，
Worker 执行时 recover=False，图从头再跑一遍——断点存了却不用。
这里锁住三件事：重试负载带标记、Worker 透传、图真的从断点续。
"""
import json
import time
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import TestCase, mock

import fakeredis

from app.graphs import planning_graph as pg
from app.graphs.planning_graph import PlanningState, PlanningWaitingInput, run_planning_graph
from app.infrastructure import redis_client
from app.models.schemas import TripPlan, TripRequest
from app.services import planning_worker


def _request():
    start = (date.today() + timedelta(days=30)).isoformat()
    return TripRequest(
        destination_only=True, origin_city="上海", city="北京",
        start_date=start, end_date=start, travel_days=1,
        transportation="high_speed_train", accommodation="舒适型酒店",
    )


class RetryEnqueueTests(TestCase):
    def setUp(self):
        self._orig_client = redis_client._client
        redis_client._client = fakeredis.FakeRedis(decode_responses=True)
        redis_client._group_ready = False
        redis_client.set_job_state("retry-job", status="running", attempt=1)

    def tearDown(self):
        redis_client._client = self._orig_client
        redis_client._group_ready = False

    def test_retry_payload_marks_recover_without_mutating_input(self):
        original = {"attempt": 1, "request": {"city": "北京"}}
        self.assertTrue(redis_client.schedule_retry("retry-job", "plan", original, 1))
        members = redis_client._client.zrange(redis_client._RETRY, 0, -1)
        self.assertEqual(len(members), 1)
        queued = json.loads(members[0])
        self.assertIs(queued["payload"]["recover"], True)
        self.assertEqual(queued["payload"]["attempt"], 1)
        # 原字典不能被子调用改掉：Worker 同一轮还要用它回传事件
        self.assertNotIn("recover", original)


class WorkerRecoveryTests(TestCase):
    def setUp(self):
        self._orig_client = redis_client._client
        redis_client._client = fakeredis.FakeRedis(decode_responses=True)
        redis_client._group_ready = False

    def tearDown(self):
        redis_client._client = self._orig_client
        redis_client._group_ready = False

    def _execute(self, payload):
        captured = {}
        state = {
            "status": "queued", "queued_at": time.time(), "attempt": 0,
            "admission_until": time.time() + 600,
        }

        class FakeExecutor:
            def run(self, spec, *args, **kwargs):
                captured.update(spec)
                return TripPlan(
                    city="北京", start_date=_request().start_date,
                    end_date=_request().end_date, days=[], overall_suggestions="测试",
                )

        class FakeRecorder:
            def __init__(self, *args, **kwargs):
                self.diagnostics = []

            def callback(self):
                return lambda *a, **k: None

            def diagnostic(self, event):
                self.diagnostics.append(event)

            def mark_started(self, attempt):
                pass

            def complete(self, plan):
                self.completed = plan

            def waiting_input(self, question):
                pass

            def cancel(self):
                pass

            def fail(self, message):
                self.failed = message

        recorder = FakeRecorder()
        fields = {"job_id": "retry-job", "type": "plan", "payload": json.dumps(payload)}
        with mock.patch.object(redis_client, "get_job_state", side_effect=lambda *a, **k: state), \
             mock.patch.object(redis_client, "set_job_state"), \
             mock.patch.object(redis_client, "heartbeat_job", return_value=True), \
             mock.patch.object(redis_client, "owns_job_lease", return_value=True), \
             mock.patch.object(redis_client, "ack_job"), \
             mock.patch("app.services.planning_job_service.RedisJobRecorder", return_value=recorder), \
             mock.patch("app.services.job_process.isolated_executor", FakeExecutor()):
            planning_worker._execute("1-0", fields)
        return captured, recorder

    def test_retry_payload_requests_checkpoint_recovery(self):
        spec, recorder = self._execute({"attempt": 1, "recover": True})
        self.assertIs(spec["recover"], True)
        self.assertTrue(any(e.get("reason") == "retry_from_checkpoint" for e in recorder.diagnostics))

    def test_plain_message_does_not_request_recovery(self):
        spec, _ = self._execute({"attempt": 0})
        self.assertIs(spec["recover"], False)


class RetryEndToEndTests(TestCase):
    """真图 + InMemorySaver：第一次失败，第二次重试必须从断点续，不重跑研究。

    这是"白存了断点"那个问题的直接验收：只验证负载和分支选择不够，
    要证明研究节点确实没有被第二次触发。
    """

    def setUp(self):
        from langgraph.checkpoint.memory import InMemorySaver
        from tests.test_langgraph_stage_e import StubPlanner
        from app.services.trip_quality_service import trip_quality_service

        self._orig_client = redis_client._client
        redis_client._client = fakeredis.FakeRedis(decode_responses=True)
        redis_client._group_ready = False

        class CountingPlanner(StubPlanner):
            def __init__(self):
                super().__init__()
                self.research_calls = {}
                self.fail_generation = 1

            def _count(self, label):
                self.research_calls[label] = self.research_calls.get(label, 0) + 1

            def run_agent_safely(self, agent, query, label):
                self._count(label)
                return super().run_agent_safely(agent, query, label)

            def query_transportation_context(self, request):
                self._count("跨城交通")
                return super().query_transportation_context(request)

            def parse_response(self, response, request):
                if self.fail_generation:
                    self.fail_generation -= 1
                    raise RuntimeError("模拟第一次生成失败")
                return super().parse_response(response, request)

        self.planner = CountingPlanner()
        self.hotel_queries = 0
        self.patches = [
            mock.patch.object(pg, "get_checkpointer", return_value=InMemorySaver()),
            mock.patch.object(pg, "_get_planner", return_value=self.planner),
            mock.patch.object(pg, "research_hotels", side_effect=self._hotel),
            mock.patch.object(
                trip_quality_service, "finalize",
                side_effect=lambda plan, request, **kwargs: plan,
            ),
            mock.patch.object(
                trip_quality_service, "refine_overall_suggestions",
                side_effect=lambda plan, request, **kwargs: plan.overall_suggestions,
            ),
        ]
        for patch in self.patches:
            patch.start()
        pg.reset_compiled_graph()

    def _hotel(self, request):
        self.hotel_queries += 1
        return [], "酒店检索降级"

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        pg.reset_compiled_graph()
        redis_client._client = self._orig_client
        redis_client._group_ready = False

    def _request(self):
        from tests.test_langgraph_stage_e import _request
        # 经济型酒店：预算内，避免第二次执行落到预算确认中断
        return _request("经济型酒店")

    def test_retry_resumes_without_rerunning_research(self):
        first = run_planning_graph(self._request(), None, job_id="retry-e2e")
        self.assertTrue(first.is_fallback, "第一次失败应走降级参考计划")
        research_after_first = dict(self.planner.research_calls)
        hotel_after_first = self.hotel_queries
        self.assertTrue(research_after_first, "第一次至少跑过一次研究分支")

        second = run_planning_graph(self._request(), None, job_id="retry-e2e", recover=True)

        self.assertFalse(second.is_fallback, "第二次应产出正常计划")
        self.assertEqual(
            self.planner.research_calls, research_after_first,
            "重试不应重新执行研究节点",
        )
        self.assertEqual(self.hotel_queries, hotel_after_first, "重试不应重新检索酒店")
        # 断点停在 generate_plan 之前：第二次应"重跑生成、不重跑研究"，
        # 而不是直接返回上一轮降级结果（那是 fallback，没有存成 result）。
        self.assertEqual(len(self.planner.generated), 1, "第二次应重新执行生成节点")

    def test_without_recover_the_same_job_reruns_research(self):
        run_planning_graph(self._request(), None, job_id="retry-e2e-b")
        research_after_first = dict(self.planner.research_calls)

        run_planning_graph(self._request(), None, job_id="retry-e2e-b", recover=False)

        self.assertNotEqual(
            self.planner.research_calls, research_after_first,
            "不带 recover 时会从头重跑，这正是要修掉的行为",
        )


class CheckpointBranchTests(TestCase):
    """图入口的分支选择：续跑、重入中断、没有可续点时重开。"""

    def _run(self, checkpoint, **kwargs):
        class FakeGraph:
            checkpointer = object()

            def __init__(self):
                self.payloads = []

            def get_state(self, config):
                return checkpoint

            def invoke(self, payload, config):
                self.payloads.append(payload)
                raise PlanningWaitingInput({"type": "budget_confirm"})

        graph = FakeGraph()

        class Planner:
            def report_progress(self, *args, **kwargs):
                pass

        with mock.patch.object(pg, "_get_planner", return_value=Planner()), \
             mock.patch.object(pg, "get_planning_graph", return_value=graph):
            try:
                run_planning_graph(_request(), None, job_id="retry-1", recover=True, **kwargs)
            except PlanningWaitingInput:
                pass
        return graph.payloads

    def test_pending_interrupt_is_reentered_instead_of_restarting(self):
        checkpoint = SimpleNamespace(next=(), values={"plan": None}, tasks=[SimpleNamespace(interrupts=(object(),))])
        self.assertEqual(self._run(checkpoint), [None])

    def test_resume_wins_even_when_interrupt_metadata_is_missing(self):
        # RedisSaver 0.2.1 恢复出的 task.interrupts 可能为空，但 next 仍指向确认节点。
        # 此时如果先判"有待执行节点"，就会丢掉用户的回答并再次暂停。
        checkpoint = SimpleNamespace(next=("budget_confirm",), values={"plan": None}, tasks=[])
        payloads = self._run(
            checkpoint, resume_value="keep", expected_question={"type": "budget_confirm"}
        )
        self.assertEqual(len(payloads), 1)
        self.assertIsNotNone(payloads[0])
        self.assertEqual(getattr(payloads[0], "resume", None), "keep")

    def test_empty_checkpoint_restarts_from_state(self):
        checkpoint = SimpleNamespace(next=(), values={}, tasks=[])
        payloads = self._run(checkpoint)
        self.assertEqual(len(payloads), 1)
        # PlanningState 是 TypedDict：没有可续进度时传入的是"新任务状态"而不是 None。
        # 注：原断言含 payloads[0]["mode"] == "plan"，债 4 拆分 state 时 mode 字段
        # 已删除（它在全项目只写不读，"哪张图"由入口函数本身决定），
        # 改为断言 job_id 与 request 仍在，确认新状态构造未丢字段。
        self.assertEqual(payloads[0]["job_id"], "retry-1")
        self.assertEqual(payloads[0]["request"].city, "北京")

    def test_finished_checkpoint_returns_result_without_invoking(self):
        plan = TripPlan(
            city="北京", start_date=_request().start_date, end_date=_request().end_date,
            days=[], overall_suggestions="已有结果",
        )
        checkpoint = SimpleNamespace(next=(), values={"result": plan}, tasks=[])
        captured = {}

        class FakeGraph:
            checkpointer = object()

            def get_state(self, config):
                return checkpoint

            def invoke(self, payload, config):
                captured["called"] = True
                raise AssertionError("已有结果时不应再次执行图")

        class Planner:
            def report_progress(self, *args, **kwargs):
                pass

        with mock.patch.object(pg, "_get_planner", return_value=Planner()), \
             mock.patch.object(pg, "get_planning_graph", return_value=FakeGraph()):
            result = run_planning_graph(_request(), None, job_id="retry-1", recover=True)
        self.assertIs(result, plan)
        self.assertNotIn("called", captured)
